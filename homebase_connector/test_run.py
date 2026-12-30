import base64
import io
import json
import unittest
from unittest import mock
import urllib.error

import run


def code(u="https://abc.supabase.co", k="sb_publishable_x", t="hbc_" + "a" * 64):
    return base64.urlsafe_b64encode(json.dumps({"u": u, "k": k, "t": t}).encode()).decode().rstrip("=")


class FakeWorld:
    def __init__(self):
        self.states = [
            {"entity_id": "light.wohnzimmer", "state": "off", "attributes": {"friendly_name": "Wohnzimmer", "brightness": None, "rgb_color": [1, 2, 3]}},
            {"entity_id": "scene.abend", "state": "unknown", "attributes": {"friendly_name": "Abend"}},
            {"entity_id": "lock.haustuer", "state": "locked", "attributes": {"friendly_name": "Haustür"}},
        ]
        self.calls = []
        self.commands = []
        self.robot_rows = []
        self.control_rows = []
        self.speaker_rows = []
        self.tv_rows = []
        self.timer_rows = []
        self.no_provider = False
        self.notify_fails = False
        self.old_database = False
        self.echo = lambda: None

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url, headers, body))
        if url.endswith("/template") and "'identifiers'" in body["template"]:
            return json.dumps(self.control_rows)
        if url.endswith("/template") and "'webostv'" in body["template"]:
            return json.dumps(self.tv_rows)
        if url.endswith("/template") and "timer(_" in body["template"]:
            return json.dumps(self.timer_rows)
        if url.endswith("/template") and "^media_player" in body["template"]:
            return json.dumps(self.speaker_rows)
        if url.endswith("/play_media") and self.no_provider:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b'{"message": "Invalid music provider"}'))
        if url.endswith("/template") and "roborock') | select" in body["template"]:
            return json.dumps(self.robot_rows)
        if url.endswith("/rpc/connector_app"):
            return "https://app.example"
        if url.endswith("/api/notify") and self.notify_fails:
            raise OSError("offline")
        if url.endswith("/template"):
            return [["light.wohnzimmer", "Wohnzimmer"], ["scene.abend", ""], ["lock.haustuer", "Flur"]]
        if "/states/media_player." in url:
            return self.echo()
        if url.endswith("/states"):
            return self.states
        if url.endswith("/rpc/connector_wait") and self.old_database:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        if url.endswith(("/rpc/connector_pull", "/rpc/connector_wait")):
            c, self.commands = self.commands, []
            return c
        return None


class ConnectorTest(unittest.TestCase):
    def setUp(self):
        self.w = FakeWorld()
        self.c = run.Connector(run.decode_code(code()), "ha-token", self.w)

    def rpcs(self, fn):
        return [b for m, u, h, b in self.w.calls if u.endswith("/rpc/" + fn)]

    def test_code(self):
        self.assertEqual(run.decode_code(code())["url"], "https://abc.supabase.co")
        with self.assertRaises(Exception):
            run.decode_code(code(u="http://unsicher"))
        with self.assertRaises(Exception):
            run.decode_code("kaputt")

    def test_full_sync_sends_only_allowed_domains_and_slim_attributes(self):
        self.c.refresh_entities()
        self.c.sync(full=True)
        body = self.rpcs("connector_sync")[0]
        ids = [d["entity_id"] for d in body["p_devices"]]
        self.assertEqual(sorted(ids), ["light.wohnzimmer", "scene.abend"])
        self.assertTrue(body["p_full"])
        light = next(d for d in body["p_devices"] if d["entity_id"] == "light.wohnzimmer")
        self.assertEqual(light["area"], "Wohnzimmer")
        self.assertNotIn("rgb_color", light["attributes"])
        # Schlüssel nur als apikey, nicht als Bearer (neuer publishable key)
        h = [h for m, u, h, b in self.w.calls if "/rpc/" in u][0]
        self.assertEqual(h, {"apikey": "sb_publishable_x"})

    def test_released_switches_and_scenes_only(self):
        c = run.Connector(run.decode_code(code()), "ha-token", self.w, released=["scene.andere"])
        c.refresh_entities()
        c.sync(full=True)
        ids = [d["entity_id"] for d in self.rpcs("connector_sync")[0]["p_devices"]]
        self.assertEqual(ids, ["light.wohnzimmer"])
        self.assertFalse(c.allowed({"id": 1, "entity_id": "scene.abend", "domain": "scene", "action": "turn_on", "data": {}}))
        self.assertTrue(c.allowed({"id": 2, "entity_id": "light.wohnzimmer", "domain": "light", "action": "turn_on", "data": {}}))

    def test_partial_sync_only_changes(self):
        self.c.refresh_entities()
        self.c.sync(full=True)
        self.assertEqual(self.c.sync(full=False), 0)
        self.w.states[0] = {**self.w.states[0], "state": "on"}
        self.assertEqual(self.c.sync(full=False), 1)
        self.assertEqual(self.rpcs("connector_sync")[-1]["p_devices"][0]["state"], "on")

    def test_pull_executes_allowed_and_rejects_rest(self):
        self.w.commands = [
            {"id": 1, "entity_id": "light.wohnzimmer", "domain": "light", "action": "turn_on", "data": {"brightness_pct": 40}},
            {"id": 2, "entity_id": "lock.haustuer", "domain": "lock", "action": "unlock", "data": {}},
            {"id": 3, "entity_id": "light.x", "domain": "light", "action": "turn_on", "data": {"brightness_pct": 400}},
            {"id": 4, "entity_id": "scene.abend", "domain": "scene", "action": "turn_off", "data": {}},
            {"id": 5, "entity_id": "lock.haustuer", "domain": "light", "action": "turn_on", "data": {}},
        ]
        self.assertEqual(self.c.pull(), 5)
        services = [(u, b) for m, u, h, b in self.w.calls if "/services/" in u]
        self.assertEqual(len(services), 1)
        self.assertTrue(services[0][0].endswith("/services/light/turn_on"))
        self.assertEqual(services[0][1], {"entity_id": "light.wohnzimmer", "brightness_pct": 40})
        self.assertEqual(sorted(b["p_command"] for b in self.rpcs("connector_report")), [2, 3, 4, 5])

    def test_vacuum_start_and_dock_map_to_vacuum_services(self):
        self.w.commands = [
            {"id": 1, "entity_id": "vacuum.robbi", "domain": "vacuum", "action": "turn_on", "data": {}},
            {"id": 2, "entity_id": "vacuum.robbi", "domain": "vacuum", "action": "turn_off", "data": {}},
            {"id": 3, "entity_id": "vacuum.robbi", "domain": "vacuum", "action": "toggle", "data": {}},
            {"id": 4, "entity_id": "vacuum.robbi", "domain": "vacuum", "action": "turn_on", "data": {"brightness_pct": 50}},
        ]
        self.c.pull()
        urls = [u for m, u, h, b in self.w.calls if "/services/" in u]
        self.assertEqual([u.split("/services/")[1] for u in urls], ["vacuum/start", "vacuum/return_to_base"])
        self.assertEqual(sorted(b["p_command"] for b in self.rpcs("connector_report")), [3, 4])

    def controls(self):
        def st(entity, name, state="unknown", **a):
            return {"entity_id": entity, "state": state, "attributes": {"friendly_name": name, **a}}
        t = "laundry_care_washer_enum_type_"
        w, o = ("BOSCH-123", "home_connect"), ("OFEN-9", "home_connect")
        rows = [
            (st("vacuum.robbi", "Robbi", "docked", fan_speed="balanced", fan_speed_list=["quiet", "balanced", "max"]), "devR", "duid1", "roborock"),
            (st("select.robbi_wisch_intensitat", "Robbi Wisch-Intensität", "low", options=["off", "low"]), "devR", "duid1", "roborock"),
            (st("switch.robbi_dock_staubentleerung", "Robbi Dock Staubentleerung", "off"), "devD", "duid1_dock", "roborock"),
            (st("switch.robbi_dock_kindersicherung", "Robbi Dock Kindersicherung", "off"), "devD", "duid1_dock", "roborock"),
            (st("select.wm_ausgewahltes_programm", "Waschmaschine Ausgewähltes Programm", options=["laundry_care_washer_program_cotton"]), "devW", *w),
            (st("select.wm_aktives_programm", "Waschmaschine Aktives Programm", options=["laundry_care_washer_program_cotton"]), "devW", *w),
            (st("select.wm_temperatur", "Waschmaschine Temperatur", options=[t + "temperature_g_c_40"]), "devW", *w),
            (st("number.wm_beenden_in_relativ", "Waschmaschine Beenden in relativ", "8000", min=8000, max=86400, step=60, mode="auto"), "devW", *w),
            (st("switch.wm_wasser", "Waschmaschine Wasser +", "off"), "devW", *w),
            (st("button.wm_stop", "Washer Stop program"), "devW", *w),
            (st("select.ofen_ausgewahltes_programm", "Ofen Ausgewähltes Programm", options=["cooking_oven_program_heating_mode_hot_air"]), "devO", *o),
            (st("button.ofen_programm_stoppen", "Ofen Programm stoppen"), "devO", *o),
        ]
        self.w.states += [r[0] for r in rows]
        self.w.control_rows = [[r[0]["entity_id"], "Bad", *r[1:]] for r in rows]
        self.c.refresh_entities()
        self.c.areas["vacuum.robbi"] = "Flur"
        self.c.sync(full=True)
        return {d["entity_id"]: d for d in self.rpcs("connector_sync")[-1]["p_devices"]}

    def test_controls_of_robot_and_washer(self):
        sent = self.controls()
        self.assertEqual({e: d["attributes"]["ctl"] for e, d in sent.items() if "ctl" in d["attributes"]}, {
            "select.robbi_wisch_intensitat": "mop_intensity", "switch.robbi_dock_staubentleerung": "empty",
            "select.wm_ausgewahltes_programm": "program", "select.wm_temperatur": "temperature",
            "number.wm_beenden_in_relativ": "finish", "switch.wm_wasser": "water_plus", "button.wm_stop": "stop"})
        # Station und Roboter gehören zusammen; Seriennummern bleiben zuhause
        self.assertEqual(sent["vacuum.robbi"]["attributes"]["dev"], sent["switch.robbi_dock_staubentleerung"]["attributes"]["dev"])
        self.assertNotIn("BOSCH-123", json.dumps(sent))
        self.assertNotIn("devW", json.dumps(sent))

    def test_control_commands_only_reported_values(self):
        self.controls()
        w = "select.wm_ausgewahltes_programm"
        cmds = [
            ("vacuum.robbi", "set_fan_speed", {"fan_speed": "max"}), ("vacuum.robbi", "set_fan_speed", {"fan_speed": "turbo"}),
            ("vacuum.robbi", "pause", {}), (w, "select_option", {"option": "laundry_care_washer_program_cotton"}),
            (w, "select_option", {"option": "anderes"}), (w, "start_program", {"finish_in": 9000}), (w, "start_program", {"finish_in": 5}),
            ("select.wm_temperatur", "start_program", {}), ("button.wm_stop", "press", {}), ("button.ofen_programm_stoppen", "press", {}),
            (w, "select_option", {}),
        ]
        self.w.commands = [{"id": i, "entity_id": e, "domain": e.split(".")[0], "action": a, "data": d} for i, (e, a, d) in enumerate(cmds)]
        self.c.pull()
        calls = [(u.split("/services/")[1], b) for m, u, h, b in self.w.calls if "/services/" in u]
        self.assertEqual([c[0] for c in calls], ["vacuum/set_fan_speed", "vacuum/pause", "select/select_option",
                                                 "home_connect/start_selected_program", "button/press"])
        self.assertEqual(calls[3][1], {"device_id": "devW", "b_s_h_common_option_finish_in_relative": 9000})
        self.assertEqual([b["p_command"] for b in self.rpcs("connector_report")], [1, 4, 6, 7, 9, 10])

    def test_finish_time_without_finish_entity(self):
        self.controls()
        state = {s["entity_id"]: s for s in self.w.states}
        program, t = "laundry_care_washer_program_cotton", "laundry_care_washer_enum_type_"
        state["number.wm_beenden_in_relativ"]["state"] = "unavailable"
        state["select.wm_ausgewahltes_programm"]["state"] = program
        state["select.wm_temperatur"]["state"] = t + "temperature_g_c_40"
        state["switch.wm_wasser"]["state"] = "on"
        cmd = {"entity_id": "select.wm_ausgewahltes_programm", "domain": "select", "action": "start_program"}

        def run_one(i, data):
            before = len(self.w.calls)
            self.w.commands = [{"id": i, **cmd, "data": data}]
            self.c.pull()
            return [(u.split("/services/")[1], b) for m, u, h, b in self.w.calls[before:] if "/services/" in u]
        self.assertEqual(run_one(1, {"finish_in": 9000}), [("home_connect/set_program_and_options", {
            "device_id": "devW", "affects_to": "active_program", "program": program,
            "b_s_h_common_option_finish_in_relative": 9000,
            "laundry_care_washer_option_temperature": t + "temperature_g_c_40", "laundry_care_washer_option_water_plus": True})])
        # Ohne Endzeit bleibt alles beim normalen Start
        self.assertEqual(run_one(2, {}), [("home_connect/start_selected_program", {"device_id": "devW"})])
        # Wartet die Maschine schon, wird nur die Endzeit geändert
        status = {"entity_id": "sensor.wm_betriebszustand", "state": "delayedstart", "attributes": {}}
        self.w.states.append(status)
        self.c.controls["sensor.wm_betriebszustand"] = self.c.controls[cmd["entity_id"]]
        self.assertEqual(run_one(4, {"finish_in": 7200}), [("home_connect/set_program_and_options", {
            "device_id": "devW", "affects_to": "active_program", "b_s_h_common_option_finish_in_relative": 7200})])
        status["state"] = "ready"
        # Ohne gewähltes Programm startet nichts
        state["select.wm_ausgewahltes_programm"]["state"] = "unknown"
        self.assertEqual(run_one(3, {"finish_in": 9000}), [])
        self.assertEqual([b["p_command"] for b in self.rpcs("connector_report")], [3])

    def test_slow_commands_are_queued(self):
        import queue
        self.controls()
        self.c.slow = queue.Queue()
        self.w.commands = [{"id": 1, "entity_id": "vacuum.robbi", "domain": "vacuum", "action": "pause", "data": {}},
                           {"id": 2, "entity_id": "light.wohnzimmer", "domain": "light", "action": "turn_on", "data": {}}]
        self.c.pull()
        self.assertEqual([u.split("/services/")[1] for m, u, h, b in self.w.calls if "/services/" in u], ["light/turn_on"])
        self.assertEqual(self.c.slow.get_nowait()["id"], 1)

    def test_old_database_falls_back_to_pull(self):
        self.w.old_database = True
        for _ in range(2):
            self.w.commands = [{"id": 1, "entity_id": "light.wohnzimmer", "domain": "light", "action": "turn_on", "data": {}}]
            self.assertEqual(self.c.pull(), 1)
        self.assertEqual((len(self.rpcs("connector_wait")), len(self.rpcs("connector_pull"))), (1, 2))

    def test_only_latest_volume_is_sent(self):
        import queue
        self.speaker()
        self.c.slow, self.c.music = queue.Queue(), queue.Queue()
        echo = {"entity_id": "media_player.kueche", "domain": "media_player"}
        self.w.commands = [{"id": 1, **echo, "action": "set_volume", "data": {"volume": 30}}, {"id": 2, **echo, "action": "pause", "data": {}},
                           {"id": 3, **echo, "action": "set_volume", "data": {"volume": 40}}]
        self.c.pull()
        self.assertTrue(self.c.slow.empty())
        while not self.c.music.empty():
            self.c.work(self.c.music.get())
        self.assertEqual([(u.split("/services/")[1], b.get("volume_level")) for m, u, h, b in self.w.calls if "/services/" in u],
                         [("media_player/media_pause", None), ("media_player/volume_set", 0.4)])
        self.assertTrue(self.c.changed.is_set())

    def test_error_text_uses_home_assistant_message(self):
        import io
        import urllib.error
        err = urllib.error.HTTPError("http://x", 500, "Server Error", {}, io.BytesIO(b'{"message": "Program not startable"}'))
        self.assertEqual(run.error_text(err), "Program not startable")

    def test_supervisor_token_from_env(self):
        import os
        os.environ.pop("SUPERVISOR_TOKEN", None)
        os.environ["HASSIO_TOKEN"] = "abc"
        try:
            self.assertEqual(run.supervisor_token(), "abc")
            os.environ["SUPERVISOR_TOKEN"] = "xyz"
            self.assertEqual(run.supervisor_token(), "xyz")
        finally:
            os.environ.pop("HASSIO_TOKEN", None)
            os.environ.pop("SUPERVISOR_TOKEN", None)

    def test_people_only_router_state_without_location(self):
        def tracker(name, src, state):
            return {"entity_id": "device_tracker." + name, "state": state, "attributes": {"source_type": src, "ip": "192.168.178.2", "mac": "AA"}}

        def person(name, *trackers):
            return {"entity_id": "person." + name, "state": "Büro", "attributes": {
                "friendly_name": name, "latitude": 48.6, "device_trackers": ["device_tracker." + t for t in trackers]}}
        self.w.states += [
            tracker("a_wlan", "router", "not_home"), tracker("a_gps", "gps", "home"),
            tracker("b_wlan", "router", "home"), tracker("c_gps", "gps", "home"), tracker("d_wlan", "router", "unavailable"),
            person("a", "a_wlan", "a_gps"), person("b", "b_wlan"), person("c", "c_gps"), person("d", "d_wlan"), person("e"),
        ]
        self.c.refresh_entities()
        self.c.sync(full=True)
        sent = {d["entity_id"]: d for d in self.rpcs("connector_sync")[0]["p_devices"]}
        self.assertEqual({k: v["state"] for k, v in sent.items() if k.startswith("person.")},
                         {"person.a": "not_home", "person.b": "home", "person.d": "unknown"})
        self.assertFalse(any(k.startswith("device_tracker.") for k in sent))
        self.assertEqual(sent["person.a"]["attributes"], {})

    def test_slim_keeps_group_members(self):
        st = {"entity_id": "light.flur", "state": "on", "attributes": {
            "friendly_name": "Flur", "is_hue_group": True, "hue_type": "room", "entity_id": ["light.flur_1", "light.flur_2"], "hue_scenes": ["x"]}}
        a = run.slim(st)["attributes"]
        self.assertEqual(a, {"is_hue_group": True, "hue_type": "room", "members": ["light.flur_1", "light.flur_2"]})

    def test_climate_only_set_temperature_in_range(self):
        self.w.commands = [
            {"id": 1, "entity_id": "climate.bad", "domain": "climate", "action": "set_temperature", "data": {"temperature": 21.5}},
            {"id": 2, "entity_id": "climate.bad", "domain": "climate", "action": "set_temperature", "data": {"temperature": 35}},
            {"id": 3, "entity_id": "climate.bad", "domain": "climate", "action": "turn_off", "data": {}},
            {"id": 4, "entity_id": "climate.bad", "domain": "climate", "action": "set_temperature", "data": {}},
            {"id": 5, "entity_id": "light.x", "domain": "light", "action": "turn_on", "data": {"temperature": 20}},
        ]
        self.c.pull()
        services = [(u, b) for m, u, h, b in self.w.calls if "/services/" in u]
        self.assertEqual(len(services), 1)
        self.assertTrue(services[0][0].endswith("/services/climate/set_temperature"))
        self.assertEqual(services[0][1], {"entity_id": "climate.bad", "temperature": 21.5})
        self.assertEqual(sorted(b["p_command"] for b in self.rpcs("connector_report")), [2, 3, 4, 5])

    def robot(self):
        def e(eid, state, name, **a):
            self.w.robot_rows.append([eid, "Flur", "Robbi Dock" if "dock" in eid else "Robbi"])
            self.w.states.append({"entity_id": eid, "state": state, "attributes": {"friendly_name": "Robbi " + name, **a}})
        dur = {"device_class": "duration", "unit_of_measurement": "h"}
        e("sensor.robbi_verbleibende_zeit_der_hauptburste", "0.4", "Verbleibende Zeit der Hauptbürste", **dur)
        e("sensor.robbi_verbleibende_filterzeit", "80", "Verbleibende Filterzeit", **dur)
        e("sensor.robbi_verbleibende_sensorzeit", "9", "Verbleibende Sensorzeit", **dur)
        e("sensor.robbi_side_brush_time_left", "9", "Side brush time left", **dur)
        e("sensor.robbi_dock_burstenwartung_verbleibend", "9", "Bürstenwartung verbleibend", **dur)
        e("sensor.robbi_dock_schmutzfanger_verbleibend", "9", "Schmutzfänger verbleibend", **dur)
        e("sensor.robbi_gesamtreinigungszeit", "99", "Gesamtreinigungszeit", **dur)
        e("sensor.robbi_dock_trocknen", "1", "Verbleibende Zeit zum Trocknen des Mopps", **dur)
        e("sensor.robbi_staubsauger_fehler", "none", "Staubsauger-Fehler", device_class="enum", options=["none", "main_brush_jammed"])
        e("sensor.robbi_dock_fehler", "ok", "Dock-Fehler", device_class="enum", options=["ok", "water_empty"])
        e("sensor.robbi_status", "charging", "Status", device_class="enum", options=["charging", "cleaning"])
        e("binary_sensor.robbi_wasserknappheit", "off", "Wasserknappheit", device_class="problem")
        e("binary_sensor.robbi_reinigen", "off", "Reinigen", device_class="running")

    def test_robot_maintenance_sensors(self):
        self.robot()
        self.c.refresh_entities()
        self.c.sync(full=True)
        got = {d["entity_id"].split("robbi_")[1]: d["attributes"]["maint"] for d in self.rpcs("connector_sync")[0]["p_devices"] if "robbi" in d["entity_id"]}
        self.assertEqual(got, {
            "verbleibende_zeit_der_hauptburste": "main_brush", "verbleibende_filterzeit": "filter", "verbleibende_sensorzeit": "sensor",
            "side_brush_time_left": "side_brush", "dock_burstenwartung_verbleibend": "dock_brush", "dock_schmutzfanger_verbleibend": "strainer",
            "staubsauger_fehler": "vacuum_error", "dock_fehler": "dock_error", "wasserknappheit": "problem"})
        d = next(d for d in self.rpcs("connector_sync")[0]["p_devices"] if "dock_fehler" in d["entity_id"])
        self.assertEqual(d["attributes"], {"maint": "dock_error", "robot": "Robbi"})

    def test_maintenance_ping(self):
        pings = lambda: [h for m, u, h, b in self.w.calls if u == "https://app.example/api/notify"]
        self.c.refresh_entities()
        self.c.sync(full=True)
        self.c.check_maintenance(0)
        self.assertEqual(pings(), [])  # ohne Saugroboter keine Anfrage
        self.robot()
        self.c.refresh_entities()
        self.c.sync(full=True)
        self.c.check_maintenance(0)
        self.c.check_maintenance(10)
        self.assertEqual(len(pings()), 1)
        self.assertEqual(pings()[0], {"Authorization": "Bearer hbc_" + "a" * 64})
        next(s for s in self.w.states if "staubsauger_fehler" in s["entity_id"])["state"] = "main_brush_jammed"
        self.c.sync(full=False)
        self.w.notify_fails = True
        self.c.check_maintenance(20)   # Fehler stört nicht ...
        self.w.notify_fails = False
        self.c.check_maintenance(30)   # ... und wird nicht sofort wiederholt
        self.assertEqual(len(pings()), 2)
        self.c.check_maintenance(700)
        self.c.check_maintenance(800)
        self.assertEqual(len(pings()), 3)
        self.c.check_maintenance(5000)
        self.assertEqual(len(pings()), 4)


    def speaker(self):
        self.w.speaker_rows = [["media_player.kueche", "Küche", "dev1"]]
        self.w.states.append({"entity_id": "media_player.kueche", "state": "playing", "attributes": {
            "friendly_name": "Echo Küche", "volume_level": 0.35, "media_title": "Lied", "media_artist": "Band", "media_position": 12,
            "entity_picture": "/api/x?token=geheim", "supported_features": 1 | 4 | 8 | 32 | 512 | 16384}})
        self.w.states.append({"entity_id": "media_player.fernseher", "state": "on", "attributes": {}})
        self.c.refresh_entities()
        self.c.sync(full=True)

    def test_speakers_are_synced_slim(self):
        self.speaker()
        devices = {d["entity_id"]: d for d in self.rpcs("connector_sync")[-1]["p_devices"]}
        self.assertNotIn("media_player.fernseher", devices)
        self.assertEqual(devices["media_player.kueche"], {
            "entity_id": "media_player.kueche", "name": "Echo Küche", "state": "playing", "area": "Küche",
            "attributes": {"ctl": "music", "can": ["pause", "volume", "next", "search", "play"], "volume": 35, "title": "Lied", "artist": "Band"}})

    def music_calls(self, commands, entity="media_player.kueche"):
        self.w.calls.clear()
        self.w.commands = [{"id": i, "entity_id": entity, "domain": "media_player", "action": a, "data": d}
                           for i, (a, d) in enumerate(commands)]
        self.c.pull()
        return [(u.split("/services/")[1], b) for _, u, _, b in self.w.calls if "/services/" in u]

    def test_music_commands(self):
        self.speaker()
        e = {"entity_id": "media_player.kueche"}
        self.assertEqual(self.music_calls([("pause", {}), ("next", {}), ("set_volume", {"volume": 40}), ("play_music", {"search": " Jazz "})]), [
            ("media_player/media_pause", e), ("media_player/media_next_track", e), ("media_player/volume_set", {**e, "volume_level": 0.4}),
            ("media_player/play_media", {**e, "media_content_type": "APPLE_MUSIC", "media_content_id": "Jazz"})])

    def test_music_falls_back_to_text_command(self):
        self.speaker()
        self.w.no_provider = True
        self.assertEqual(self.music_calls([("play_music", {"search": "Jazz"})])[-1], (
            "alexa_devices/send_text_command", {"device_id": "dev1", "text_command": "spiele Jazz auf Apple Music"}))
        self.assertFalse(self.rpcs("connector_report"))

    def song(self, answers, search="den Song Größtes Lied von Bänd & Gast"):
        """answers: was der Echo nach dem ersten, zweiten, … Startversuch spielt."""
        self.speaker()
        self.c.wording = 0
        starts = lambda: sum(u.endswith(("/play_media", "/send_text_command")) for _, u, _, _ in self.w.calls)
        def echo():
            n = starts()
            title, artist = answers[n - 1] if n else ("Altes Lied", "Wer")
            return {"state": "playing" if title else "idle", "attributes": {"media_title": title, "media_artist": artist}}
        self.w.echo = echo
        with mock.patch.object(run.time, "sleep"):
            calls = self.music_calls([("play_music", {"search": search})])
        return [b.get("media_content_id") or b["text_command"] for _, b in calls]

    def test_song_right_at_first(self):
        self.assertEqual(self.song([("Grösstes Lied (Remastered 2011)", "BÄND")]), ["Größtes Lied von Bänd & Gast"])

    def test_song_retries_with_other_wording(self):
        self.assertEqual(self.song([("Irgendwas", "Andere"), ("Größtes Lied", "Bänd")]),
                         ["Größtes Lied von Bänd & Gast", "spiele den Song Größtes Lied von Bänd & Gast auf Apple Music"])
        self.assertEqual(self.c.wording, 1)
        self.assertFalse(self.rpcs("connector_report"))

    def test_song_not_found_is_reported(self):
        # Zweimal derselbe falsche Titel, dann eine Live-Fassung
        self.assertEqual(len(self.song([("Irgendwas", "Andere"), ("Irgendwas", "Andere"), ("Größtes Lied (Live)", "Bänd")])), 3)
        self.assertEqual(self.rpcs("connector_report")[-1]["p_error"], "Alexa findet „Größtes Lied von Bänd & Gast“ nicht und spielt „Größtes Lied (Live)“.")

    def test_song_again_does_not_trust_the_old_report(self):
        """Dasselbe Lied noch einmal: Der Echo meldet erst den alten Stand und spielt dann etwas anderes."""
        self.speaker()
        polls = {"n": 0}
        def playing(_):
            polls["n"] += 1
            return ("Lied", "Band") if polls["n"] <= 4 else ("Irgendwas", "Andere")
        with mock.patch.object(run.time, "sleep"), mock.patch.object(self.c, "playing", playing):
            self.assertEqual(self.c.listen("media_player.echo", "Lied von Band", "Lied"), "Irgendwas")
        with mock.patch.object(run.time, "sleep"), mock.patch.object(self.c, "playing", lambda _: ("Lied", "Band")):
            self.assertEqual(self.c.listen("media_player.echo", "Lied von Band", "Lied"), "")

    def test_song_nothing_started(self):
        self.assertEqual(len(self.song([("", ""), ("", ""), ("", "")])), 3)
        self.assertEqual(self.rpcs("connector_report")[-1]["p_error"], "Alexa findet „Größtes Lied von Bänd & Gast“ nicht.")

    def test_song_check_ends_when_state_never_changes(self):
        self.assertEqual(len(self.song([("Altes Lied", "Wer")])), 1)

    def test_is_song(self):
        for wanted, title, credit, ok in [
            ("Lied von Band", "Lied", "Band", True), ("Lied von Band", "Lied", "Andere", False), ("Lied von Band", "Lied 2", "Band", False),
            ("Lied von Band", "Lied - 2011 Remaster", "Band", True), ("Lied von Band", "Lied", "", True),
            ("Traum von Amsterdam von Axel", "Traum von Amsterdam", "Axel", True), ("Traum von Amsterdam von Axel", "Traum", "Axel", False),
            ("Lied von Herbert von Karajan", "Lied", "Herbert von Karajan", True)]:
            self.assertEqual(run.is_song(wanted, title, credit), ok, (wanted, title, credit))

    def test_television(self):
        self.w.tv_rows = [["media_player.tv", "Wohnzimmer"]]
        self.w.states.append({"entity_id": "media_player.tv", "state": "playing", "attributes": {
            "friendly_name": "LG", "volume_level": 0.12, "source": "Netflix", "source_list": ["HDMI 1", "Netflix"], "app_id": "netflix",
            "entity_picture": "/api/x?token=geheim", "supported_features": 1 | 4 | 256 | 1024 | 2048 | 16384}})
        self.speaker()
        devices = {d["entity_id"]: d for d in self.rpcs("connector_sync")[-1]["p_devices"]}
        self.assertEqual(devices["media_player.tv"], {
            "entity_id": "media_player.tv", "name": "LG", "state": "playing", "area": "Wohnzimmer",
            "attributes": {"ctl": "tv", "can": ["pause", "volume", "play", "off", "source", "step"], "volume": 12,
                           "options": ["HDMI 1", "Netflix"], "source": "Netflix"}})
        e = {"entity_id": "media_player.tv"}
        good = [("turn_on", {}), ("turn_off", {}), ("pause", {}), ("set_volume", {"volume": 14}), ("select_option", {"option": "HDMI 1"}), ("press", {"option": "UP"})]
        bad = [("select_option", {"option": "Fremd"}), ("press", {"option": "POWER"}), ("press", {}), ("play_music", {"search": "Jazz"}), ("next", {})]
        self.assertEqual(self.music_calls(good + bad, "media_player.tv"), [
            ("media_player/turn_on", e), ("media_player/turn_off", e), ("media_player/media_pause", e), ("media_player/volume_set", {**e, "volume_level": 0.14}),
            ("media_player/select_source", {**e, "source": "HDMI 1"}), ("webostv/button", {**e, "button": "UP"})])
        self.assertEqual(len(self.rpcs("connector_report")), len(bad))

    def test_tv_volume_steps(self):
        """Mehrere Stufen kommen alle an, mit Abstand, denn Soundbars verschlucken zu schnelle Tasten."""
        self.w.tv_rows = [["media_player.tv", "Wohnzimmer"]]
        self.w.states.append({"entity_id": "media_player.tv", "state": "on", "attributes": {"friendly_name": "LG", "supported_features": 1024}})
        self.speaker()
        with mock.patch.object(run.time, "sleep") as sleep:
            calls = self.music_calls([("press", {"option": "VOLUMEUP"})] * 4 + [("press", {"option": "UP"})], "media_player.tv")
        button = lambda key: ("webostv/button", {"entity_id": "media_player.tv", "button": key})
        self.assertEqual(calls, [button("VOLUMEUP")] * 4 + [button("UP")])
        self.assertEqual(sleep.call_args_list, [mock.call(run.VOLUME_GAP)] * 4)

    def test_weather(self):
        self.c.refresh_entities()
        self.assertNotIn("sensor.homebase_wetter", self.c.current())
        self.w.states += [
            {"entity_id": "weather.andere", "state": "sunny", "attributes": {"temperature": 30}},
            {"entity_id": "weather.forecast_home", "state": "snowy", "attributes": {"temperature": -1.6, "temperature_unit": "°C", "friendly_name": "Forecast Musterstadt"}}]
        self.assertEqual(self.c.current()["sensor.homebase_wetter"], {
            "entity_id": "sensor.homebase_wetter", "name": "Wetter", "state": "snowy", "area": "", "attributes": {"ctl": "weather", "temperature": -2}})
        self.w.states[-1]["state"] = "unavailable"
        self.assertEqual(self.c.current()["sensor.homebase_wetter"]["state"], "sunny")

    def test_timer(self):
        self.w.timer_rows = [["sensor.echo_kuche_nachster_timer", "Küche", "Echo Küche"]]
        self.w.states.append({"entity_id": "sensor.echo_kuche_nachster_timer", "state": "2026-12-27T19:00:00+00:00",
                              "attributes": {"friendly_name": "Echo Küche Nächster Timer", "device_class": "timestamp"}})
        self.c.refresh_entities()
        self.assertEqual(self.c.current()["sensor.echo_kuche_nachster_timer"], {
            "entity_id": "sensor.echo_kuche_nachster_timer", "name": "Echo Küche", "state": "2026-12-27T19:00:00+00:00", "area": "Küche", "attributes": {"ctl": "timer"}})

    def test_music_rejects_bad_commands(self):
        self.speaker()
        bad = [("set_volume", {}), ("set_volume", {"volume": 101}), ("play_music", {}), ("play_music", {"search": "  "}),
               ("play_music", {"search": "a\nb"}), ("play_music", {"search": "x" * 101}), ("turn_on", {}), ("press", {"option": "UP"})]
        self.assertEqual(self.music_calls(bad), [])
        self.assertEqual(len(self.rpcs("connector_report")), len(bad))


class AlexaWorld:
    def __init__(self):
        self.state, self.calls, self.ops = "1", [], []
        self.lists = [["todo.x_einkaufsliste_silvester", "Einkaufsliste Silvester"], ["todo.x_to_do_liste", "X To-do-Liste"],
                      ["todo.x_einkaufsliste", "X Einkaufsliste"]]

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((url, body))
        if url.endswith("/template"):
            return self.lists
        if "/states/" in url:
            return {"state": self.state}
        if "get_items" in url:
            return {"service_response": {body["entity_id"]: {"items": [
                {"uid": "a", "summary": "Milch", "status": "needs_action"}, {"uid": "b", "summary": "Brot", "status": "completed"}]}}}
        if url.endswith("connector_alexa"):
            return self.ops
        return None


class AlexaTest(unittest.TestCase):
    def setUp(self):
        self.w = AlexaWorld()
        self.a = run.AlexaList(run.Connector(run.decode_code(code()), "ha", self.w))

    def test_reads_shopping_list_and_applies_changes(self):
        self.w.ops = [{"op": "add", "name": "Eier"}, {"op": "update", "uid": "a", "done": True},
                      {"op": "update", "uid": "a", "name": "2 Milch"}, {"op": "remove", "uid": "b"}]
        self.assertEqual(self.a.round(0), 2)
        sent = next(b for u, b in self.w.calls if u.endswith("connector_alexa"))
        self.assertEqual(sent["p_items"], [{"uid": "a", "name": "Milch", "done": False}, {"uid": "b", "name": "Brot", "done": True}])
        e = {"entity_id": "todo.x_einkaufsliste"}
        self.assertEqual([(u.rsplit("/", 1)[1], b) for u, b in self.w.calls[-4:]], [
            ("add_item", {**e, "item": "Eier"}), ("update_item", {**e, "item": "a", "status": "completed"}),
            ("update_item", {**e, "item": "a", "rename": "2 Milch"}), ("remove_item", {**e, "item": "b"})])

    def test_no_sync_while_list_unavailable_or_missing(self):
        self.w.state = "unavailable"
        self.a.round(0)
        self.w.lists = []
        self.assertEqual(self.a.round(100), 60)
        self.assertFalse([u for u, _ in self.w.calls if u.endswith("connector_alexa")])

    def test_configured_list_wins(self):
        self.a.wanted = "todo.x_einkaufsliste_silvester"
        self.assertEqual(self.a.find(), "todo.x_einkaufsliste_silvester")


if __name__ == "__main__":
    unittest.main()
