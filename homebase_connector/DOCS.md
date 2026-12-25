# HOMEBASE Connector

Verbindet dieses Home Assistant mit eurem HOMEBASE-Haushalt.

1. In HOMEBASE unter **Haushalt → Zuhause → Home Assistant verbinden** einen Verbindungscode erzeugen (nur Admins).
2. Den Code hier unter **Konfiguration → code** einfügen, speichern und das Add-on starten.

Was der Connector tut:
- Er meldet Lichter, Schalter, Szenen und die Sensoren von Home Connect (z. B. Waschmaschine) samt Raum an HOMEBASE.
- Von Saugrobotern (Roborock) meldet er zusätzlich Restlaufzeiten der Verschleißteile und Störungen, damit HOMEBASE an die Wartung erinnern kann.
- Er holt Befehle aus HOMEBASE ab (an, aus, umschalten, Helligkeit) und führt sie hier aus.
- Er baut nur ausgehende Verbindungen auf. Home Assistant muss nicht aus dem Internet erreichbar sein.
- Andere Aktionen als an/aus/umschalten/Helligkeit für Licht, Schalter und Szenen führt er nicht aus, auch wenn sie verlangt würden.

Code neu erzeugen macht den alten sofort ungültig.
