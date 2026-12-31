# ScanBook

Kostenloses Programm für die Schulbücherei. Bücher scannen, an Schüler verleihen, Regale planen.

Läuft auf dem Bücherei-PC (Windows, macOS oder Linux) im Browser. Braucht nur Python, keine weiteren Pakete. Aktuelle Version: **2.28.0**

![Katalog mit Covern](bilder/katalog.png)

## Was ScanBook kann

- **Erfassen:** ISBN scannen, die Buchdaten kommen von selbst (Deutsche Nationalbibliothek, Google Books, Open Library). Fehlt ein Cover, lässt sich ein Bildlink einfügen.
- **Ausleihe:** Schülerausweis scannen, Bücher scannen, fertig. Überfällige und bald fällige Bücher sind markiert.
- **Erinnern:** Mahnbriefe aus eigener Word- oder HTML-Vorlage oder Erinnerungen per E-Mail.
- **Katalog:** Cover oder Liste, Serien und Staffeln, Suche und Filter nach Kategorie, Regal und Verfügbarkeit.
- **Regale:** ScanBook sagt für jedes Buch, in welches Regal und Fach es gehört. Mit Regal-Kategorien, Mehrfachauswahl und Regalliste zum Drucken.
- **Schüler:** Klassenlisten importieren, Ausweise mit Barcode drucken, Etiketten (Mediencodes) für jedes Exemplar.
- **Zugänge:** Admin, Lehrkraft und Bücherei-Kraft. Die Bücherei-Kraft wechselt jedes Jahr, ohne dass jemand helfen muss.
- **Gast-Ansicht:** Den Katalog können alle ohne Anmeldung ansehen.
- **Anpassen:** eigenes Logo, Hell oder Dunkel, nicht benötigte Funktionen ausschalten.
- **Sicher:** tägliche Datensicherung, Updates mit einem Klick.

| Ausleihe im Dunkelmodus | Regale |
| --- | --- |
| ![Ausleihe](bilder/ausleihe-dunkel.png) | ![Regale](bilder/regale.png) |

## Installation

1. **Python installieren** von [python.org](https://www.python.org/downloads/). Unter Windows das Häkchen „Add python.exe to PATH“ setzen.
2. **ScanBook herunterladen:** oben auf **Code**, dann **Download ZIP**. Die Dateien `ScanBook.py` und `ScanBook_Web.py` zusammen in einen Ordner legen, z. B. `C:\ScanBook`.
3. **Starten:**

   | System | So geht's |
   | --- | --- |
   | Windows | Im Ordner oben in die Adresszeile `cmd` tippen, Enter, dann `py ScanBook_Web.py` |
   | macOS, Linux | Im Terminal im Ordner `python3 ScanBook_Web.py` |

   Der Browser öffnet sich von selbst. Beenden mit Strg+C im schwarzen Fenster.
4. **Admin anlegen:** Beim ersten Start legst du den Admin an und bekommst einen **Notfall-Code**. Ausdrucken und sicher aufbewahren.

ScanBook läuft nur auf diesem PC und ist von anderen Geräten im Netzwerk nicht erreichbar. Datenbank, Backups, Exporte und Vorlagen legt ScanBook im selben Ordner an.

Ohne Browser geht es auch im Terminal: `py ScanBook.py` (Windows) bzw. `python3 ScanBook.py`. Beide nutzen dieselbe Datenbank.

## Erste Schritte

1. **Verwaltung:** Schulname, Leihdauer und Löschfrist eintragen. Wenn ihr wollt, Logo hochladen und Funktionen ausschalten, die ihr nicht braucht.
2. **Regale:** Regale mit Fächern anlegen und je eine Regal-Kategorie wählen.
3. **Schüler:** Klassenliste importieren und Ausweise drucken.
4. **Erfassen:** Bücher scannen. ScanBook zeigt sofort, wo jedes Buch hingehört.
5. **Ausleihe:** Ausweis scannen, Bücher scannen.

Hinter dem kleinen **i** neben einem Hinweis steht in ScanBook jeweils die genaue Erklärung.

## Funktionen im Einzelnen

### Erfassen und Katalog

- Jede ISBN wird geprüft, ISBN-10 wird in ISBN-13 umgerechnet. So landet kein Buch doppelt im Katalog.
- Vor dem Speichern lassen sich alle Angaben prüfen und ändern. Bücher ohne ISBN trägt man von Hand ein.
- Ein Klick auf ein Buch öffnet die Vorschau mit Cover, Beschreibung, Standort, Ausleihen und den anderen Bänden der Serie.
- **Serien und Staffeln:** Bände einer Serie stehen zusammen und in der richtigen Reihenfolge. Reihen wie „Warrior Cats“ bekommen zusätzlich Staffeln.
- **Cover per Bildlink:** Findet ScanBook kein Cover, erscheint ein Feld für einen Bildlink. Im Browser auf das Bild rechts klicken und „Bildadresse kopieren“.
- **Alle Bücher nachladen** ergänzt bei älteren Einträgen fehlende Beschreibungen, Cover und Serien. Eigene Angaben bleiben.

### Ausleihe

- Ausweis scannen, dann die Bücher. Mit dem nächsten Ausweis geht es mit dem nächsten Schüler weiter. Lehrkräfte ohne Ausweis trägt man per Name ein.
- Zurückgeben: Mediencode scannen, fertig. Mit der ISBN fragt ScanBook nach, welches Exemplar.
- Der Admin kann ein Rückgabedatum von Hand ändern, z. B. bei einem Tippfehler.

### Mahnbriefe und E-Mail

- **Mahnbriefe:** Ein Brief pro Schüler mit allen überfälligen Büchern. Die Vorlagen liegen im Ordner `vorlagen` (Word `.docx` oder `.html`). Platzhalter wie `{Vorname}`, `{Klasse}` oder `{Bücherliste}` füllt ScanBook aus. Die Liste aller Platzhalter steht in `vorlagen/LIESMICH.txt`.
- **E-Mail:** Unter *Ausleihe → Per E-Mail erinnern* bekommt jeder Schüler eine Mail an seine Schuladresse. Vorher siehst du, wer was bekommt. Wer in den letzten 7 Tagen schon erinnert wurde, ist nicht angehakt.
- Einrichten unter *Verwaltung → E-Mail-Versand* (SMTP-Server, Absender, Test-Mail). Unter Windows lässt sich das Passwort geschützt speichern, es ist dann nur auf diesem PC mit diesem Windows-Konto lesbar.
- Schuladressen schlägt ScanBook nach einem Muster wie `vorname.nachname@schule.de` vor, oder sie kommen mit der Klassenliste.

### Regale und Standorte

- Regale mit Fächern anlegen. Jedes Regal oder Fach bekommt eine **Regal-Kategorie** (12 sind vorgegeben, z. B. Fantasy, Krimi, Sachbücher). Namen und Farben lassen sich ändern.
- ScanBook verteilt die Bücher nach Kategorie, dann nach Autor. Ist ein Fach voll, geht es im nächsten passenden weiter. Bücher, die schon richtig stehen, bleiben dort.
- **Zu tun:** Grün heißt neu einräumen, gelb heißt umstellen. Buch antippen, sobald es steht, oder „Erledigt, so eingeräumt“.
- **Selbst festlegen:** Ein Buch an einen bestimmten Platz stellen, dann bleibt es dort. Geht in der Vorschau, per Scan direkt am Regal oder für viele Bücher mit **Mehrere auswählen**.
- **Mehrere auswählen:** Viele Bücher auf einmal als eingeräumt markieren, festlegen, verschieben oder ihre Kategorie ändern.
- **Regalliste:** Als Liste drucken (Fach für Fach zum Abhaken), als Excel-Tabelle exportieren, Plätze ändern und wieder importieren. Die nötigen Umzüge stehen danach unter „Zu tun“ und lassen sich als Umstell-Liste drucken.
- Das Suchfeld über den Regalen findet Fächer nach Kategorie, Regalname oder Buchtitel.

### Schüler, Ausweise und Mediencodes

- Schüler einzeln anlegen oder die Klassenliste aus Excel einfügen (Nachname, Vorname, Klasse, optional E-Mail).
- Ausweise im Scheckkartenformat drucken (10 pro A4-Seite). Beim Drucken 100 % wählen.
- **Mediencodes:** Jedes Exemplar bekommt eine eigene Nummer als Etikett, z. B. auf Zweckform 3474 (70 × 37 mm). Vorhandene Etiketten lassen sich weiter nutzen.
- Barcodes sind Code 128, den jeder übliche Scanner liest.

### Anmeldung und Zugänge

| Rolle | Gültig | Darf |
| --- | --- | --- |
| Admin | dauerhaft | alles |
| Lehrkraft | dauerhaft | alles außer Einstellungen, verwaltet die Bücherei-Kraft |
| Bücherei-Kraft | bis 31.07. | Ausleihe, Katalog, Regale, Schüler |

- **Schuljahreswechsel:** Der Zugang der Bücherei-Kraft endet am 31.07. Danach legt sich die neue Kraft am Bücherei-PC selbst einen Zugang an.
- **Passwort vergessen:** Admin oder Lehrkraft setzen ein neues. Für das Admin-Passwort gibt es den Notfall-Code oder im Terminal `py ScanBook.py --admin-reset`.
- Passwörter werden nur verschlüsselt gespeichert (PBKDF2). Nach 60 Minuten ohne Klick wird man abgemeldet.
- **Gast-Ansicht:** Ohne Anmeldung ist nur der Katalog zu sehen, ohne Namen und ohne Schülerdaten. Der Admin kann sie ausschalten.

### Verwaltung

- **Darstellung:** Hell, Dunkel oder wie das Gerät. Gilt nur für dieses Gerät.
- **Funktionen:** Regale, Bücherei-Kraft, Mahnbriefe und E-Mail lassen sich ausschalten. Die Daten bleiben und sind beim Einschalten wieder da.
- **Logo:** eigenes Bild hochladen (PNG, JPG, GIF, WebP oder SVG, bis 1 MB) oder einen Link eintragen.
- **Statistik und Export:** Bestand, Ausleihen und Mahnliste als CSV für Excel, nach Klasse sortiert.

## Datensicherung

- ScanBook sichert die Datenbank jeden Tag in den Ordner `backups` und behält 14 Tage.
- Vor jedem Update wird zusätzlich gesichert.
- Unter *Verwaltung → Datensicherung* lässt sich ein zweiter Ordner eintragen, z. B. ein USB-Stick oder Netzlaufwerk.
- Wiederherstellen: ScanBook beenden, die Backup-Datei als `buecherei_system.db` in den Programmordner kopieren.

## Datenschutz

- Abgeschlossene Ausleihen werden nach der Löschfrist gelöscht (Standard 12 Monate, einstellbar).
- Die Datenbank mit den Namen bleibt auf dem PC und wird nicht auf GitHub hochgeladen.
- Ein gespeichertes E-Mail-Passwort ist mit dem Windows-Konto verschlüsselt und aus einem Backup nicht lesbar.

## Hilfe bei Problemen

- **Buchsuche meldet `CERTIFICATE_VERIFY_FAILED`:** `py -m pip install certifi` ausführen (macOS, Linux: `python3 -m pip install certifi`).
- **Buchsuche langsam:** Antwortet eine Quelle nicht, gibt ScanBook nach 5 Sekunden auf und fragt sie 10 Minuten lang nicht mehr.
- **Google Books (optional):** Mit einem eigenen API-Schlüssel in der Umgebungsvariable `GOOGLE_API_KEY` sind mehr Abfragen pro Tag möglich. Nie in den Code schreiben.

## Updates

Unter *Verwaltung → Programm-Update* prüft ScanBook, ob es eine neue Version gibt, und installiert sie. Danach startet ScanBook neu. Die letzten 3 alten Versionen bleiben in `backups`.

**Für Entwickler:** In `ScanBook.py` die Zeile `VERSION = "..."` erhöhen und auf GitHub hochladen, am besten mit einem Release (Tag z. B. `v2.28.0`). ScanBook holt bevorzugt das neueste Release, sonst den Branch `main`. Ein Update ersetzt `ScanBook.py` und `ScanBook_Web.py` und wird nur installiert, wenn beide Dateien fehlerfrei laden. Das Repository muss öffentlich sein.

## Lizenz

ScanBook ist freie Software unter der [GNU General Public License Version 3](LICENSE). Jeder darf ScanBook kostenlos nutzen, weitergeben und verändern. Veränderte Versionen müssen ebenfalls unter dieser Lizenz frei bleiben.
