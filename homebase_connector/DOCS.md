# HOMEBASE Connector

Verbindet dieses Home Assistant mit eurem HOMEBASE-Haushalt.

1. In HOMEBASE unter **Haushalt → Zuhause → Home Assistant verbinden** einen Verbindungscode erzeugen (nur Admins).
2. Den Code hier unter **Konfiguration → code** einfügen, speichern und das Add-on starten.

3. Empfohlen: Unter **Konfiguration → freigabe** die Schalter und Szenen eintragen, die HOMEBASE sehen und schalten darf,
   je Zeile eine Entität (z. B. `switch.kaffeemaschine`, `scene.abend`). Ist die Liste leer, sind alle freigegeben.
   Türöffner, Garage und Alarm gehören nicht hinein. Lichter, Heizung und Bedienelemente von Saugroboter und Waschmaschine sind davon nicht betroffen.

Was der Connector tut:
- Er meldet Lichter, Schalter, Szenen und die Sensoren von Home Connect (z. B. Waschmaschine) samt Raum an HOMEBASE.
- Von Saugrobotern (Roborock) meldet er zusätzlich Restlaufzeiten der Verschleißteile und Störungen, damit HOMEBASE an die Wartung erinnern kann.
- Für die Detailansichten meldet er die Einstellungen von Saugrobotern (z. B. Saugkraft, Wischen, Station) und Waschmaschine (Programm, Temperatur, Schleudern, Endzeit). Ausgeführt wird nur, was das Gerät selbst anbietet; Seriennummern bleiben in Home Assistant.
- Er gleicht die gemeinsame Einkaufsliste mit der Alexa-Einkaufsliste ab, wenn hier die Integration „Alexa Devices“ eingerichtet ist (Home Assistant ab 2026.7). Andere Alexa-Listen verlassen Home Assistant nicht. Wird die Liste nicht automatisch erkannt, ihre Entität unter **Konfiguration → alexa_list** eintragen (z. B. `todo.einkaufsliste`).
- Von Echo-Lautsprechern der Integration „Alexa Devices“ (Home Assistant ab 2026.6) meldet er Titel, Interpret und Lautstärke und startet auf Wunsch Musik über Apple Music. Apple Music muss dafür in der Alexa-App verknüpft sein.
- Von Echos der Integration „Alexa Devices“ meldet er, wann der nächste Timer abläuft. Wecker und Erinnerungen überträgt er nicht.
- Vom Wetter überträgt er nur Zustand und Temperatur, nicht den Ort. Bevorzugt wird die Vorhersage, die Home Assistant selbst einrichtet (`weather.forecast_…`).
- Von Fernsehern der Integration „LG webOS TV“ meldet er, ob sie laufen, welche App offen ist und wie laut sie sind. Er kann sie schalten, Apps starten und Tasten der Fernbedienung drücken.
- Er holt Befehle aus HOMEBASE ab (an, aus, umschalten, Helligkeit) und führt sie hier aus.
- Er baut nur ausgehende Verbindungen auf. Home Assistant muss nicht aus dem Internet erreichbar sein.
- Andere Geräte-Aktionen als die hier genannten führt er nicht aus, auch wenn sie verlangt würden.

Code neu erzeugen macht den alten sofort ungültig.
