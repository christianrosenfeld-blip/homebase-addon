"""HOMEBASE Connector: verbindet Home Assistant mit HOMEBASE.

Nur ausgehende Verbindungen:
  - zu Home Assistant über den Supervisor-Proxy (SUPERVISOR_TOKEN, nichts konfigurieren)
  - zu HOMEBASE (Supabase) über RPC-Funktionen, angemeldet mit einem Connector-Token

Ausschließlich Python-Standardbibliothek.
"""
import base64
import hashlib
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request

log = logging.getLogger("homebase")

HA_API = os.environ.get("HA_API", "http://supervisor/core/api")
ALLOWED = {"light": {"turn_on", "turn_off", "toggle"}, "switch": {"turn_on", "turn_off", "toggle"}, "scene": {"turn_on"},
           "vacuum": {"turn_on", "turn_off", "pause", "locate", "set_fan_speed"}, "climate": {"set_temperature"},
           "select": {"select_option", "start_program"}, "button": {"press"},
           "media_player": {"play", "pause", "next", "previous", "set_volume", "play_music", "turn_on", "turn_off", "select_option", "press"}}
# Saugroboter: Einschalten = Reinigung starten, Ausschalten = zurück zur Station
SERVICE_MAP = {("vacuum", "turn_on"): "start", ("vacuum", "turn_off"): "return_to_base",
               ("media_player", "play"): "media_play", ("media_player", "pause"): "media_pause",
               ("media_player", "next"): "media_next_track", ("media_player", "previous"): "media_previous_track"}
# Was ein Lautsprecher gerade kann, meldet Home Assistant als Bitfeld (MediaPlayerEntityFeature)
MUSIC_FEATURES = (("pause", 1), ("volume", 4), ("previous", 16), ("next", 32), ("search", 512), ("play", 16384))
# Fernseher melden zusätzlich, ob sie sich ein- und ausschalten lassen und ob sie Apps starten
TV_FEATURES = (("pause", 1), ("volume", 4), ("play", 16384), ("on", 128), ("off", 256), ("source", 2048), ("step", 1024))
TV_ACTIONS = {"play", "pause", "set_volume", "turn_on", "turn_off", "select_option", "press"}
# Soundbars verschlucken Lautstärke-Tasten, die zu dicht aufeinander folgen
VOLUME_GAP = 0.15
TV_KEYS = {"UP", "DOWN", "LEFT", "RIGHT", "ENTER", "BACK", "HOME", "VOLUMEUP", "VOLUMEDOWN", "MUTE"}
SYNC_DOMAINS = ("light", "switch", "scene", "vacuum", "climate", "sensor", "binary_sensor")
WEATHER_ID = "sensor.homebase_wetter"
KEEP_ATTRS = ("brightness", "supported_color_modes", "color_mode", "unit_of_measurement", "device_class", "icon", "battery_level", "is_hue_group", "hue_type",
              "current_temperature", "temperature", "min_temp", "max_temp", "target_temp_step", "hvac_action",
              "fan_speed", "fan_speed_list")

# Technische Schalter bleiben weg: Sauger, Waschmaschine, Hue-Automationen, FRITZ!Box (Internetzugang, WLAN).
# Lichter, Schalter, Szenen, Sauger, Heizung, Fenster-/Türsensoren + Sensoren von Home Connect (Waschmaschine), jeweils mit Raum
ENTITY_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- set ids = (states.light | map(attribute='entity_id') | list)"
    " + (states.switch | map(attribute='entity_id')"
    " | reject('in', integration_entities('roborock') + integration_entities('home_connect') + integration_entities('hue') + integration_entities('fritz')) | list)"
    " + (states.scene | map(attribute='entity_id') | list)"
    " + (states.vacuum | map(attribute='entity_id') | list)"
    " + (states.climate | map(attribute='entity_id') | list)"
    " + (states.binary_sensor | selectattr('attributes.device_class', 'defined')"
    " | selectattr('attributes.device_class', 'in', ['window', 'door', 'opening']) | map(attribute='entity_id') | list)"
    " + (integration_entities('home_connect') | select('match', '^(sensor|binary_sensor)\\\\.') | list) -%}"
    "{%- for e in ids | unique -%}{%- set ns.out = ns.out + [[e, area_name(e) or '']] -%}{%- endfor -%}"
    "{{ ns.out | to_json }}"
)


# Wartungssensoren der Saugroboter (Integration „roborock“): [Entität, Raum, Gerätename]
ROBOT_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for e in integration_entities('roborock') | select('match', '^(sensor|binary_sensor)\\\\.') -%}"
    "{%- set ns.out = ns.out + [[e, area_name(e) or '', device_attr(e, 'name_by_user') or device_attr(e, 'name') or '']] -%}"
    "{%- endfor -%}{{ ns.out | to_json }}"
)
# Bedienelemente von Saugrobotern und Waschmaschine: [Entität, Raum, Geräte-ID, Gerätekennung, Integration]
CONTROL_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for i in ['roborock', 'home_connect'] -%}{%- for e in integration_entities(i) -%}"
    "{%- set ident = (device_attr(e, 'identifiers') or []) | map('last') | map('string') | sort | first | default('') -%}"
    "{%- set ns.out = ns.out + [[e, area_name(e) or '', device_id(e) or '', ident, i]] -%}"
    "{%- endfor -%}{%- endfor -%}{{ ns.out | to_json }}"
)
# Bedienelemente erkennt man am Namensende (deutsch oder englisch), Auswahlen der Waschmaschine an ihren Werten
CONTROLS = {
    ("roborock", "select"): (
        ("mop_intensity", r"wisch intensitat|mop intensity"), ("mop_mode", r"wisch modus|mop mode"),
        ("cleaning_mode", r"reinigungsmodus|cleaning mode"), ("water_flow", r"wasserdurchfluss|water flow"),
        ("route", r"reinigungsroute|cleaning route"), ("cycles", r"reinigungszyklen|cleaning cycles"),
        ("dust_mode", r"entleerungsmodus|empty mode"),
    ),
    ("roborock", "switch"): (
        ("empty", r"staubentleerung|dust emptying"), ("mop_wash", r"moppwasche|mop washing"),
        ("mop_dry", r"mopptrocknung|mop drying"),
    ),
    ("roborock", "button"): (
        ("empty", r"staubbehalter entleeren|empty dustbin"), ("dock_fix", r"ladestation fehler beheben|resolve dock error"),
    ),
    ("home_connect", "select"): (("program", r"ausgewahltes programm|selected program"),),
    ("home_connect", "number"): (("finish", r"beenden in relativ|finish in relative"),),
    ("home_connect", "switch"): (
        ("prewash", r"vorwasche|prewash|pre wash"), ("less_ironing", r"bugelleicht|less ironing"),
        ("water_plus", r"wasser|water plus"), ("rinse_hold", r"spulstopp|rinse hold"), ("soak", r"einweichen|soak(ing)?"),
        ("silent", r"stiller modus|silent mode"), ("mini_load", r"miniladung|mini load"),
        ("speed_plus", r"vario speed( plus)?"), ("intensive_plus", r"intensiv|intensive plus"),
        ("idos1", r"i dos 1 (aktiv|active)"), ("idos2", r"i dos 2 (aktiv|active)"),
    ),
    ("home_connect", "button"): (
        ("pause", r"programm pausieren|pause program"), ("resume", r"programm fortsetzen|resume program"),
        ("stop", r"programm stoppen|stop program"),
    ),
}
WASHER_OPTIONS = (
    ("temperature", "laundry_care_washer_enum_type_temperature_"), ("spin", "laundry_care_washer_enum_type_spin_speed_"),
    ("rinse_plus", "laundry_care_washer_enum_type_rinse_plus_"), ("stains", "laundry_care_washer_enum_type_stains_"),
    ("vario", "laundry_care_common_enum_type_vario_perfect_"),
)
# So heißen dieselben Einstellungen in der Home-Assistant-Aktion „Programm und Optionen setzen“
WASHER_FIELDS = {
    "temperature": "laundry_care_washer_option_temperature", "spin": "laundry_care_washer_option_spin_speed",
    "rinse_plus": "laundry_care_washer_option_rinse_plus", "stains": "laundry_care_washer_option_stains",
    "vario": "laundry_care_common_option_vario_perfect", "silent": "laundry_care_common_option_silent_mode",
    "prewash": "laundry_care_washer_option_prewash", "less_ironing": "laundry_care_washer_option_less_ironing",
    "water_plus": "laundry_care_washer_option_water_plus", "rinse_hold": "laundry_care_washer_option_rinse_hold",
    "soak": "laundry_care_washer_option_soak", "mini_load": "laundry_care_washer_option_mini_load",
    "intensive_plus": "laundry_care_washer_option_intensive_plus",
    "idos1": "laundry_care_washer_option_i_dos_1_active", "idos2": "laundry_care_washer_option_i_dos_2_active",
}
# Echo-Lautsprecher der Integration „Alexa Devices“ (ab Home Assistant 2026.6): [Entität, Raum, Geräte-ID]
MUSIC_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for e in integration_entities('alexa_devices') | select('match', '^media_player\\\\.') -%}"
    "{%- set ns.out = ns.out + [[e, area_name(e) or '', device_id(e) or '']] -%}"
    "{%- endfor -%}{{ ns.out | to_json }}"
)
# Nächster Timer je Echo: [Entität, Raum, Gerätename]. Wecker und Erinnerungen bleiben in Home Assistant.
TIMER_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for e in integration_entities('alexa_devices') | select('match', '^sensor\\\\..*timer(_[0-9]+)?$') -%}"
    "{%- set ns.out = ns.out + [[e, area_name(e) or '', device_attr(e, 'name_by_user') or device_attr(e, 'name') or '']] -%}"
    "{%- endfor -%}{{ ns.out | to_json }}"
)
# Fernseher der Integration „LG webOS TV“: [Entität, Raum]
TV_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for e in integration_entities('webostv') | select('match', '^media_player\\\\.') -%}"
    "{%- set ns.out = ns.out + [[e, area_name(e) or '']] -%}"
    "{%- endfor -%}{{ ns.out | to_json }}"
)
# Einkaufsliste der Integration „Alexa Devices“: [Entität, Name]
ALEXA_TEMPLATE = (
    "{%- set ns = namespace(out=[]) -%}"
    "{%- for e in integration_entities('alexa_devices') | select('match', '^todo\\\\.') -%}"
    "{%- set ns.out = ns.out + [[e, state_attr(e, 'friendly_name') or '']] -%}"
    "{%- endfor -%}{{ ns.out | to_json }}"
)
SHOPPING = re.compile(r"(einkaufsliste|shopping[ _]list)$", re.I)
# Restlaufzeiten erkennt man nur am Namen (deutsch oder englisch, je nach Sprache von Home Assistant)
LEFT = re.compile(r"verbleib|_left|\bleft\b|remaining")
PARTS = (
    ("dock_brush", r"burstenwartung|maintenance.brush|cleaning.brush"),
    ("main_brush", r"hauptburste|main.brush"),
    ("side_brush", r"seitenburste|side.brush"),
    ("strainer", r"schmutzfanger|strainer"),
    ("mop", r"lebensdauer.*mop|mop.life"),
    ("filter", r"filter"),
    ("sensor", r"sensor"),
)


def maintenance_kind(st: dict) -> str | None:
    """Welche Wartung ein Roborock-Sensor beschreibt, oder None (dann wird er nicht übertragen)."""
    a = st.get("attributes") or {}
    domain, _, slug = str(st.get("entity_id", "")).partition(".")
    if domain == "binary_sensor":
        return "problem" if a.get("device_class") == "problem" else None
    options = a.get("options") or []
    if "main_brush_jammed" in options:
        return "vacuum_error"
    if "water_empty" in options and "ok" in options:
        return "dock_error"
    if a.get("device_class") != "duration":
        return None
    text = slug + " " + str(a.get("friendly_name", "")).lower().translate(str.maketrans("äöü", "aou"))
    if not LEFT.search(text):
        return None
    return next((kind for kind, pattern in PARTS if re.search(pattern, text)), None)


def control_kind(st: dict, integration: str) -> str | None:
    """Welches Bedienelement eine Entität ist, oder None (dann wird sie nicht übertragen)."""
    a = st.get("attributes") or {}
    domain, _, slug = str(st.get("entity_id", "")).partition(".")
    options = [str(o) for o in a.get("options") or []]
    if integration == "home_connect" and domain == "select":
        for kind, prefix in WASHER_OPTIONS:
            if any(o.startswith(prefix) for o in options):
                return kind
        # Nur Wäsche: Backofen, Kaffeemaschine und andere Geräte startet HOMEBASE nicht
        if not options or not all(re.match(r"laundry_care_\w*program_", o) for o in options):
            return None

    def plain(text):
        text = text.lower().translate(str.maketrans("äöü", "aou"))
        return re.sub(r"[^a-z0-9]+", " ", text).strip()
    texts = plain(str(a.get("friendly_name", ""))), re.sub(r" \d+$", "", plain(slug))
    for kind, pattern in CONTROLS.get((integration, domain), ()):
        if any(re.search(rf"(^| )({pattern})$", t) for t in texts):
            return kind
    return None


def error_text(err: Exception) -> str:
    """Grund eines Fehlers; Home Assistant nennt ihn im Antworttext."""
    if isinstance(err, urllib.error.HTTPError):
        try:
            message = json.loads(err.read()).get("message")
            if message:
                return str(message)
        except Exception:  # noqa: BLE001 - dann eben nur der Statuscode
            pass
    return str(err)


def plain_words(text: str) -> str:
    """Für Vergleiche: ohne Klammerzusätze, Akzente, Satzzeichen und Großschreibung."""
    text = re.sub(r"[(\[][^)\]]*[)\]]", " ", text)
    text = "".join(ch for ch in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(ch))
    return " ".join(re.findall(r"[^\W_]+", text))


OTHER_VERSION = re.compile(r"\b(live|remix|karaoke|instrumental|cover|tribute)\b", re.I)


def is_song(wanted: str, title: str, credits: str) -> bool:
    """Ob der laufende Titel der gewünschte ist. wanted: „Titel von Interpret“, credits: Interpret und Album laut Echo."""
    if OTHER_VERSION.search(title) and not OTHER_VERSION.search(wanted):
        return False
    # „Lied - 2011 Remaster“ ist dasselbe Lied
    name = plain_words(re.sub(r"\s+-\s+.*(remaster|version|edit|mono|stereo).*$", "", title, flags=re.I))
    text = plain_words(wanted)
    if not name or not text.startswith(name + " von "):
        return False
    artist = [w for w in text[len(name) + 5:].split() if w not in ("und", "and", "the", "die", "der", "das")]
    if name != text.rpartition(" von ")[0]:
        # „von“ steht auch im Titel oder im Namen: Dann muss der Name gleich nach dem Titel beginnen
        artist = artist[:1]
    return not artist or not plain_words(credits) or bool(set(artist) & set(plain_words(credits).split()))


def decode_code(code: str) -> dict:
    """Verbindungscode aus HOMEBASE: base64url(JSON {u: Supabase-URL, k: öffentlicher Schlüssel, t: Token})."""
    code = code.strip()
    cfg = json.loads(base64.urlsafe_b64decode(code + "=" * (-len(code) % 4)))
    if not str(cfg.get("u", "")).startswith("https://") or not str(cfg.get("t", "")).startswith("hbc_") or not cfg.get("k"):
        raise ValueError("Verbindungscode ungültig")
    return {"url": cfg["u"].rstrip("/"), "key": cfg["k"], "token": cfg["t"]}


def http(method: str, url: str, headers: dict, body=None, timeout: float = 10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def slim(st: dict) -> dict:
    a = st.get("attributes", {}) or {}
    return {
        "entity_id": st["entity_id"],
        "name": str(a.get("friendly_name") or st["entity_id"])[:120],
        "state": str(st.get("state", ""))[:255],
        "attributes": {
            **{k: a[k] for k in KEEP_ATTRS if k in a},
            # Lichtgruppen (z. B. Hue-Räume) nennen ihre Mitglieder unter entity_id
            **({"members": [str(m) for m in a["entity_id"]][:50]} if isinstance(a.get("entity_id"), list) else {}),
        },
    }


def weather(states: list[dict]) -> dict:
    """Das Wetter zuhause: nur Zustand und Temperatur, kein Ort.

    Läuft als Sensor, damit die Datenbank keine neue Geräteart braucht. Bevorzugt wird die Vorhersage, die Home Assistant selbst einrichtet.
    """
    found = [st for st in states if str(st.get("entity_id", "")).startswith("weather.") and st.get("state") not in (None, "", "unknown", "unavailable")]
    if not found:
        return {}
    st = min(found, key=lambda s: (not s["entity_id"].startswith("weather.forecast_"), s["entity_id"]))
    a = st.get("attributes") or {}
    t = a.get("temperature")
    if isinstance(t, (int, float)) and a.get("temperature_unit") == "°F":
        t = (t - 32) / 1.8
    return {WEATHER_ID: {"entity_id": WEATHER_ID, "name": "Wetter", "state": str(st["state"])[:255], "area": "",
                         "attributes": {"ctl": "weather", **({"temperature": round(t)} if isinstance(t, (int, float)) else {})}}}


def music(st: dict, area: str) -> dict:
    """Lautsprecher mit dem, was gerade läuft. Cover und Spielposition bleiben weg."""
    a = st.get("attributes") or {}
    features = a.get("supported_features") or 0
    volume = a.get("volume_level")
    d = slim(st)
    d["attributes"] = {
        "ctl": "music", "can": [name for name, bit in MUSIC_FEATURES if features & bit],
        **({"volume": round(volume * 100)} if isinstance(volume, (int, float)) else {}),
        **({k: str(a[f"media_{k}"])[:200] for k in ("title", "artist") if a.get(f"media_{k}")} if st.get("state") in ("playing", "paused") else {}),
    }
    d["area"] = area
    return d


def television(st: dict, area: str) -> dict:
    """Fernseher mit laufender App und Lautstärke. Einen Titel gibt es nur beim Fernsehsender."""
    a = st.get("attributes") or {}
    features = a.get("supported_features") or 0
    volume = a.get("volume_level")
    d = slim(st)
    d["attributes"] = {
        "ctl": "tv", "can": [name for name, bit in TV_FEATURES if features & bit],
        **({"volume": round(volume * 100)} if isinstance(volume, (int, float)) else {}),
        **({"options": [str(o)[:120] for o in a["source_list"]][:100]} if isinstance(a.get("source_list"), list) else {}),
        **({"source": str(a["source"])[:120]} if a.get("source") else {}),
        **({"title": str(a["media_title"])[:200]} if a.get("media_title") else {}),
    }
    d["area"] = area
    return d


def people(states: list) -> dict[str, dict]:
    """Personen aus Home Assistant, nur mit „zuhause“ oder „nicht zuhause“ laut Router (WLAN).

    Übertragen werden nur Personen, denen ein Router-Tracker zugeordnet ist (Einstellungen → Personen).
    Standort, Zonen, IP- und MAC-Adresse bleiben in Home Assistant.
    """
    router = {s["entity_id"]: s.get("state") for s in states
              if str(s.get("entity_id", "")).startswith("device_tracker.")
              and (s.get("attributes") or {}).get("source_type") == "router"}
    out = {}
    for s in states:
        if not str(s.get("entity_id", "")).startswith("person."):
            continue
        a = s.get("attributes") or {}
        mine = [router[t] for t in a.get("device_trackers") or [] if t in router]
        if not mine:
            continue
        state = "home" if "home" in mine else "not_home" if "not_home" in mine else "unknown"
        out[s["entity_id"]] = {"entity_id": s["entity_id"], "name": str(a.get("friendly_name") or s["entity_id"])[:120],
                               "state": state, "attributes": {}, "area": ""}
    return out


def valid_command(c: dict) -> bool:
    """Zweite Sicherung neben der Datenbank: nur erlaubte Aktionen und Daten."""
    dom = str(c.get("entity_id", "")).split(".")[0]
    if dom != c.get("domain") or c.get("action") not in ALLOWED.get(dom, set()):
        return False
    data = c.get("data") or {}
    if data == {}:
        return dom != "climate" and c["action"] not in ("select_option", "set_fan_speed", "set_volume", "play_music")
    if c["action"] == "set_volume":
        v = data.get("volume") if set(data) == {"volume"} else None
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100
    if c["action"] == "play_music":
        v = data.get("search") if set(data) == {"search"} else None
        return isinstance(v, str) and 1 <= len(v.strip()) <= 100 and v.isprintable()
    if c["action"] == "press":
        return dom == "media_player" and set(data) == {"option"} and data["option"] in TV_KEYS
    if c["action"] in ("select_option", "set_fan_speed"):
        key = "option" if c["action"] == "select_option" else "fan_speed"
        return set(data) == {key} and isinstance(data[key], str) and 1 <= len(data[key]) <= 120
    if c["action"] == "start_program":
        v = data.get("finish_in") if set(data) == {"finish_in"} else None
        return isinstance(v, int) and not isinstance(v, bool) and 60 <= v <= 86400
    if dom == "climate":
        v = data.get("temperature") if set(data) == {"temperature"} else None
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 5 <= v <= 30
    if dom != "light" or set(data) != {"brightness_pct"}:
        return False
    v = data["brightness_pct"]
    return isinstance(v, (int, float)) and 1 <= v <= 100


class Connector:
    def __init__(self, cfg: dict, ha_token: str, http_fn=http, released=()):
        # Freigegebene Schalter und Szenen. Leer: alle, wie bisher
        self.released = {str(e).strip() for e in released if str(e).strip()}
        self.cfg, self.ha_token, self.http = cfg, ha_token, http_fn
        self.areas: dict[str, str] = {}
        self.sent: dict[str, dict] = {}
        self.robots: dict[str, tuple[str, str]] = {}
        # Entität → (Raum, Geräte-ID in Home Assistant, anonyme Gerätekennung, Integration)
        self.controls: dict[str, tuple[str, str, str, str]] = {}
        # Lautsprecher → (Raum, Geräte-ID in Home Assistant)
        self.speakers: dict[str, tuple[str, str]] = {}
        # Timer → (Raum, Name des Echo)
        self.timers: dict[str, tuple[str, str]] = {}
        # Fernseher → Raum
        self.tvs: dict[str, str] = {}
        # Langsame Befehle (Cloud von Roborock, Bosch und Amazon) laufen getrennt, damit Licht nie wartet
        self.slow: queue.Queue | None = None
        # Lautsprecher haben eine eigene Warteschlange, damit Pause nicht auf Roboter oder Waschmaschine wartet
        self.music: queue.Queue | None = None
        # Auch der Fernseher wartet auf niemanden: Reagiert er nicht, sollen Licht und Musik weiterlaufen
        self.tv: queue.Queue | None = None
        # Lautsprecher und Fernseher → jüngster Lautstärkebefehl. Ältere, die noch warten, werden übersprungen
        self.volume: dict[str, int] = {}
        # Nach einem Befehl den neuen Zustand gleich melden, nicht erst beim nächsten Abgleich
        self.changed = threading.Event()
        self.waits = True
        # Formulierung, mit der Alexa zuletzt den richtigen Titel gefunden hat
        self.wording = 0
        self.maint_seen: dict[str, str] | None = None
        self.maint_next = 0.0

    # --- Home Assistant
    def ha(self, method: str, path: str, body=None, timeout: float = 10):
        return self.http(method, HA_API + path, {"Authorization": f"Bearer {self.ha_token}"}, body, timeout)

    def may_share(self, entity: str) -> bool:
        return not self.released or entity.split(".")[0] not in ("switch", "scene") or entity in self.released

    def refresh_entities(self):
        rendered = self.ha("POST", "/template", {"template": ENTITY_TEMPLATE})
        pairs = json.loads(rendered) if isinstance(rendered, str) else rendered
        self.areas = {e: a for e, a in pairs if e.split(".")[0] in SYNC_DOMAINS and self.may_share(e)}
        try:
            rendered = self.ha("POST", "/template", {"template": ROBOT_TEMPLATE})
            rows = json.loads(rendered) if isinstance(rendered, str) else rendered
            self.robots = {e: (a, re.sub(r"\s+dock$", "", n, flags=re.I)) for e, a, n in rows or []}
        except Exception as err:  # noqa: BLE001 - Wartung ist Zusatz, Licht und Co. laufen weiter
            log.warning("Wartungssensoren nicht lesbar: %s", err)
        try:
            rendered = self.ha("POST", "/template", {"template": CONTROL_TEMPLATE})
            rows = json.loads(rendered) if isinstance(rendered, str) else rendered
            self.controls = {
                # Die Kennung enthält die Seriennummer, deshalb wird nur ein Hash übertragen. Station und Roboter gehören zusammen.
                e: (a, dev, hashlib.sha256(f"{i}:{re.sub(r'_dock$', '', ident)}".encode()).hexdigest()[:12] if ident else "", i)
                for e, a, dev, ident, i in rows or []}
        except Exception as err:  # noqa: BLE001
            log.warning("Bedienelemente nicht lesbar: %s", err)
        try:
            rendered = self.ha("POST", "/template", {"template": MUSIC_TEMPLATE})
            rows = json.loads(rendered) if isinstance(rendered, str) else rendered
            self.speakers = {e: (a, dev) for e, a, dev in rows or []}
        except Exception as err:  # noqa: BLE001
            log.warning("Lautsprecher nicht lesbar: %s", err)
        try:
            rendered = self.ha("POST", "/template", {"template": TIMER_TEMPLATE})
            rows = json.loads(rendered) if isinstance(rendered, str) else rendered
            self.timers = {e: (a, n) for e, a, n in rows or []}
        except Exception as err:  # noqa: BLE001
            log.warning("Timer nicht lesbar: %s", err)
        try:
            rendered = self.ha("POST", "/template", {"template": TV_TEMPLATE})
            rows = json.loads(rendered) if isinstance(rendered, str) else rendered
            self.tvs = {e: a for e, a in rows or []}
        except Exception as err:  # noqa: BLE001
            log.warning("Fernseher nicht lesbar: %s", err)

    def current(self) -> dict[str, dict]:
        states = self.ha("GET", "/states") or []
        out = {**people(states), **weather(states)}
        kinds = {st["entity_id"]: k for st in states if (c := self.controls.get(st.get("entity_id"))) and c[2]
                 and (k := control_kind(st, c[3]))}
        # Bei Home Connect nur Geräte mit Waschprogrammen
        washers = {self.controls[e][2] for e, k in kinds.items() if k == "program"}
        for st in states:
            if st.get("entity_id") in self.areas:
                d = slim(st)
                d["area"] = self.areas[st["entity_id"]]
                if (c := self.controls.get(st["entity_id"])) and c[2]:
                    d["attributes"]["dev"] = c[2]
                out[d["entity_id"]] = d
            elif st.get("entity_id") in self.robots and (kind := maintenance_kind(st)):
                area, robot = self.robots[st["entity_id"]]
                d = slim(st)
                unit = (st.get("attributes") or {}).get("unit_of_measurement")
                d["attributes"] = {"maint": kind, "robot": robot[:60], **({"unit_of_measurement": unit} if unit else {})}
                d["area"] = area
                out[d["entity_id"]] = d
            elif st.get("entity_id") in self.speakers:
                out[st["entity_id"]] = music(st, self.speakers[st["entity_id"]][0])
            elif st.get("entity_id") in self.timers:
                area, echo = self.timers[st["entity_id"]]
                d = slim(st)
                out[d["entity_id"]] = {**d, "name": (echo or d["name"])[:120], "attributes": {"ctl": "timer"}, "area": area}
            elif st.get("entity_id") in self.tvs:
                out[st["entity_id"]] = television(st, self.tvs[st["entity_id"]])
            elif kind := kinds.get(st.get("entity_id")):
                area, _, dev, integration = self.controls[st["entity_id"]]
                if integration == "home_connect" and dev not in washers:
                    continue
                a = st.get("attributes") or {}
                d = slim(st)
                d["attributes"] = {"ctl": kind, "dev": dev, **{k: a[k] for k in ("min", "max", "step") if k in a}}
                if isinstance(a.get("options"), list):
                    d["attributes"]["options"] = [str(o)[:120] for o in a["options"]][:100]
                d["area"] = area
                out[d["entity_id"]] = d
        return out

    # --- HOMEBASE
    def rpc(self, fn: str, body: dict):
        h = {"apikey": self.cfg["key"]}
        if self.cfg["key"].startswith("eyJ"):  # alter anon-Schlüssel (JWT) zusätzlich als Bearer
            h["Authorization"] = f"Bearer {self.cfg['key']}"
        return self.http("POST", f"{self.cfg['url']}/rest/v1/rpc/{fn}", h, body)

    def sync(self, full: bool):
        now = self.current()
        changed = list(now.values()) if full else [d for e, d in now.items() if self.sent.get(e) != d]
        if changed or full:
            self.rpc("connector_sync", {"p_token": self.cfg["token"], "p_devices": changed, "p_full": full})
            self.sent = now if full else {**self.sent, **{d["entity_id"]: d for d in changed}}
        return len(changed)

    def check_maintenance(self, now: float):
        """HOMEBASE bitten, den Wartungsbedarf zu prüfen: sofort bei neuen Störungen, sonst stündlich.

        Darf den Abgleich nie stören; bei Fehlern neuer Versuch nach 10 Minuten.
        """
        maint = {e: d for e, d in self.sent.items() if d["attributes"].get("maint")}
        if not maint:
            return
        # Restlaufzeiten ändern sich ständig, dafür reicht der stündliche Blick
        seen = {e: d["state"] for e, d in maint.items() if d["attributes"]["maint"] in ("problem", "vacuum_error", "dock_error")}
        if now < self.maint_next and (seen == self.maint_seen or self.maint_seen is None):
            return
        try:
            app = self.rpc("connector_app", {"p_token": self.cfg["token"]})
            if not str(app).startswith("https://"):
                raise ValueError("Adresse der App fehlt")
            self.http("POST", f"{app}/api/notify", {"Authorization": f"Bearer {self.cfg['token']}"}, {"type": "maintenance"})
            self.maint_seen, self.maint_next = seen, now + 3600
        except Exception as err:  # noqa: BLE001
            log.warning("Wartungsprüfung nicht möglich: %s, neuer Versuch in 10 Minuten", err)
            self.maint_seen, self.maint_next = None, now + 600

    def allowed(self, c: dict) -> bool:
        """Auswahlen, Knöpfe und Programmstart nur bei Geräten und Werten, die Home Assistant selbst gemeldet hat."""
        if not valid_command(c):
            return False
        # Nicht Freigegebenes wird nicht gemeldet und auch auf Verlangen nicht geschaltet
        if not self.may_share(c["entity_id"]) and c["entity_id"] not in self.sent:
            return False
        attrs = (self.sent.get(c["entity_id"]) or {}).get("attributes") or {}
        data = c.get("data") or {}
        if attrs.get("ctl") == "tv":
            if c["action"] not in TV_ACTIONS:
                return False
        elif c["domain"] == "media_player" and c["action"] in ("turn_on", "turn_off", "select_option", "press"):
            return False
        if c["action"] == "set_fan_speed":
            return data["fan_speed"] in (attrs.get("fan_speed_list") or [])
        if c["action"] == "select_option":
            return "ctl" in attrs and data["option"] in (attrs.get("options") or [])
        if c["action"] == "start_program":
            return attrs.get("ctl") == "program" and bool(self.controls.get(c["entity_id"], ("", ""))[1])
        return c["domain"] not in ("button", "media_player") or "ctl" in attrs

    def report(self, c: dict, error: str):
        self.rpc("connector_report", {"p_token": self.cfg["token"], "p_command": c["id"], "p_error": error[:300]})

    def play_music(self, entity: str, search: str, timeout: float):
        """Startet Apple Music. Kennt die Integration den Dienst nicht, übernimmt es ein Sprachbefehl als Text."""
        try:
            self.ha("POST", "/services/media_player/play_media",
                    {"entity_id": entity, "media_content_type": "APPLE_MUSIC", "media_content_id": search}, timeout)
        except urllib.error.HTTPError as err:
            # 400: Eingabe abgelehnt, es wurde sicher nichts gestartet. Alles andere könnte doppelt starten.
            device = self.speakers.get(entity, ("", ""))[1]
            if err.code != 400 or not device:
                raise
            log.info("Apple Music nicht direkt verfügbar (%s), nutze Sprachbefehl", error_text(err))
            self.text_command(entity, f"spiele {search} auf Apple Music", timeout)

    def text_command(self, entity: str, text: str, timeout: float):
        self.ha("POST", "/services/alexa_devices/send_text_command", {"device_id": self.speakers[entity][1], "text_command": text}, timeout)

    def playing(self, entity: str) -> tuple[str, str]:
        """Laufender Titel sowie Interpret und Album, oder leer."""
        st = self.ha("GET", f"/states/{entity}") or {}
        a = st.get("attributes") or {}
        if st.get("state") != "playing":
            return "", ""
        return str(a.get("media_title") or ""), f"{a.get('media_artist') or ''} {a.get('media_album_name') or ''}".strip()

    def listen(self, entity: str, song: str, before: str, pause: float = 0.7) -> str | None:
        """Wartet, bis der Echo meldet, was er spielt: "" = der richtige Titel, sonst der falsche, None = nicht feststellbar."""
        wrong = same = 0
        for _ in range(14):
            time.sleep(pause)
            if self.music is not None and not self.music.empty():
                return None  # inzwischen wurde etwas anderes getippt, das geht vor
            title, credits = self.playing(entity)
            if title and is_song(song, title, credits):
                # Lief derselbe Titel schon vorher, ist das oft noch die alte Meldung: erst glauben, wenn sie bleibt
                same += 1
                if title != before or same >= 8:
                    return ""
                continue
            same = 0
            # Kurz nach dem Start melden Echos manchmal noch Zwischenstände
            wrong = wrong + 1 if title and title != before else 0
            if wrong >= 4:
                return title
        return None if title else "nichts"

    def play_song(self, entity: str, song: str, timeout: float):
        """Startet genau einen Titel („Titel von Interpret“).

        Alexa nimmt keine Titelnummer an, sondern nur einen Suchtext, und greift dabei oft daneben. Deshalb wird
        geprüft, was der Echo spielt, und bei einem falschen Titel anders formuliert.
        """
        title, _, artist = song.rpartition(" von ")
        ways = [
            lambda: self.play_music(entity, song, timeout),
            lambda: self.text_command(entity, f"spiele den Song {song} auf Apple Music", timeout),
            lambda: self.play_music(entity, f"{artist} {title}".strip(), timeout),
        ]
        first, heard = self.wording, ""
        for i in [first] + [n for n in range(len(ways)) if n != first]:
            before = self.playing(entity)[0]
            ways[i]()
            result = self.listen(entity, song, before)
            if result == "":
                self.wording = i
                return
            if result is None and not (heard and before == heard):
                return
            heard = result or heard
            log.info("Gewünscht: %s, Echo spielt: %s (Formulierung %d)", song, heard, i + 1)
            if self.music is not None and not self.music.empty():
                return
        raise ValueError(f"Alexa findet „{song}“ nicht" + (f" und spielt „{heard}“." if heard != "nichts" else "."))

    def washer_settings(self, entity: str) -> dict[str, str]:
        """Aktuelle Einstellungen der Maschine, z. B. {"program": …, "temperature": …}. Nicht verfügbare fehlen."""
        dev = self.controls[entity][1]
        out = {}
        for st in self.ha("GET", "/states") or []:
            c = self.controls.get(st.get("entity_id"))
            if c and c[1] == dev and st["entity_id"].startswith("sensor.") and st.get("state") == "delayedstart":
                out["waiting"] = "on"
            elif c and c[1] == dev and st.get("state") not in (None, "", "unknown", "unavailable") and (kind := control_kind(st, c[3])):
                out[kind] = st["state"]
            elif c and c[1] == dev and st.get("state") == "unknown" and control_kind(st, c[3]) == "finish":
                out["finish"] = "unknown"  # vorhanden, nur noch ohne Wert
        return out

    def change_finish(self, body: dict, timeout: float):
        """Die Maschine wartet schon auf ihren Start: nur die Endzeit ändern, nichts neu starten."""
        try:
            self.ha("POST", "/services/home_connect/set_program_and_options", {**body, "affects_to": "active_program"}, timeout)
        except urllib.error.HTTPError as err:
            raise ValueError(f"finish_change: {error_text(err)}") from err

    def start_with_finish(self, body: dict, settings: dict[str, str], timeout: float):
        """Start mit Endzeit, wenn Home Assistant „Beenden in relativ“ für die Maschine nicht anbietet (home-assistant/core#189190).

        „Ausgewähltes Programm starten“ lehnt die Endzeit dann ab. Diese Aktion reicht sie weiter, übernimmt aber
        Temperatur, Schleudern usw. nicht von selbst. Programm und Endzeit gehen in einem Auftrag an die Maschine.
        """
        if "program" not in settings:
            raise ValueError("Kein Programm gewählt")
        if settings.get("speed_plus") == "on":
            raise ValueError("finish_in: SpeedPerfect lässt sich nicht zusammen mit einer Endzeit übertragen")
        for kind, field in WASHER_FIELDS.items():
            if kind in settings:
                body[field] = settings[kind] == "on" if settings[kind] in ("on", "off") else settings[kind]
        try:
            self.ha("POST", "/services/home_connect/set_program_and_options",
                    {**body, "affects_to": "active_program", "program": settings["program"]}, timeout)
        except urllib.error.HTTPError as err:
            raise ValueError(f"finish_in: {error_text(err)}") from err

    def execute(self, c: dict, timeout: float = 10):
        data = c.get("data") or {}
        try:
            if c["action"] == "start_program":
                body = {"device_id": self.controls[c["entity_id"]][1]}
                if "finish_in" in data:
                    body["b_s_h_common_option_finish_in_relative"] = data["finish_in"]
                    settings = self.washer_settings(c["entity_id"])
                    if settings.get("waiting"):
                        self.change_finish(body, timeout)
                        return
                    if "finish" not in settings:
                        self.start_with_finish(body, settings, timeout)
                        return
                self.ha("POST", "/services/home_connect/start_selected_program", body, timeout)
                return
            if c["action"] == "play_music":
                search = data["search"].strip()
                # So schickt das Dashboard einen Treffer aus der Titelsuche
                if search.startswith("den Song ") and " von " in search:
                    self.play_song(c["entity_id"], search[9:], timeout)
                else:
                    self.play_music(c["entity_id"], search, timeout)
                return
            if c["entity_id"] in self.tvs and c["action"] == "select_option":
                self.ha("POST", "/services/media_player/select_source", {"entity_id": c["entity_id"], "source": data["option"]}, timeout)
                return
            if c["entity_id"] in self.tvs and c["action"] == "press":
                self.ha("POST", "/services/webostv/button", {"entity_id": c["entity_id"], "button": data["option"]}, timeout)
                if data["option"] in ("VOLUMEUP", "VOLUMEDOWN"):
                    time.sleep(VOLUME_GAP)
                return
            if c["action"] == "set_volume":
                self.ha("POST", "/services/media_player/volume_set", {"entity_id": c["entity_id"], "volume_level": data["volume"] / 100}, timeout)
                return
            service = SERVICE_MAP.get((c["domain"], c["action"]), c["action"])
            self.ha("POST", f"/services/{c['domain']}/{service}", {"entity_id": c["entity_id"], **data}, timeout)
        except Exception as err:  # noqa: BLE001
            text = error_text(err)
            log.warning("Befehl fehlgeschlagen: %s", text)
            self.report(c, text)

    def run_queue(self, jobs: queue.Queue):
        """Arbeitet langsame Befehle der Reihe nach ab (erst Programm wählen, dann starten)."""
        while True:
            self.work(jobs.get())

    def work(self, c: dict):
        if c["action"] == "set_volume" and self.volume.get(c["entity_id"]) != c["id"]:
            return
        try:
            self.execute(c, timeout=40)
        except Exception as err:  # noqa: BLE001 - HOMEBASE kurz nicht erreichbar
            log.warning("Rückmeldung nicht möglich: %s", err)
        self.changed.set()

    def fetch(self) -> list:
        """Offene Befehle. connector_wait antwortet, sobald einer da ist; ältere Datenbanken kennen nur connector_pull."""
        if self.waits:
            try:
                return self.rpc("connector_wait", {"p_token": self.cfg["token"]}) or []
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    raise
                log.info("Schnelle Befehle noch nicht eingerichtet (SQL 20261227020000), frage jede Sekunde")
                self.waits = False
        return self.rpc("connector_pull", {"p_token": self.cfg["token"]}) or []

    def pull(self) -> int:
        cmds = self.fetch()
        for c in cmds:
            if not self.allowed(c):
                log.warning("Befehl abgelehnt: %s", c)
                self.report(c, "nicht erlaubt")
            elif self.music is not None and c["entity_id"] in self.speakers:
                if c["action"] == "set_volume":
                    self.volume[c["entity_id"]] = c["id"]
                self.music.put(c)
            elif self.tv is not None and c["entity_id"] in self.tvs:
                if c["action"] == "set_volume":
                    self.volume[c["entity_id"]] = c["id"]
                self.tv.put(c)
            elif self.slow is not None and c["entity_id"] in self.controls:
                self.slow.put(c)
            else:
                self.execute(c)
                self.changed.set()
        return len(cmds)

    def run_pull(self):
        """Holt Befehle in einem eigenen Thread, damit sie nie auf den Abgleich der Zustände warten."""
        backoff = 2.0
        while True:
            try:
                self.pull()
                backoff = 2.0
                time.sleep(0 if self.waits else 1)
            except Exception as err:  # noqa: BLE001
                log.warning("Befehle nicht abrufbar: %s, neuer Versuch in %.0f s", err, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)


class AlexaList:
    """Gleicht die gemeinsame HOMEBASE-Einkaufsliste mit der Alexa-Einkaufsliste ab.

    Läuft in einem eigenen Thread, damit langsame Antworten von Amazon Licht und Co. nie aufhalten.
    Was sich ändert, entscheidet die Datenbank (connector_alexa); hier wird nur gelesen und ausgeführt.
    """

    def __init__(self, conn: Connector, entity: str = ""):
        self.conn, self.wanted, self.entity = conn, entity.strip(), ""
        self.next_lookup = 0.0

    def find(self) -> str:
        rendered = self.conn.ha("POST", "/template", {"template": ALEXA_TEMPLATE})
        rows = json.loads(rendered) if isinstance(rendered, str) else rendered or []
        if self.wanted:
            return next((e for e, _ in rows if e == self.wanted), "")
        hits = [e for e, name in rows if SHOPPING.search(e) or SHOPPING.search(name.strip())]
        return min(hits, key=lambda e: (len(e), e), default="")

    def items(self) -> list[dict] | None:
        """Einträge der Alexa-Liste, oder None, wenn sie gerade nicht verlässlich lesbar ist."""
        state = str((self.conn.ha("GET", f"/states/{self.entity}") or {}).get("state", ""))
        if not state.isdigit():
            return None
        r = self.conn.ha("POST", "/services/todo/get_items?return_response", {"entity_id": self.entity})
        rows = ((r or {}).get("service_response") or {}).get(self.entity, {}).get("items")
        if not isinstance(rows, list):
            return None
        return [{"uid": i["uid"], "name": i["summary"], "done": i.get("status") == "completed"}
                for i in rows if i.get("uid") and i.get("summary")]

    def apply(self, op: dict):
        def call(service, body):
            self.conn.ha("POST", f"/services/todo/{service}", {"entity_id": self.entity, **body})
        if op.get("op") == "add":
            call("add_item", {"item": op["name"]})
        elif op.get("op") == "remove":
            call("remove_item", {"item": op["uid"]})
        elif op.get("op") == "update":
            call("update_item", {"item": op["uid"], **({"rename": op["name"]} if "name" in op else {}),
                                 **({"status": "completed" if op["done"] else "needs_action"} if "done" in op else {})})

    def round(self, now: float) -> float:
        """Ein Abgleich. Gibt zurück, nach wie vielen Sekunden der nächste folgt."""
        if now >= self.next_lookup:
            found = self.find()
            if found != self.entity:
                log.info("Alexa-Einkaufsliste: %s", found or "nicht mehr gefunden")
            self.entity, self.next_lookup = found, now + 60
        if not self.entity:
            return 60
        items = self.items()
        if items is None:
            return 30
        ops = self.conn.rpc("connector_alexa", {"p_token": self.conn.cfg["token"], "p_items": items}) or []
        for op in ops:
            self.apply(op)
        return 2 if ops else 5

    def run(self):
        while True:
            try:
                pause = self.round(time.monotonic())
            except Exception as err:  # noqa: BLE001 - der Abgleich ist Zusatz und versucht es später erneut
                # 404 von HOMEBASE: Die Datenbank kennt den Abgleich noch nicht
                pause = 600 if isinstance(err, urllib.error.HTTPError) and "connector_alexa" in str(err.url) and err.code == 404 else 60
                log.warning("Alexa-Einkaufsliste: %s, neuer Versuch in %d s", err, pause)
            time.sleep(pause)


def supervisor_token() -> str:
    """Token, den der Supervisor jedem Add-on mitgibt (Umgebung oder s6-Umgebungsdatei)."""
    for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
        try:
            with open(f"/run/s6/container_environment/{name}", encoding="utf-8") as f:
                if (v := f.read().strip()):
                    return v
        except OSError:
            pass
    return ""


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open("/data/options.json", encoding="utf-8") as f:
        options = json.load(f)
    code = options.get("code", "")
    try:
        cfg = decode_code(code)
    except Exception:  # noqa: BLE001
        log.error("Kein gültiger Verbindungscode. In HOMEBASE unter Haushalt → Zuhause erzeugen und hier eintragen.")
        time.sleep(300)
        return
    token = supervisor_token()
    if not token:
        log.error("Kein Zugang zu Home Assistant (SUPERVISOR_TOKEN fehlt). Bitte das Add-on neu installieren.")
        time.sleep(300)
        return
    conn = Connector(cfg, token, released=options.get("freigabe") or [])
    if conn.released:
        log.info("Freigabeliste aktiv: %d Schalter und Szenen", len(conn.released))
    conn.slow, conn.music, conn.tv = queue.Queue(), queue.Queue(), queue.Queue()
    for jobs in (conn.slow, conn.music, conn.tv):
        threading.Thread(target=conn.run_queue, args=(jobs,), daemon=True).start()
    log.info("HOMEBASE Connector startet (%s)", cfg["url"])
    threading.Thread(target=AlexaList(conn, options.get("alexa_list") or "").run, daemon=True).start()
    last_full = last_states = eager = 0.0
    backoff = 2.0
    started = False
    while True:
        try:
            t = time.monotonic()
            if t - last_full > 60:
                conn.refresh_entities()
                n = conn.sync(full=True)
                last_full = last_states = t
                log.info("Vollständiger Abgleich: %d Geräte", n)
            elif t - last_states > 0.8:  # nur innerhalb des Heimnetzes, übertragen werden allein Änderungen
                conn.sync(full=False)
                last_states = t
            if not started:  # erst jetzt ist bekannt, welche Geräte es gibt
                threading.Thread(target=conn.run_pull, daemon=True).start()
                started = True
            conn.check_maintenance(time.monotonic())
            backoff = 2.0
            if conn.changed.wait(0.5 if time.monotonic() < eager else 1):
                conn.changed.clear()
                time.sleep(0.4)
                conn.sync(full=False)
                last_states = time.monotonic()
                # Amazon und Co. melden den neuen Zustand oft erst Sekunden später
                eager = last_states + 10
        except urllib.error.HTTPError as err:
            if err.code in (401, 403) or b"invalid token" in (err.read() or b""):
                log.error("HOMEBASE lehnt den Verbindungscode ab. Bitte neu erzeugen.")
                time.sleep(300)
            else:
                log.warning("HTTP-Fehler %s, neuer Versuch in %.0f s", err.code, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)
        except Exception as err:  # noqa: BLE001
            log.warning("Fehler: %s, neuer Versuch in %.0f s", err, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)


if __name__ == "__main__":
    main()
