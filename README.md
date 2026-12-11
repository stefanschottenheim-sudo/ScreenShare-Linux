# Bildschirm teilen (ScreenShare) für Linux Mint und Ubuntu

Eine kleine Desktop-App, die wie **Win+K** unter Windows funktioniert: Fenster öffnen, Empfänger aus der Liste wählen, fertig. Sie findet automatisch Geräte im WLAN und schickt deinen Bildschirm (mit Ton) dorthin.

![Bildschirm teilen](docs/screenshot.png)

| Empfänger | Wie die App sendet | Verzögerung |
|---|---|---|
| **AirServer, Apple TV, AirPlay-Fernseher** (Samsung, Roku, Hisense …) | echtes AirPlay-Spiegeln über [doubletake](https://github.com/omarroth/doubletake) | gering (unter 1 s) |
| **Chromecast, Google TV, Android-TV, AirServer mit Google Cast** | Google Cast, MP4-Livestream | ca. 1–2 s (kompatibler Modus: 4–8 s) |
| **Smart-TVs mit DLNA** | DLNA-Livestream | einige Sekunden (je nach TV) |
| **AirServer, Windows-PCs, Fernseher mit „Miracast über Netzwerk“** | Miracast (MICE), direkt in der App | gering |

Läuft unter **X11** (Linux Mint/Cinnamon) und unter **Wayland** (Ubuntu). Unter Wayland fragt das System beim Verbinden, welcher Bildschirm geteilt werden soll.

## Installation / Update

```bash
git clone https://github.com/stefanschottenheim-sudo/ScreenShare-Linux.git
cd ScreenShare-Linux
./install.sh
```

Das Skript installiert GStreamer & Co. über `apt`, lädt den AirPlay-Sender **doubletake** von GitHub (mit Prüfsummen-Kontrolle), legt alles in `~/.local/share/screenshare` ab, trägt „Bildschirm teilen“ ins Menü ein, richtet auf Wunsch **Super+K** ein und öffnet bei aktiver Firewall (ufw) die nötigen Ports. Ein Update ist dasselbe: `git pull`, dann `./install.sh` erneut ausführen.

Entfernen: `./uninstall.sh`

## Benutzung

1. **Super+K** drücken oder „Bildschirm teilen“ im Menü öffnen.
2. Gerät doppelt anklicken (oder auswählen → **Verbinden**). Jeder Empfänger steht nur einmal in der Liste. Bei „Verbindung: Automatisch“ probiert die App nacheinander AirPlay, Miracast, Google Cast und DLNA, bis eins klappt. Du kannst die Verbindungsart auch fest wählen.
3. Beim ersten AirPlay-Verbinden zeigt der Empfänger evtl. einen **Code** an. Die App fragt ihn ab und merkt sich die Kopplung.
4. Zum Beenden: **Freigabe beenden**. Schließt du das Fenster während der Freigabe, läuft sie weiter. Mit Super+K holst du es zurück.

## AirServer

AirServer bietet AirPlay, Miracast (über das Netzwerk) und Google Cast an. Aktueller Stand mit AirServer Connect 2 (Dezember 2026):

* **Google Cast funktioniert.** Das Bild startet nach etwa 7 Sekunden, danach läuft es mit 1–2 Sekunden Verzögerung.
* **AirPlay funktioniert nicht.** Verbindungsaufbau und Verschlüsselung klappen, aber AirServer schließt den Videokanal nach dem ersten Bild. Das liegt am Zusammenspiel von doubletake und AirServer, nicht an dieser App.
* **Miracast funktioniert nicht.** AirServer schließt die Verbindung sofort nach der Anmeldung der App. Vermutlich verlangt er ein gesichertes Verfahren, das die App nicht beherrscht.

Mit „Verbindung: Automatisch“ landet die App bei AirServer deshalb nach wenigen Sekunden bei Google Cast. Direkt an Fernseher (AirPlay, DLNA) funktioniert alles, und AirPlay ist dort am schnellsten.

## Google Cast

Die App schickt zuerst einen MP4-Livestream mit ca. 1–2 s Verzögerung. Spielt ein Gerät den nicht ab, wechselt sie automatisch in den **kompatiblen Modus** (HLS, 4–8 s Verzögerung) und merkt sich das für dieses Gerät. Zurücksetzen: in `~/.config/screenshare/settings.json` den Eintrag `cast_hls` leeren.

## Miracast

Die App spricht **Miracast über das Netzwerk** (MS-MICE) selbst, ohne zweites Fenster und ohne WiFi Direct. Das können AirServer, Windows-PCs mit „Drahtlose Anzeige“ und viele neuere Fernseher. Der Empfänger baut dabei eine Verbindung zum PC auf (TCP-Port 7236). Eine Firewall auf dem PC muss das zulassen, `install.sh` erledigt das für ufw.

Klassisches Miracast nur über WiFi Direct (ältere Fernseher/Beamer ohne Netzwerk) ist noch nicht eingebaut.

## Fehlersuche

```bash
screenshare --list     # sucht 8 s nach Empfängern und zeigt sie im Terminal
screenshare --debug    # startet die App mit ausführlichem Protokoll
```

* **Protokoll:** Die App schreibt bei jedem Start ein ausführliches Protokoll nach `~/.cache/screenshare/screenshare.log`. Bei Problemen bitte diese Datei an ein Issue anhängen.
* **Kein Gerät gefunden:** Sind PC und Empfänger im selben WLAN/Netz? Firewall (`sudo ufw status`)? Gast- und Firmen-WLANs blockieren oft die Geräteerkennung.
* **Schwarzes Bild oder Abbruch bei Cast/DLNA:** Der Empfänger holt den Stream vom PC (Port 8765). Eine Firewall darf das nicht blockieren.
* **Kein Ton:** Ist „Ton mitsenden“ an? Aufgenommen wird, was über das Standard-Ausgabegerät läuft.
* **Ruckelt:** Qualität auf „Flüssig (720p)“ stellen.

## Technik

Python 3 + GTK 3. AirPlay-Spiegeln: [doubletake](https://github.com/omarroth/doubletake) (LGPL-3.0, eigenständiges Programm, wird von der App gestartet). Cast/DLNA: GStreamer-Aufnahme (`ximagesrc` unter X11, xdg-desktop-portal + `pipewiresrc` unter Wayland), H.264/AAC, eingebauter HTTP-Server, `pychromecast`, UPnP-AVTransport. Geräteerkennung über `zeroconf` (mDNS) und SSDP. Miracast: eigene MS-MICE/Wi-Fi-Display-Umsetzung (RTSP + MPEG-TS über RTP), nach dem Vorbild von GNOME Network Displays.

## Lizenz

[MIT](LICENSE). Der AirPlay-Sender [doubletake](https://github.com/omarroth/doubletake) ist **nicht** Teil dieses Repos: `install.sh` lädt ihn bei der Installation von GitHub herunter. doubletake steht unter eigener Lizenz (LGPL-3.0).
