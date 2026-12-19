# 📻 Jabra Funkspiel – Tragbare Walkie-Talkie-Einheiten für Papa & Tochter

Ein komplett offline-fähiges **drahtloses Intercom- & Geräusche-Spiel** für **2 identische Jabra Evolve 20 (`MODEL: HSC016`) USB-Headsets** – speziell entwickelt für Kinder von **3 bis 6 Jahren** (ohne Bildschirm und ohne Lesekenntnisse, Steuerung komplett über die runden Jabra-Tasten & LEDs am Kabel!).

Jeder bekommt seine eigene winzige **Taschen-Einheit** (je ein **Raspberry Pi Zero 2 W** + kleine Mini-Powerbank in der Hosentasche oder einer kleinen Kinder-Bauchtasche) und kann sich **völlig frei im ganzen Haus, im Garten, im Wald oder im Urlaub bewegen**!

---

## 🎒 Einkaufs- & Teileliste (für 2 tragbare Funk-Einheiten)

1. **2× Jabra Evolve 20 (`HSC016`) USB-Headsets** *(vorhanden)*
2. **2× Raspberry Pi Zero 2 W** *(winzig & federleicht, ca. 16–18 € pro Stück, WLAN ist fest eingebaut)*
3. **2× MicroSD-Karte** *(16–32 GB reichen locker)*
4. **2× kleine Mini-Powerbank** *(z. B. 5.000 mAh im Lippenstift-/Kreditkartenformat – hält am Pi Zero 2 W ca. **10–14 Stunden** am Stück!) + 2 kurze **Micro-USB-Stromkabel** für die Buchse `PWR IN`*
5. **2× kurzes Micro-USB-OTG-Adapterkabel** *(ca. 2–3 € pro Stück – **wichtig!** Der Daten-Anschluss `USB` am Pi Zero 2 W ist Micro-USB:*
   - *Falls eure Jabras den großen **USB-A**-Stecker haben:* **2× Micro-USB-Stecker auf USB-A-Buchse (OTG)**
   - *Falls eure Jabras einen **USB-C**-Stecker haben:* **2× Micro-USB-Stecker auf USB-C-Buchse (OTG)**)*
6. **Optional:** 2 kleine belüftete Pi-Zero-Gehäuse & eine kleine **Kinder-Bauchtasche / Umhängetasche** für deine Tochter, in der Pi Zero + Mini-Powerbank sicher verschwinden, sodass nur das Headset-Kabel mit dem runden Jabra-Knopf herausschaut.

---

## 🌍 Wie funktioniert die Funkverbindung (zu Hause & draußen)?

Beide Einheiten arbeiten vollautomatisch zusammen ([`WirelessIntercomLink`](file:///home/antigravity/jabra-funkspiel/funkspiel/net_link.py#L121-L398)):

- **Zu Hause (im ganzen Haus / über WLAN-Repeater hinweg):**
  Beide Pis verbinden sich automatisch mit eurem Heim-WLAN und finden sich innerhalb einer halben Sekunde von selbst (ohne IP-Adressen eintippen!).
- **Draußen / im Garten / Wald / Urlaub (ganz ohne Router & ohne Internet!):**
  Ist kein Heim-WLAN in Reichweite, spannt **Einheit 1 (Papa)** automatisch ein eigenes verschlüsseltes Direkt-Funknetz (`Jabra-Funkbox`, `10.42.0.1`) auf, und **Einheit 2 (Tochter)** bucht sich von allein dort ein (ca. **40–70 Meter** freie Sichtweite!).
- **Echtes Funkgerät-Gefühl bei Reichweiten-Grenze:**
  Läuft einer zu weit weg, meldet das Headset freundlich *„Krrrk – Funkpartner außer Reichweite…“* und verbindet sich sofort wieder (*„Piep-Piep! Funkverbindung steht!“*), sobald ihr wieder näher zusammen seid.

---

## 🎮 Tastenbelegung am runden Jabra-Controller (`EVOLVE 20 MS` / `0b0e:0300` & `HSC016`)

Die Systemlautstärke (`+` / `-`) wird gesperrt (`EVIOCGRAB`), damit deine Tochter die Lautstärke **nie versehentlich auf 100 % drehen** kann. Auf **Einheit 2 (`--role kind`)** ist außerdem immer der **Kinder-Gehörschutz-Limiter (`PeakStop`)** aktiv.

| Taste am runden 4-Wege-Jabra-Puck | Im **Dauer-Funk** *(Standard für 3–6 J.)* | Im **Walkie-Talkie-Modus (PTT)** |
|---|---|---|
| **📞 Hörer-Taste unten (kurz drücken)** | 🔔 **Beim anderen anklingeln** (*Funk-Klingel* + grüne LED blinkt bei beiden!) | 🎙️ **Sprechen Ein / Aus** (grüne LED an beim Funken, beim Beenden *„Krrrk-Piep!“*) |
| **📞 Hörer-Taste unten (gedrückt halten)** | 🚓 **Polizei-Sirene** (*Tatü-Tata* + rot/grünes Blinklicht an **beiden** Pucks!) | — |
| **📞 Hörer-Taste unten (Doppelklick)** | 🕵️‍♀️ **Synchrones Geräusche-Rätsel** für euch beide | 🕵️‍♀️ **Synchrones Geräusche-Rätsel** für euch beide |
| **🔇 Mikro-Stumm-Taste oben** | 🕵️‍♀️ **Nächstes Geräusche-Rätsel / Mitmach-Auftrag** *(ohne Mikro stummzuschalten!)* | 🕵️‍♀️ **Nächstes Geräusche-Rätsel / Mitmach-Auftrag** |
| **`+` Taste rechts** | 🔊 **Lustiger Soundeffekt auf beiden Headsets** (Sirene, Heli, Hund, Katze, Ente …) | 🔊 **Lustiger Soundeffekt auf beiden Headsets** |
| **`-` Taste links** | 🎭 **Eigene Stimme verwandeln** (Maus 🐭, Bär 🐻, Roboter 🤖, Funk 📻) | 🎭 **Eigene Stimme verwandeln** |

---

## 🚀 Einmalige Einrichtung der 2 Raspberry Pi Zero 2 W (ca. 10 Min.)

1. **Beide MicroSD-Karten bespielen:**
   Im kostenlosen **Raspberry Pi Imager** *„Raspberry Pi OS Lite (64-bit)“* wählen und in den Einstellungen:
   - Euer **Heim-WLAN** + **SSH aktivieren** eintragen
   - Karte 1 Hostname: `funk-papa` · Karte 2 Hostname: `funk-kind`
2. **Auf Einheit 1 (`funk-papa.local`) installieren:**
   ```bash
   tar -xzf jabra-funkspiel.tar.gz
   cd jabra-funkspiel
   bash install_pi.sh --role papa --child-name "Mia"
   ```
3. **Auf Einheit 2 (`funk-kind.local`) installieren:**
   ```bash
   tar -xzf jabra-funkspiel.tar.gz
   cd jabra-funkspiel
   bash install_pi.sh --role kind --child-name "Mia"
   ```
   *(Tipp: Möchtet ihr auch zu Hause immer die direkte 1-zu-1-Funkverbindung ohne Heim-Router nutzen, hängt einfach `--wifi-mode direct` an beide Befehle an!)*

Danach einfach Powerbank + Jabra-Headset an jede Einheit anstecken – nach ~20 Sekunden begrüßen sich beide Einheiten per Funk im Kopfhörer und ihr könnt loslaufen!

*(Bonus: Öffnest du im WLAN `http://funk-papa.local:8080` auf dem Handy, hast du zusätzlich das große bunte **Bilder-Soundboard** ohne Text sowie Regler für Funkmodus und Kinder-Maximallautstärke.)*
