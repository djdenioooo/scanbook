"""ScanBook – Oberfläche im Browser.

Starten mit:  python3 ScanBook_Web.py
Danach öffnet sich der Browser automatisch. Beenden mit Strg+C im Terminal.
Die Oberfläche benutzt dieselbe Datenbank wie das Terminal-Programm ScanBook.py.
"""
import io
import os
import base64
import re
import html
import csv
import sys
import time
import json
import hashlib
import secrets
import sqlite3
import threading
import webbrowser
import zipfile
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode

import ScanBook as sb

HOST = "127.0.0.1"
START_PORT = 8765
ERLAUBTE_HOSTS = {"127.0.0.1", "localhost"}


class ApiFehler(Exception):
    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


# --- HELFER ---
def isbn_pruefen(wert):
    isbn = sb.normalize_isbn(str(wert or ""))
    if not isbn:
        raise ApiFehler("Ungültige ISBN: Die Prüfziffer stimmt nicht.")
    return isbn


def buch_oder_fehler(isbn):
    buch = sb.lade_buch(isbn)
    if not buch:
        raise ApiFehler("Dieses Buch ist nicht im Katalog.", 404)
    buch["isbn"] = isbn
    buch["standort"], buch["standort_soll"] = sb.standort_von(isbn)
    return buch


def text(daten, feld):
    return str(daten.get(feld) or "").strip()


def positive_zahl(wert, default):
    try:
        zahl = int(wert)
    except (TypeError, ValueError):
        return default
    return zahl if zahl > 0 else default


def tage_bis(iso_datum):
    return (date.fromisoformat(iso_datum) - sb.heute()).days


def buchdaten_aus(body):
    return sb.neue_buchdaten(*(text(body, feld) for feld, _ in sb.BUCH_FELDER),
                             **{feld: text(body, feld) for feld, _ in sb.SERIEN_FELDER},
                             **{feld: text(body, feld) for feld in sb.ZUSATZ_FELDER},
                             kategorie=text(body, sb.KATEGORIE_FELD))


def fehlende_felder(daten):
    return [feld for feld, _ in sb.BUCH_FELDER if daten[feld].strip() in sb.LEERWERTE]


# --- LESENDE ABFRAGEN (GET) ---
def api_info(_):
    return {
        "version": sb.VERSION,
        "bib_name": sb.get_einstellung("bib_name", "Schulbibliothek"),
        "schulname": sb.get_einstellung("schulname"),
        "standard_leihdauer": sb.get_einstellung_int("standard_leihdauer", 14),
        "einraeumen_bestaetigen": sb.get_einstellung(sb.EINRAEUMEN_BESTAETIGEN) == "1",
        "kategorien": sb.kategorien(),
    }


def api_books(params):
    suche = params.get("q", "").strip()
    sql = f"SELECT {sb.BUCH_SPALTEN}, autoren, verlag, cover_url, kategorie FROM buecher"
    werte = ()
    if suche:
        muster = f"%{sb.normalize_isbn(suche) or suche}%"
        sql += " WHERE titel LIKE ? OR autoren LIKE ? OR genre LIKE ? OR isbn LIKE ? OR verlag LIKE ? OR serie LIKE ? OR kategorie LIKE ?"
        werte = (muster,) * 7
    with sb.db_connection() as conn:
        rows = conn.execute(sql + " ORDER BY autor_nachname, titel", werte).fetchall()
        codes = {}
        for isbn, code in conn.execute("SELECT isbn, code FROM exemplare WHERE isbn IS NOT NULL"):
            codes.setdefault(isbn, []).append(code)
    plan = sb.regal_plan()
    orte = sb.standorte(plan)
    regal_nr = {r["id"]: i for i, r in enumerate(plan["regale"])}
    regal_name = {r["id"]: r["name"] for r in plan["regale"]}
    buecher = []
    for r in rows:
        ort, regal_id, geplant = orte.get(r[6], ("", None, False))
        buecher.append({
            "autor": r[0], "titel": r[1], "jahr": r[2], "genre": r[3], "gesamt": r[4],
            "verfuegbar": r[5], "isbn": r[6], "serie": r[7] or "", "band": r[8] or "", "staffel": r[9] or "", "autoren": r[10], "verlag": r[11],
            "standort": ort, "geplant": geplant, "regal": regal_name.get(regal_id, ""), "regal_nr": regal_nr.get(regal_id, -1),
            "cover_url": r[12] or "", "codes": " ".join(codes.get(r[6], [])), "kategorie": r[13] or "",
        })
    return buecher


def api_book(params):
    """Ein Buch mit allem, was die Vorschau braucht: aktuelle Ausleihen und die anderen Bände der Serie."""
    isbn = isbn_pruefen(params.get("isbn"))
    buch = buch_oder_fehler(isbn)
    with sb.db_connection() as conn:
        buch["ausleihen"] = [
            {"name": name, "bis": bis, "tage": tage_bis(bis), "exemplar": exemplar or ""}
            for name, bis, exemplar in conn.execute(
                "SELECT ausleiher, rueckgabe_bis, exemplar FROM ausleihen WHERE isbn = ? AND status = 'aktiv' ORDER BY rueckgabe_bis",
                (isbn,))
        ]
        baende = []
        if buch["serie"]:
            baende = [
                {"isbn": r[0], "titel": r[1], "band": r[2] or "", "verfuegbar": r[3], "gesamt": r[4], "staffel": r[5] or ""}
                for r in conn.execute(
                    "SELECT isbn, titel, band, anzahl_verfuegbar, anzahl_gesamt, staffel FROM buecher WHERE serie = ? COLLATE NOCASE",
                    (buch["serie"],))
            ]
    buch["serie_baende"] = sorted(baende, key=lambda b: (sb.folge_in_serie(b), b["titel"]))
    buch["exemplare"] = sb.exemplare_von(isbn)
    plan = sb.regal_plan()
    b = plan["buecher"].get(isbn) or {}
    buch["platz"] = {"ist": b.get("ist"), "soll": b.get("soll"), "fest": b.get("fest", False),
                     "regale": [{"id": r["id"], "name": r["name"], "faecher": r["faecher"]} for r in plan["regale"]]}
    return buch


def api_loans(params):
    sql = '''
        SELECT a.id, a.isbn, b.titel, b.autor_formatiert, a.ausleiher, a.ausgeliehen_am, a.rueckgabe_bis,
               COALESCE(a.verlaengerungen, 0), COALESCE(s.klasse, ''), COALESCE(a.exemplar, '')
        FROM ausleihen a JOIN buecher b ON a.isbn = b.isbn LEFT JOIN schueler s ON s.id = a.schueler_id
        WHERE a.status = 'aktiv'
    '''
    werte = ()
    code = params.get("code") or params.get("isbn")
    if code:
        try:
            werte = tuple(sb.ausleihen_zum_code(code))
        except ValueError as e:
            raise ApiFehler(str(e))
        sql += f" AND a.id IN ({','.join('?' * len(werte)) or 'NULL'})"
    with sb.db_connection() as conn:
        rows = conn.execute(sql + " ORDER BY a.rueckgabe_bis", werte).fetchall()
    return [
        {"id": r[0], "isbn": r[1], "titel": r[2], "autor": r[3], "ausleiher": r[4],
         "ausgeliehen_am": r[5], "rueckgabe_bis": r[6], "verlaengerungen": r[7], "tage": tage_bis(r[6]),
         "klasse": r[8], "exemplar": r[9]}
        for r in rows
    ]


def api_borrowers(params):
    with sb.db_connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ausleiher FROM ausleihen WHERE ausleiher LIKE ? ORDER BY ausleiher LIMIT 500",
            (f"%{params.get('q', '').strip()}%",),
        ).fetchall()
    return [r[0] for r in rows]


def api_borrower(params):
    name = params.get("name", "")
    with sb.db_connection() as conn:
        rows = conn.execute('''
            SELECT a.id, b.titel, a.ausgeliehen_am, a.rueckgabe_bis, a.status, a.zurueckgegeben_am
            FROM ausleihen a JOIN buecher b ON a.isbn = b.isbn
            WHERE a.ausleiher = ?
            ORDER BY a.ausgeliehen_am DESC
        ''', (name,)).fetchall()
    eintraege = [
        {"id": r[0], "titel": r[1], "ausgeliehen_am": r[2], "rueckgabe_bis": r[3],
         "aktiv": r[4] == "aktiv", "zurueckgegeben_am": r[5],
         "tage": tage_bis(r[3]) if r[4] == "aktiv" else None}
        for r in rows
    ]
    return {
        "name": name,
        "aktiv": [e for e in eintraege if e["aktiv"]],
        "frueher": [e for e in eintraege if not e["aktiv"]],
    }


def api_stats(_):
    with sb.db_connection() as conn:
        titel, exemplare, verfuegbar = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(anzahl_gesamt), 0), COALESCE(SUM(anzahl_verfuegbar), 0) FROM buecher"
        ).fetchone()
        aktiv, ueberfaellig, personen = conn.execute('''
            SELECT COUNT(*), COALESCE(SUM(rueckgabe_bis < ?), 0), COUNT(DISTINCT ausleiher)
            FROM ausleihen WHERE status = 'aktiv'
        ''', (sb.heute().isoformat(),)).fetchone()
        top = conn.execute('''
            SELECT b.titel, COUNT(*) AS anzahl
            FROM ausleihen a JOIN buecher b ON a.isbn = b.isbn
            GROUP BY a.isbn ORDER BY anzahl DESC, b.titel LIMIT 5
        ''').fetchall()
    return {
        "titel": titel, "exemplare": exemplare, "verfuegbar": verfuegbar,
        "aktiv": aktiv, "ueberfaellig": ueberfaellig, "personen": personen,
        "top": [{"titel": t, "anzahl": a} for t, a in top],
    }


def api_settings(_):
    return [
        {"key": key, "label": label, "zahl": pruefung is not None, "wert": sb.get_einstellung(key)}
        for key, label, pruefung in sb.STAMMDATEN
    ]


# --- SCHREIBENDE AKTIONEN (POST) ---
def sieht_aus_wie_isbn(eingabe):
    # Nur 10 oder 13 Stellen sind eine verscannte ISBN; andere Ziffernfolgen wie 405-70211226 sind Mediencodes
    ziffern = re.sub(r"[\s-]", "", eingabe)
    return bool(re.fullmatch(r"\d{9}[\dXx]|\d{13}", ziffern))


def api_scan(body):
    eingabe = sb.code_normalisieren(text(body, "isbn"))
    neuer_code = sb.code_normalisieren(text(body, "code"))  # vorher gescanntes, noch unbekanntes Etikett, das zugeordnet werden soll
    treffer = sb.code_aufloesen(eingabe)
    if treffer and treffer[0] == "exemplar":
        return {"status": "exemplar", "code": treffer[2], "buch": buch_oder_fehler(treffer[1])}
    if treffer and treffer[0] == "schueler":
        raise ApiFehler("Das ist ein Schülerausweis. Ausleihen geht im Tab „Ausleihe“.")
    if not treffer:
        if not sb.code_gueltig(eingabe) and sb.ungueltige_zeichen(eingabe):
            raise ApiFehler(f"„{eingabe}“ enthält Zeichen, die in keinem Barcode vorkommen: "
                            f"{' '.join(sb.ungueltige_zeichen(eingabe))}. Ist der Scanner auf die deutsche Tastatur eingestellt?")
        if neuer_code or sieht_aus_wie_isbn(eingabe) or not sb.code_gueltig(eingabe):
            raise ApiFehler("Ungültige ISBN: Die Prüfziffer stimmt nicht.")
        # Unbekanntes Etikett: als eigener Mediencode merken, das nächste gescannte Buch bekommt ihn
        return {"status": "neuer_code", "code": eingabe}
    isbn = treffer[1]

    if neuer_code and sb.lade_buch(isbn):
        try:
            code, aufgestockt = sb.exemplar_anlegen(isbn, neuer_code)
        except ValueError as e:
            raise ApiFehler(str(e))
        return {"status": "zugeordnet", "code": code, "aufgestockt": aufgestockt, "buch": buch_oder_fehler(isbn)}

    if not neuer_code:
        with sb.db_connection() as conn:
            aufgestockt = conn.execute('''
                UPDATE buecher SET anzahl_gesamt = anzahl_gesamt + 1, anzahl_verfuegbar = anzahl_verfuegbar + 1
                WHERE isbn = ?
            ''', (isbn,)).rowcount
        if aufgestockt:
            return {"status": "aufgestockt", "buch": buch_oder_fehler(isbn)}

    daten = sb.fetch_book_data(isbn)
    return {
        "status": "neu",
        "isbn": isbn,
        "code": neuer_code,
        "daten": daten,
        "fehlend": fehlende_felder(daten) if daten else [feld for feld, _ in sb.BUCH_FELDER],
    }


def api_book_create(body):
    isbn = isbn_pruefen(body.get("isbn"))
    if not text(body, "titel"):
        raise ApiFehler("Bitte einen Titel eingeben.")
    if sb.lade_buch(isbn):
        raise ApiFehler("Dieses Buch ist schon im Katalog. Zum Aufstocken einfach scannen.")
    code = text(body, "code")
    if code:
        with sb.db_connection() as conn:
            try:
                sb.neuer_code_pruefen(conn, code)
            except ValueError as e:
                raise ApiFehler(str(e))
    daten = buchdaten_aus(body)
    daten["cover_url"] = cover_link_pruefen(daten.get("cover_url"))
    sb.buch_speichern(isbn, daten, positive_zahl(body.get("anzahl"), 1),
                      nachgeladen=body.get("nachgeladen") in (True, "1"))
    if code:
        sb.exemplar_anlegen(isbn, code)
    _, umstellen, grund = sb.buch_einraeumen(isbn)
    buch = buch_oder_fehler(isbn)
    buch["umstellen"], buch["kein_platz"] = umstellen, grund
    return buch


def cover_link_pruefen(url):
    """Eigener Bildlink fürs Cover: nur http(s), ohne Leerzeichen (leer = Link entfernen)."""
    url = (url or "").strip()
    if url and (len(url) > 2000 or not re.fullmatch(r"https?://[^\s\"'<>]+", url)):
        raise ApiFehler("Bitte einen Bildlink eingeben, der mit https:// beginnt.")
    return url


def api_book_cover(body):
    """Bildlink fürs Cover speichern, z. B. wenn online keins gefunden wurde."""
    isbn = isbn_pruefen(body.get("isbn"))
    buch_oder_fehler(isbn)
    sb.buch_aktualisieren(isbn, {"cover_url": cover_link_pruefen(body.get("cover_url"))})
    return buch_oder_fehler(isbn)


def api_book_update(body):
    isbn = isbn_pruefen(body.get("isbn"))
    buch_oder_fehler(isbn)
    if not text(body, "titel"):
        raise ApiFehler("Bitte einen Titel eingeben.")
    daten = buchdaten_aus(body)
    felder = [f for f, _ in sb.BUCH_FELDER + sb.SERIEN_FELDER] + ["beschreibung", sb.KATEGORIE_FELD]
    sb.buch_aktualisieren(isbn, {f: daten[f] for f in felder})
    return buch_oder_fehler(isbn)


def api_book_refresh(body):
    isbn = isbn_pruefen(body.get("isbn"))
    buch_oder_fehler(isbn)
    ergaenzt = sb.daten_nachladen(isbn)
    return {"gefunden": ergaenzt is not None, "ergaenzt": ergaenzt or [], "nicht_erreichbar": sb.letzte_fehler()}


# Nachladen für den ganzen Katalog läuft im Hintergrund, die Oberfläche fragt den Fortschritt ab
nachladen_status = {"laeuft": False, "erledigt": 0, "gesamt": 0, "titel": "", "ergaenzt": 0, "fehler": ""}
nachladen_sperre = threading.Lock()


def nachladen_im_hintergrund():
    def fortschritt(nr, gesamt, titel):
        nachladen_status.update(erledigt=nr, gesamt=gesamt, titel=titel)
    try:
        _, ergaenzt = sb.alle_nachladen(fortschritt)
        nachladen_status["ergaenzt"] = ergaenzt
    except Exception as e:
        print(f"⚠️ Nachladen abgebrochen: {e}")
        nachladen_status["fehler"] = str(e)
    finally:
        nachladen_status["laeuft"] = False


def api_refresh_all(_):
    with nachladen_sperre:
        if not nachladen_status["laeuft"]:
            offen = len(sb.noch_nicht_nachgeladen())
            nachladen_status.update(laeuft=bool(offen), erledigt=0, gesamt=offen, titel="", ergaenzt=0, fehler="")
            if offen:
                threading.Thread(target=nachladen_im_hintergrund, daemon=True).start()
    return api_refresh_status(None)


def api_refresh_status(_):
    return dict(nachladen_status, offen=len(sb.noch_nicht_nachgeladen()))


def api_book_remove_copy(body):
    isbn = isbn_pruefen(body.get("isbn"))
    buch_oder_fehler(isbn)
    try:
        sb.exemplar_entfernen(isbn)
    except ValueError as e:
        raise ApiFehler(str(e))
    return buch_oder_fehler(isbn)


def api_book_delete(body):
    isbn = isbn_pruefen(body.get("isbn"))
    buch_oder_fehler(isbn)
    try:
        sb.buch_loeschen(isbn)
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"ok": True}


def api_checkout(body):
    """Buch (Mediencode oder ISBN) an eine Person (Schülerausweis oder Name) ausleihen."""
    treffer = sb.code_aufloesen(text(body, "code") or text(body, "isbn"))
    if not treffer or treffer[0] == "schueler":
        raise ApiFehler("Bitte ein Buch scannen (Mediencode oder ISBN).")
    _, isbn, exemplar = treffer
    buch = buch_oder_fehler(isbn)
    ausleiher, schueler_id = sb.person_aufloesen(text(body, "ausleiher"))
    if not ausleiher:
        raise ApiFehler("Bitte den Schülerausweis scannen oder einen Namen eingeben.")
    tage = positive_zahl(body.get("tage"), sb.get_einstellung_int("standard_leihdauer", 14))
    try:
        ausleiher, rueckgabe_bis = sb.buch_ausleihen(isbn, ausleiher, tage, schueler_id, exemplar)
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"titel": buch["titel"], "ausleiher": ausleiher, "rueckgabe_bis": rueckgabe_bis.isoformat(),
            "exemplar": exemplar or ""}


def aktive_ausleihe(conn, ausleihe_id):
    row = conn.execute('''
        SELECT a.isbn, b.titel, a.ausleiher, a.rueckgabe_bis
        FROM ausleihen a JOIN buecher b ON a.isbn = b.isbn
        WHERE a.id = ? AND a.status = 'aktiv'
    ''', (ausleihe_id,)).fetchone()
    if not row:
        raise ApiFehler("Diese Ausleihe gibt es nicht (mehr).", 404)
    return row


def api_return(body):
    with sb.db_connection() as conn:
        isbn, titel, ausleiher, rueckgabe_bis = aktive_ausleihe(conn, body.get("id"))
        conn.execute(
            "UPDATE ausleihen SET status = 'zurueckgegeben', zurueckgegeben_am = ? WHERE id = ?",
            (sb.heute().isoformat(), body.get("id")),
        )
        conn.execute("UPDATE buecher SET anzahl_verfuegbar = anzahl_verfuegbar + 1 WHERE isbn = ?", (isbn,))
    return {"titel": titel, "ausleiher": ausleiher, "verspaetung": max(0, -tage_bis(rueckgabe_bis))}


def api_extend(body):
    tage = positive_zahl(body.get("tage"), sb.get_einstellung_int("standard_leihdauer", 14))
    with sb.db_connection() as conn:
        _, titel, ausleiher, rueckgabe_bis = aktive_ausleihe(conn, body.get("id"))
        # Bei überfälligen Büchern ab heute verlängern, sonst ab dem bisherigen Rückgabedatum
        neues_datum = max(sb.heute(), date.fromisoformat(rueckgabe_bis)) + timedelta(days=tage)
        conn.execute('''
            UPDATE ausleihen SET rueckgabe_bis = ?, verlaengerungen = COALESCE(verlaengerungen, 0) + 1
            WHERE id = ?
        ''', (neues_datum.isoformat(), body.get("id")))
    return {"titel": titel, "ausleiher": ausleiher, "rueckgabe_bis": neues_datum.isoformat()}


def api_rueckgabedatum(body):
    """Admin: Rückgabedatum einer Ausleihe von Hand setzen, auch in die Vergangenheit (z. B. Tippfehler korrigieren)."""
    try:
        neues_datum = date.fromisoformat(text(body, "datum"))
    except ValueError:
        raise ApiFehler("Bitte ein gültiges Datum wählen.")
    if not 2000 <= neues_datum.year <= 2100:
        raise ApiFehler("Bitte ein gültiges Datum wählen.")
    with sb.db_connection() as conn:
        _, titel, ausleiher, _ = aktive_ausleihe(conn, body.get("id"))
        conn.execute("UPDATE ausleihen SET rueckgabe_bis = ? WHERE id = ?", (neues_datum.isoformat(), body.get("id")))
    return {"titel": titel, "ausleiher": ausleiher, "rueckgabe_bis": neues_datum.isoformat()}


def api_settings_save(body):
    werte = body.get("werte") or {}
    for key, label, pruefung in sb.STAMMDATEN:
        if key not in werte:
            continue
        neu = str(werte[key]).strip()
        if not neu:
            raise ApiFehler(f"'{label}' darf nicht leer sein.")
        if pruefung and not neu.isdigit():
            raise ApiFehler(f"'{label}': bitte eine ganze Zahl eingeben.")
        if pruefung == "positiv" and int(neu) < 1:
            raise ApiFehler(f"'{label}' muss mindestens 1 sein.")
    for key, _, _ in sb.STAMMDATEN:
        if key in werte:
            sb.set_einstellung(key, str(werte[key]).strip())
    return api_settings(None)


# --- EIGENES LOGO & GAST-ANSICHT ---
LOGO_DATEN, LOGO_TYP, LOGO_URL = "logo_daten", "logo_typ", "logo_url"
GAST_KATALOG = "gast_katalog"  # "1" = Katalog ist ohne Anmeldung lesbar
LOGO_MAX_BYTES = 1024 * 1024
LOGO_TYPEN = {  # Dateianfang → Bildtyp; andere Dateien werden abgelehnt
    b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif", b"RIFF": "image/webp",
}


def bild_typ(daten):
    for anfang, typ in LOGO_TYPEN.items():
        if daten.startswith(anfang) and (typ != "image/webp" or daten[8:12] == b"WEBP"):
            return typ
    kopf = daten[:1000].lstrip().lower()
    if kopf.startswith(b"<svg") or (kopf.startswith(b"<?xml") and b"<svg" in kopf):
        return "image/svg+xml"
    return None


def logo_adresse():
    """Wo die Oberfläche das Logo holt: "" = eingebautes Logo."""
    if url := sb.get_einstellung(LOGO_URL):
        return url
    daten = sb.get_einstellung(LOGO_DATEN)
    return f"/logo?v={hashlib.sha256(daten.encode()).hexdigest()[:10]}" if daten else ""


def gast_erlaubt():
    return sb.get_einstellung(GAST_KATALOG, "1") == "1"


def api_logo_save(body):
    art = text(body, "art")
    if art == "standard":
        for key in (LOGO_DATEN, LOGO_TYP, LOGO_URL):
            sb.set_einstellung(key, "")
    elif art == "link":
        url = text(body, "url")
        if not re.match(r"^https?://[^\s\"'<>]+$", url, re.I) or len(url) > 2000:
            raise ApiFehler("Bitte einen vollständigen Link angeben, der mit http:// oder https:// beginnt.")
        sb.set_einstellung(LOGO_URL, url)
    elif art == "datei":
        try:
            daten = base64.b64decode(text(body, "daten").split(",", 1)[-1], validate=True)
        except ValueError:
            raise ApiFehler("Die Datei konnte nicht gelesen werden.")
        if len(daten) > LOGO_MAX_BYTES:
            raise ApiFehler("Das Bild ist zu groß (höchstens 1 MB).")
        typ = bild_typ(daten)
        if not typ:
            raise ApiFehler("Bitte ein Bild als PNG, JPG, GIF, WebP oder SVG hochladen.")
        sb.set_einstellung(LOGO_DATEN, base64.b64encode(daten).decode())
        sb.set_einstellung(LOGO_TYP, typ)
        sb.set_einstellung(LOGO_URL, "")
    else:
        raise ApiFehler("Ungültige Anfrage.")
    return {"logo": logo_adresse()}


# --- FUNKTIONEN EIN/AUS: Ausgeschaltetes verschwindet aus der Oberfläche, die Daten bleiben ---
FUNKTIONEN = [("regale", "Regale und Standorte"), ("bufdi", "Bücherei-Kraft mit Zugang bis zum 31.07."),
              ("mahnbriefe", "Mahnbriefe"), ("mail", "E-Mail-Erinnerungen")]


def funktionen():
    return {key: sb.get_einstellung("funktion_" + key, "1") != "0" for key, _ in FUNKTIONEN}


def api_funktionen_save(body):
    werte = body.get("werte") or {}
    for key, _ in FUNKTIONEN:
        if key in werte:
            sb.set_einstellung("funktion_" + key, "1" if werte[key] else "0")
    return {"funktionen": funktionen()}


def api_gast_save(body):
    sb.set_einstellung(GAST_KATALOG, "1" if body.get("an") else "0")
    return {"gast_katalog": gast_erlaubt()}


def gast_books(params):
    """Katalog für Gäste: ohne Mediencodes."""
    return [{k: v for k, v in b.items() if k != "codes"} for b in api_books(params)]


def gast_book(params):
    """Buchvorschau für Gäste: keine Namen von Ausleihern, keine Codes, kein Umstellen."""
    isbn = isbn_pruefen(params.get("isbn"))
    buch = buch_oder_fehler(isbn)
    with sb.db_connection() as conn:
        baende = []
        if buch["serie"]:
            baende = [
                {"isbn": r[0], "titel": r[1], "band": r[2] or "", "verfuegbar": r[3], "gesamt": r[4], "staffel": r[5] or ""}
                for r in conn.execute(
                    "SELECT isbn, titel, band, anzahl_verfuegbar, anzahl_gesamt, staffel FROM buecher WHERE serie = ? COLLATE NOCASE",
                    (buch["serie"],))
            ]
    buch["serie_baende"] = sorted(baende, key=lambda b: (sb.folge_in_serie(b), b["titel"]))
    buch["ausleihen"], buch["exemplare"] = [], []
    buch["platz"] = {"ist": None, "soll": None, "fest": False, "regale": []}
    return buch


def gast_info(_):
    return {"version": sb.VERSION, "bib_name": sb.get_einstellung("bib_name", "Schulbibliothek"),
            "schulname": sb.get_einstellung("schulname"), "standard_leihdauer": 0, "einraeumen_bestaetigen": False,
            "kategorien": sb.kategorien()}


GAST_ROUTEN = {"books": gast_books, "book": gast_book, "info": gast_info}


def api_backup(_):
    pfad = sb.erstelle_backup()
    return {"pfad": pfad, "kopie_fehler": sb.backup_status["kopie_fehler"]}


def api_backups(_):
    liste = sb.backups_liste()
    return {
        "ordner": sb.BACKUP_DIR,
        "anzahl": len(liste),
        "letztes": liste[0][1].isoformat(timespec="minutes") if liste else "",
        "behalten": sb.MAX_AUTO_BACKUPS,
        "zweiter_ordner": sb.zweiter_backup_ordner(),
        "kopie_fehler": sb.backup_status["kopie_fehler"],
    }


def api_backup_ordner(body):
    ordner = text(body, "ordner").strip('"')
    if ordner:
        fehler = sb.backup_ordner_pruefen(ordner)
        if fehler:
            raise ApiFehler(fehler)
    sb.set_einstellung(sb.BACKUP_ORDNER_EINSTELLUNG, ordner)
    if ordner:
        sb.erstelle_backup()  # gleich eine erste Kopie dorthin legen
    return api_backups(None)


def backups_im_hintergrund():
    """Läuft ScanBook über Nacht weiter, wird trotzdem jeden Tag gesichert."""
    while True:
        time.sleep(15 * 60)
        try:
            sb.auto_backup()
        except Exception as e:  # eine fehlgeschlagene Sicherung darf den Server nicht stoppen
            print(f"⚠️ Automatisches Backup fehlgeschlagen: {e}")


# --- REGALE ---
def regal_buch(regale, b):
    return {"isbn": b["isbn"], "titel": b["titel"], "autor": b["autor"], "serie": b["serie"], "band": b["band"],
            "staffel": b["staffel"], "anzahl": b["anzahl"], "genre": ", ".join(b["genres"]), "kategorie": b["kategorie"],
            "neu": not b["ist"], "von": sb.standort_text(regale, b["ist"]) if b["ist"] != b["soll"] else "",
            "fest": b["fest"], "nach": sb.standort_text(regale, b["soll"])}


def api_regale(_):
    plan = sb.regal_plan()
    regale = plan["regale"]
    return {
        "regale": [
            {"id": r["id"], "name": r["name"], "faecher": r["faecher"], "kapazitaet": r["kapazitaet"], "genres": r["genres"],
             "fach_genres": r["fach_genres"], "fach_kapazitaet": r["fach_kapazitaet"], "fach_kap": r["fach_kap"],
             "inhalt": [[regal_buch(regale, b) for b in fach] for fach in r["inhalt"]]}
            for r in regale
        ],
        "umstellen": [regal_buch(regale, b) for b in sb.umstellungen(plan)],
        "einraeumen": len(sb.noch_einzuraeumen(plan)),
        "ohne_platz": [dict(regal_buch(regale, b), grund=grund) for b, grund in plan["ohne_platz"]],
        "ohne_kategorie": sum(1 for b in plan["buecher"].values() if not b["kategorie"]),
        "genres": sb.alle_genres(),
        "kategorien": sb.kategorien(),
    }


def api_regal_save(body):
    name = text(body, "name")
    if not name:
        raise ApiFehler("Bitte einen Namen für das Regal eingeben.")
    faecher, kapazitaet = positive_zahl(body.get("faecher"), 0), positive_zahl(body.get("kapazitaet"), 0)
    if not faecher or not kapazitaet:
        raise ApiFehler("Fächer und Bücher pro Fach müssen mindestens 1 sein.")
    regal_id = body.get("id") or None
    if regal_id and regal_id not in {r["id"] for r in sb.lade_regale()}:
        raise ApiFehler("Dieses Regal gibt es nicht (mehr).", 404)
    fach_genres = body.get("fach_genres")
    fach_genres = [sb.genre_liste(str(g or "")) for g in fach_genres] if isinstance(fach_genres, list) else None
    fach_kap = body.get("fach_kapazitaet")
    fach_kap = [positive_zahl(k, 0) for k in fach_kap] if isinstance(fach_kap, list) else None
    sb.regal_speichern(regal_id, name, faecher, kapazitaet, sb.genre_liste(text(body, "genres")), fach_genres, fach_kap)
    return api_regale(None)


# --- REGAL-KATEGORIEN ---
def api_kategorien_save(body):
    liste = body.get("kategorien")
    if not isinstance(liste, list) or not all(isinstance(k, dict) for k in liste):
        raise ApiFehler("Die Kategorien fehlen.")
    try:
        return {"kategorien": sb.kategorien_speichern(liste)}
    except ValueError as e:
        raise ApiFehler(str(e))


def api_kategorie_zuordnung(_):
    return {"gruppen": sb.kategorie_zuordnung(), "kategorien": sb.kategorien()}


def api_kategorien_zuordnen(body):
    zuordnung = body.get("zuordnung")
    if not isinstance(zuordnung, dict):
        raise ApiFehler("Die Zuordnung fehlt.")
    return {"geaendert": sb.kategorien_zuordnen(zuordnung)}


def api_regal_delete(body):
    sb.regal_loeschen(body.get("id"))
    return api_regale(None)


def api_regal_move(body):
    sb.regal_verschieben(body.get("id"), -1 if body.get("richtung") == "hoch" else 1)
    return api_regale(None)


def api_regale_uebernehmen(_):
    sb.plan_uebernehmen()
    return api_regale(None)


def api_einraeumen_bestaetigen(body):
    """Schalter unter „Erfassen“: neu gescannte Bücher erst nach Bestätigung als eingeräumt merken."""
    sb.set_einstellung(sb.EINRAEUMEN_BESTAETIGEN, "1" if body.get("an") else "0")
    return {"an": bool(body.get("an"))}


def api_umstell_text(params):
    """Versteckte Funktion: Umstell-Liste als Text, eine Zeile pro Buch (z. B. für die Erinnerungen-App).
    von/bis = Regal-IDs; es zählen die Bücher, deren neuer Platz in diesen Regalen liegt."""
    plan = sb.regal_plan()
    regale = plan["regale"]
    nr = {r["id"]: i for i, r in enumerate(regale)}
    von = nr.get(int(params["von"])) if str(params.get("von", "")).isdigit() else None
    bis = nr.get(int(params["bis"])) if str(params.get("bis", "")).isdigit() else None
    von = 0 if von is None else von
    bis = len(regale) - 1 if bis is None else bis
    von, bis = min(von, bis), max(von, bis)
    buecher = sb.umstellungen(plan) + [b for b in sb.noch_einzuraeumen(plan) if b.get("ziel")]
    buecher = [b for b in buecher if von <= nr.get(b["soll"][0], -1) <= bis]
    position = {b["isbn"]: i for r in regale for inhalt in r["inhalt"] for i, b in enumerate(inhalt)}
    buecher.sort(key=lambda b: (nr[b["soll"][0]], b["soll"][1], position.get(b["isbn"], 0)))
    zeilen = [{"isbn": b["isbn"],
               "text": f'{b["titel"]}: {sb.standort_text(regale, b["ist"]) or "noch nicht eingeräumt"} → {sb.standort_text(regale, b["soll"])}'}
              for b in buecher]
    return {"zeilen": zeilen, "regale": [{"id": r["id"], "name": r["name"]} for r in regale]}


def api_buecher_eingeraeumt(body):
    """Einzelne oder mehrere Bücher als eingeräumt bzw. umgestellt bestätigen."""
    n = sb.buecher_eingeraeumt(isbn_liste(body))
    return dict(api_regale(None), geaendert=n)


def isbn_liste(body):
    isbns = body.get("isbns")
    if not isinstance(isbns, list) or not isbns:
        raise ApiFehler("Bitte mindestens ein Buch auswählen.")
    return [str(i) for i in isbns]


def fach_aus(body):
    regal_id, fach = body.get("regal_id"), body.get("fach")
    if not isinstance(regal_id, int) or not isinstance(fach, int):
        raise ApiFehler("Bitte Regal und Fach auswählen.")
    return regal_id, fach


def api_buecher_festlegen(body):
    """Bücher selbst in ein Fach stellen – sie bleiben dort, auch wenn der Plan sie anders sortieren würde."""
    try:
        sb.buecher_festlegen(isbn_liste(body), *fach_aus(body))
    except ValueError as e:
        raise ApiFehler(str(e))
    return api_regale(None)


def api_buecher_freigeben(body):
    sb.buecher_freigeben(isbn_liste(body))
    return api_regale(None)


def api_buecher_hier_festlegen(body):
    """Ausgewählte Bücher bleiben fest in dem Fach, in dem sie gerade angezeigt werden."""
    n = sb.buecher_hier_festlegen(isbn_liste(body))
    return dict(api_regale(None), geaendert=n)


def api_buecher_kategorie(body):
    """Mehreren Büchern auf einmal dieselbe Regal-Kategorie geben."""
    try:
        n = sb.buecher_kategorie_setzen(isbn_liste(body), text(body, "kategorie"))
    except ValueError as e:
        raise ApiFehler(str(e))
    return dict(api_regale(None), geaendert=n)


def api_fach_scan(body):
    """Fach einräumen per Scan: ISBN oder Mediencode eines Buchs, das jetzt in diesem Fach steht."""
    regal_id, fach = fach_aus(body)
    treffer = sb.code_aufloesen(text(body, "code"))
    if treffer and treffer[0] == "schueler":
        raise ApiFehler("Das ist ein Schülerausweis, kein Buch.")
    if not treffer:
        raise ApiFehler("Unbekannter Code. Bitte ISBN oder Mediencode scannen.")
    isbn = treffer[1]
    buch = sb.lade_buch(isbn)
    if not buch:
        raise ApiFehler("Dieses Buch ist noch nicht im Katalog. Erfasse es zuerst unter „Erfassen“.", 404)
    vorher = sb.standort_von(isbn)[0]
    try:
        sb.buecher_festlegen([isbn], regal_id, fach)
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"isbn": isbn, "titel": buch["titel"], "vorher": vorher, "jetzt": sb.standort_von(isbn)[0]}



def api_regalliste_import(body):
    """Bearbeitete Regalliste einlesen: erst nur ansehen (uebernehmen false), dann übernehmen."""
    try:
        daten = base64.b64decode(body.get("datei") or "", validate=True)
    except (ValueError, TypeError):
        raise ApiFehler("Die Datei ließ sich nicht hochladen.")
    if len(daten) > 20 * 1024 * 1024:
        raise ApiFehler("Die Datei ist zu groß (mehr als 20 MB).")
    try:
        ergebnis = sb.regalliste_importieren(daten, uebernehmen=body.get("uebernehmen") is True)
    except ValueError as e:
        raise ApiFehler(str(e))
    regale = sb.lade_regale()
    for a in ergebnis["aenderungen"]:
        a["felder"] = [{"feld": f, "alt": alt, "neu": neu} for f, (alt, neu) in a["felder"].items()]
        a.pop("platz", None)
        a.pop("datei_platz", None)
    ergebnis["aenderungen"] = ergebnis["aenderungen"][:1000]
    ergebnis["regale"] = len(regale)
    return ergebnis

# --- PROGRAMM-UPDATE ---
neustart = {"angefordert": False}


def api_update_check(_):
    try:
        version, quelle, dateien = sb.update_suchen()
    except ValueError as e:
        raise ApiFehler(str(e))
    except Exception as e:
        raise ApiFehler(f"GitHub ist gerade nicht erreichbar ({e}).", 502)
    return {"installiert": sb.VERSION, "verfuegbar": version, "quelle": quelle, "neu": bool(dateien)}


def api_update_install(_):
    try:
        version, _, dateien = sb.update_suchen()
    except ValueError as e:
        raise ApiFehler(str(e))
    except Exception as e:
        raise ApiFehler(f"GitHub ist gerade nicht erreichbar ({e}).", 502)
    if not dateien:
        raise ApiFehler("ScanBook ist schon auf dem neuesten Stand.")
    backups = sb.update_installieren(dateien)
    print(f"🚀 Update auf Version {version} installiert – ScanBook startet neu ...")
    neustart["angefordert"] = True
    # Erst antworten, dann den Server anhalten; main() startet das Programm danach neu
    threading.Thread(target=lambda: (time.sleep(0.5), server_ref["server"].shutdown()), daemon=True).start()
    return {"version": version, "backups": backups}


# --- ANMELDUNG & BENUTZER ---
SITZUNG_COOKIE = "scanbook_sitzung"
SITZUNG_MINUTEN = 60          # ohne Klick so lange angemeldet bleiben
MAX_FEHLVERSUCHE = 5
SPERRE_MINUTEN = 5
LOKALE_ADRESSEN = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
fehlversuche = {}             # benutzername (klein) bzw. "#notfall" -> (anzahl, gesperrt_bis)
konto_sperre = threading.Lock()


# Sitzungen bewusst ohne sb.db_connection(): die zählt jede Änderung und würde sonst
# bei jedem Klick den zwischengespeicherten Regalplan verwerfen.
def sitzung_db():
    return sqlite3.connect(sb.DB_NAME)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def sitzung_neu(benutzer_id):
    token = secrets.token_urlsafe(32)
    with sitzung_db() as conn:
        conn.execute("INSERT INTO sitzungen (token, benutzer_id, letzte_aktivitaet) VALUES (?, ?, ?)",
                     (token_hash(token), benutzer_id, time.time()))
    return token


def sitzung_benutzer(token):
    """Gibt den angemeldeten Benutzer (dict) zurück oder None, wenn die Sitzung abgelaufen ist."""
    if not token:
        return None
    jetzt, schluessel = time.time(), token_hash(token)
    conn = sitzung_db()
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT b.*, s.letzte_aktivitaet FROM sitzungen s JOIN benutzer b ON b.id = s.benutzer_id "
                           "WHERE s.token = ?", (schluessel,)).fetchone()
        if not row:
            return None
        b = dict(row)
        if jetzt - (b["letzte_aktivitaet"] or 0) > SITZUNG_MINUTEN * 60 or not sb.benutzer_aktiv(b):
            conn.execute("DELETE FROM sitzungen WHERE token = ?", (schluessel,))
            conn.commit()
            return None
        if jetzt - b["letzte_aktivitaet"] > 60:  # nicht bei jedem Klick schreiben
            conn.execute("UPDATE sitzungen SET letzte_aktivitaet = ? WHERE token = ?", (jetzt, schluessel))
            conn.commit()
        return b
    finally:
        conn.close()


def sitzung_beenden(token):
    if token:
        with sitzung_db() as conn:
            conn.execute("DELETE FROM sitzungen WHERE token = ?", (token_hash(token),))


def alte_sitzungen_loeschen():
    with sitzung_db() as conn:
        conn.execute("DELETE FROM sitzungen WHERE letzte_aktivitaet < ?", (time.time() - SITZUNG_MINUTEN * 60,))


def fehlversuch_pruefen(schluessel):
    anzahl, bis = fehlversuche.get(schluessel, (0, 0))
    if bis > time.time():
        minuten = max(1, round((bis - time.time()) / 60))
        raise ApiFehler(f"Zu viele falsche Versuche. Bitte in {minuten} Minute{'n' if minuten > 1 else ''} noch einmal probieren.", 429)


def fehlversuch_merken(schluessel):
    anzahl = fehlversuche.get(schluessel, (0, 0))[0] + 1
    if anzahl >= MAX_FEHLVERSUCHE:
        fehlversuche[schluessel] = (0, time.time() + SPERRE_MINUTEN * 60)
    else:
        fehlversuche[schluessel] = (anzahl, 0)


def benutzer_daten(b, ich=None):
    abgelaufen = bool(b["gueltig_bis"]) and b["gueltig_bis"] < sb.heute().isoformat()
    daten = {
        "id": b["id"], "benutzername": b["benutzername"], "name": b["name"], "rolle": b["rolle"],
        "rolle_text": sb.ROLLEN.get(b["rolle"], b["rolle"]), "gueltig_bis": b["gueltig_bis"],
        "gesperrt": bool(b["gesperrt"]), "abgelaufen": abgelaufen, "passwort_aendern": bool(b["passwort_aendern"]),
        "selbst_angelegt": bool(b["selbst_angelegt"]), "bestaetigt": bool(b["bestaetigt"]),
        "angelegt_am": b["angelegt_am"], "letzte_anmeldung": b["letzte_anmeldung"],
    }
    if ich:
        daten["ich"] = b["id"] == ich["id"]
        daten["darf_bearbeiten"] = darf_verwalten(ich, b)
    return daten


def darf_verwalten(ich, ziel):
    """Admins verwalten alle Zugänge, Lehrkräfte nur die der Bücherei-Kräfte."""
    return ich["rolle"] == "admin" or (ich["rolle"] == "lehrkraft" and ziel["rolle"] == "buecherei")


def angemeldet(h, benutzer_id):
    with sb.db_connection() as conn:
        conn.execute("UPDATE benutzer SET letzte_anmeldung = ? WHERE id = ?",
                     (datetime.now().isoformat(timespec="seconds"), benutzer_id))
    h.cookie_setzen(sitzung_neu(benutzer_id))


def neues_passwort(body, feld="passwort"):
    passwort = str(body.get(feld) or "")
    if problem := sb.passwort_problem(passwort):
        raise ApiFehler(problem)
    return passwort


def nur_lokal(h, was):
    if not h.ist_lokal():
        raise ApiFehler(f"{was} geht nur direkt am Bücherei-PC.", 403)


def api_anmeldung(h, _):
    lokal = h.ist_lokal()
    return {
        "eingerichtet": sb.gibt_es_benutzer(),
        "benutzer": benutzer_daten(h.benutzer) if h.benutzer else None,
        "lokal": lokal,
        "bufdi_frei": lokal and funktionen()["bufdi"] and sb.buecherei_zugang_frei(),
        "stichtag": sb.naechster_stichtag().isoformat(),
        "bib_name": sb.get_einstellung("bib_name", "Schulbibliothek"),
        "version": sb.VERSION,
        "logo": logo_adresse(),
        "gast_katalog": gast_erlaubt(),
        "funktionen": funktionen(),
    }


def api_login(h, body):
    benutzername = text(body, "benutzername")
    passwort = str(body.get("passwort") or "")
    schluessel = benutzername.lower()
    fehlversuch_pruefen(schluessel)
    with sb.db_connection() as conn:
        treffer = sb.benutzer_laden(conn, "benutzername = ?", (benutzername,))
    if not treffer or not sb.passwort_pruefen(passwort, treffer[0]["passwort"]):
        if not treffer:
            sb.passwort_hash(passwort)  # gleich lange rechnen, damit man Benutzernamen nicht erraten kann
        fehlversuch_merken(schluessel)
        raise ApiFehler("Benutzername oder Passwort stimmt nicht.", 401)
    b = treffer[0]
    fehlversuche.pop(schluessel, None)
    if b["gesperrt"]:
        raise ApiFehler("Dieser Zugang ist gesperrt. Bitte bei der Lehrkraft oder beim Admin melden.", 403)
    if not sb.benutzer_aktiv(b):
        hinweis = " Neue Bücherei-Kraft? Dann leg dir unten einen eigenen Zugang an." if b["rolle"] == "buecherei" else ""
        raise ApiFehler(f"Dieser Zugang ist am {sb.de_datum(b['gueltig_bis'])} abgelaufen.{hinweis}", 403)
    angemeldet(h, b["id"])
    return {"ok": True}


def api_logout(h, _):
    sitzung_beenden(h.token)
    h.cookie_setzen("", loeschen=True)
    return {"ok": True}


def api_einrichten(h, body):
    """Allererster Start: Admin-Zugang anlegen. Geht nur, solange es noch gar keinen Benutzer gibt."""
    nur_lokal(h, "Das Einrichten")
    with konto_sperre:
        if sb.gibt_es_benutzer():
            raise ApiFehler("ScanBook ist schon eingerichtet.", 403)
        try:
            with sb.db_connection() as conn:
                neu = sb.benutzer_anlegen(conn, text(body, "benutzername"), text(body, "name"), "admin", neues_passwort(body))
        except ValueError as e:
            raise ApiFehler(str(e))
    angemeldet(h, neu)
    return {"notfall_code": sb.notfall_code_neu()}


def api_bufdi_anlegen(h, body):
    """Neue Bücherei-Kraft legt sich selbst an – nur am Bücherei-PC und nur, wenn kein gültiger Bücherei-Zugang da ist."""
    if not funktionen()["bufdi"]:
        raise ApiFehler("Diese Funktion ist ausgeschaltet. Bitte beim Admin melden.", 403)
    nur_lokal(h, "Einen eigenen Zugang anlegen")
    with konto_sperre:
        if not sb.buecherei_zugang_frei():
            raise ApiFehler("Es gibt schon einen gültigen Bücherei-Zugang. Bitte bei der Lehrkraft oder beim Admin melden.", 403)
        if not text(body, "name"):
            raise ApiFehler("Bitte deinen Namen eingeben.")
        try:
            with sb.db_connection() as conn:
                neu = sb.benutzer_anlegen(conn, text(body, "benutzername"), text(body, "name"), "buecherei",
                                          neues_passwort(body), selbst=True)
        except ValueError as e:
            raise ApiFehler(str(e))
    print(f"👋 Neue Bücherei-Kraft hat sich angemeldet: {text(body, 'name')}")
    angemeldet(h, neu)
    return {"gueltig_bis": sb.naechster_stichtag().isoformat()}


def api_notfall(h, body):
    """Admin-Passwort vergessen: mit dem ausgedruckten Notfall-Code ein neues setzen."""
    nur_lokal(h, "Der Notfall-Zugang")
    fehlversuch_pruefen("#notfall")
    if not sb.notfall_code_pruefen(text(body, "code")):
        fehlversuch_merken("#notfall")
        raise ApiFehler("Der Notfall-Code stimmt nicht.", 401)
    passwort = neues_passwort(body)
    fehlversuche.pop("#notfall", None)
    with sb.db_connection() as conn:
        admins = sorted(sb.benutzer_laden(conn, "rolle = 'admin'"), key=lambda b: b["id"])  # der zuerst angelegte Admin
        if not admins:
            raise ApiFehler("Es gibt keinen Admin. Bitte am PC „python ScanBook.py --admin-reset“ ausführen.")
        admin = admins[0]
        sb.passwort_setzen(conn, admin["id"], passwort)
        conn.execute("UPDATE benutzer SET gesperrt = 0 WHERE id = ?", (admin["id"],))
    fehlversuche.pop(admin["benutzername"].lower(), None)
    angemeldet(h, admin["id"])
    return {"benutzername": admin["benutzername"], "notfall_code": sb.notfall_code_neu()}


def api_passwort_aendern(h, body):
    if not sb.passwort_pruefen(str(body.get("alt") or ""), h.benutzer["passwort"]):
        raise ApiFehler("Das bisherige Passwort stimmt nicht.")
    passwort = neues_passwort(body, "neu")
    with sb.db_connection() as conn:
        sb.passwort_setzen(conn, h.benutzer["id"], passwort)
    h.cookie_setzen(sitzung_neu(h.benutzer["id"]))  # alte Sitzungen sind beim Passwortwechsel beendet
    return {"ok": True}


def nur_verwalter(h):
    if h.benutzer["rolle"] not in ("admin", "lehrkraft"):
        raise ApiFehler("Das dürfen nur Lehrkräfte und Admins.", 403)


def api_benutzer(h, _):
    nur_verwalter(h)
    with sb.db_connection() as conn:
        liste = sb.benutzer_laden(conn)
    return {"benutzer": [benutzer_daten(b, h.benutzer) for b in liste], "stichtag": sb.naechster_stichtag().isoformat()}


def api_benutzer_anlegen(h, body):
    nur_verwalter(h)
    rolle = text(body, "rolle")
    if not darf_verwalten(h.benutzer, {"rolle": rolle}):
        raise ApiFehler("Lehrkräfte können nur Zugänge für Bücherei-Kräfte anlegen.", 403)
    try:
        with sb.db_connection() as conn:
            sb.benutzer_anlegen(conn, text(body, "benutzername"), text(body, "name"), rolle,
                                neues_passwort(body), passwort_aendern=True)
    except ValueError as e:
        raise ApiFehler(str(e))
    return api_benutzer(h, None)


def api_benutzer_aendern(h, body):
    nur_verwalter(h)
    aktion = text(body, "aktion")
    with sb.db_connection() as conn:
        treffer = sb.benutzer_laden(conn, "id = ?", (body.get("id"),))
        if not treffer:
            raise ApiFehler("Diesen Zugang gibt es nicht mehr.", 404)
        ziel = treffer[0]
        if not darf_verwalten(h.benutzer, ziel):
            raise ApiFehler("Lehrkräfte können nur Zugänge von Bücherei-Kräften ändern.", 403)
        if aktion in ("sperren", "loeschen"):
            if ziel["id"] == h.benutzer["id"]:
                raise ApiFehler("Den eigenen Zugang kannst du nicht sperren oder löschen.")
            if ziel["rolle"] == "admin" and not sb.aktive_admins(conn, ausser=ziel["id"]):
                raise ApiFehler("Es muss immer mindestens einen Admin geben.")
        if aktion == "sperren":
            conn.execute("UPDATE benutzer SET gesperrt = 1, bestaetigt = 1 WHERE id = ?", (ziel["id"],))
            conn.execute("DELETE FROM sitzungen WHERE benutzer_id = ?", (ziel["id"],))
        elif aktion == "entsperren":
            conn.execute("UPDATE benutzer SET gesperrt = 0 WHERE id = ?", (ziel["id"],))
        elif aktion == "bestaetigen":
            conn.execute("UPDATE benutzer SET bestaetigt = 1 WHERE id = ?", (ziel["id"],))
        elif aktion == "verlaengern":
            if ziel["rolle"] != "buecherei":
                raise ApiFehler("Nur Bücherei-Zugänge haben ein Ablaufdatum.")
            bisher = date.fromisoformat(ziel["gueltig_bis"]) if ziel["gueltig_bis"] else sb.heute()
            ab = max(bisher + timedelta(days=1), sb.heute())
            conn.execute("UPDATE benutzer SET gueltig_bis = ? WHERE id = ?", (sb.naechster_stichtag(ab).isoformat(), ziel["id"]))
        elif aktion == "passwort":
            try:
                sb.passwort_setzen(conn, ziel["id"], neues_passwort(body), muss_aendern=True)
            except ValueError as e:
                raise ApiFehler(str(e))
            conn.execute("UPDATE benutzer SET gesperrt = 0 WHERE id = ?", (ziel["id"],))
            fehlversuche.pop(ziel["benutzername"].lower(), None)
        elif aktion == "loeschen":
            conn.execute("DELETE FROM sitzungen WHERE benutzer_id = ?", (ziel["id"],))
            conn.execute("DELETE FROM benutzer WHERE id = ?", (ziel["id"],))
        else:
            raise ApiFehler("Unbekannte Aktion.")
    return api_benutzer(h, None)


def api_notfall_neu(h, _):
    return {"notfall_code": sb.notfall_code_neu()}


# --- BARCODES (Code 128, ohne Zusatzpakete) ---
# Breiten von Strich/Lücke/Strich/Lücke/Strich/Lücke für die Werte 0–106 (104 = Start B, 106 = Stopp)
CODE128 = (
    "212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 "
    "221312 231212 112232 122132 122231 113222 123122 123221 223211 221132 "
    "221231 213212 223112 312131 311222 321122 321221 312212 322112 322211 "
    "212123 212321 232121 111323 131123 131321 112313 132113 132311 211313 "
    "231113 231311 112133 112331 132131 113123 113321 133121 313121 211331 "
    "231131 213113 213311 213131 311123 311321 331121 312113 312311 332111 "
    "314111 221411 431111 111224 111422 121124 121421 141122 141221 112214 "
    "112412 122114 122411 142112 142211 241211 221114 413111 241112 134111 "
    "111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 "
    "214121 412121 111143 111341 131141 114113 114311 411113 411311 113141 "
    "114131 311141 411131 211412 211214 211232 2331112"
).split()


def code128_module(text):
    """Strich- und Lückenbreiten (in Modulen) für Code 128 B, mit Prüfzeichen."""
    werte = [104] + [ord(z) - 32 for z in text]
    pruefsumme = sum(w * max(i, 1) for i, w in enumerate(werte)) % 103
    return "".join(CODE128[w] for w in werte + [pruefsumme, 106])


def barcode_svg(text, hoehe=40):
    """Barcode als SVG, das sich im Browser in jeder Größe scharf drucken lässt."""
    ruhezone = 10
    x, striche = ruhezone, []
    for i, breite in enumerate(code128_module(text)):
        if i % 2 == 0:
            striche.append(f'<rect x="{x}" width="{breite}" height="{hoehe}"/>')
        x += int(breite)
    return (f'<svg class="barcode" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {x + ruhezone} {hoehe}" '
            f'preserveAspectRatio="none" shape-rendering="crispEdges">{"".join(striche)}</svg>')


# --- SCHÜLER ---
def schueler_daten(row):
    sid, ausweis, vorname, nachname, klasse, aktiv, ueberfaellig, email = row
    return {"id": sid, "ausweis": ausweis, "vorname": vorname, "nachname": nachname, "klasse": klasse or "", "email": email or "",
            "name": sb.schueler_name(vorname, nachname), "aktiv": aktiv, "ueberfaellig": ueberfaellig}


# Aktive Ausleihen einmal pro Schüler zusammenzählen (statt zwei Unterabfragen je Schüler)
SCHUELER_SQL = '''
    SELECT s.id, s.ausweis, s.vorname, s.nachname, s.klasse, COALESCE(z.aktiv, 0), COALESCE(z.ueber, 0), s.email
    FROM schueler s LEFT JOIN (
        SELECT schueler_id, COUNT(*) AS aktiv, SUM(rueckgabe_bis < ?) AS ueber
        FROM ausleihen WHERE status = 'aktiv' AND schueler_id IS NOT NULL GROUP BY schueler_id
    ) z ON z.schueler_id = s.id
'''


def lade_schuelerliste(klasse=None, suche="", ids=None):
    sql, werte = SCHUELER_SQL + " WHERE 1", [sb.heute().isoformat()]
    if klasse is not None:
        sql += " AND s.klasse = ?"
        werte.append(klasse)
    if suche:
        sql += " AND (s.vorname || ' ' || s.nachname LIKE ? OR s.nachname || ' ' || s.vorname LIKE ? OR s.ausweis LIKE ?)"
        werte += [f"%{suche}%"] * 3
    if ids is not None:
        sql += f" AND s.id IN ({','.join('?' * len(ids)) or 'NULL'})"
        werte += ids
    with sb.db_connection() as conn:
        rows = conn.execute(sql, werte).fetchall()
    liste = [schueler_daten(r) for r in rows]
    liste.sort(key=lambda s: (sb.klassen_sortierwert(s["klasse"]), s["nachname"].lower(), s["vorname"].lower()))
    return liste


def api_schueler(params):
    klasse = params.get("klasse")
    with sb.db_connection() as conn:
        klassen = [k for (k,) in conn.execute("SELECT DISTINCT klasse FROM schueler")]
    return {
        "schueler": lade_schuelerliste(klasse, params.get("q", "").strip()),
        "klassen": sorted(klassen, key=sb.klassen_sortierwert),
    }


def schueler_mit_ausleihen(schueler_id):
    s = sb.lade_schueler(schueler_id)
    if not s:
        raise ApiFehler("Diesen Schüler gibt es nicht (mehr).", 404)
    with sb.db_connection() as conn:
        s["ausleihen"] = [
            {"titel": t, "bis": bis, "tage": tage_bis(bis), "exemplar": ex or ""}
            for t, bis, ex in conn.execute('''
                SELECT b.titel, a.rueckgabe_bis, a.exemplar FROM ausleihen a JOIN buecher b ON a.isbn = b.isbn
                WHERE a.schueler_id = ? AND a.status = 'aktiv' ORDER BY a.rueckgabe_bis
            ''', (schueler_id,))
        ]
    return s


def api_code(params):
    """Was steckt hinter einem gescannten Code? Schülerausweis, Mediencode oder ISBN."""
    eingabe = text(params, "c")
    treffer = sb.code_aufloesen(eingabe)
    if not treffer:
        raise ApiFehler(f"Der Code „{eingabe}“ ist weder ein Schülerausweis noch ein Mediencode oder eine gültige ISBN.", 404)
    typ, schluessel, code = treffer
    if typ == "schueler":
        return {"typ": "schueler", "schueler": schueler_mit_ausleihen(schluessel)}
    buch = buch_oder_fehler(schluessel)
    besitzer = ""
    if code:
        with sb.db_connection() as conn:
            row = conn.execute("SELECT ausleiher FROM ausleihen WHERE exemplar = ? AND status = 'aktiv'", (code,)).fetchone()
        besitzer = row[0] if row else ""
    return {"typ": "buch", "buch": buch, "exemplar": code or "", "ausgeliehen_an": besitzer}


def api_schueler_save(body):
    try:
        sid = sb.schueler_speichern(body.get("id") or None, text(body, "vorname"), text(body, "nachname"),
                                    text(body, "klasse"), text(body, "ausweis"),
                                    text(body, "email") if "email" in body else None)
    except ValueError as e:
        raise ApiFehler(str(e))
    return sb.lade_schueler(sid)


def api_schueler_delete(body):
    try:
        sb.schueler_loeschen(body.get("id"))
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"ok": True}


def api_schueler_import(body):
    return sb.schueler_importieren(body.get("text"))


# --- ERINNERUNGEN PER E-MAIL ---
def mit_valueerror(funktion, *args):
    try:
        return funktion(*args)
    except ValueError as e:
        raise ApiFehler(str(e))


def api_mail_settings(_):
    return {
        "felder": [{"key": k, "label": l, "hinweis": h, "wert": sb.mail_einstellung(k)} for k, l, h in sb.MAIL_EINSTELLUNGEN],
        "sicherheit": sb.SMTP_SICHERHEIT,
        **sb.mail_passwort_status(),
    }


def api_mail_settings_save(body):
    mit_valueerror(sb.mail_einstellungen_speichern, body.get("werte") or {})
    return api_mail_settings(None)


def passwort_uebernehmen(body):
    """Ein mitgeschicktes Passwort gilt ab jetzt bis zum Beenden von ScanBook (gespeichert wird es nur über
    „Passwort speichern“ in den Einstellungen)."""
    if text(body, "passwort"):
        sb.mail_passwort["wert"] = str(body["passwort"])


def api_mail_passwort_vergessen(_):
    sb.mail_passwort_loeschen()
    return sb.mail_passwort_status()


def api_mail_passwort_speichern(body):
    passwort = str(body.get("passwort") or "")
    mit_valueerror(sb.mail_passwort_speichern, passwort)
    return sb.mail_passwort_status()


def api_mail_test(body):
    passwort_uebernehmen(body)
    return {"an": mit_valueerror(sb.test_mail_senden), **sb.mail_passwort_status()}


def api_mail_vorschlaege(_):
    return {"muster": sb.mail_einstellung("mail_muster"), "vorschlaege": sb.mail_vorschlaege()}


def api_mail_adressen(body):
    eintraege = body.get("eintraege")
    if not isinstance(eintraege, list):
        raise ApiFehler("Ungültige Anfrage.")
    return {"anzahl": mit_valueerror(sb.mail_adressen_uebernehmen, [e for e in eintraege if isinstance(e, dict)])}


def api_mail_erinnerungen(_):
    return {
        "personen": sb.mail_erinnerungen(),
        "vorlagen": sb.mail_vorlagen(),
        "passwort_gesetzt": sb.mail_passwort_laden(),
        "eingerichtet": all(sb.mail_einstellung(k) for k in ("smtp_server", "smtp_benutzer", "mail_absender")),
        "sperre_tage": sb.MAIL_SPERRE_TAGE,
    }


def api_mail_senden(body):
    if not funktionen()["mail"]:
        raise ApiFehler("E-Mail-Erinnerungen sind ausgeschaltet (Verwaltung → Funktionen).")
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        raise ApiFehler("Ungültige Anfrage.")
    passwort_uebernehmen(body)
    ergebnis = mit_valueerror(sb.mail_erinnerungen_senden, ids, text(body, "vorlage"))
    ergebnis["passwort_gesetzt"] = bool(sb.mail_passwort["wert"])
    return ergebnis


# --- MEDIENCODES ---
def api_exemplar_neu(body):
    isbn = isbn_pruefen(body.get("isbn"))
    try:
        code, aufgestockt = sb.exemplar_anlegen(isbn, text(body, "code"))
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"code": code, "aufgestockt": aufgestockt, "buch": buch_oder_fehler(isbn)}


def api_codes_erzeugen(body):
    isbn = isbn_pruefen(body.get("isbn")) if body.get("isbn") else None
    return {"codes": sb.fehlende_codes_erzeugen(isbn)}


def api_exemplar_loeschen(body):
    try:
        sb.exemplar_loeschen(text(body, "code"))
    except ValueError as e:
        raise ApiFehler(str(e))
    return {"ok": True}


def api_exemplar_entfernen(body):
    isbn = isbn_pruefen(body.get("isbn"))
    try:
        sb.exemplar_entfernen(isbn, text(body, "code") or None)
    except ValueError as e:
        raise ApiFehler(str(e))
    return buch_oder_fehler(isbn)


def api_etiketten_gedruckt(body):
    codes = [str(c) for c in body.get("codes") or []]
    with sb.db_connection() as conn:
        conn.executemany("UPDATE exemplare SET gedruckt = 1 WHERE code = ?", [(c,) for c in codes])
    return {"ok": True}


def api_codes_status(_):
    with sb.db_connection() as conn:
        mit_code, ungedruckt = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(eigener = 0 AND gedruckt = 0), 0) FROM exemplare").fetchone()
    return {"mit_code": mit_code, "ohne_code": sb.exemplare_ohne_code(), "ungedruckt": ungedruckt}


# --- DRUCKSEITEN (Ausweise und Etiketten, gedruckt über den Browser) ---
DRUCK_CSS = """
* { box-sizing: border-box; }
body { margin: 0; font: 13px/1.3 -apple-system, BlinkMacSystemFont, "Helvetica Neue", "Segoe UI", Roboto, Arial, sans-serif; color: #000; background: #f2f2f7; }
.leiste { position: sticky; top: 0; display: flex; gap: 12px; align-items: center; flex-wrap: wrap; padding: 12px 20px; background: rgba(255,255,255,.92); border-bottom: .5px solid rgba(60,60,67,.2); }
.leiste .grow { flex: 1; min-width: 200px; color: rgba(60,60,67,.7); }
.leiste button { font: inherit; font-weight: 600; border: 0; border-radius: 10px; padding: 8px 16px; background: #2d6a4f; color: #fff; cursor: pointer; }
.leiste button.zweit { background: rgba(118,118,128,.12); color: #2d6a4f; }
.leiste a.knopf { font-weight: 600; border-radius: 10px; padding: 8px 16px; background: rgba(118,118,128,.12); color: #2d6a4f; text-decoration: none; }
.blatt { width: 210mm; height: 297mm; margin: 16px auto; background: #fff; display: grid; align-content: start; overflow: hidden; box-shadow: 0 2px 12px rgba(0,0,0,.1); break-after: page; }
.barcode { display: block; width: 100%; fill: #000; }
.leer { padding: 40px; text-align: center; color: rgba(60,60,67,.7); }
/* Schülerausweise im Scheckkartenformat, 10 pro A4-Seite */
.ausweise { grid-template-columns: repeat(2, 85.6mm); grid-auto-rows: 54mm; gap: 3mm 8mm; padding: 7mm 15.4mm; }
.ausweis { border: .3mm dashed #bbb; border-radius: 3.2mm; padding: 4mm 5mm 3mm; display: flex; flex-direction: column; overflow: hidden; break-inside: avoid; }
.ausweis .kopf { display: flex; justify-content: space-between; gap: 4mm; font-size: 8pt; color: #555; border-bottom: .3mm solid #2d6a4f; padding-bottom: 1.5mm; }
.ausweis .kopf b { color: #2d6a4f; }
.ausweis .name { font-size: 14pt; font-weight: 700; margin-top: 2.5mm; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ausweis .klasse { font-size: 10pt; color: #333; }
.ausweis .barcode { height: 12mm; margin-top: auto; }
.ausweis .nummer { text-align: center; font: 9pt ui-monospace, Menlo, Consolas, monospace; letter-spacing: .1em; margin-top: .8mm; }
/* Buchetiketten 70 × 37 mm, 24 pro A4-Seite (3 × 8) */
.etiketten { grid-template-columns: repeat(3, 70mm); grid-auto-rows: 37mm; }
.etikett { padding: 3mm 5mm 2mm; display: flex; flex-direction: column; overflow: hidden; break-inside: avoid; outline: .2mm dashed #ddd; outline-offset: -.1mm; }
.etikett .bib { font-size: 7pt; color: #555; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.etikett .titel { font-size: 8.5pt; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.etikett .barcode { height: 13mm; margin-top: auto; }
.etikett .nummer { text-align: center; font: 9pt ui-monospace, Menlo, Consolas, monospace; letter-spacing: .1em; }
/* Regalliste: fließender Text über mehrere Seiten, jedes Regal auf eigener Seite */
.blatt.liste { height: auto; min-height: 297mm; padding: 14mm 14mm 12mm; display: block; page: liste; }
.liste h1 { font-size: 16pt; margin: 0; }
.liste .unter { color: #555; margin: 1mm 0 4mm; }
.liste table { width: 100%; border-collapse: collapse; }
.liste th { text-align: left; font-size: 8pt; text-transform: uppercase; letter-spacing: .04em; color: #555; border-bottom: .4mm solid #000; padding: 1.5mm 2mm; }
.liste td { border-bottom: .2mm solid #ddd; padding: 1.2mm 2mm; vertical-align: top; }
.liste tr { break-inside: avoid; }
.liste tr.fach td { background: #e8f3ec; font-weight: 700; border-bottom: .3mm solid #2d6a4f; padding-top: 2.5mm; }
.liste tr.fach .sub { font-weight: 400; color: #555; margin-left: 2mm; }
.liste .haken { width: 6mm; color: #999; }
.liste .anz { width: 8mm; text-align: right; }
.liste .hinweis { color: #8a5a00; font-size: 9pt; }
.liste .leer td { color: #999; font-style: italic; }
@page liste { size: A4; margin: 12mm 14mm; }
/* Mahnbriefe: ein Brief pro A4-Seite, Aussehen kommt aus der Vorlage */
.blatt.briefe { display: block; }
.brief { padding: 20mm 20mm 20mm 25mm; font-size: 11pt; line-height: 1.5; }
.leiste select { font: inherit; border: .5px solid rgba(60,60,67,.3); border-radius: 8px; padding: 6px 8px; background: #fff; }
.leiste a { text-decoration: none; }
@page { size: A4; margin: 0; }
@media print {
  body { background: #fff; }
  .leiste { display: none; }
  .blatt { margin: 0; box-shadow: none; }
  .blatt.liste { width: auto; min-height: 0; padding: 0; }
  .ausweis, .etikett { outline: none; }
}
"""


def druckseite(titel, hinweis, felder, pro_seite, klasse, skript="", knopf=None, steuerung="", kopf=""):
    if knopf is None:
        knopf = '<button onclick="window.print()">Drucken</button>' if felder else ""
    blaetter = "".join(f'<div class="blatt {klasse}">{"".join(felder[i:i + pro_seite])}</div>'
                       for i in range(0, len(felder), pro_seite))
    return f"""<!doctype html><html lang="de"><head><meta charset="utf-8"><title>{html.escape(titel)}</title>
<style>{DRUCK_CSS}</style>{kopf}</head><body>
<div class="leiste"><span class="grow"><b>{html.escape(titel)}</b> · {html.escape(hinweis)}</span>{steuerung}{knopf}
<button class="zweit" onclick="window.close()">Schließen</button></div>
{blaetter or '<p class="leer">Nichts zu drucken.</p>'}
<script>{skript}</script></body></html>"""


def druck_ausweise(params):
    ids = [int(i) for i in params.get("ids", "").split(",") if i.isdigit()] if params.get("ids") else None
    liste = lade_schuelerliste(params.get("klasse"), ids=ids)
    bib = sb.get_einstellung("bib_name", "Schulbibliothek")
    schule = sb.get_einstellung("schulname")
    karten = [f"""<div class="ausweis">
  <div class="kopf"><b>{html.escape(bib)}</b><span>{html.escape(schule)}</span></div>
  <div class="name">{html.escape(s["name"])}</div>
  <div class="klasse">{f"Klasse {html.escape(s['klasse'])}" if s["klasse"] else "Leseausweis"}</div>
  {barcode_svg(s["ausweis"])}
  <div class="nummer">{html.escape(s["ausweis"])}</div>
</div>""" for s in liste]
    titel = f"Ausweise Klasse {params['klasse']}" if params.get("klasse") else "Schülerausweise"
    return druckseite(titel, f"{len(liste)} Ausweis(e), 10 pro Seite. Beim Drucken „Tatsächliche Größe“ bzw. 100 % wählen.",
                      karten, 10, "ausweise")


def druck_etiketten(params):
    sql = '''
        SELECT e.code, b.titel FROM exemplare e JOIN buecher b ON b.isbn = e.isbn
    '''
    if params.get("isbn"):
        sql, werte = sql + " WHERE e.isbn = ? AND e.eigener = 0", (isbn_pruefen(params["isbn"]),)
    elif params.get("codes"):
        codes = params["codes"].split(",")
        sql, werte = sql + f" WHERE e.code IN ({','.join('?' * len(codes))})", codes
    else:  # alle selbst erzeugten Codes, die noch nicht gedruckt wurden
        sql, werte = sql + " WHERE e.eigener = 0 AND e.gedruckt = 0", ()
    with sb.db_connection() as conn:
        rows = conn.execute(sql + " ORDER BY b.autor_nachname, b.titel, e.code", werte).fetchall()
    bib = sb.get_einstellung("bib_name", "Schulbibliothek")
    # Leere Felder am Anfang, damit ein angebrochener Etikettenbogen weiter benutzt werden kann
    leer = min(positive_zahl(params.get("frei"), 0), 23)
    etiketten = ['<div class="etikett"></div>'] * leer + [f"""<div class="etikett">
  <div class="bib">{html.escape(bib)}</div><div class="titel">{html.escape(titel)}</div>
  {barcode_svg(code)}<div class="nummer">{html.escape(code)}</div>
</div>""" for code, titel in rows]
    codes = json.dumps([c for c, _ in rows])
    # Nach dem Drucken als gedruckt merken, damit sie beim nächsten Mal nicht wieder erscheinen
    skript = f"""window.addEventListener("afterprint", () => fetch("/api/etiketten_gedruckt", {{
  method: "POST", headers: {{"Content-Type": "application/json", "X-ScanBook": "1"}}, body: JSON.stringify({{codes: {codes}}})
}}));"""
    return druckseite("Buchetiketten", f"{len(rows)} Etikett(en) im Format 70 × 37 mm, 24 pro Seite (z. B. Zweckform 3474). "
                      "Beim Drucken 100 % wählen.", etiketten if rows else [], 24, "etiketten", skript)


def druck_regale(params):
    plan = sb.regal_plan()
    regale = plan["regale"]
    if params.get("regal"):
        regale = [r for r in regale if str(r["id"]) == params["regal"]]
        if not regale:
            raise ApiFehler("Dieses Regal gibt es nicht (mehr).", 404)
    bib = sb.get_einstellung("bib_name", "Schulbibliothek")
    datum = date.today().strftime("%d.%m.%Y")
    farben = {k["name"].lower(): k["farbe"] for k in sb.kategorien()}

    def mit_farbe(genres):
        """Genres als Text, Regal-Kategorien mit ihrem Farbpunkt davor."""
        return ", ".join(
            (f'<span style="display:inline-block;width:.7em;height:.7em;border-radius:50%;margin-right:3px;'
             f'background:{farben[g.lower()]};print-color-adjust:exact;-webkit-print-color-adjust:exact"></span>'
             if g.lower() in farben else "") + html.escape(g) for g in genres)

    def zeile(b):
        mit_serie = b["serie"] and b["band"] and b["serie"].lower() not in b["titel"].lower()
        folge = sb.serie_text(b["serie"], b["band"], b["staffel"]) if b["staffel"] else f'{b["serie"]} {b["band"]}'
        titel = (f'{folge}: ' if mit_serie else "") + b["titel"]
        hinweis = ("noch einräumen" if not b["ist"] else
                   f'steht noch in {sb.standort_text(plan["regale"], b["ist"])}' if b["ist"] != b["soll"] else "")
        return (f'<tr><td class="haken">☐</td><td>{html.escape(titel)}'
                f'{f"""<div class="hinweis">{html.escape(hinweis)}</div>""" if hinweis else ""}</td>'
                f'<td>{html.escape(b["autor"])}</td><td>{mit_farbe(b["genres"])}</td>'
                f'<td class="anz">{b["anzahl"]}</td></tr>')

    seiten, gesamt = [], 0
    for r in regale:
        zeilen = []
        for nr, fach in enumerate(r["inhalt"], 1):
            n = sum(b["anzahl"] for b in fach)
            gesamt += n
            genres = r["fach_genres"][nr - 1] or r["genres"]
            zeilen.append(f'<tr class="fach"><td colspan="5">Fach {nr}<span class="sub">{n}/{r["fach_kap"][nr - 1]} Bücher'
                          f'{" · " + mit_farbe(genres) if genres else ""}</span></td></tr>')
            zeilen += [zeile(b) for b in fach] or ['<tr class="leer"><td></td><td colspan="4">leer</td></tr>']
        seiten.append(f"""<h1>{html.escape(r["name"])}</h1>
<div class="unter">{html.escape(bib)} · {r["faecher"]} Fächer · Stand {datum}</div>
<table><thead><tr><th class="haken"></th><th>Titel</th><th>Autor</th><th>Genre</th><th class="anz">Anz.</th></tr></thead>
<tbody>{"".join(zeilen)}</tbody></table>""")
    if not params.get("regal") and plan["ohne_platz"]:
        zeilen = [zeile(b) for b, _ in plan["ohne_platz"]]
        seiten.append(f"""<h1>Ohne Platz</h1>
<div class="unter">Diese Bücher passen in kein Regal · Stand {datum}</div>
<table><thead><tr><th class="haken"></th><th>Titel</th><th>Autor</th><th>Genre</th><th class="anz">Anz.</th></tr></thead>
<tbody>{"".join(zeilen)}</tbody></table>""")
    titel = f'Regal {regale[0]["name"]}' if params.get("regal") else "Regalliste"
    return druckseite(titel, f"{len(regale)} Regal(e), {gesamt} Bücher. Jedes Regal beginnt auf einer neuen Seite.",
                      seiten, 1, "liste")


def druck_umstellen(params):
    """Liste zum Abarbeiten: welches Buch von wo nach wo muss – sortiert nach dem alten Platz (zum Herausnehmen)
    oder nach dem neuen Platz (zum Einräumen)."""
    plan = sb.regal_plan()
    regale = plan["regale"]
    nach_ziel = params.get("sortierung") == "nach"
    mit_neuen = params.get("neu") == "1"
    reihenfolge = {r["id"]: i for i, r in enumerate(regale)}
    position = {}
    for r in regale:
        for f, inhalt in enumerate(r["inhalt"], 1):
            for i, b in enumerate(inhalt):
                position[b["isbn"]] = i
    bib = sb.get_einstellung("bib_name", "Schulbibliothek")
    datum = date.today().strftime("%d.%m.%Y")

    def platz_schluessel(platz):
        return (reihenfolge.get(platz[0], 999), platz[1]) if platz else (-1, 0)

    # Bücher ohne bisherigen Platz nur auf Wunsch – außer sie haben aus einer importierten Regalliste einen neuen Platz
    buecher = sb.umstellungen(plan) + [b for b in sb.noch_einzuraeumen(plan) if mit_neuen or b.get("ziel")]
    gruppe = (lambda b: b["soll"]) if nach_ziel else (lambda b: b["ist"])
    buecher.sort(key=lambda b: (platz_schluessel(gruppe(b)), platz_schluessel(b["soll"] if not nach_ziel else b["ist"]),
                                position.get(b["isbn"], 0), sb.natuerlich(b["titel"])))

    def titel_von(b):
        mit_serie = b["serie"] and b["band"] and b["serie"].lower() not in b["titel"].lower()
        folge = sb.serie_text(b["serie"], b["band"], b["staffel"]) if b["staffel"] else f'{b["serie"]} {b["band"]}'
        return (f'{folge}: ' if mit_serie else "") + b["titel"]

    zeilen, letzte = [], object()
    for b in buecher:
        platz = gruppe(b)
        if platz != letzte:
            letzte = platz
            ueber = sb.standort_text(regale, platz) or "Noch nicht eingeräumt"
            zeilen.append(f'<tr class="fach"><td colspan="4">{"Nach: " if nach_ziel else "Aus: "}{html.escape(ueber)}</td></tr>')
        anderer = sb.standort_text(regale, b["ist"] if nach_ziel else b["soll"]) or "noch nicht eingeräumt"
        zeilen.append(f'<tr><td class="haken">☐</td><td>{html.escape(titel_von(b))}</td><td>{html.escape(b["autor"])}</td>'
                      f'<td><b>{"" if nach_ziel else "→ "}{html.escape(anderer)}</b></td></tr>')
    spalte = "Kommt aus" if nach_ziel else "Kommt nach"
    seite = f"""<h1>Bücher umstellen</h1>
<div class="unter">{html.escape(bib)} · {len(buecher)} {"Buch" if len(buecher) == 1 else "Bücher"} · Stand {datum} ·
{"sortiert nach dem neuen Platz (zum Einräumen)" if nach_ziel else "sortiert nach dem alten Platz (zum Herausnehmen)"}</div>
<table><thead><tr><th class="haken"></th><th>Titel</th><th>Autor</th><th>{spalte}</th></tr></thead>
<tbody>{"".join(zeilen)}</tbody></table>
<p class="unter" style="margin-top:12px">Wenn alles steht, tippe in ScanBook unter Regale bei „Zu tun“ auf „Erledigt“.</p>"""

    def link(text, **neu):
        werte = {"sortierung": params.get("sortierung", "von"), "neu": params.get("neu", "0"), **neu}
        return f'<a class="zweit knopf" href="?{urlencode(werte)}">{html.escape(text)}</a>'
    steuerung = (link("Nach neuem Platz sortieren", sortierung="nach") if not nach_ziel else link("Nach altem Platz sortieren", sortierung="von"))
    steuerung += link("Ohne neue Bücher", neu="0") if mit_neuen else link("Neue Bücher (noch einräumen) dazu", neu="1")
    return druckseite("Umstell-Liste", f"{len(buecher)} Bücher zum Umstellen.", [seite] if buecher else [], 1, "liste",
                      steuerung=steuerung)


def mahn_auswahl(params):
    """Gewählte Vorlage, Personen und Klassen für die Mahnbriefe."""
    try:
        name, pfad = sb.mahn_vorlage_pfad(params.get("vorlage", ""))
    except OSError as e:
        raise ApiFehler(f"Der Vorlagen-Ordner lässt sich nicht öffnen: {e}", 500)
    schueler = int(params["schueler"]) if params.get("schueler", "").isdigit() else None
    alle = sb.mahn_personen(schueler_id=schueler)
    klassen = sorted({p["klasse"] for p in alle if p["klasse"]}, key=sb.klassen_sortierwert)
    personen = [p for p in alle if not params.get("klasse") or p["klasse"] == params["klasse"]]
    return name, pfad, personen, klassen


def druck_mahnbriefe(params):
    name, pfad, personen, klassen = mahn_auswahl(params)

    def auswahl(feld, werte, gewaehlt, leer=None):
        optionen = ([f'<option value="">{html.escape(leer)}</option>'] if leer else []) + [
            f'<option{" selected" if w == gewaehlt else ""}>{html.escape(w)}</option>' for w in werte]
        return f'<select name="{feld}" onchange="this.form.submit()">{"".join(optionen)}</select>'
    versteckt = (f'<input type="hidden" name="schueler" value="{html.escape(params["schueler"])}">'
                 if params.get("schueler") else "")
    steuerung = (f'<form method="get" style="display:contents">{versteckt}'
                 f'{auswahl("vorlage", sb.mahn_vorlagen(), name)}'
                 f'{auswahl("klasse", klassen, params.get("klasse", ""), "Alle Klassen") if klassen else ""}</form>')
    ordner = f"Vorlagen liegen im Ordner {sb.VORLAGEN_DIR}"

    if name.lower().endswith(".docx"):
        abfrage = urlencode({"vorlage": name, **{k: params[k] for k in ("klasse", "schueler") if params.get(k)}})
        knopf = (f'<a href="/export/mahnbriefe.docx?{html.escape(abfrage)}"><button type="button">Word-Datei herunterladen</button></a>'
                 if personen else "")
        zeilen = "".join(f'<tr><td>{html.escape(p["name"])}</td><td>{html.escape(p["klasse"])}</td>'
                         f'<td>{"<br>".join(html.escape(sb.mahn_buchzeile(b)) for b in p["buecher"])}</td></tr>'
                         for p in personen)
        seite = (f'<h1>Mahnbriefe mit „{html.escape(name)}“</h1><div class="unter">Die Word-Datei enthält einen Brief pro Seite '
                 f'für diese {len(personen)} Person(en). Öffne sie nach dem Herunterladen in Word und drucke sie dort.</div>'
                 f'<table><thead><tr><th>Name</th><th>Klasse</th><th>Überfällige Bücher</th></tr></thead>'
                 f'<tbody>{zeilen}</tbody></table>')
        return druckseite("Mahnbriefe", f"{len(personen)} Brief(e). {ordner}", [seite] if personen else [], 1, "liste",
                          knopf=knopf, steuerung=steuerung)

    try:
        with open(pfad, encoding="utf-8-sig") as f:
            stile, briefe = sb.mahnbriefe_html(f.read(), personen)
    except (OSError, UnicodeDecodeError) as e:
        raise ApiFehler(f"Die Vorlage „{name}“ lässt sich nicht lesen: {e}", 500)
    return druckseite("Mahnbriefe", f"{len(briefe)} Brief(e), einer pro Seite. {ordner}",
                      [f'<div class="brief">{b}</div>' for b in briefe], 1, "briefe", steuerung=steuerung, kopf=stile)


def mahnbriefe_docx(params):
    name, pfad, personen, _ = mahn_auswahl(params)
    if not name.lower().endswith(".docx"):
        raise ApiFehler("Bitte eine Word-Vorlage (.docx) wählen.")
    if not personen:
        raise ApiFehler("Keine überfälligen Bücher, es gibt nichts zu mahnen.", 404)
    try:
        return sb.mahnbriefe_docx(pfad, personen)
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        raise ApiFehler(f"Die Word-Vorlage „{name}“ lässt sich nicht verarbeiten: {e}", 500)


DRUCK_ROUTEN = {"ausweise": druck_ausweise, "etiketten": druck_etiketten, "regale": druck_regale, "umstellen": druck_umstellen,
                "mahnbriefe": druck_mahnbriefe}


GET_ROUTEN = {
    "info": api_info,
    "books": api_books,
    "backups": api_backups,
    "book": api_book,
    "refresh_status": api_refresh_status,
    "loans": api_loans,
    "borrowers": api_borrowers,
    "borrower": api_borrower,
    "stats": api_stats,
    "settings": api_settings,
    "regale": api_regale,
    "umstell_text": api_umstell_text,
    "kategorie_zuordnung": api_kategorie_zuordnung,
    "update_check": api_update_check,
    "schueler": api_schueler,
    "code": api_code,
    "codes_status": api_codes_status,
    "mail_settings": api_mail_settings,
    "mail_vorschlaege": api_mail_vorschlaege,
    "mail_erinnerungen": api_mail_erinnerungen,
}

POST_ROUTEN = {
    "scan": api_scan,
    "book_create": api_book_create,
    "book_update": api_book_update,
    "book_cover": api_book_cover,
    "funktionen": api_funktionen_save,
    "book_remove_copy": api_book_remove_copy,
    "book_delete": api_book_delete,
    "book_refresh": api_book_refresh,
    "refresh_all": api_refresh_all,
    "checkout": api_checkout,
    "return": api_return,
    "extend": api_extend,
    "rueckgabedatum": api_rueckgabedatum,
    "settings": api_settings_save,
    "backup": api_backup,
    "backup_ordner": api_backup_ordner,
    "regal_save": api_regal_save,
    "regal_delete": api_regal_delete,
    "kategorien": api_kategorien_save,
    "kategorien_zuordnen": api_kategorien_zuordnen,
    "regal_move": api_regal_move,
    "regale_uebernehmen": api_regale_uebernehmen,
    "buecher_eingeraeumt": api_buecher_eingeraeumt,
    "einraeumen_bestaetigen": api_einraeumen_bestaetigen,
    "buecher_festlegen": api_buecher_festlegen,
    "buecher_freigeben": api_buecher_freigeben,
    "buecher_hier_festlegen": api_buecher_hier_festlegen,
    "buecher_kategorie": api_buecher_kategorie,
    "fach_scan": api_fach_scan,
    "regalliste_import": api_regalliste_import,
    "update_install": api_update_install,
    "logo": api_logo_save,
    "gast": api_gast_save,
    "schueler_save": api_schueler_save,
    "schueler_delete": api_schueler_delete,
    "schueler_import": api_schueler_import,
    "exemplar_neu": api_exemplar_neu,
    "exemplar_loeschen": api_exemplar_loeschen,
    "exemplar_entfernen": api_exemplar_entfernen,
    "codes_erzeugen": api_codes_erzeugen,
    "etiketten_gedruckt": api_etiketten_gedruckt,
    "mail_settings": api_mail_settings_save,
    "mail_test": api_mail_test,
    "mail_passwort_vergessen": api_mail_passwort_vergessen,
    "mail_passwort_speichern": api_mail_passwort_speichern,
    "mail_adressen": api_mail_adressen,
    "mail_senden": api_mail_senden,
}

EXPORT_TYPEN = ("katalog", "ausleihen", "mahnliste", "regalliste")

# Diese Aufrufe bekommen den Handler (angemeldeter Benutzer, Cookie, Adresse) mit
KONTO_GET = {"anmeldung": api_anmeldung, "benutzer": api_benutzer}
KONTO_POST = {
    "login": api_login,
    "logout": api_logout,
    "einrichten": api_einrichten,
    "bufdi_anlegen": api_bufdi_anlegen,
    "notfall": api_notfall,
    "passwort_aendern": api_passwort_aendern,
    "benutzer_anlegen": api_benutzer_anlegen,
    "benutzer_aendern": api_benutzer_aendern,
    "notfall_neu": api_notfall_neu,
}
OHNE_ANMELDUNG = {"anmeldung", "login", "logout", "einrichten", "bufdi_anlegen", "notfall"}
VOR_PASSWORTWECHSEL = OHNE_ANMELDUNG | {"passwort_aendern"}  # mehr geht erst nach eigenem Passwort
NUR_ADMIN_POST = {"funktionen", "rueckgabedatum", "settings", "backup_ordner", "notfall_neu", "logo", "gast", "mail_settings", "mail_test", "mail_adressen",
                  "mail_passwort_vergessen", "mail_passwort_speichern"}


# --- WEBSERVER ---
class Handler(BaseHTTPRequestHandler):
    server_version = "ScanBook"
    neues_cookie = None
    token = ""
    benutzer = None

    def log_message(self, *args):
        pass  # Terminal nicht mit Zugriffen vollschreiben

    def _senden(self, status, inhalt, content_type, extra_header=None):
        daten = inhalt.encode("utf-8") if isinstance(inhalt, str) else inhalt
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "no-store")
        for name, wert in (extra_header or {}).items():
            self.send_header(name, wert)
        if self.neues_cookie:
            self.send_header("Set-Cookie", self.neues_cookie)
        self.end_headers()
        self.wfile.write(daten)

    def _json(self, status, daten):
        self._senden(status, json.dumps(daten, ensure_ascii=False), "application/json; charset=utf-8")

    def _host_erlaubt(self):
        # Schutz davor, dass fremde Webseiten über den Browser auf ScanBook zugreifen
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ERLAUBTE_HOSTS:
            self._json(403, {"fehler": "Zugriff verweigert."})
            return False
        return True

    def ist_lokal(self):
        return self.client_address[0] in LOKALE_ADRESSEN

    def cookie_setzen(self, token, loeschen=False):
        alter = 0 if loeschen else SITZUNG_MINUTEN * 60 * 12  # die Sitzung selbst endet nach SITZUNG_MINUTEN ohne Klick
        self.neues_cookie = f"{SITZUNG_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={alter}"

    def _anmelden(self, name, gast=False):
        """Liest die Sitzung aus dem Cookie. False = Anfrage wurde schon mit einem Fehler beantwortet."""
        self.neues_cookie = None
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie") or "")
        except Exception:
            pass
        self.token = cookie[SITZUNG_COOKIE].value if SITZUNG_COOKIE in cookie else ""
        self.benutzer = sitzung_benutzer(self.token)
        if name in OHNE_ANMELDUNG:
            return True
        if not self.benutzer and gast and name in GAST_ROUTEN and gast_erlaubt():
            return True
        if not self.benutzer:
            self._json(401, {"fehler": "Bitte anmelden.", "anmelden": True})
            return False
        if self.benutzer["passwort_aendern"] and name not in VOR_PASSWORTWECHSEL:
            self._json(403, {"fehler": "Bitte zuerst ein eigenes Passwort festlegen.", "passwort_aendern": True})
            return False
        return True

    def _api_ausfuehren(self, funktion, argument):
        try:
            self._json(200, funktion(argument))
        except ApiFehler as e:
            self._json(e.status, {"fehler": str(e)})
        except Exception as e:
            print(f"⚠️ Fehler: {e}")
            self._json(500, {"fehler": f"Interner Fehler: {e}"})

    def _logo_senden(self):
        daten, typ = sb.get_einstellung(LOGO_DATEN), sb.get_einstellung(LOGO_TYP)
        if not daten or not typ:
            self._json(404, {"fehler": "Kein eigenes Logo."})
            return
        # sandbox: ein SVG-Logo darf keine Skripte ausführen, auch wenn man es direkt öffnet
        self._senden(200, base64.b64decode(daten), typ,
                     {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox", "X-Content-Type-Options": "nosniff"})

    def do_GET(self):
        if not self._host_erlaubt():
            return
        url = urlparse(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        name = url.path[5:] if url.path.startswith("/api/") else url.path

        if url.path == "/":
            self.neues_cookie = None
            self._senden(200, HTML, "text/html; charset=utf-8")
            return
        if url.path == "/logo":
            self.neues_cookie = None
            self._logo_senden()
            return
        if not self._anmelden(name, gast=url.path.startswith("/api/")):
            return
        if not self.benutzer and name in GAST_ROUTEN:
            self._api_ausfuehren(GAST_ROUTEN[name], params)
        elif name in KONTO_GET:
            self._api_ausfuehren(lambda p: KONTO_GET[name](self, p), params)
        elif url.path.startswith("/api/") and url.path[5:] in GET_ROUTEN:
            self._api_ausfuehren(GET_ROUTEN[url.path[5:]], params)
        elif url.path.startswith("/druck/") and url.path[7:] in DRUCK_ROUTEN:
            try:
                self._senden(200, DRUCK_ROUTEN[url.path[7:]](params), "text/html; charset=utf-8")
            except ApiFehler as e:
                self._senden(e.status, html.escape(str(e)), "text/plain; charset=utf-8")
        elif url.path == "/export/mahnbriefe.docx":
            try:
                daten = mahnbriefe_docx(params)
            except ApiFehler as e:
                self._senden(e.status, html.escape(str(e)), "text/plain; charset=utf-8")
                return
            dateiname = f"Mahnbriefe_{sb.heute():%Y%m%d}.docx"
            self._senden(200, daten, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                         {"Content-Disposition": f'attachment; filename="{dateiname}"'})
        elif url.path.startswith("/export/") and url.path[8:-4] in EXPORT_TYPEN and url.path.endswith(".csv"):
            typ = url.path[8:-4]
            kopf, zeilen = sb.export_daten(typ)
            puffer = io.StringIO()
            writer = csv.writer(puffer, delimiter=";")
            writer.writerow(kopf)
            writer.writerows(zeilen)
            dateiname = f"{typ}_{sb.heute():%Y%m%d}.csv"
            self._senden(200, "﻿" + puffer.getvalue(), "text/csv; charset=utf-8",
                         {"Content-Disposition": f'attachment; filename="{dateiname}"'})
        else:
            self._json(404, {"fehler": "Nicht gefunden."})

    def do_POST(self):
        if not self._host_erlaubt():
            return
        if self.headers.get("X-ScanBook") != "1":
            self._json(403, {"fehler": "Zugriff verweigert."})
            return
        name = urlparse(self.path).path[5:]
        if not self.path.startswith("/api/") or (name not in POST_ROUTEN and name not in KONTO_POST):
            self.neues_cookie = None
            self._json(404, {"fehler": "Nicht gefunden."})
            return
        if not self._anmelden(name):
            return
        if name in NUR_ADMIN_POST and self.benutzer["rolle"] != "admin":
            self._json(403, {"fehler": "Das darf nur ein Admin."})
            return
        try:
            laenge = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(laenge) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json(400, {"fehler": "Ungültige Anfrage."})
            return
        if name in KONTO_POST:
            self._api_ausfuehren(lambda b: KONTO_POST[name](self, b), body)
        else:
            self._api_ausfuehren(POST_ROUTEN[name], body)


server_ref = {}


def starte_server():
    # Nach einem Update wieder denselben Port nehmen, damit die offene Seite weiterläuft
    wunsch = [int(a.split("=", 1)[1]) for a in sys.argv[1:] if a.startswith("--port=") and a[7:].isdigit()]
    for port in wunsch + list(range(START_PORT, START_PORT + 20)):
        try:
            return ThreadingHTTPServer((HOST, port), Handler), port
        except OSError:
            continue
    raise SystemExit("❌ Kein freier Port gefunden.")


def main():
    sb.alte_datenbank_uebernehmen()
    sb.update_backup()
    sb.auto_backup()
    sb.init_db()
    sb.alte_ausleihen_loeschen()
    alte_sitzungen_loeschen()

    server, port = starte_server()
    server_ref["server"] = server
    threading.Thread(target=backups_im_hintergrund, daemon=True).start()
    url = f"http://localhost:{port}/"
    print(f"📚 ScanBook {sb.VERSION} – Oberfläche läuft unter: {url}")
    print("   Zum Beenden hier im Terminal Strg+C drücken.")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nProgramm beendet. Auf Wiedersehen!")
    finally:
        server.server_close()

    if neustart["angefordert"]:
        sys.argv = [sys.argv[0], "--no-browser", f"--port={port}"]
        sb.neu_starten(os.path.realpath(__file__))


# --- OBERFLÄCHE (HTML, CSS & JAVASCRIPT) ---
HTML = r"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ScanBook</title>
<script>try { const t = localStorage.getItem("sb-thema"); if (t === "hell" || t === "dunkel") document.documentElement.dataset.thema = t; } catch (e) {}</script>
<link rel="icon" id="favicon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'><rect width='512' height='512' rx='112' fill='%231f4a35'/><path d='M92 170Q172 140 250 176V386Q172 352 92 378Z' fill='%23fff'/><path d='M420 170Q340 140 262 176V386Q340 352 420 378Z' fill='%23fff'/><rect x='68' y='252' width='376' height='24' rx='12' fill='%23e0a43a'/></svg>">
<style>
/* Farben nach der 60-30-10-Regel, abgeleitet vom Logo:
   60 % neutral (helles Grau/Weiß bzw. Schwarz/Dunkelgrau), 30 % Dunkelgrün (Seitenleiste, Überschriften,
   Knöpfe, Links, Auswahl), 10 % Gold (nur Markierungen: aktiver Tab, Fortschritt, Treffer, Anmelden als Gast).
   Rot bleibt allein für Fehler/Löschen. Keine Verläufe, kein Milchglas. */
:root {
  --bg: #f2f2f7; --surface: #ffffff; --surface-2: #f2f2f7; --fill: rgba(118, 118, 128, .12); --border: rgba(60, 60, 67, .18);
  --text: #000000; --muted: rgba(60, 60, 67, .6); --accent: #2d6a4f; --accent-hover: #24573f; --accent-soft: rgba(45, 106, 79, .1);
  --akzent: #b7791f; --tinte: #1b3a2a; --knopf: #2d6a4f; --knopf-hover: #24573f;
  --danger: #d70015; --danger-soft: rgba(215, 0, 21, .1); --warn: #c77c00; --warn-soft: rgba(255, 149, 0, .14); --ok: #248a3d; --ok-soft: rgba(52, 199, 89, .14);
  --bar: #ffffff;
  /* Seitenleiste in Dunkelgrün, passend zum Logo */
  --side: #1f3d2c; --side-text: rgba(255, 255, 255, .86); --side-muted: rgba(255, 255, 255, .55);
  --side-icon: #9fd4b5; --side-hover: rgba(255, 255, 255, .08); --side-active: rgba(255, 255, 255, .15); --marke: #e0a43a;
  --shadow: none; --segment-aktiv: #ffffff;
  --radius: 12px;
  color-scheme: light;
}
/* Dunkel: folgt dem Gerät, außer in der Verwaltung ist „Hell“ oder „Dunkel“ fest gewählt */
@media (prefers-color-scheme: dark) {
  :root:not([data-thema="hell"]) {
    --bg: #000000; --surface: #1c1c1e; --surface-2: #2c2c2e; --fill: rgba(118, 118, 128, .24); --border: rgba(84, 84, 88, .6);
    --text: #ffffff; --muted: rgba(235, 235, 245, .6); --accent: #9fd4b5; --accent-hover: #bfe3cd; --accent-soft: rgba(159, 212, 181, .16);
    --akzent: #f0b54f; --tinte: #ffffff; --knopf: #3a7d5c; --knopf-hover: #47906b;
    --danger: #ff453a; --danger-soft: rgba(255, 69, 58, .2); --warn: #ff9f0a; --warn-soft: rgba(255, 159, 10, .18); --ok: #30d158; --ok-soft: rgba(48, 209, 88, .18);
    --bar: #1c1c1e; --side: #142a1f; --segment-aktiv: #636366;
    color-scheme: dark;
  }
}
:root[data-thema="dunkel"] {
  --bg: #000000; --surface: #1c1c1e; --surface-2: #2c2c2e; --fill: rgba(118, 118, 128, .24); --border: rgba(84, 84, 88, .6);
  --text: #ffffff; --muted: rgba(235, 235, 245, .6); --accent: #9fd4b5; --accent-hover: #bfe3cd; --accent-soft: rgba(159, 212, 181, .16);
  --akzent: #f0b54f; --tinte: #ffffff; --knopf: #3a7d5c; --knopf-hover: #47906b;
  --danger: #ff453a; --danger-soft: rgba(255, 69, 58, .2); --warn: #ff9f0a; --warn-soft: rgba(255, 159, 10, .18); --ok: #30d158; --ok-soft: rgba(48, 209, 88, .18);
  --bar: #1c1c1e; --side: #142a1f; --segment-aktiv: #636366;
  color-scheme: dark;
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.47 -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", "Segoe UI", Roboto, Arial, sans-serif;
  -webkit-font-smoothing: antialiased; letter-spacing: -.01em;
}
/* Seitenleiste */
header {
  position: fixed; top: 0; bottom: 0; left: 0; width: 232px; z-index: 10;
  background: var(--side);
}
.header-inner { height: 100%; display: flex; flex-direction: column; padding: 18px 10px 14px; }
.brand { display: grid; grid-template-columns: 42px 1fr; column-gap: 12px; align-items: center; padding: 2px 8px 20px; }
.brand .logo { grid-row: 1 / span 2; width: 42px; height: 42px; border-radius: 10px; }
.brand h1 { margin: 0; font-size: 19px; font-weight: 700; letter-spacing: -.02em; color: #fff; align-self: end; }
.brand .bib { color: var(--side-muted); font-size: 12px; line-height: 1.3; align-self: start; }
.brand .version { position: absolute; bottom: 16px; left: 20px; color: var(--side-muted); font-size: 12px; }
#update-hinweis { grid-column: 1 / -1; }
nav { display: flex; flex-direction: column; gap: 2px; }
nav button {
  display: flex; align-items: center; gap: 10px; width: 100%; text-align: left;
  border: 0; background: none; color: var(--side-text); font: inherit; font-size: 14px; font-weight: 500;
  padding: 7px 10px; border-radius: 8px; cursor: pointer; white-space: nowrap;
}
nav button svg { width: 19px; height: 19px; flex: none; color: var(--side-icon); }
nav button:hover { background: var(--side-hover); }
nav button.active { background: var(--side-active); color: #fff; box-shadow: inset 3px 0 0 var(--akzent); }
nav button.active svg { color: #fff; }
main { margin-left: 232px; max-width: 1060px; padding: 34px 36px 60px; }
.seiten-titel { color: var(--tinte); margin: 0 0 18px; font-size: 34px; font-weight: 700; letter-spacing: -.025em; line-height: 1.15; }
section { display: none; }
section.active { display: block; animation: rein .25s ease-out; }
/* Schmale Fenster: Titelleiste oben, Tab-Leiste unten wie auf dem iPhone */
@media (max-width: 860px) {
  /* ohne backdrop-filter, sonst hängt die fixierte Tab-Leiste am Kopf statt am Fensterrand */
  header { position: sticky; bottom: auto; right: 0; width: auto; }
  .header-inner { padding: 10px 16px; }
  .brand { display: flex; align-items: center; gap: 8px; padding: 0; }
  .brand .logo { width: 28px; height: 28px; border-radius: 7px; box-shadow: none; }
  .brand h1 { font-size: 17px; font-weight: 600; align-self: auto; }
  .brand .bib { align-self: auto; }
  .brand .version { display: none; }
  nav {
    position: fixed; left: 0; right: 0; bottom: 0; flex-direction: row; gap: 0; overflow-x: auto; scrollbar-width: none;
    padding: 6px 4px calc(6px + env(safe-area-inset-bottom)); background: var(--bar); border-top: .5px solid var(--border);
  }
  nav button { flex: 1 1 0; min-width: 54px; flex-direction: column; gap: 2px; padding: 4px 2px; font-size: 10px; color: var(--muted); text-align: center; }
  nav button span { overflow: hidden; text-overflow: ellipsis; max-width: 100%; }
  nav button svg { width: 24px; height: 24px; color: inherit; }
  nav button:hover { background: none; }
  nav button.active { background: none; color: var(--akzent); box-shadow: none; }
  nav button.active svg { color: var(--akzent); }
  main { margin-left: 0; padding: 18px 16px 110px; }
  .seiten-titel { font-size: 30px; margin-bottom: 14px; }
}
/* Gruppierte Karten */
.card {
  background: var(--surface); border: 0; border-radius: var(--radius);
  padding: 18px 20px; margin-bottom: 22px;
}
.card h2 { color: var(--tinte); margin: 0 0 4px; font-size: 20px; font-weight: 600; letter-spacing: -.02em; }
.card h3 { margin: 0 0 10px; font-size: 13px; font-weight: 400; text-transform: uppercase; letter-spacing: .02em; color: var(--muted); }
.hint { margin: 0 0 14px; color: var(--muted); font-size: 13px; }
/* i-Knopf: klappt die ausführliche Erklärung (.hint-mehr) direkt darunter auf und zu */
.info-knopf { float: right; margin: 0 0 4px 10px; width: 22px; height: 22px; padding: 0; border-radius: 50%; border: 1.5px solid currentColor;
  background: none; color: var(--accent); font: 600 12px/1 Georgia, "Times New Roman", serif; font-style: normal; cursor: pointer; }
.info-knopf:hover, .info-knopf[aria-expanded="true"] { background: var(--accent); color: var(--surface); border-color: var(--accent); }
.hint-mehr { clear: both; margin-top: -6px; padding: 10px 12px; border-radius: 10px; background: var(--fill); color: var(--text); }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; }
.grid-2 > .card { margin-bottom: 0; }
@media (max-width: 1060px) { .grid-2 { grid-template-columns: 1fr; } }
.row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.row > .grow { flex: 1; min-width: 180px; }
label { display: block; font-size: 13px; font-weight: 400; color: var(--muted); margin-bottom: 5px; }
input, textarea, select {
  width: 100%; font: inherit; color: var(--text); background: var(--fill);
  border: 0; border-radius: 10px; padding: 9px 12px; transition: box-shadow .15s;
}
input::placeholder, textarea::placeholder { color: var(--muted); }
textarea { resize: vertical; min-height: 90px; line-height: 1.45; }
select { width: auto; padding-right: 28px; cursor: pointer; }
input:focus, textarea:focus, select:focus { outline: none; box-shadow: 0 0 0 3.5px color-mix(in srgb, var(--accent) 40%, transparent); }
input.big { font-size: 20px; padding: 13px 16px; border-radius: 12px; }
input.missing { background: var(--warn-soft); box-shadow: inset 0 0 0 1px var(--warn); }
.form-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px 14px; }
.form-grid .full { grid-column: 1 / -1; }
@media (max-width: 560px) { .form-grid { grid-template-columns: 1fr; } }
/* Knöpfe: gefüllt (Hauptaktion), grau (Nebenaktion), rot (zerstörend) */
button.btn {
  font: inherit; font-weight: 600; border-radius: 10px; padding: 9px 18px; cursor: pointer;
  border: 0; background: var(--knopf); color: #fff; white-space: nowrap; transition: filter .15s, transform .1s;
}
button.btn:hover { background: var(--knopf-hover); }
button.btn:active { transform: scale(.97); }
button.btn.secondary { background: var(--fill); color: var(--accent); }
button.btn.secondary:hover { filter: brightness(.95); }
button.btn.danger { background: var(--danger-soft); color: var(--danger); }
button.btn.danger:hover { filter: brightness(.95); }
button.btn.small { padding: 5px 12px; font-size: 13px; border-radius: 999px; }
button.btn:disabled { opacity: .4; cursor: default; transform: none; }
button.link { border: 0; background: none; color: var(--accent); font: inherit; cursor: pointer; padding: 0; margin-top: 14px; }
button.link:hover { opacity: .7; }
.actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 18px; }
/* Tabellen als Liste mit eingerückten Trennlinien */
.table-wrap { overflow-x: auto; margin: 0 -20px -18px; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 11px 12px; vertical-align: top; }
td { box-shadow: inset 0 .5px 0 var(--border); }
th:first-child, td:first-child { padding-left: 20px; }
th:last-child, td:last-child { padding-right: 20px; }
th { font-size: 12px; text-transform: uppercase; letter-spacing: .02em; color: var(--muted); font-weight: 400; padding-top: 6px; padding-bottom: 6px; }
tbody tr.clickable { cursor: pointer; }
tbody tr.clickable:hover, tbody tr.highlight { background: var(--fill); }
td .sub { color: var(--muted); font-size: 13px; }
td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.empty { color: var(--muted); padding: 18px 20px; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.badge.ok { background: var(--ok-soft); color: var(--ok); }
.badge.warn { background: var(--warn-soft); color: var(--warn); }
.badge.danger { background: var(--danger-soft); color: var(--danger); }
.book-info { margin-top: 10px; padding: 11px 14px; border-radius: 10px; background: var(--fill); font-size: 14px; min-height: 42px; }
.book-info.error { background: var(--danger-soft); color: var(--danger); }
.log { list-style: none; margin: 0; padding: 0; }
.log li { padding: 9px 0; box-shadow: inset 0 .5px 0 var(--border); display: flex; gap: 10px; align-items: baseline; }
.log li:first-child { box-shadow: none; }
.log .time { color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
.tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px; margin-bottom: 22px; }
.tile { background: var(--surface); border-radius: var(--radius); padding: 16px 18px; }
.tile .value { font-size: 30px; font-weight: 700; letter-spacing: -.02em; font-variant-numeric: tabular-nums; }
.tile .label { color: var(--muted); font-size: 13px; }
.tile.alert .value { color: var(--danger); }
.chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.chip { border: 0; background: var(--fill); color: var(--text); border-radius: 999px; padding: 6px 13px; font: inherit; font-size: 14px; cursor: pointer; }
.chip:hover { filter: brightness(.95); }
.chip.active { background: var(--knopf); color: #fff; }
ol.top { margin: 0; padding-left: 22px; }
ol.top li { padding: 3px 0; }
.hidden { display: none !important; }
/* Dialoge als Sheet */
dialog {
  border: 0; border-radius: 14px; background: var(--surface); color: var(--text);
  padding: 0; width: min(620px, calc(100vw - 32px)); box-shadow: 0 20px 60px rgba(0,0,0,.3);
}
dialog[open] { animation: sheet .28s cubic-bezier(.2, .9, .3, 1); }
dialog::backdrop { background: rgba(0, 0, 0, .35); }
dialog .dlg-body { padding: 24px; }
dialog h2 { margin: 0 0 4px; font-size: 22px; font-weight: 700; letter-spacing: -.02em; }
/* Anmeldung */
body.abgemeldet > header, body.abgemeldet > main { visibility: hidden; }
.anmelde-schirm { position: fixed; inset: 0; z-index: 50; background: var(--bg); display: flex; align-items: center; justify-content: center; padding: 24px 16px; overflow-y: auto; }
.anmelde-karte { width: 100%; max-width: 410px; margin: auto; background: var(--surface); border-radius: 18px; padding: 28px 26px 24px; }
.anmelde-kopf { display: flex; align-items: center; gap: 12px; margin-bottom: 20px; }
.anmelde-kopf .logo { width: 46px; height: 46px; border-radius: 11px; flex: none; }
.anmelde-kopf b { display: block; font-size: 20px; letter-spacing: -.02em; }
.anmelde-kopf span { color: var(--muted); font-size: 13px; }
.anmelde-karte h2 { margin: 0 0 6px; font-size: 22px; font-weight: 700; letter-spacing: -.02em; }
.anmelde-karte form > div { margin-bottom: 12px; }
.anmelde-karte .btn[type="submit"] { width: 100%; padding-top: 11px; padding-bottom: 11px; }
.anmelde-links { display: flex; flex-direction: column; align-items: flex-start; gap: 2px; margin-top: 6px; }
.anmelde-links .link { margin-top: 8px; }
.notfall-code { font: 600 22px/1.3 ui-monospace, Menlo, Consolas, monospace; letter-spacing: .06em; text-align: center; background: var(--fill); padding: 14px 10px; border-radius: 12px; margin: 12px 0 14px; user-select: all; overflow-wrap: anywhere; }
.konto { margin: auto 8px 30px; padding-top: 14px; border-top: .5px solid rgba(255, 255, 255, .14); color: var(--side-text); font-size: 13px; }
.konto b { display: block; color: #fff; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.konto .rolle { color: var(--side-muted); font-size: 12px; }
.konto .row { gap: 6px; margin-top: 8px; }
.konto button { border: 0; background: var(--side-hover); color: var(--side-text); font: inherit; font-size: 12px; padding: 4px 10px; border-radius: 999px; cursor: pointer; }
.konto button:hover { background: var(--side-active); }
.konto .kurz { display: none; }
@media (max-width: 480px) { .brand .bib { display: none; } }
@media (max-width: 860px) {
  .header-inner { flex-direction: row; align-items: center; justify-content: space-between; gap: 10px; }
  .konto { margin: 0; padding: 0; border: 0; display: flex; align-items: center; gap: 8px; min-width: 0; }
  .konto > div:first-child, .konto .lang { display: none; }
  .konto .kurz { display: inline; }
  .konto .row { margin: 0; flex-wrap: nowrap; }
}
img.logo { object-fit: contain; background: #fff; padding: 3px; }
/* Gast-Ansicht: nur der Katalog, nur lesen */
#konto-an, .gast-hinweis, .anmelde-links #anm-gast-link { display: none; }
body.gast nav button:not([data-tab="katalog"]), body.gast .konto .row button:not(#konto-an), body.gast #nachladen-box,
body.gast #pv-codes-block, body.gast #pv-edit, body.gast #pv-refresh, body.gast #update-hinweis { display: none !important; }
body.gast #konto-an { display: inline-block; background: var(--akzent); color: #fff; font-weight: 600; padding: 6px 16px; }
body.gast .gast-hinweis { display: block; }
body.gast-moeglich .anmelde-links #anm-gast-link { display: inline; }
@media (max-width: 860px) { body.gast nav { display: none; } }  /* nur ein Tab: keine Tab-Leiste */
.logo-vorschau { display: flex; align-items: center; gap: 14px; margin: 4px 0 12px; }
.logo-vorschau .logo { width: 56px; height: 56px; border-radius: 12px; flex: none; }
body:not([data-rolle="admin"]) .nur-admin { display: none !important; }
/* Ausgeschaltete Funktionen (Verwaltung → Funktionen) */
body.aus-regale .f-regale, body.aus-bufdi .f-bufdi, body:not(.aus-bufdi) .f-ohne-bufdi, body.aus-mahnbriefe .f-mahnbriefe, body.aus-mail .f-mail { display: none !important; }
.funktion { padding: 6px 0; }
body[data-rolle="buecherei"] .nur-verwalter { display: none !important; }
.benutzer-neu { background: var(--warn-soft); border-radius: 10px; padding: 10px 14px; margin-bottom: 12px; font-size: 14px; }
.benutzer-neu .actions { margin-top: 8px; }
td .aktionen { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
#toasts { position: fixed; top: 18px; right: 20px; left: 20px; display: flex; flex-direction: column; align-items: center; gap: 8px; z-index: 100; pointer-events: none; }
.toast {
  pointer-events: auto; max-width: 440px; padding: 11px 18px; border-radius: 10px; font-size: 14px; font-weight: 500;
  background: var(--surface); color: var(--text); box-shadow: 0 0 0 .5px var(--border), 0 4px 14px rgba(0,0,0,.12);
  animation: toast .2s ease-out;
}
.toast.error { background: var(--danger); color: #fff; }
/* Katalog: Serien */
.toolbar { display: flex; gap: 14px; align-items: center; flex-wrap: wrap; margin: 12px 0 14px; }
.toolbar .hint { margin: 0; }
.check { display: inline-flex; gap: 8px; align-items: center; margin: 0; font-size: 14px; color: var(--text); font-weight: 400; cursor: pointer; }
/* Kontrollkästchen als iOS-Schalter */
.check input {
  appearance: none; -webkit-appearance: none; width: 38px; height: 23px; margin: 0; padding: 0; flex: none;
  border-radius: 999px; background: var(--fill); position: relative; cursor: pointer; transition: background .2s;
}
.check input::after {
  content: ""; position: absolute; top: 2px; left: 2px; width: 19px; height: 19px; border-radius: 50%;
  background: #fff; box-shadow: 0 2px 4px rgba(0,0,0,.2); transition: transform .2s;
}
.check input:checked { background: var(--knopf); }
.check input:checked::after { transform: translateX(15px); }
tr.serie-zeile td { background: transparent; }
.ort { white-space: nowrap; }
.ort.geplant { color: var(--muted); }
/* Auf dem Handy ist die Standort-Spalte weit rechts – dort steht er zusätzlich unter dem Titel */
.ort-mobil { display: none; margin-top: 2px; font-size: 13px; }
@media (max-width: 860px) { .ort-mobil { display: block; } }
tr.serie-zeile .pfeil { display: inline-block; width: 1em; color: var(--muted); transition: transform .15s; }
tr.serie-zeile.offen .pfeil { transform: rotate(90deg); }
tr.band-zeile td:nth-child(2) { padding-left: 34px; }
tr.staffel-zeile td { padding: 8px 12px 4px 34px; background: transparent; color: var(--muted); font-size: 12px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.staffel-trenner.ende { height: 0; margin: 0; }
.staffel-trenner { grid-column: 1 / -1; margin-bottom: -10px; color: var(--muted); font-size: 12px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.baende li.staffel-kopf { cursor: default; padding-top: 10px; color: var(--muted); font-size: 12px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.baende li.staffel-kopf:hover { background: none; }
.staffel-wahl { width: 100%; }
.staffel-neu { margin-top: 8px; }
.band-nr { display: inline-block; min-width: 2.4em; margin-right: 6px; padding: 1px 7px; border-radius: 6px; background: var(--accent-soft); color: var(--accent); font-size: 12px; font-weight: 600; text-align: center; }
.serie-tag { color: var(--accent); font-size: 13px; }
.nachladen { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; padding: 12px 16px; border-radius: 12px; background: var(--accent-soft); margin-bottom: 14px; font-size: 14px; }
.nachladen .grow { flex: 1; min-width: 200px; }
.balken { height: 6px; border-radius: 3px; background: var(--fill); overflow: hidden; margin-top: 6px; }
.balken > div { height: 100%; background: var(--akzent); width: 0; transition: width .3s; border-radius: 3px; }

/* Buchvorschau */
dialog.vorschau { width: min(760px, calc(100vw - 32px)); }
dialog.breit { width: min(760px, calc(100vw - 32px)); }
.mail-liste { max-height: 48vh; overflow: auto; margin: 12px 0; }
.mail-liste td { vertical-align: top; }
.mail-liste .buecher { color: var(--muted); font-size: 13px; }
.mail-liste .adresse { color: var(--muted); font-size: 13px; word-break: break-all; margin-right: 6px; }
.mail-liste td:first-child { width: 28px; }
.mail-liste input[type=email] { padding: 6px 8px; font-size: 14px; min-width: 220px; }
.mail-liste tr.ohne td { color: var(--muted); }
.datum-aendern { border: 0; background: none; cursor: pointer; padding: 0 2px; font-size: 13px; opacity: .55; }
.datum-aendern:hover { opacity: 1; }
.cover-link { margin-top: 14px; padding: 12px 14px; border-radius: 10px; background: var(--fill); }
.cover-link label { color: var(--text); margin: 0; }
.cover-link .hint { margin-bottom: 8px; }
.cover-link input { background: var(--surface); }
body.gast .cover-link { display: none !important; }
.vorschau-kopf { display: grid; grid-template-columns: 150px 1fr; gap: 22px; }
@media (max-width: 560px) { .vorschau-kopf { grid-template-columns: 1fr; } .cover-box { max-width: 160px; } }
.cover-box { aspect-ratio: 2 / 3; border-radius: 8px; overflow: hidden; background: var(--fill); display: flex; align-items: center; justify-content: center; box-shadow: 0 4px 14px rgba(0,0,0,.15); }
.cover-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
.cover-leer { color: var(--muted); font-size: 13px; }
.vorschau-titel { margin: 0 0 4px; font-size: 24px; font-weight: 700; letter-spacing: -.02em; line-height: 1.2; }
.vorschau-autor { color: var(--muted); margin-bottom: 10px; }
.daten { display: grid; grid-template-columns: auto 1fr; gap: 3px 14px; font-size: 14px; margin: 12px 0 0; }
.daten dt { color: var(--muted); }
.daten dd { margin: 0; }
.beschreibung { margin-top: 18px; font-size: 14px; line-height: 1.6; white-space: pre-line; max-height: 260px; overflow-y: auto; padding-right: 6px; }
.beschreibung.leer { color: var(--muted); font-style: italic; }
.vorschau-block { margin-top: 18px; }
.vorschau-block h3 { font-size: 13px; font-weight: 400; text-transform: uppercase; letter-spacing: .02em; color: var(--muted); margin: 0 0 8px; }
.baende { list-style: none; margin: 0; padding: 0; }
.baende li { display: flex; gap: 8px; align-items: center; padding: 6px 10px; border-radius: 8px; cursor: pointer; font-size: 14px; }
.baende li:hover { background: var(--fill); }
.baende li.aktuell { background: var(--accent-soft); cursor: default; font-weight: 600; }
.baende li .badge { margin-left: auto; }
.nb-vorschau { display: flex; gap: 14px; align-items: flex-start; margin-bottom: 14px; }
.nb-vorschau .cover-box { width: 70px; flex: none; }
.nb-vorschau .sub { color: var(--muted); font-size: 13px; display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
/* Regale */
.platz-box { margin-top: 12px; padding: 12px 16px; border-radius: 12px; background: var(--accent-soft); font-size: 15px; }
.platz-box b { font-size: 18px; color: var(--accent); }
.platz-box.warn { background: var(--warn-soft); color: var(--warn); }
.regal { border-radius: 12px; margin-top: 12px; background: var(--surface-2); overflow: hidden; }
.regal-kopf { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; padding: 12px 16px; }
.regal-kopf .grow { flex: 1; min-width: 200px; }
.regal-kopf .sub { color: var(--muted); font-size: 13px; }
.regal summary { cursor: pointer; padding: 0 16px 12px; color: var(--accent); font-size: 14px; }
.fach { display: grid; grid-template-columns: 90px 1fr; gap: 4px 12px; padding: 10px 16px; box-shadow: inset 0 .5px 0 var(--border); background: var(--surface); }
.fach-nr { font-weight: 600; font-size: 14px; }
.fach-nr .sub { display: block; font-weight: 400; }
.fach .balken { margin: 0 0 8px; }
.fach .balken.voll > div { background: var(--warn); }
.fach-buecher { display: flex; flex-wrap: wrap; gap: 5px; }
.fach-nr .fach-genre { display: block; font-weight: 500; font-size: 12px; color: var(--accent); overflow-wrap: anywhere; }
#rg-fach-details { margin-top: 12px; }
#rg-fach-details summary { cursor: pointer; color: var(--accent); font-size: 14px; }
.fach-genres { display: grid; grid-template-columns: auto 1fr 84px; gap: 6px 10px; align-items: center; }
.fach-genres .kopf { font-size: 12px; font-weight: 400; color: var(--muted); }
.fach-genres span { font-size: 14px; font-weight: 600; white-space: nowrap; }
.buch-chip { font-size: 13px; padding: 3px 10px; border-radius: 999px; border: 0; background: var(--fill); cursor: pointer; max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.buch-chip:hover { filter: brightness(.95); }
.buch-chip.neu { background: var(--ok-soft); color: var(--ok); }
.buch-chip.umstellen { background: var(--warn-soft); color: var(--warn); }
/* kleine Symbole als Vektor statt Emoji: ik-pin = fest im Fach, ik-ort = Standort */
.ik, .buch-chip.fest::before { content: ""; display: inline-block; width: .95em; height: .95em; margin-right: .25em; vertical-align: -.12em; flex: none;
  background: currentColor; -webkit-mask: var(--ik) center / contain no-repeat; mask: var(--ik) center / contain no-repeat; }
.ik-pin, .buch-chip.fest::before { --ik: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath d='M9 2h6l-1 7 3.5 3.5V15H13v6l-1 1.5-1-1.5v-6H6.5v-2.5L10 9z'/%3E%3C/svg%3E"); }
.ik-ort { --ik: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath fill-rule='evenodd' d='M12 22s7-6.3 7-12.2A7 7 0 0 0 5 9.8C5 15.7 12 22 12 22zm0-9.3a2.7 2.7 0 1 0 0-5.4 2.7 2.7 0 0 0 0 5.4z'/%3E%3C/svg%3E"); opacity: .7; }
.fach > * { min-width: 0; }  /* lange Titel nicht über den Rand schieben (schmale Fenster) */
.fach-buecher .buch-chip { max-width: min(260px, 100%); }
.waehlen .buch-chip { box-shadow: inset 0 0 0 1px var(--border); }
.waehlen .buch-chip.gewaehlt { background: var(--knopf); color: #fff; box-shadow: none; }
.fach-nr .fach-scan { margin-top: 6px; }
.regal-such-zeile { margin-top: 14px; }
.fach-nr .fach-genre { width: fit-content; max-width: 100%; }
.fach-nr .fach-genre.geerbt { color: var(--muted); }
.fach.treffer .fach-genre, .regal-kopf b.treffer { background: var(--accent-soft); border-radius: 4px; padding: 0 3px; }
.buch-chip.treffer { box-shadow: inset 0 0 0 2px var(--akzent); }
.auswahl-leiste { position: sticky; bottom: 16px; z-index: 5; display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
  margin-top: 14px; padding: 10px 14px; border-radius: 14px; background: var(--surface); box-shadow: 0 6px 24px rgba(0, 0, 0, .18), 0 0 0 .5px var(--border); }
.auswahl-leiste { flex-direction: column; align-items: stretch; gap: 8px; }
.aw-zeile { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.aw-zeile + .aw-zeile { border-top: .5px solid var(--border); padding-top: 8px; }
.auswahl-leiste b { margin-right: auto; }
.aw-label { color: var(--muted); font-size: 13px; min-width: 110px; }
.fach-alle { display: none; }
.waehlen .fach-alle { display: inline-flex; }
.waehlen .fach-scan { display: none; }
.aw-mehr { display: none; }
@media (max-width: 860px) {
  /* Auf dem Handy nur die wichtigsten Knöpfe, Verschieben und Kategorie hinter „Mehr“ */
  .aw-mehr { display: inline-flex; }
  .auswahl-leiste:not(.offen) .aw-extra { display: none; }
  .aw-label { min-width: 0; width: 100%; }
  .auswahl-leiste .fach-wahl { flex-wrap: nowrap; }
  .auswahl-leiste select { min-width: 0; }
}
@media (max-width: 860px) { .auswahl-leiste { bottom: calc(72px + env(safe-area-inset-bottom)); } }
.fach-wahl { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
/* Regal-Kategorien: Farbpunkt vor dem Namen, Auswahlfeld mit Punkt */
.kat-punkt { display: inline-block; width: .7em; height: .7em; border-radius: 50%; margin-right: 5px; vertical-align: .02em; flex: none; background: var(--kat, transparent); }
.kat-feld { position: relative; }
.kat-feld select { width: 100%; padding-left: 32px; }
.kat-feld .kat-punkt { position: absolute; left: 13px; top: 50%; transform: translateY(-50%); margin: 0; pointer-events: none; }
.kat-feld .kat-punkt.leer { box-shadow: inset 0 0 0 1.5px var(--muted); }
.kat-name { white-space: nowrap; }
.genre-klein { display: block; font-size: 12px; color: var(--muted); }
.kat-liste { display: flex; flex-wrap: wrap; gap: 6px 14px; margin: 4px 0 10px; font-size: 14px; }
.kat-liste span { white-space: nowrap; }
.kat-liste .sub { color: var(--muted); font-size: 12px; margin-left: 3px; }
.kat-zeilen { display: grid; grid-template-columns: 44px 1fr auto; gap: 8px 10px; align-items: center; margin: 12px 0; }
.kat-zeilen input[type="color"] { width: 44px; height: 36px; padding: 2px; border-radius: 9px; cursor: pointer; }
.zuordnung-liste select { width: 100%; min-width: 180px; }
.fach-genres .fach-kat { grid-column: 2 / span 2; }
#katalog-kategorie { max-width: 240px; }
.legende { display: flex; gap: 14px; flex-wrap: wrap; font-size: 13px; color: var(--muted); margin-top: 6px; }
.legende .buch-chip { cursor: default; }
.aufgaben li { display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline; }
.aufgaben .pfad { color: var(--muted); font-size: 13px; }
#update-hinweis { margin-top: 8px; justify-self: start; }
@media (max-width: 860px) { #update-hinweis { margin: 0 0 0 auto; } }
/* Schüler & Mediencodes */
.code { font: 13px ui-monospace, "SF Mono", Menlo, Consolas, monospace; letter-spacing: .03em; padding: 1px 7px; border-radius: 6px; background: var(--fill); white-space: nowrap; }
.codes li { align-items: center; flex-wrap: wrap; }
.codes li .grow { flex: 1; min-width: 140px; }
.code-zeile { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
.code-zeile input { flex: 1; min-width: 180px; }
.person-box { display: flex; gap: 12px; align-items: center; }
.person-box .avatar { width: 40px; height: 40px; border-radius: 50%; background: var(--knopf); color: #fff; display: flex; align-items: center; justify-content: center; font-weight: 600; flex: none; }
.person-box .sub { color: var(--muted); font-size: 13px; }
#co-log { margin-top: 10px; }
#co-log:empty { display: none; }
/* Segment-Umschalter wie in iOS */
.segment { display: inline-flex; gap: 2px; padding: 2px; border-radius: 9px; background: var(--fill); margin-bottom: 12px; max-width: 100%; overflow-x: auto; scrollbar-width: none; }
.segment button { border: 0; background: none; color: var(--text); font: inherit; font-size: 13px; font-weight: 500; padding: 5px 14px; border-radius: 7px; cursor: pointer; white-space: nowrap; transition: background .15s; }
.segment button.active { background: var(--segment-aktiv); box-shadow: 0 1px 3px rgba(0,0,0,.12); }
.segment button span { color: var(--muted); font-variant-numeric: tabular-nums; margin-left: 2px; }
.segment.gross { margin-bottom: 18px; }
.segment.gross button { font-size: 14px; padding: 6px 20px; }
/* Kennzahlen oben auf der Ausleihe-Seite */
.tiles.klein { grid-template-columns: repeat(4, 1fr); margin-bottom: 22px; }
.tiles.klein .tile { padding: 12px 16px; cursor: pointer; transition: transform .1s; }
.tiles.klein .tile:active { transform: scale(.98); }
.tiles.klein .value { font-size: 24px; }
.tile.warn .value { color: var(--warn); }
@media (max-width: 860px) { .tiles.klein { grid-template-columns: repeat(2, 1fr); } }
/* Lange Listen stückweise zeichnen */
.mehr { padding: 14px 20px 18px; text-align: center; color: var(--muted); font-size: 13px; box-shadow: inset 0 .5px 0 var(--border); }
.mehr button { margin-left: 8px; }
.chips.zeile { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; padding-bottom: 2px; }
.chips.zeile .chip { flex: none; }
#katalog-filter .chip, #regal-filter .chip, #klassen-chips .chip { padding: 4px 12px; font-size: 13px; }
td.titel-zelle { min-width: 220px; }
/* Katalog als Cover-Wand: echtes Cover, sonst ein gemaltes in der Farbe des Genres */
.cover-wand { display: grid; grid-template-columns: repeat(auto-fill, minmax(136px, 1fr)); gap: 22px 18px; padding: 6px 20px 20px; }
.cover-wand > .empty { grid-column: 1 / -1; padding: 0; }
.kachel { border: 0; background: none; padding: 0; font: inherit; color: var(--text); text-align: left; cursor: pointer; min-width: 0; }
.kachel:focus-visible { outline: none; }
.kachel:focus-visible .cover { box-shadow: 0 0 0 3.5px color-mix(in srgb, var(--accent) 50%, transparent); }
.cover {
  aspect-ratio: 2 / 3; position: relative; overflow: hidden; border-radius: 4px 10px 10px 4px; color: #fff;
  background: var(--c1);
  box-shadow: 0 1px 2px rgba(0, 0, 0, .18), 0 4px 10px rgba(0, 0, 0, .08); transition: transform .15s;
}
.kachel:hover .cover { transform: translateY(-2px); }
.cover::before { content: ""; position: absolute; z-index: 2; left: 0; top: 0; bottom: 0; width: 7px; background: rgba(0, 0, 0, .18); box-shadow: 1px 0 0 rgba(255, 255, 255, .25); }
.cover img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; background: var(--surface); }
.cover-text { position: absolute; inset: 0; padding: 14px 12px 12px 18px; display: flex; flex-direction: column; justify-content: space-between; }
.cover-titel { font: 700 15px/1.2 Georgia, "Times New Roman", serif; letter-spacing: 0; display: -webkit-box; -webkit-line-clamp: 6; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.cover-autor { font-size: 11px; opacity: .9; text-transform: uppercase; letter-spacing: .06em; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.cover.mit-band .cover-text { padding-top: 38px; }
.cover-band { position: absolute; z-index: 3; top: 11px; left: 17px; background: rgba(255, 255, 255, .92); color: #1b3a2a; font-size: 11px; font-weight: 700; border-radius: 999px; padding: 1px 7px; }
/* Serie: als Stapel, aufgeklappt mit Rahmen */
.stapel { position: relative; isolation: isolate; margin-bottom: 8px; }
.stapel::before, .stapel::after { content: ""; position: absolute; z-index: -1; inset: 0; border-radius: 4px 10px 10px 4px; }
.stapel::before { transform: translate(8px, 8px); background: color-mix(in srgb, var(--c2) 25%, var(--surface)); }
.stapel::after { transform: translate(4px, 4px); background: color-mix(in srgb, var(--c2) 50%, var(--surface)); }
.kachel.band .cover { outline: 2px solid var(--accent-soft); outline-offset: 3px; }
.kachel-titel { margin-top: 9px; font-size: 13px; font-weight: 600; line-height: 1.3; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.kachel-sub { color: var(--muted); font-size: 12px; line-height: 1.35; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.punkt { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; background: var(--ok); vertical-align: 0; }
.punkt.weg { background: var(--warn); }
@media (max-width: 560px) {
  .cover-wand { grid-template-columns: repeat(auto-fill, minmax(100px, 1fr)); gap: 16px 12px; padding: 4px 16px 16px; }
  .cover-text { padding: 10px 8px 8px 13px; }
  .cover.mit-band .cover-text { padding-top: 32px; }
  .cover-band { top: 8px; left: 12px; }
  .cover-titel { font-size: 12.5px; }
  .cover-autor { font-size: 9.5px; }
}
@keyframes rein { from { opacity: 0; transform: translateY(6px); } }
@keyframes toast { from { opacity: 0; transform: translateY(-12px) scale(.96); } }
@keyframes sheet { from { opacity: 0; transform: translateY(24px) scale(.98); } }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation: none !important; transition: none !important; } }
</style>
</head>
<body class="abgemeldet">
<header>
  <div class="header-inner">
    <div class="brand">
      <svg class="logo" viewBox="0 0 512 512" aria-hidden="true">
        <defs>
        <clipPath id="logo-seiten"><path d="M92 170Q172 140 250 176V386Q172 352 92 378Z"/><path d="M420 170Q340 140 262 176V386Q340 352 420 378Z"/></clipPath></defs>
        <rect width="512" height="512" rx="112" fill="#1f4a35"/>
        <path d="M92 170Q172 140 250 176V386Q172 352 92 378Z" fill="#fff"/><path d="M420 170Q340 140 262 176V386Q340 352 420 378Z" fill="#fff"/>
        <g clip-path="url(#logo-seiten)" fill="#1b3a2a"><rect x="118" y="196" width="8" height="150"/><rect x="132" y="196" width="4" height="150"/><rect x="142" y="196" width="12" height="150"/><rect x="160" y="196" width="4" height="150"/><rect x="170" y="196" width="6" height="150"/><rect x="182" y="196" width="10" height="150"/><rect x="198" y="196" width="4" height="150"/><rect x="208" y="196" width="8" height="150"/><rect x="222" y="196" width="4" height="150"/><rect x="286" y="196" width="4" height="150"/><rect x="296" y="196" width="10" height="150"/><rect x="312" y="196" width="4" height="150"/><rect x="322" y="196" width="8" height="150"/><rect x="336" y="196" width="12" height="150"/><rect x="354" y="196" width="4" height="150"/><rect x="364" y="196" width="6" height="150"/><rect x="376" y="196" width="10" height="150"/></g>
        <rect x="68" y="258" width="376" height="12" rx="6" fill="#e0a43a" opacity=".35"/><rect x="68" y="260" width="376" height="8" rx="4" fill="#e0a43a"/>
      </svg>
      <h1>ScanBook</h1><span class="bib" id="bib-name"></span><span class="version" id="version"></span><button class="btn small hidden" type="button" id="update-hinweis"></button>
    </div>
    <nav id="nav">
      <button data-tab="ausleihe"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 4 3 8l4 4M3 8h13M17 20l4-4-4-4M21 16H8"/></svg><span>Ausleihe</span></button>
      <button data-tab="katalog"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19.5V5a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1v14.5M9 19.5V7a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1v12.5"/><path d="m14.5 7.8 2.9-.8a1 1 0 0 1 1.2.7l2.9 10.9a1 1 0 0 1-.7 1.2l-2.9.8a1 1 0 0 1-1.2-.7L14 8.9"/><path d="M3 20h12"/></svg><span>Katalog</span></button>
      <button data-tab="schueler"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="5" width="19" height="14" rx="2.5"/><circle cx="8.5" cy="11" r="2.2"/><path d="M5 16.2c.5-1.7 1.8-2.6 3.5-2.6s3 .9 3.5 2.6M14.5 10h4M14.5 13.5h3"/></svg><span>Schüler</span></button>
      <button data-tab="scan"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><path d="M8 8v8M11 8v8M14 8v8M17 8v8"/></svg><span>Erfassen</span></button>
      <button data-tab="regale" class="f-regale"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M7 5.5v2M10 5.5v2M7 11.5v2M14 17.5v2M17 17.5v2"/></svg><span>Regale</span></button>
      <button data-tab="verwaltung"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1z"/></svg><span>Verwaltung</span></button>
    </nav>
    <div class="konto" id="konto">
      <div><b id="konto-name"></b><span class="rolle" id="konto-rolle"></span></div>
      <div class="row"><button type="button" id="konto-pw"><span class="lang">Passwort ändern</span><span class="kurz">Passwort</span></button><button type="button" id="konto-ab">Abmelden</button><button type="button" id="konto-an">Anmelden</button></div>
    </div>
  </div>
</header>

<main>
  <h1 class="seiten-titel" id="seiten-titel"></h1>
  <!-- SCANNEN -->
  <section id="tab-scan">
    <div class="card">
      <h2 id="scan-titel">Bücher scannen</h2>
      <p class="hint">Scanne die ISBN. Neue Bücher sucht ScanBook online, bekannte bekommen ein Exemplar dazu.</p>
      <form id="scan-form" class="row">
        <input id="scan-isbn" class="big grow" placeholder="ISBN oder eigenes Etikett scannen …" autocomplete="off">
        <button class="btn" type="submit">Hinzufügen</button>
      </form>
      <form id="kategorie-form" class="row hidden" style="margin-top:10px">
        <span class="kat-feld grow"><i class="kat-punkt leer"></i><select id="feste-regal-kategorie" aria-label="Feste Regal-Kategorie für alle neuen Bücher"></select></span>
        <input id="kategorie-feld" class="grow" placeholder="Festes Genre, z. B. Manga (leer = aus)" autocomplete="off">
        <button class="btn secondary" type="submit">Merken</button>
      </form>
      <div class="platz-box hidden" id="kategorie-box"></div>
      <div class="platz-box hidden" id="code-box"></div>
      <div class="platz-box hidden" id="platz-box"></div>
      <label class="check f-regale" style="margin-top:12px"><input type="checkbox" id="einraeumen-bestaetigen"> Erst nach Bestätigung als eingeräumt merken</label>
      <p class="hint f-regale" id="einraeumen-hint" style="margin:4px 0 0"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Ist der Schalter an, bleibt das Buch grün, bis du „Steht drin“ tippst. Ist er aus, gilt es sofort als eingeräumt.</p><p class="hint hint-mehr hidden">Grün heißt „geplant“: ScanBook hat dem Buch einen Platz gegeben, es steht aber noch nicht dort. Aus: Neue Bücher gelten sofort als eingeräumt. An: Das Buch bleibt grün, bis du „Steht drin“ tippst, hier oder im Tab „Regale“.</p>
      <button class="link" id="manual-btn" type="button">Buch ohne Scan von Hand eintragen</button>
      <p class="hint" style="margin:10px 0 0">Hat das Buch ein eigenes Etikett, scanne erst das Etikett und dann die ISBN. Etiketten druckst du unter <a href="#verwaltung">Verwaltung</a>.</p>
    </div>

    <div class="card hidden" id="new-book-card">
      <h2 id="new-book-title">Neues Buch</h2>
      <p class="hint" id="new-book-hint"></p>
      <form id="new-book-form">
        <div class="nb-vorschau hidden" id="nb-vorschau">
          <div class="cover-box"><img alt="" referrerpolicy="no-referrer"><span class="cover-leer hidden">Kein Cover</span></div>
          <div class="sub" id="nb-beschreibung"></div>
        </div>
        <div class="cover-link hidden" id="nb-cover-link"><p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button><label for="nb-cover-feld" style="display:inline">Kein Cover gefunden. Füge einen Bildlink ein.</label></p><p class="hint hint-mehr hidden">Suche das Buch z. B. in der Bildersuche. Tippe lange oder mit rechts auf das Bild und wähle „Bildadresse kopieren“.</p>
          <input id="nb-cover-feld" type="url" inputmode="url" placeholder="Bildlink einfügen, https://…" autocomplete="off"></div>
        <input type="hidden" name="beschreibung"><input type="hidden" name="cover_url"><input type="hidden" name="nachgeladen"><input type="hidden" name="code">
        <div class="form-grid">
          <div><label for="nb-isbn">ISBN</label><input id="nb-isbn" name="isbn" autocomplete="off"></div>
          <div><label for="nb-anzahl">Anzahl Exemplare</label><input id="nb-anzahl" name="anzahl" type="number" min="1" value="1"></div>
          <div class="full"><label for="nb-titel">Titel</label><input id="nb-titel" name="titel"></div>
          <div class="full"><label for="nb-autoren">Autor(en), mit Komma getrennt</label><input id="nb-autoren" name="autoren"></div>
          <div><label for="nb-verlag">Verlag</label><input id="nb-verlag" name="verlag"></div>
          <div><label for="nb-erscheinungsjahr">Erscheinungsjahr</label><input id="nb-erscheinungsjahr" name="erscheinungsjahr"></div>
          <div class="full"><label for="nb-kategorie">Regal-Kategorie (bestimmt das Regal)</label>
            <span class="kat-feld"><i class="kat-punkt leer"></i><select id="nb-kategorie" name="kategorie" class="kat-wahl"></select></span></div>
          <div class="full"><label for="nb-genre">Genre (mehrere mit Komma, für die Suche; ohne Kategorie bestimmt das erste den Platz)</label><input id="nb-genre" name="genre" placeholder="z. B. Krieg, Geschichte"></div>
          <div class="full"><label for="nb-serie">Serie (leer = keine)</label><input id="nb-serie" name="serie" list="serien-liste" autocomplete="off"></div>
          <div><label for="nb-staffel-wahl">Staffel</label><select id="nb-staffel-wahl" class="staffel-wahl"></select>
            <input id="nb-staffel" name="staffel" class="staffel-neu hidden" placeholder="Neue Staffel, z. B. 2" autocomplete="off"></div>
          <div><label for="nb-band">Band</label><input id="nb-band" name="band" inputmode="numeric" autocomplete="off"></div>
        </div>
        <div class="actions">
          <button class="btn" type="submit" id="nb-save">Speichern</button>
          <button class="btn secondary" type="button" id="nb-cancel">Verwerfen</button>
        </div>
      </form>
    </div>

    <div class="card">
      <h3>Zuletzt erfasst</h3>
      <ul class="log" id="scan-log"><li class="sub" style="color:var(--muted)">Noch nichts gescannt.</li></ul>
    </div>

  </section>

  <!-- KATALOG -->
  <section id="tab-katalog">
    <p class="hint gast-hinweis">Du siehst den Katalog als Gast. Zum Ausleihen und Verwalten bitte <button class="link" type="button" id="gast-anmelden" style="margin:0">anmelden</button>.</p>
    <div class="card">
      <div class="row">
        <input id="katalog-suche" class="grow" placeholder="Suchen nach Titel, Autor, Serie, Genre, Verlag, Regal, ISBN oder Mediencode …" autocomplete="off">
        <span class="sub" id="katalog-anzahl" style="color:var(--muted)"></span>
      </div>
      <div class="toolbar">
        <div class="chips" id="katalog-filter" style="margin:0"></div>
        <div class="f-regale"><div class="chips hidden" id="regal-filter" style="margin:0"></div></div>
        <select id="katalog-kategorie" class="hidden" aria-label="Nach Regal-Kategorie filtern"></select>
        <label class="check" style="margin-left:auto"><input type="checkbox" id="serien-gruppieren" checked> Serien zusammenfassen</label>
        <div class="segment" id="katalog-ansicht" style="margin:0"><button type="button" data-ansicht="cover">Cover</button><button type="button" data-ansicht="liste">Liste</button></div>
      </div>
      <div class="nachladen hidden" id="katalog-versteckt"></div>
      <div class="nachladen hidden" id="nachladen-box">
        <div class="grow"><span id="nachladen-text"></span><div class="balken hidden" id="nachladen-balken"><div></div></div></div>
        <button class="btn small" type="button" id="nachladen-btn">Alle Bücher nachladen</button>
      </div>
      <div class="table-wrap">
        <table id="katalog-tabelle">
          <thead><tr><th>Titel</th><th>Autor</th><th>Jahr</th><th>Kategorie / Genre</th><th class="f-regale">Standort</th><th>Verfügbar</th></tr></thead>
          <tbody id="katalog-body"></tbody>
        </table>
        <div class="cover-wand" id="katalog-wand"></div>
        <div class="mehr hidden" id="katalog-mehr"></div>
      </div>
    </div>
  </section>

  <!-- REGALE -->
  <section id="tab-regale">
    <div class="card hidden" id="regal-aufgaben">
      <h2 id="zu-tun-titel" style="user-select:none;-webkit-user-select:none;-webkit-touch-callout:none">Zu tun</h2>
      <p class="hint" id="regal-aufgaben-text"></p>
      <ul class="log aufgaben" id="regal-umstellen"></ul>
      <div class="actions"><button class="btn" type="button" id="regal-uebernehmen">Erledigt, so eingeräumt</button>
        <button class="btn secondary" type="button" id="umstellen-drucken" title="Liste zum Abhaken: welches Buch von wo nach wo">Umstell-Liste drucken</button></div>
    </div>
    <div class="card" id="kategorien-karte">
      <div class="row">
        <h2 class="grow" style="margin:0">Regal-Kategorien</h2>
        <button class="btn secondary" type="button" id="kategorien-bearbeiten">Liste bearbeiten</button>
        <button class="btn" type="button" id="kategorien-zuordnen">Bücher ohne Kategorie zuordnen</button>
      </div>
      <p class="hint" style="margin-top:8px" id="kategorien-hint"></p>
      <div class="kat-liste" id="kategorien-liste"></div>
    </div>
    <div class="card">
      <div class="row">
        <h2 class="grow" style="margin:0">Regale</h2>
        <button class="btn secondary" type="button" id="regale-drucken">Als Liste drucken</button>
        <button class="btn secondary" type="button" id="regal-waehlen" title="Mehrere Bücher antippen und dann für alle auf einmal etwas ändern">Mehrere auswählen</button>
        <button class="btn secondary" type="button" id="regal-scan" title="Fach wählen und die Bücher scannen, die dort stehen sollen">Per Scan einräumen</button>
        <button class="btn" type="button" id="regal-neu">Regal hinzufügen</button>
      </div>
      <div class="row regal-such-zeile">
        <input id="regal-suche" class="grow" type="search" placeholder="Kategorie suchen, z. B. Manga, Krimi, Sachbuch … (auch Regalname oder Buchtitel)" autocomplete="off" aria-label="Kategorie in den Regalen suchen">
        <span class="sub" id="regal-suche-info" style="color:var(--muted)"></span>
      </div>
      <p class="hint" style="margin-top:6px"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Lege ein Regal an und wähle unter „Bearbeiten“ eine Regal-Kategorie. Ein Regal ohne Kategorie nimmt alle übrigen Bücher auf.</p><p class="hint hint-mehr hidden">Die Regal-Kategorie wählst du für das ganze Regal oder je Fach. ScanBook sortiert innerhalb eines Regals nach Regal-Kategorie bzw. Genre, dann nach Autor. Bände einer Serie stehen zusammen. Beim Scannen siehst du sofort, wo ein neues Buch hingehört.</p>
      <div class="legende"><span><span class="buch-chip neu">Titel</span> neu einräumen</span><span><span class="buch-chip umstellen">Titel</span> umstellen</span><span><span class="buch-chip fest">Titel</span> selbst festgelegt, bleibt in diesem Fach</span><span>Grüne und gelbe Bücher antippen, sobald sie an ihrem Platz stehen.</span></div>
      <div id="regale-liste"></div>
      <div class="auswahl-leiste hidden" id="auswahl-leiste">
        <div class="aw-zeile">
          <b id="auswahl-zahl">Bücher antippen, um sie auszuwählen</b>
          <button class="btn small secondary" type="button" id="aw-alle" title="Alle Bücher auswählen, die gerade zu sehen sind (z. B. nach einer Suche)">Alle sichtbaren</button>
          <button class="btn small secondary" type="button" id="aw-keine">Keine</button>
          <button class="btn small secondary" type="button" id="aw-ende">Fertig</button>
        </div>
        <div class="aw-zeile aw-aktionen">
          <button class="btn small" type="button" id="aw-eingeraeumt" title="Die Bücher stehen jetzt an ihrem Platz (grün/gelb wird normal)">✓ Steht drin</button>
          <button class="btn small secondary" type="button" id="aw-fest" title="Die Bücher bleiben in dem Fach, in dem sie gerade angezeigt werden"><i class="ik ik-pin"></i>Fest an diesem Platz</button>
          <button class="btn small secondary" type="button" id="aw-freigeben" title="ScanBook sortiert diese Bücher wieder selbst ein">↺ Automatisch</button>
          <button class="btn small secondary aw-mehr" type="button" id="aw-mehr" aria-expanded="false">Mehr ▾</button>
        </div>
        <div class="aw-zeile aw-extra">
          <span class="aw-label">Verschieben nach</span>
          <span class="fach-wahl"><select id="aw-regal" aria-label="Regal"></select><select id="aw-fach" aria-label="Fach"></select></span>
          <button class="btn small" type="button" id="aw-verschieben">Hierhin stellen</button>
        </div>
        <div class="aw-zeile aw-extra">
          <span class="aw-label">Regal-Kategorie</span>
          <select id="aw-kat" aria-label="Regal-Kategorie für die ausgewählten Bücher"></select>
          <button class="btn small secondary" type="button" id="aw-kat-setzen">Ändern</button>
        </div>
      </div>
    </div>
    <div class="card hidden" id="ohne-platz">
      <h2>Ohne Platz</h2>
      <p class="hint">Für diese Bücher ist kein Platz. Lege mehr Fächer an, erhöhe „Bücher pro Fach“ oder lege ein Regal ohne Kategorie an.</p>
      <ul class="log aufgaben" id="ohne-platz-liste"></ul>
    </div>
    <div class="card" id="regalliste-karte">
      <div class="row">
        <h2 class="grow" style="margin:0">Regalliste exportieren / importieren</h2>
        <a href="/export/regalliste.csv"><button class="btn secondary" type="button" id="regalliste-export">Exportieren</button></a>
        <button class="btn" type="button" id="regalliste-import">Importieren …</button>
        <input type="file" id="regalliste-datei" accept=".csv,.txt,.xlsx,text/csv" class="hidden">
      </div>
      <p class="hint" style="margin-top:8px"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Beim Exportieren entsteht eine Excel-Tabelle mit allen Regalen. Darin kannst du Plätze ändern oder Claude sortieren lassen. Beim Importieren siehst du zuerst eine Vorschau, die Umzüge stehen danach unter „Zu tun“.</p><p class="hint hint-mehr hidden">In der Tabelle stehen alle Regale mit allen Fächern und Büchern. Ändern kannst du <b>Regal</b>, <b>Fach</b>, <b>Regal-Kategorie</b>, Genre, Serie, Staffel und Band, selbst oder du gibst die Datei Claude zum Sortieren. Beim Importieren siehst du zuerst, was sich ändert. Bücher mit neuem Platz stehen danach oben unter „Zu tun“ (von → nach). Ausleihen, Schüler und alles andere bleiben, wie sie sind.</p>
    </div>
  </section>

  <!-- AUSLEIHE -->
  <section id="tab-ausleihe">
    <div class="tiles klein" id="ausleihe-tiles"></div>
    <div class="grid-2" style="margin-bottom:22px">
      <div class="card">
        <h2>Buch ausleihen</h2>
        <p class="hint">Schülerausweis scannen, dann die Bücher scannen. Jedes Buch wird sofort ausgeliehen.</p>
        <form id="person-form">
          <label for="co-name">Schülerausweis oder Name</label>
          <input id="co-name" list="namen-liste" autocomplete="off" placeholder="Ausweis scannen oder Namen eingeben …">
        </form>
        <div class="book-info" id="co-person">Noch niemand ausgewählt.</div>
        <form id="checkout-form">
          <div class="row" style="margin-top:12px">
            <div class="grow"><label for="co-isbn">Buch (Mediencode oder ISBN)</label><input id="co-isbn" autocomplete="off" placeholder="Buch scannen …" disabled></div>
            <div style="width:110px"><label for="co-tage">Tage</label><input id="co-tage" type="number" min="1"></div>
          </div>
          <ul class="log" id="co-log"></ul>
          <div class="actions"><button class="btn secondary" type="button" id="co-fertig" disabled>Fertig, nächste Person</button></div>
        </form>
        <datalist id="namen-liste"></datalist>
      </div>
      <div class="card">
        <h2>Zurückgeben oder verlängern</h2>
        <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Scanne den Mediencode, dann ist das Buch sofort zurückgebucht. Bei einer ISBN fragt ScanBook noch einmal nach.</p><p class="hint hint-mehr hidden">Ein Mediencode gehört zu genau einem Exemplar, deshalb geht die Rückgabe sofort. Bei einer ISBN fragt ScanBook nach. Ist das Buch mehrfach ausgeliehen, wird es unten in der Liste hervorgehoben und du wählst die richtige Person.</p>
        <form id="return-form">
          <label for="re-isbn">Buch (Mediencode oder ISBN)</label>
          <input id="re-isbn" autocomplete="off" placeholder="Buch scannen …">
        </form>
        <div class="book-info" id="re-info">Oder unten in der Liste auswählen.</div>
      </div>
    </div>

    <div class="card">
      <div class="row" style="margin-bottom:14px">
        <h2 class="grow" style="margin:0">Aktuelle Ausleihen</h2>
        <input id="loans-filter" style="max-width:260px" placeholder="Filtern nach Name, Klasse oder Titel …" autocomplete="off">
        <button class="btn secondary f-mahnbriefe" type="button" id="mahnbriefe-btn" title="Mahnbriefe aus der eigenen Vorlage (Ordner „vorlagen“)">Mahnbriefe</button>
        <button class="btn secondary f-mail" type="button" id="mailerinnern-btn" title="Überfällige Bücher per E-Mail an die Schüler erinnern">Per E-Mail erinnern</button>
      </div>
      <div class="segment" id="loans-status">
        <button type="button" data-status="alle" class="active">Alle <span id="anz-alle"></span></button>
        <button type="button" data-status="ueber">Überfällig <span id="anz-ueber"></span></button>
        <button type="button" data-status="bald">Bald fällig <span id="anz-bald"></span></button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Buch</th><th>Ausleiher</th><th>Geliehen am</th><th>Rückgabe bis</th><th>Status</th><th></th></tr></thead>
          <tbody id="loans-body"></tbody>
        </table>
        <div class="mehr hidden" id="loans-mehr"></div>
      </div>
    </div>
  </section>

  <!-- SCHÜLER -->
  <section id="tab-schueler">
    <div class="segment gross" id="schueler-ansicht">
      <button type="button" data-ansicht="liste" class="active">Schülerliste</button>
      <button type="button" data-ansicht="verlauf">Ausleih-Verlauf</button>
    </div>
    <div id="ansicht-liste">
    <div class="card">
      <div class="row">
        <input id="schueler-suche" class="grow" placeholder="Suchen nach Name oder Ausweisnummer …" autocomplete="off">
        <button class="btn" type="button" id="schueler-neu">Schüler hinzufügen</button>
        <button class="btn secondary" type="button" id="schueler-import-btn">Klassenliste importieren</button>
      </div>
      <div class="chips zeile" id="klassen-chips"></div>
      <div class="toolbar">
        <p class="hint" id="schueler-anzahl"></p>
        <button class="btn small secondary" type="button" id="ausweise-drucken" style="margin-left:auto">Ausweise drucken</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Name</th><th>Klasse</th><th>Ausweis</th><th>Ausgeliehen</th><th></th></tr></thead>
          <tbody id="schueler-body"></tbody>
        </table>
        <div class="mehr hidden" id="schueler-mehr"></div>
      </div>
    </div>
    </div>
    <div id="ansicht-verlauf" class="hidden">
    <div class="card">
      <p class="hint">Hier siehst du, was jemand gerade oder früher ausgeliehen hat, auch ohne Ausweis.</p>
      <input id="personen-suche" placeholder="Name suchen …" autocomplete="off">
      <div class="chips" id="personen-liste"></div>
    </div>
    <div id="person-detail"></div>
    </div>
  </section>

  <!-- VERWALTUNG -->
  <section id="tab-verwaltung">
    <div class="card">
      <h2>Darstellung</h2>
      <p class="hint">Gilt nur für dieses Gerät.</p>
      <div class="segment" id="thema-wahl" style="margin:0"><button type="button" data-thema="auto">Wie das Gerät</button><button type="button" data-thema="hell">Hell</button><button type="button" data-thema="dunkel">Dunkel</button></div>
    </div>
    <div class="card nur-admin">
      <h2>Funktionen</h2>
      <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Schalte aus, was ihr nicht braucht. Es verschwindet, die Daten bleiben.</p><p class="hint hint-mehr hidden">Schaltest du eine Funktion wieder ein, ist alles wieder da. Bücherei-Kraft aus: Niemand kann sich mehr selbst einen Zugang anlegen. Bestehende Zugänge der Bücherei-Kraft funktionieren weiter, bis sie ablaufen. Regale aus: Der Tab „Regale“ und alle Standort-Angaben verschwinden.</p>
      <div id="funktionen-liste"></div>
    </div>
    <div class="card nur-verwalter" id="benutzer-karte">
      <h2>Benutzer &amp; Zugänge</h2>
      <p class="hint f-ohne-bufdi">Alle Zugänge bleiben dauerhaft.</p>
      <p class="hint f-bufdi"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Admin und Lehrkräfte bleiben dauerhaft. Zugänge der Bücherei-Kraft enden am 31.07., danach legt die neue Kraft am Bücherei-PC selbst einen an.</p><p class="hint hint-mehr hidden">Zugänge der Bücherei-Kraft enden automatisch am 31.07. Gibt es danach keinen gültigen Bücherei-Zugang mehr, kann sich die neue Kraft direkt am Bücherei-PC selbst einen anlegen. Du siehst sie dann hier oben und kannst sie bestätigen.</p>
      <div id="benutzer-neu"></div>
      <div class="table-wrap" style="margin-bottom:0"><table>
        <thead><tr><th>Name</th><th>Rolle</th><th>Gültig bis</th><th>Status</th><th></th></tr></thead>
        <tbody id="benutzer-liste"></tbody>
      </table></div>
      <div id="benutzer-neu-anlegen">
      <h3 style="margin-top:22px">Neuen Zugang anlegen</h3>
      <p class="hint">Du vergibst ein Startpasswort. Beim ersten Anmelden wählt die Person ein eigenes.</p>
      <form id="benutzer-form">
        <div class="form-grid">
          <div><label for="bn-name">Name</label><input id="bn-name" name="name" required autocomplete="off"></div>
          <div><label for="bn-benutzername">Benutzername</label><input id="bn-benutzername" name="benutzername" required autocomplete="off" autocapitalize="none"></div>
          <div><label for="bn-rolle">Rolle</label><select id="bn-rolle" name="rolle"></select></div>
          <div><label for="bn-passwort">Startpasswort (mind. 8 Zeichen)</label><input id="bn-passwort" name="passwort" required minlength="8" autocomplete="off"></div>
        </div>
        <div class="actions"><button class="btn" type="submit">Zugang anlegen</button></div>
      </form></div>
      <div class="nur-admin">
        <h3 style="margin-top:22px">Notfall-Code</h3>
        <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Mit dem Code setzt du ein vergessenes Admin-Passwort neu. Bewahre ihn ausgedruckt im Sekretariat auf, ein neuer Code ersetzt den alten.</p><p class="hint hint-mehr hidden">Den Notfall-Code gibst du am Bücherei-PC unter „Passwort vergessen“ ein. Ein neuer Code macht den alten ungültig. Ohne Code geht es am PC außerdem immer mit <code>python ScanBook.py --admin-reset</code>.</p>
        <button class="btn secondary" type="button" id="notfall-neu">Neuen Notfall-Code erzeugen</button>
      </div>
    </div>
    <div class="tiles" id="stat-tiles"></div>
    <div class="grid-2" style="margin-bottom:22px">
      <div class="card">
        <h3>Meistgeliehene Bücher</h3>
        <div id="stat-top"></div>
      </div>
      <div class="card">
        <h3>Export (öffnet sich in Excel)</h3>
        <div class="actions" style="margin-top:0">
          <a href="/export/katalog.csv"><button class="btn secondary" type="button">Katalog</button></a>
          <a href="/export/ausleihen.csv"><button class="btn secondary" type="button">Aktuelle Ausleihen</button></a>
          <a href="/export/mahnliste.csv"><button class="btn secondary" type="button">Mahnliste</button></a>
          <button class="btn secondary f-mahnbriefe" type="button" id="mahnbriefe-btn2">Mahnbriefe</button>
        </div>
        <h3 style="margin-top:22px">Datensicherung</h3>
        <p class="hint" id="backup-info">ScanBook sichert einmal am Tag automatisch.</p>
        <p class="hint hidden" id="backup-warnung" style="color:var(--danger)"></p>
        <label class="nur-admin" for="backup-ordner">Zusätzlich sichern nach (z. B. USB-Stick, OneDrive oder Netzlaufwerk)</label>
        <div class="row nur-admin">
          <input id="backup-ordner" class="grow" placeholder="z. B. E:\ScanBook-Backups oder C:\Users\…\OneDrive\ScanBook" autocomplete="off">
          <button class="btn secondary" type="button" id="backup-ordner-btn">Speichern</button>
        </div>
        <div class="actions"><button class="btn secondary" type="button" id="backup-btn">Backup jetzt erstellen</button></div>
      </div>
    </div>
    <div class="card">
      <h2>Mediencodes &amp; Etiketten</h2>
      <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Jedes Exemplar bekommt eine Nummer als Etikett. So siehst du genau, wer welches Exemplar hat.</p><p class="hint hint-mehr hidden">Die Nummer klebt als Etikett im Buch. Beim Ausleihen und Zurückgeben scannst du dann den Mediencode statt der ISBN. Das hilft vor allem, wenn ihr ein Buch mehrmals habt.</p>
      <p class="hint"><b>Eigene Etiketten verwenden:</b> den Code des Etiketts unter „Erfassen“ ins Scan-Feld scannen, danach die ISBN des Buchs. ScanBook merkt sich den Code für dieses Exemplar. Einzelne Codes lassen sich auch in der Buchvorschau eintragen.</p>
      <p class="hint" id="codes-status"></p>
      <div class="actions" style="margin-top:0">
        <button class="btn secondary" type="button" id="codes-erzeugen">Codes für alle Exemplare ohne Code erzeugen</button>
        <button class="btn secondary" type="button" id="etiketten-drucken">Neue Etiketten drucken</button>
      </div>
    </div>
    <div class="card nur-admin">
      <h2>Stammdaten &amp; Einstellungen</h2>
      <p class="hint">Erledigte Ausleihen werden nach der Frist gelöscht (Datenschutz).</p>
      <form id="settings-form">
        <div class="form-grid" id="settings-fields"></div>
        <div class="actions"><button class="btn" type="submit">Speichern</button></div>
      </form>
    </div>
    <div class="card nur-admin f-mail">
      <h2>E-Mail-Versand</h2>
      <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Damit schickst du Rückgabe-Erinnerungen per Mail. Nimm das Bücherei-Konto bei IServ, kein privates. Die Zugangsdaten bekommst du von der Schul-IT.</p><p class="hint hint-mehr hidden">Die Erinnerungen verschickst du unter „Ausleihe“. ScanBook verschickt nur Mails, es liest kein Postfach. „vorname“ und „nachname“ im Adress-Muster werden durch den Namen ersetzt (ä → ae, ß → ss, Leerzeichen → Bindestrich). Platzhalter wie in der Mahnbrief-Vorlage gehen auch im Betreff, z. B. {Name} oder {Anzahl}. Der Text der Mail kommt aus deiner HTML-Vorlage im Ordner „vorlagen“.</p>
      <form id="mail-form">
        <div class="form-grid">
          <div class="full"><label for="ml-mail_muster">Muster für Schüler-Adressen</label>
            <div class="row"><input id="ml-mail_muster" name="mail_muster" class="grow" autocomplete="off" placeholder="z. B. vorname.nachname@meine-schule.de">
            <button class="btn secondary" type="button" id="mail-vorschlaege-btn">Adressen vorschlagen …</button></div>
            <p class="hint" style="margin:4px 0 0">Zum Beispiel vorname.nachname@schule.de, dabei wird ä zu ae und ß zu ss. Das genaue Muster siehst du in IServ.</p></div>
          <div><label for="ml-smtp_server">Mailserver (SMTP)</label><input id="ml-smtp_server" name="smtp_server" autocomplete="off"></div>
          <div class="row" style="gap:10px;align-items:end">
            <div style="width:90px"><label for="ml-smtp_port">Port</label><input id="ml-smtp_port" name="smtp_port" type="number" min="1" max="65535"></div>
            <div class="grow"><label for="ml-smtp_sicherheit">Verschlüsselung</label><select id="ml-smtp_sicherheit" name="smtp_sicherheit" style="width:100%"></select></div>
          </div>
          <div><label for="ml-smtp_benutzer">Benutzername</label><input id="ml-smtp_benutzer" name="smtp_benutzer" autocomplete="off"></div>
          <div><label for="ml-mail_absender">Absender-Adresse</label><input id="ml-mail_absender" name="mail_absender" type="email" autocomplete="off"></div>
          <div class="full"><label for="ml-mail_betreff">Betreff</label><input id="ml-mail_betreff" name="mail_betreff" autocomplete="off">
            <p class="hint" style="margin:4px 0 0">Platzhalter wie {Name} oder {Anzahl} funktionieren auch hier. Der Mailtext kommt aus der HTML-Vorlage.</p></div>
        </div>
        <div class="actions">
          <button class="btn" type="submit">Speichern</button>
          <button class="btn secondary" type="button" id="mail-test-btn">Test-Mail an mich senden</button>
        </div>
        <h3 style="margin-top:22px">Passwort</h3>
        <p class="hint" id="mail-passwort-info"></p>
        <div class="row" id="mail-passwort-zeile">
          <input id="ml-passwort" type="password" class="grow" autocomplete="new-password" placeholder="Passwort des Mail-Kontos">
          <button class="btn secondary" type="button" id="mail-pw-speichern-btn">Passwort speichern</button>
        </div>
        <div class="actions" style="margin-top:10px"><button class="btn danger hidden" type="button" id="mail-vergessen-btn">Passwort löschen</button></div>
      </form>
    </div>
    <div class="card nur-admin">
      <h2>Logo &amp; Gast-Ansicht</h2>
      <div class="logo-vorschau"><span id="logo-vorschau"></span><p class="hint" id="logo-text" style="margin:0"></p></div>
      <div class="row">
        <button class="btn secondary" type="button" id="logo-hochladen">Bild hochladen …</button>
        <input type="file" id="logo-datei" accept="image/png,image/jpeg,image/gif,image/webp,image/svg+xml" class="hidden">
        <button class="btn secondary" type="button" id="logo-standard">ScanBook-Logo verwenden</button>
      </div>
      <form class="row" id="logo-link-form" style="margin-top:10px">
        <input class="grow" id="logo-link" type="url" placeholder="… oder Link zum Bild, z. B. https://meine-schule.de/logo.png" autocomplete="off">
        <button class="btn secondary" type="submit">Link übernehmen</button>
      </form>
      <p class="hint" style="margin-top:6px"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Erlaubt sind Bilder bis 1 MB, zum Beispiel PNG, JPG oder SVG.</p><p class="hint hint-mehr hidden">Erlaubt sind PNG, JPG, GIF, WebP oder SVG. Ein hochgeladenes Bild ist auch im Backup enthalten, ein Link braucht Internet.</p>
      <label class="check" style="margin-top:14px"><input type="checkbox" id="gast-katalog"> Katalog ohne Anmeldung zeigen (Gast-Ansicht)</label>
      <p class="hint" style="margin:4px 0 0"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>Gäste sehen nur den Katalog mit Standort und Anzahl der Exemplare.</p><p class="hint hint-mehr hidden">Ausleihen, Schülerdaten, Mediencodes und die Verwaltung bleiben hinter der Anmeldung.</p>
    </div>
    <div class="card" id="update-karte">
      <h2>Programm-Update</h2>
      <p class="hint" id="update-text">ScanBook sucht nach einer neuen Version. Deine Daten bleiben erhalten.</p>
      <div class="actions" style="margin-top:0">
        <button class="btn secondary" type="button" id="update-check">Nach Updates suchen</button>
        <button class="btn hidden" type="button" id="update-install">Jetzt installieren</button>
      </div>
    </div>
  </section>
</main>

<!-- BUCH-BEARBEITEN-DIALOG -->
<dialog id="edit-dialog">
  <form id="edit-form" class="dlg-body">
    <h2>Buch bearbeiten</h2>
    <p class="hint" id="edit-hint"></p>
    <div class="form-grid">
      <div class="full"><label for="ed-titel">Titel</label><input id="ed-titel" name="titel"></div>
      <div class="full"><label for="ed-autoren">Autor(en), mit Komma getrennt</label><input id="ed-autoren" name="autoren"></div>
      <div><label for="ed-verlag">Verlag</label><input id="ed-verlag" name="verlag"></div>
      <div><label for="ed-erscheinungsjahr">Erscheinungsjahr</label><input id="ed-erscheinungsjahr" name="erscheinungsjahr"></div>
      <div class="full"><label for="ed-kategorie">Regal-Kategorie (bestimmt das Regal)</label>
        <span class="kat-feld"><i class="kat-punkt leer"></i><select id="ed-kategorie" name="kategorie" class="kat-wahl"></select></span></div>
      <div class="full"><label for="ed-genre">Genre (mehrere mit Komma, für die Suche; ohne Kategorie bestimmt das erste den Platz)</label><input id="ed-genre" name="genre" placeholder="z. B. Krieg, Geschichte"></div>
      <div class="full"><label for="ed-serie">Serie (leer = keine)</label><input id="ed-serie" name="serie" list="serien-liste" autocomplete="off"></div>
      <div><label for="ed-staffel-wahl">Staffel</label><select id="ed-staffel-wahl" class="staffel-wahl"></select>
        <input id="ed-staffel" name="staffel" class="staffel-neu hidden" placeholder="Neue Staffel, z. B. 2" autocomplete="off"></div>
      <div><label for="ed-band">Band</label><input id="ed-band" name="band" inputmode="numeric" autocomplete="off"></div>
      <div class="full"><label for="ed-beschreibung">Beschreibung</label><textarea id="ed-beschreibung" name="beschreibung" rows="5"></textarea></div>
    </div>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="ed-remove">Ein Exemplar entfernen</button>
      <button class="btn danger" type="button" id="ed-delete">Buch löschen</button>
      <button class="btn secondary" type="button" id="ed-close" style="margin-left:auto">Schließen</button>
    </div>
  </form>
</dialog>

<!-- BUCHVORSCHAU -->
<dialog id="preview-dialog" class="vorschau">
  <div class="dlg-body">
    <div class="vorschau-kopf">
      <div class="cover-box" id="pv-cover"><img alt="" referrerpolicy="no-referrer"><span class="cover-leer hidden">Kein Cover</span></div>
      <div>
        <h2 class="vorschau-titel" id="pv-titel"></h2>
        <div class="vorschau-autor" id="pv-autor"></div>
        <div id="pv-bestand"></div>
        <dl class="daten" id="pv-daten"></dl>
      </div>
    </div>
    <form class="cover-link hidden" id="pv-cover-link"><p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button><label for="pv-cover-feld" style="display:inline">Kein Cover gefunden. Füge einen Bildlink ein.</label></p><p class="hint hint-mehr hidden">Suche das Buch z. B. in der Bildersuche. Tippe lange oder mit rechts auf das Bild und wähle „Bildadresse kopieren“.</p>
      <div class="row"><input class="grow" id="pv-cover-feld" type="url" inputmode="url" placeholder="Bildlink einfügen, https://…" autocomplete="off">
      <button class="btn small" type="submit">Cover speichern</button></div></form>
    <div class="beschreibung" id="pv-beschreibung"></div>
    <div class="vorschau-block hidden" id="pv-baende-block"><h3 id="pv-baende-titel"></h3><ul class="baende" id="pv-baende"></ul></div>
    <div class="vorschau-block hidden" id="pv-ausleihen-block"><h3>Gerade ausgeliehen</h3><ul class="log" id="pv-ausleihen"></ul></div>
    <div class="vorschau-block hidden f-regale" id="pv-platz-block">
      <h3>Standort selbst festlegen</h3>
      <div class="code-zeile fach-wahl">
        <select id="pv-regal" aria-label="Regal"></select><select id="pv-fach" aria-label="Fach"></select>
        <button class="btn small" type="button" id="pv-festlegen">Hierhin stellen</button>
        <button class="btn small secondary" type="button" id="pv-freigeben">Wieder automatisch</button>
      </div>
      <p class="hint" id="pv-platz-hint"></p>
    </div>
    <div class="vorschau-block" id="pv-codes-block">
      <h3 id="pv-codes-titel">Mediencodes</h3>
      <ul class="log codes" id="pv-codes"></ul>
      <form class="code-zeile" id="pv-code-form">
        <input id="pv-code-neu" placeholder="Eigenen Code scannen oder eingeben …" autocomplete="off">
        <button class="btn small" type="submit">Zuordnen</button>
        <button class="btn small secondary" type="button" id="pv-codes-erzeugen">Fehlende Codes erzeugen</button>
        <button class="btn small secondary" type="button" id="pv-etiketten">Etiketten drucken</button>
      </form>
    </div>
    <div class="actions">
      <button class="btn" type="button" id="pv-edit">Bearbeiten</button>
      <button class="btn secondary" type="button" id="pv-refresh">Daten online nachladen</button>
      <button class="btn secondary" type="button" id="pv-close" style="margin-left:auto">Schließen</button>
    </div>
  </div>
</dialog>

<!-- FACH PER SCAN EINRÄUMEN -->
<dialog id="fach-scan-dialog">
  <form class="dlg-body" id="fs-form">
    <h2>Fach per Scan einräumen</h2>
    <p class="hint">Wähle ein Fach und scanne die Bücher, die fest dort stehen sollen.</p>
    <div class="fach-wahl"><select id="fs-regal" aria-label="Regal"></select><select id="fs-fach" aria-label="Fach"></select></div>
    <input class="big" id="fs-code" placeholder="Buch scannen …" autocomplete="off" style="margin-top:12px">
    <ul class="log" id="fs-log"></ul>
    <div class="actions"><button class="btn secondary" type="button" id="fs-close" style="margin-left:auto">Fertig</button></div>
  </form>
</dialog>

<!-- EINGERÄUMT BESTÄTIGEN -->
<dialog id="eingeraeumt-dialog">
  <div class="dlg-body">
    <h2 id="ei-titel"></h2>
    <p id="ei-text"></p>
    <div class="actions">
      <button class="btn" type="button" id="ei-ja"></button>
      <button class="btn secondary" type="button" id="ei-ansehen">Buch ansehen</button>
      <button class="btn secondary" type="button" id="ei-abbrechen" style="margin-left:auto">Abbrechen</button>
    </div>
  </div>
</dialog>

<!-- REGAL-DIALOG -->
<dialog id="regal-dialog">
  <form id="regal-form" class="dlg-body">
    <h2 id="regal-dlg-titel">Regal</h2>
    <p class="hint">Das ist ein ungefährer Wert. Gib lieber etwas weniger an, dann bleibt Platz für neue Bücher.</p>
    <input type="hidden" name="regal_id">
    <div class="form-grid">
      <div class="full"><label for="rg-name">Name</label><input id="rg-name" name="name" placeholder="z. B. Regal 1 oder Wohnzimmer links" autocomplete="off"></div>
      <div><label for="rg-faecher">Anzahl Fächer</label><input id="rg-faecher" name="faecher" type="number" min="1"></div>
      <div><label for="rg-kapazitaet">Bücher pro Fach</label><input id="rg-kapazitaet" name="kapazitaet" type="number" min="1"></div>
      <div class="full"><label for="rg-kat">Regal-Kategorie</label>
        <span class="kat-feld"><i class="kat-punkt leer"></i><select id="rg-kat" data-fuer="rg-genres"></select></span></div>
      <div class="full rg-genres-zeile"><label for="rg-genres">Genres, mit Komma getrennt (leer = alle übrigen Bücher)</label><input id="rg-genres" name="genres" autocomplete="off"></div>
    </div>
    <details id="rg-fach-details">
      <summary>Einzelne Fächer: eigene Kategorie und Anzahl Bücher</summary>
      <p class="hint"><button class="info-knopf" type="button" aria-expanded="false" aria-label="Mehr erfahren">i</button>„Wie das Regal“: Das Fach übernimmt die Regal-Kategorie des Regals. Ist ein Fach voll, geht der Rest in die anderen Fächer.</p><p class="hint hint-mehr hidden">„Wie das Regal“ heißt: Das Fach bekommt, was das Regal bekommt. Ein Fach mit eigener Regal-Kategorie bekommt genau diese Bücher. Ist es voll, kommen sie in die übrigen Fächer. Bei „Bücher“ kannst du für schmale Bücher wie Mangas mehr eintragen (oder für dicke weniger).</p>
      <div class="fach-genres" id="rg-fach-genres"></div>
    </details>
    <p class="hint hidden" id="rg-chips-hint" style="margin:10px 0 0">Genre antippen, um es ins ausgewählte Feld zu übernehmen:</p>
    <div class="chips hidden" id="rg-genre-chips"></div>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="rg-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- KATEGORIEN-DIALOG -->
<dialog id="kategorien-dialog">
  <form id="kategorien-form" class="dlg-body">
    <h2>Regal-Kategorien</h2>
    <p class="hint">Änderst du einen Namen, ändert er sich bei allen Büchern und Regalen. Tippe auf eine Farbe, um sie zu ändern.</p>
    <div class="kat-zeilen" id="kat-zeilen"></div>
    <button class="btn small secondary" type="button" id="kat-neu">＋ Kategorie hinzufügen</button>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="kat-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- UMSTELL-LISTE ALS TEXT (versteckt: lange auf „Zu tun“ drücken) -->
<dialog id="umstell-text-dialog">
  <div class="dlg-body">
    <h2>Umstell-Liste als Text</h2>
    <p class="hint">Jede Zeile wird eine Erinnerung. Kopierte Bücher gelten als umgestellt.</p>
    <div class="form-grid">
      <div><label for="ut-von">Neuer Platz von Regal</label><select id="ut-von"></select></div>
      <div><label for="ut-bis">bis Regal</label><select id="ut-bis"></select></div>
    </div>
    <p class="hint" id="ut-info" style="margin-top:12px"></p>
    <textarea id="ut-text" rows="8" readonly style="width:100%;font-size:13px"></textarea>
    <div class="actions">
      <button class="btn" type="button" id="ut-kopieren">Kopieren und als erledigt markieren</button>
      <button class="btn secondary" type="button" id="ut-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </div>
</dialog>

<!-- REGALLISTE IMPORTIEREN -->
<dialog id="import-regale-dialog" class="breit">
  <div class="dlg-body">
    <h2>Regalliste importieren</h2>
    <p class="hint" id="ir-info"></p>
    <ul class="log" id="ir-meldungen"></ul>
    <div class="table-wrap mail-liste"><table>
      <thead><tr><th style="width:38%">Buch</th><th>Was sich ändert</th></tr></thead>
      <tbody id="ir-body"></tbody>
    </table></div>
    <div class="actions">
      <button class="btn" type="button" id="ir-uebernehmen">Übernehmen</button>
      <button class="btn secondary" type="button" id="ir-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </div>
</dialog>

<!-- KATEGORIEN ZUORDNEN -->
<dialog id="zuordnung-dialog" class="breit">
  <form id="zuordnung-form" class="dlg-body">
    <h2>Bücher ohne Kategorie zuordnen</h2>
    <p class="hint" id="zo-info"></p>
    <div class="table-wrap mail-liste zuordnung-liste"><table>
      <thead><tr><th>Bisheriges Genre</th><th class="num">Bücher</th><th>wird zu</th></tr></thead>
      <tbody id="zo-body"></tbody>
    </table></div>
    <div class="actions">
      <button class="btn" type="submit">Zuordnung übernehmen</button>
      <button class="btn secondary" type="button" id="zo-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- SCHÜLER-DIALOG -->
<dialog id="schueler-dialog">
  <form id="schueler-form" class="dlg-body">
    <h2 id="schueler-dlg-titel">Schüler</h2>
    <p class="hint">Lässt du das Feld leer, vergibt ScanBook die nächste freie Nummer. Vorhandene Schulausweise kannst du einfach einscannen.</p>
    <input type="hidden" name="id">
    <div class="form-grid">
      <div><label for="sc-vorname">Vorname</label><input id="sc-vorname" name="vorname" autocomplete="off"></div>
      <div><label for="sc-nachname">Nachname</label><input id="sc-nachname" name="nachname" autocomplete="off"></div>
      <div><label for="sc-klasse">Klasse</label><input id="sc-klasse" name="klasse" list="klassen-liste" autocomplete="off" placeholder="z. B. 5a"></div>
      <div><label for="sc-ausweis">Ausweisnummer</label><input id="sc-ausweis" name="ausweis" autocomplete="off" placeholder="leer = automatisch"></div>
      <div class="full f-mail"><label for="sc-email">E-Mail Schüler</label><input id="sc-email" name="email" type="email" autocomplete="off" placeholder="z. B. max.muster@meine-schule.de"></div>
    </div>
    <div class="vorschau-block hidden" id="sc-ausleihen-block"><h3>Gerade ausgeliehen</h3><ul class="log" id="sc-ausleihen"></ul></div>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="sc-drucken">Ausweis drucken</button>
      <button class="btn danger" type="button" id="sc-loeschen">Löschen</button>
      <button class="btn secondary" type="button" id="sc-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- RÜCKGABEDATUM ÄNDERN (Admin) -->
<dialog id="datum-dialog" style="width:min(420px, calc(100vw - 32px))">
  <form id="datum-form" class="dlg-body">
    <h2>Rückgabedatum ändern</h2>
    <p class="hint" id="datum-info"></p>
    <input type="hidden" name="id">
    <label for="datum-neu">Zurückgeben bis</label>
    <input id="datum-neu" name="datum" type="date" required>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="datum-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- E-MAIL-ERINNERUNGEN -->
<dialog id="mail-dialog" class="breit">
  <form id="mail-senden-form" class="dlg-body">
    <h2>Per E-Mail erinnern</h2>
    <p class="hint" id="md-info"></p>
    <div class="row" id="md-vorlage-zeile"><label for="md-vorlage" style="margin:0">Vorlage</label><select id="md-vorlage"></select>
      <label class="check" style="margin-left:auto"><input type="checkbox" id="md-alle"> alle mit Adresse</label></div>
    <div class="table-wrap mail-liste"><table>
      <thead><tr><th></th><th>Schüler und überfällige Bücher</th></tr></thead>
      <tbody id="md-body"></tbody>
    </table></div>
    <p class="hint" id="md-ohne"></p>
    <div id="md-passwort-zeile"><label for="md-passwort">Passwort des Mail-Kontos</label>
      <input id="md-passwort" type="password" autocomplete="off">
      <p class="hint" style="margin:4px 0 0">Wird nicht gespeichert. ScanBook merkt es sich nur, bis du es beendest.</p></div>
    <div class="actions">
      <button class="btn" type="submit" id="md-senden">Senden</button>
      <button class="btn secondary" type="button" id="md-briefe">Briefe für die anderen drucken</button>
      <button class="btn secondary" type="button" id="md-close" style="margin-left:auto">Schließen</button>
    </div>
  </form>
</dialog>

<dialog id="vorschlag-dialog" class="breit">
  <form id="vorschlag-form" class="dlg-body">
    <h2>E-Mail-Adressen vorschlagen</h2>
    <p class="hint" id="vs-info"></p>
    <div class="table-wrap mail-liste"><table>
      <thead><tr><th><input type="checkbox" id="vs-alle" checked></th><th>Schüler</th><th>Klasse</th><th>Vorschlag</th></tr></thead>
      <tbody id="vs-body"></tbody>
    </table></div>
    <div class="actions">
      <button class="btn" type="submit">Ausgewählte übernehmen</button>
      <button class="btn secondary" type="button" id="vs-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<!-- KLASSENLISTE-IMPORT -->
<dialog id="import-dialog">
  <form id="import-form" class="dlg-body">
    <h2>Klassenliste importieren</h2>
    <p class="hint">Eine Zeile pro Schüler: <b>Nachname; Vorname; Klasse</b>, optional als vierte Spalte eine vorhandene Ausweisnummer und als fünfte die E-Mail-Adresse. Am einfachsten die Spalten aus Excel kopieren und hier einfügen, oder eine CSV-Datei wählen. Eine Kopfzeile mit „Vorname“, „Nachname“, „Klasse“ darf dabei sein, dann ist die Reihenfolge egal. Schüler, die es schon gibt, werden übersprungen (eine fehlende E-Mail-Adresse wird aber ergänzt).</p>
    <textarea name="text" id="import-text" rows="9" placeholder="Muster;Max;5a&#10;Beispiel;Lea;5a"></textarea>
    <div class="row" style="margin-top:10px"><input type="file" id="import-datei" accept=".csv,.txt,text/csv,text/plain" style="background:none;padding:0"></div>
    <div class="actions">
      <button class="btn" type="submit">Importieren</button>
      <button class="btn secondary" type="button" id="import-close" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<datalist id="klassen-liste"></datalist>
<datalist id="serien-liste"></datalist>
<!-- ANMELDUNG -->
<div class="anmelde-schirm hidden" id="anmeldung">
  <div class="anmelde-karte">
    <div class="anmelde-kopf"><span id="anm-logo"></span><div><b>ScanBook</b><span id="anm-bib"></span></div></div>

    <form class="ansicht" data-ansicht="login" id="anm-login">
      <h2>Anmelden</h2>
      <div><label for="al-name">Benutzername</label><input id="al-name" name="benutzername" required autocomplete="username" autocapitalize="none"></div>
      <div><label for="al-pw">Passwort</label><input id="al-pw" name="passwort" type="password" required autocomplete="current-password"></div>
      <button class="btn" type="submit">Anmelden</button>
      <div class="anmelde-links">
        <button class="link hidden" type="button" data-zu="bufdi" id="anm-bufdi-link">Ich bin die neue Bücherei-Kraft</button>
        <button class="link hidden" type="button" data-zu="notfall" id="anm-notfall-link">Admin-Passwort vergessen?</button>
        <button class="link" type="button" id="anm-gast-link">Ohne Anmeldung den Katalog ansehen</button>
      </div>
    </form>

    <form class="ansicht hidden" data-ansicht="einrichten" id="anm-einrichten">
      <h2>ScanBook einrichten</h2>
      <p class="hint">Lege zuerst den Admin-Zugang an. Danach legt der Admin die anderen Zugänge an.</p>
      <div><label for="ae-name">Dein Name</label><input id="ae-name" name="name" required autocomplete="name"></div>
      <div><label for="ae-benutzer">Benutzername</label><input id="ae-benutzer" name="benutzername" required autocomplete="username" autocapitalize="none"></div>
      <div><label for="ae-pw">Passwort (mind. 8 Zeichen)</label><input id="ae-pw" name="passwort" type="password" required minlength="8" autocomplete="new-password"></div>
      <div><label for="ae-pw2">Passwort wiederholen</label><input id="ae-pw2" name="passwort2" type="password" required autocomplete="new-password"></div>
      <button class="btn" type="submit">Admin anlegen</button>
    </form>

    <form class="ansicht hidden" data-ansicht="bufdi" id="anm-bufdi">
      <h2>Willkommen in der Bücherei!</h2>
      <p class="hint" id="anm-bufdi-text"></p>
      <div><label for="ab-name">Dein Name</label><input id="ab-name" name="name" required autocomplete="name"></div>
      <div><label for="ab-benutzer">Benutzername</label><input id="ab-benutzer" name="benutzername" required autocomplete="username" autocapitalize="none"></div>
      <div><label for="ab-pw">Passwort (mind. 8 Zeichen)</label><input id="ab-pw" name="passwort" type="password" required minlength="8" autocomplete="new-password"></div>
      <div><label for="ab-pw2">Passwort wiederholen</label><input id="ab-pw2" name="passwort2" type="password" required autocomplete="new-password"></div>
      <button class="btn" type="submit">Zugang anlegen</button>
      <div class="anmelde-links"><button class="link" type="button" data-zu="login">Zurück zur Anmeldung</button></div>
    </form>

    <form class="ansicht hidden" data-ansicht="notfall" id="anm-notfall">
      <h2>Admin-Passwort vergessen</h2>
      <p class="hint">Gib den Notfall-Code ein und lege ein neues Admin-Passwort fest.</p>
      <div><label for="an-code">Notfall-Code</label><input id="an-code" name="code" required autocomplete="off" autocapitalize="characters" placeholder="XXXX-XXXX-XXXX-XXXX"></div>
      <div><label for="an-pw">Neues Admin-Passwort (mind. 8 Zeichen)</label><input id="an-pw" name="passwort" type="password" required minlength="8" autocomplete="new-password"></div>
      <div><label for="an-pw2">Passwort wiederholen</label><input id="an-pw2" name="passwort2" type="password" required autocomplete="new-password"></div>
      <button class="btn" type="submit">Neues Passwort setzen</button>
      <div class="anmelde-links"><button class="link" type="button" data-zu="login">Zurück zur Anmeldung</button></div>
    </form>

    <div class="ansicht hidden" data-ansicht="code">
      <h2>Dein Notfall-Code</h2>
      <p class="hint" id="anm-code-text"></p>
      <div class="notfall-code" id="anm-code"></div>
      <p class="hint">Drucke den Code jetzt aus, er wird nur einmal angezeigt.</p>
      <div class="actions">
        <button class="btn secondary" type="button" id="anm-code-drucken">Drucken</button>
        <button class="btn" type="button" id="anm-code-weiter" style="margin-left:auto">Notiert, weiter</button>
      </div>
    </div>
  </div>
</div>

<!-- PASSWORT ÄNDERN -->
<dialog id="pw-dialog">
  <form id="pw-form" class="dlg-body">
    <h2>Passwort ändern</h2>
    <p class="hint" id="pw-hint"></p>
    <div class="form-grid">
      <div class="full"><label for="pw-alt" id="pw-alt-label">Bisheriges Passwort</label><input id="pw-alt" name="alt" type="password" required autocomplete="current-password"></div>
      <div><label for="pw-neu">Neues Passwort (mind. 8 Zeichen)</label><input id="pw-neu" name="neu" type="password" required minlength="8" autocomplete="new-password"></div>
      <div><label for="pw-neu2">Wiederholen</label><input id="pw-neu2" name="neu2" type="password" required autocomplete="new-password"></div>
    </div>
    <div class="actions">
      <button class="btn" type="submit">Speichern</button>
      <button class="btn secondary" type="button" id="pw-abbrechen" style="margin-left:auto">Abbrechen</button>
    </div>
  </form>
</dialog>

<div id="toasts"></div>

<script>
"use strict";
const $ = (sel) => document.querySelector(sel);
const IK_PIN = '<i class="ik ik-pin" aria-hidden="true"></i>', IK_ORT = '<i class="ik ik-ort" aria-hidden="true"></i>';
const FELDER = ["titel", "autoren", "verlag", "erscheinungsjahr", "genre"];
const SERIEN_FELDER = ["serie", "staffel", "band"];
const LEERWERTE = ["", "Unbekannt", "Unbekannter Titel", "N/A", "Keine Angabe"];
let info = { standard_leihdauer: 14 };

// --- Regal-Kategorien (feste Liste, kommt mit „info“) ---
let kategorienListe = [];
function katFinden(name) {
  const klein = String(name || "").trim().toLowerCase();
  return klein ? kategorienListe.find((k) => k.name.toLowerCase() === klein) : undefined;
}
const katFarbe = (name) => katFinden(name)?.farbe || "";
function katPunkt(name) {
  const farbe = katFarbe(name);
  return farbe ? `<i class="kat-punkt" style="--kat:${farbe}"></i>` : "";
}
// Genres als HTML; Regal-Kategorien bekommen ihren Farbpunkt
function genresMitFarbe(genres, trenner = ", ") {
  return genres.map((g) => `<span class="kat-name">${katPunkt(g)}${esc(g)}</span>`).join(trenner);
}
function katOptionen(aktuell, leer = "Keine Kategorie") {
  const unbekannt = aktuell && !katFinden(aktuell) ? [`<option value="${esc(aktuell)}">${esc(aktuell)} (nicht mehr in der Liste)</option>`] : [];
  return `<option value="">${esc(leer)}</option>` + kategorienListe.map((k) => `<option value="${esc(k.name)}">${esc(k.name)}</option>`).join("") + unbekannt.join("");
}
// Auswahlfeld füllen und den Farbpunkt daneben passend setzen
function katWahl(sel, aktuell, leer) {
  sel.innerHTML = katOptionen(aktuell, leer);
  sel.value = katFinden(aktuell)?.name ?? (aktuell || "");
  katPunktSetzen(sel);
}
function katPunktSetzen(sel) {
  const punkt = sel.closest(".kat-feld")?.querySelector(".kat-punkt");
  if (!punkt) return;
  const farbe = katFarbe(sel.value);
  punkt.classList.toggle("leer", !farbe);
  punkt.style.setProperty("--kat", farbe || "transparent");
}
document.addEventListener("change", (e) => { if (e.target.closest?.(".kat-feld")) katPunktSetzen(e.target); });
function setzeKategorien(liste) {
  kategorienListe = Array.isArray(liste) ? liste : [];
  for (const sel of document.querySelectorAll("select.kat-wahl")) katWahl(sel, sel.value);
  zeigeFesteKategorie?.();
}

// --- Helfer ---
function esc(wert) {
  return String(wert ?? "").replace(/[&<>"']/g, (z) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[z]));
}
function deDatum(iso) {
  if (!iso) return "–";
  const [j, m, t] = iso.split("-");
  return `${t}.${m}.${j}`;
}
function statusBadge(tage) {
  if (tage < 0) return `<span class="badge danger">Überfällig seit ${-tage} Tag${tage === -1 ? "" : "en"}</span>`;
  if (tage === 0) return `<span class="badge warn">Heute fällig</span>`;
  if (tage <= 2) return `<span class="badge warn">Noch ${tage} Tag${tage === 1 ? "" : "e"}</span>`;
  return `<span class="badge ok">Noch ${tage} Tage</span>`;
}
function toast(text, fehler = false) {
  const el = document.createElement("div");
  el.className = "toast" + (fehler ? " error" : "");
  el.textContent = text;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), fehler ? 6000 : 3500);
}
function anmeldungNoetig(daten) {
  if (daten.anmelden) zeigeAnmeldung();
  else if (daten.passwort_aendern) zeigePasswortDialog(true);
}
async function antwort(res) {
  const daten = await res.json().catch(() => ({}));
  if (!res.ok) { anmeldungNoetig(daten); throw new Error(daten.fehler || "Unbekannter Fehler"); }
  return daten;
}
async function get(name, params = {}) {
  return antwort(await fetch(`/api/${name}?` + new URLSearchParams(params)));
}
async function post(name, body = {}) {
  return antwort(await fetch(`/api/${name}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-ScanBook": "1" },
    body: JSON.stringify(body),
  }));
}
function formDaten(form) {
  return Object.fromEntries(new FormData(form).entries());
}
function debounce(fn, ms = 200) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
function speicherLesen(name, standard) {
  try { const w = localStorage.getItem(name); return w === null ? standard : w; } catch { return standard; }
}
function speicherSchreiben(name, wert) {
  try { localStorage.setItem(name, wert); } catch { /* egal */ }
}
// --- Darstellung: Hell / Dunkel / wie das Gerät (pro Gerät gemerkt) ---
function setzeThema(thema) {
  if (thema === "hell" || thema === "dunkel") document.documentElement.dataset.thema = thema;
  else delete document.documentElement.dataset.thema;
  document.querySelectorAll("#thema-wahl button").forEach((b) => b.classList.toggle("active", b.dataset.thema === (thema || "auto")));
}
document.addEventListener("click", (e) => {
  const t = e.target.closest("#thema-wahl button");
  if (t) { speicherSchreiben("sb-thema", t.dataset.thema); setzeThema(t.dataset.thema); return; }
  const k = e.target.closest(".info-knopf");
  if (!k) return;
  const mehr = k.closest(".hint")?.nextElementSibling;
  if (!mehr?.classList.contains("hint-mehr")) return;
  const auf = mehr.classList.toggle("hidden") === false;
  k.setAttribute("aria-expanded", auf ? "true" : "false");
});
setzeThema(speicherLesen("sb-thema", "auto"));
// Cover: gespeicherte Adresse, sonst Open Library und DNB nach ISBN fragen
function coverQuellen(b) {
  return [b.cover_url, b.isbn && `https://covers.openlibrary.org/b/isbn/${b.isbn}-M.jpg?default=false`,
    b.isbn && `https://portal.dnb.de/opac/mvb/cover?isbn=${b.isbn}`].filter(Boolean);
}
// Katalog-Kachel: klappt ein Cover nicht, die nächste Quelle versuchen – wie in der Vorschau
function coverWeiter(img) {
  const rest = img.dataset.quellen ? img.dataset.quellen.split(" ") : [];
  if (!rest.length) { img.remove(); return; }
  img.dataset.quellen = rest.slice(1).join(" ");
  img.src = rest[0];
}
function zeigeCover(box, b, beiErgebnis = () => {}) {
  const img = box.querySelector("img"), leer = box.querySelector(".cover-leer");
  const quellen = coverQuellen(b);
  let i = 0;
  const weiter = () => {
    if (i < quellen.length) { img.src = quellen[i++]; return; }
    img.removeAttribute("src"); img.classList.add("hidden"); leer.classList.remove("hidden");
    beiErgebnis(false);
  };
  img.onerror = weiter;
  img.onload = () => { if (img.naturalWidth < 20) weiter(); else beiErgebnis(true); };  // 1×1-Platzhalter überspringen
  img.classList.remove("hidden"); leer.classList.add("hidden");
  weiter();
}
function bandWert(band) {
  const n = parseInt(band, 10);
  return Number.isNaN(n) ? Infinity : n;
}
// Erst nach Staffel („Staffel 2“ vor „Staffel 10“, Bände ohne Staffel wie Specials ans Ende), dann nach Band
const nachStaffel = (a, b) => !a.staffel - !b.staffel || String(a.staffel || "").localeCompare(String(b.staffel || ""), "de", { numeric: true });
function nachBand(a, b) {
  return nachStaffel(a, b) || bandWert(a.band) - bandWert(b.band) || String(a.band).localeCompare(String(b.band)) || a.titel.localeCompare(b.titel, "de");
}
function staffelText(staffel) {
  return /^\d+$/.test(staffel) ? `Staffel ${staffel}` : staffel;
}
function serieText(serie, band, staffel = "") {
  return serie ? [serie, staffel && staffelText(staffel), band && `Band ${band}`].filter(Boolean).join(" · ") : "";
}
// Bände nach Staffeln: vor jeder Staffel eine Überschrift (nur wenn die Serie Staffeln hat)
function mitStaffeln(baende, kopf, eintrag) {
  if (!baende.some((b) => b.staffel)) return baende.map(eintrag).join("");
  let html = "", letzte = null;
  for (const b of baende) {
    if (b.staffel !== letzte) {
      letzte = b.staffel;
      const anzahl = baende.filter((x) => x.staffel === letzte).length;
      html += kopf(`${letzte ? staffelText(letzte) : "Ohne Staffel"} · ${anzahl} ${anzahl === 1 ? "Band" : "Bände"}`);
    }
    html += eintrag(b);
  }
  return html;
}
const staffelAnzahl = (baende) => new Set(baende.map((b) => b.staffel).filter(Boolean)).size;
function codeHtml(code) {
  return `<span class="code">${esc(code)}</span>`;
}
function drucken(pfad, params = {}) {
  window.open(`/druck/${pfad}?` + new URLSearchParams(params), "_blank");
}
// Liefert null, wenn sich die Antwort seit dem letzten Mal nicht geändert hat –
// dann bleibt die Liste stehen, statt beim Tabwechsel neu aufgebaut zu werden.
const letzteAntwort = new Map();
async function getNeu(name, params = {}) {
  const res = await fetch(`/api/${name}?` + new URLSearchParams(params));
  const text = await res.text();
  let daten = {};
  try { daten = JSON.parse(text); } catch { /* leer lassen */ }
  if (!res.ok) { anmeldungNoetig(daten); throw new Error(daten.fehler || "Unbekannter Fehler"); }
  if (letzteAntwort.get(name) === text) return null;
  letzteAntwort.set(name, text);
  return daten;
}
// Lange Listen in Stücken zeichnen: erst SCHRITT Zeilen, weitere beim Herunterscrollen.
// behalten = so viele Zeilen wie vorher zeigen (z. B. nach dem Aufklappen einer Serie)
const SCHRITT = 100;
const mehrBeobachter = "IntersectionObserver" in window
  ? new IntersectionObserver((eintraege) => eintraege.forEach((e) => e.isIntersecting && e.target.weiter?.()), { rootMargin: "600px" })
  : null;
function stueckweise(tbody, mehr, liste, zeile, leerHtml, behalten = false) {
  const ziel = behalten ? Math.max(SCHRITT, mehr.gezeigt || 0) : SCHRITT;
  let n = 0;
  mehr.weiter = (anzahl = SCHRITT) => {
    if (n >= liste.length) return;
    const teil = liste.slice(n, n + anzahl);
    n += teil.length;
    mehr.gezeigt = n;
    tbody.insertAdjacentHTML("beforeend", teil.map(zeile).join(""));
    const rest = liste.length - n;
    mehr.classList.toggle("hidden", rest <= 0);
    if (rest > 0) mehr.innerHTML = `${n} von ${liste.length} angezeigt <button class="btn small secondary" type="button">Weitere anzeigen</button>`;
  };
  if (mehrBeobachter && !mehr.beobachtet) { mehrBeobachter.observe(mehr); mehr.beobachtet = true; }
  tbody.innerHTML = liste.length ? "" : leerHtml;
  mehr.classList.add("hidden");
  mehr.gezeigt = 0;
  mehr.weiter(ziel);
}
document.addEventListener("click", (e) => {
  const box = e.target.closest(".mehr");
  if (box && e.target.closest("button")) box.weiter?.();
});
async function versuche(fn) {
  try { return await fn(); } catch (e) { toast(e.message, true); }
}

// --- Navigation ---
const LADER = {
  scan: () => $("#scan-isbn").focus(),
  katalog: () => ladeKatalog(),
  regale: () => ladeRegale(),
  ausleihe: () => { ladeAusleihen(); ladeNamen(); (ausleihPerson ? $("#co-isbn") : $("#co-name")).focus(); },
  schueler: () => (schuelerAnsicht === "verlauf" ? ladePersonen() : ladeSchueler()),
  verwaltung: () => {
    if (ich?.rolle !== "buecherei") ladeBenutzer();
    ladeStatistik(); ladeCodesStatus(); ladeBackups();
    if (ich?.rolle === "admin") { ladeEinstellungen(); ladeLogoEinstellung().catch(() => {}); ladeMailEinstellungen(); }
  },
};
// Alte Lesezeichen weiter unterstützen
const ALTE_TABS = { personen: "schueler", statistik: "verwaltung", einstellungen: "verwaltung" };
const SEITEN_TITEL = { scan: "Bücher erfassen" };
function zeigeTab(name) {
  if (ALTE_TABS[name]) { if (name === "personen") zeigeSchuelerAnsicht("verlauf", false); name = ALTE_TABS[name]; }
  if (!LADER[name]) name = "ausleihe";
  if (!ich) name = "katalog";
  if (name === "regale" && !funktionenAn.regale) name = "ausleihe";
  document.querySelectorAll("nav button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $("#seiten-titel").textContent = SEITEN_TITEL[name] || $(`nav button[data-tab="${name}"]`).textContent;
  document.querySelectorAll("main > section").forEach((s) => s.classList.toggle("active", s.id === "tab-" + name));
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  LADER[name]();
}
$("#nav").addEventListener("click", (e) => { const b = e.target.closest("button[data-tab]"); if (b) zeigeTab(b.dataset.tab); });
window.addEventListener("hashchange", () => zeigeTab(location.hash.slice(1)));

async function ladeInfo() {
  info = await get("info");
  $("#bib-name").textContent = info.bib_name + (info.schulname ? " · " + info.schulname : "");
  $("#version").textContent = "Version " + info.version;
  $("#co-tage").placeholder = info.standard_leihdauer;
  $("#einraeumen-bestaetigen").checked = info.einraeumen_bestaetigen;
  setzeKategorien(info.kategorien);
}

// --- Scannen ---
function logEintrag(html) {
  const log = $("#scan-log");
  if (log.querySelector(".sub")) log.innerHTML = "";
  const zeit = new Date().toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
  log.insertAdjacentHTML("afterbegin", `<li><span class="time">${zeit}</span><span>${html}</span></li>`);
  while (log.children.length > 15) log.lastChild.remove();
}

function zeigeNeuesBuch(isbn, daten, fehlend, hinweis) {
  const form = $("#new-book-form");
  form.reset();
  form.code.value = wartenderCode || "";
  form.isbn.value = isbn || "";
  form.isbn.readOnly = Boolean(isbn);
  for (const f of FELDER) {
    const wert = daten?.[f] ?? "";
    form[f].value = LEERWERTE.includes(wert) ? "" : wert;
    form[f].classList.toggle("missing", fehlend.includes(f));
  }
  if (festeKategorie) {
    form.genre.value = mitFesterKategorie(form.genre.value);
    form.genre.classList.remove("missing");
    fehlend = fehlend.filter((f) => f !== "genre");
  }
  // Feste Regal-Kategorie geht vor, sonst der Vorschlag aus dem Genre
  katWahl(form.kategorie, (katFinden(festeRegalKategorie) && festeRegalKategorie) || daten?.kategorie || "");
  for (const f of [...SERIEN_FELDER, "beschreibung", "cover_url"]) form[f].value = daten?.[f] ?? "";
  staffelAuswahl(form);
  if (!katalogGeladen) katalogHolen().then(() => staffelAuswahl(form)).catch(() => {});
  form.nachgeladen.value = daten ? "1" : "";
  const vorschau = $("#nb-vorschau");
  vorschau.classList.toggle("hidden", !daten);
  if (daten) {
    $("#nb-cover-feld").value = "";
    $("#nb-cover-link").classList.add("hidden");
    zeigeCover(vorschau.querySelector(".cover-box"), { ...daten, isbn }, (da) => { if (!da) $("#nb-cover-link").classList.remove("hidden"); });
    $("#nb-beschreibung").textContent = daten.beschreibung || "Keine Beschreibung gefunden.";
  }
  $("#new-book-title").textContent = daten ? (daten.titel || "Neues Buch") : "Neues Buch eintragen";
  $("#new-book-hint").textContent = hinweis;
  $("#new-book-card").classList.remove("hidden");
  // Ohne ISBN → ISBN-Feld, bei fehlenden Angaben → erstes fehlendes Feld, sonst → Speichern ([Enter] speichert)
  (!isbn ? form.isbn : fehlend.length ? form[fehlend[0]] : $("#nb-save")).focus();
}

// Großer Hinweis unter dem Scan-Feld: Wo gehört das Buch hin?
function zeigePlatz(b) {
  const box = $("#platz-box");
  if (!funktionenAn.regale) { box.classList.add("hidden"); return; }
  const platz = b.standort_soll || b.standort;
  box.classList.toggle("warn", !platz);
  if (platz) {
    const geplant = Boolean(b.standort_soll) && info?.einraeumen_bestaetigen;
    box.innerHTML = `${IK_ORT}„${esc(b.titel)}“ gehört nach <b>${esc(platz)}</b>`
      + (geplant ? ` <button class="btn small" type="button" id="platz-ok" data-isbn="${esc(b.isbn)}" style="margin-left:8px">✓ Steht drin</button>` : "")
      + (b.umstellen ? `<div class="sub">Dafür ${b.umstellen === 1 ? "muss 1 anderes Buch" : `müssen ${b.umstellen} andere Bücher`} umgestellt werden (siehe Tab „Regale“).</div>` : "");
  } else if (b.kein_platz === "voll") {
    box.textContent = `Für „${b.titel}“ ist in den passenden Regalen kein Platz mehr. Lege im Tab „Regale“ ein Fach oder Regal dazu.`;
  } else if (b.kein_platz === "kein_regal") {
    box.textContent = `Für das Genre von „${b.titel}“ gibt es noch kein Regal. Lege im Tab „Regale“ eins an (oder eins ohne Regal-Kategorie für alle übrigen Bücher).`;
  } else {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
}

$("#platz-box").addEventListener("click", (e) => {
  const knopf = e.target.closest("#platz-ok");
  if (!knopf) return;
  versuche(async () => {
    await post("buecher_eingeraeumt", { isbns: [knopf.dataset.isbn] });
    toast("Als eingeräumt gespeichert");
    knopf.replaceWith(Object.assign(document.createElement("span"), { textContent: " ✓ eingeräumt" }));
    $("#scan-isbn").focus();
  });
});
$("#einraeumen-bestaetigen").addEventListener("change", (e) => versuche(async () => {
  const r = await post("einraeumen_bestaetigen", { an: e.target.checked });
  info.einraeumen_bestaetigen = r.an;
  toast(r.an ? "Neue Bücher bleiben geplant, bis du sie bestätigst" : "Neue Bücher gelten sofort als eingeräumt");
  $("#scan-isbn").focus();
}));

// Versteckt: Tippen auf „Bücher scannen“ öffnet ein Feld für eine feste Kategorie.
// Sie kommt bei jedem neuen Buch vorne ins Genre, bis sie wieder ausgeschaltet wird (gemerkt in diesem Browser).
let festeKategorie = speicherLesen("scanbook-feste-kategorie", "");
let festeRegalKategorie = speicherLesen("scanbook-feste-regal-kategorie", "");
function festeKategorien() {
  return festeKategorie.split(",").map((g) => g.trim()).filter(Boolean);
}
function mitFesterKategorie(genre) {
  const feste = festeKategorien();
  const klein = feste.map((g) => g.toLowerCase());
  const rest = genre.split(",").map((g) => g.trim()).filter((g) => g && !klein.includes(g.toLowerCase()));
  return [...feste, ...rest].join(", ");
}
function zeigeFesteKategorie() {
  const box = $("#kategorie-box");
  const regalKat = katFinden(festeRegalKategorie);
  box.classList.toggle("hidden", !festeKategorie && !regalKat);
  const teile = [];
  if (regalKat) teile.push(`Regal-Kategorie <b class="kat-name">${katPunkt(regalKat.name)}${esc(regalKat.name)}</b>`);
  if (festeKategorie) teile.push(`Genre <b>${esc(festeKategorie)}</b>`);
  if (teile.length) box.innerHTML = `Fest für jedes neue Buch: ${teile.join(" und ")}.
    <button class="btn small secondary" type="button" id="kategorie-aus" style="margin-left:8px">Aus</button>`;
}
function setzeFesteKategorie(wert, regalKat = "") {
  festeKategorie = wert;
  festeKategorie = festeKategorien().join(", ");
  festeRegalKategorie = regalKat;
  speicherSchreiben("scanbook-feste-kategorie", festeKategorie);
  speicherSchreiben("scanbook-feste-regal-kategorie", festeRegalKategorie);
  zeigeFesteKategorie();
  const was = [festeRegalKategorie && `Kategorie „${festeRegalKategorie}“`, festeKategorie && `Genre „${festeKategorie}“`].filter(Boolean);
  toast(was.length ? `${was.join(" und ")} gilt jetzt für jedes neue Buch` : "Feste Kategorie aus");
  $("#scan-isbn").focus();
}
$("#scan-titel").addEventListener("click", () => {
  const form = $("#kategorie-form");
  form.classList.toggle("hidden");
  if (!form.classList.contains("hidden")) {
    $("#kategorie-feld").value = festeKategorie;
    katWahl($("#feste-regal-kategorie"), festeRegalKategorie, "Feste Regal-Kategorie: keine");
    $("#feste-regal-kategorie").focus();
  }
});
$("#kategorie-form").addEventListener("submit", (e) => {
  e.preventDefault();
  e.target.classList.add("hidden");
  setzeFesteKategorie($("#kategorie-feld").value, $("#feste-regal-kategorie").value);
});
$("#kategorie-box").addEventListener("click", (e) => {
  if (e.target.id === "kategorie-aus") setzeFesteKategorie("", "");
});
zeigeFesteKategorie();

function schliesseNeuesBuch() {
  $("#new-book-card").classList.add("hidden");
  setzeWartendenCode(null);
  $("#scan-isbn").focus();
}

// Eigenes Etikett gescannt, das ScanBook noch nicht kennt: das nächste gescannte Buch bekommt diesen Code
let wartenderCode = null;
function setzeWartendenCode(code) {
  wartenderCode = code;
  const box = $("#code-box");
  box.classList.toggle("hidden", !code);
  if (code) box.innerHTML = `Neuer Mediencode ${codeHtml(code)}. Jetzt die <b>ISBN des Buchs</b> scannen, um ihn zuzuordnen.
    <button class="btn small secondary" type="button" id="code-abbrechen" style="margin-left:8px">Abbrechen</button>`;
}
$("#code-box").addEventListener("click", (e) => {
  if (e.target.id === "code-abbrechen") { setzeWartendenCode(null); $("#scan-isbn").focus(); }
});

$("#scan-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const feld = $("#scan-isbn");
  const isbn = feld.value.trim();
  if (!isbn) return;
  feld.value = "";
  versuche(async () => {
    feld.disabled = true;
    try {
      const r = await post("scan", { isbn, code: wartenderCode || "" });
      if (r.status === "neuer_code") {
        setzeWartendenCode(r.code);
      } else if (r.status === "exemplar") {
        const b = r.buch;
        toast(`${r.code} gehört zu „${b.titel}“`);
        logEintrag(`${codeHtml(r.code)} ist ein Exemplar von <b>${esc(b.titel)}</b>${b.standort && funktionenAn.regale ? ` · ${IK_ORT}${esc(b.standort)}` : ""}`);
        zeigePlatz(b);
      } else if (r.status === "zugeordnet") {
        const b = r.buch;
        setzeWartendenCode(null);
        toast(`${r.code} → „${b.titel}“` + (r.aufgestockt ? `, neues Exemplar, jetzt ${b.anzahl_gesamt}×` : ""));
        logEintrag(`${codeHtml(r.code)} → <b>${esc(b.titel)}</b>` + (r.aufgestockt ? ` (neues Exemplar, ${b.anzahl_gesamt}×)` : " (vorhandenes Exemplar)"));
        zeigePlatz(b);
        ladeCodesStatus();
      } else if (r.status === "aufgestockt") {
        const b = r.buch;
        toast(`„${b.titel}“ aufgestockt, jetzt ${b.anzahl_gesamt}×`);
        logEintrag(`<b>${esc(b.titel)}</b> aufgestockt (${b.anzahl_verfuegbar}/${b.anzahl_gesamt} verfügbar)${b.standort && funktionenAn.regale ? ` · ${IK_ORT}${esc(b.standort)}` : ""}`);
        zeigePlatz(b);
      } else if (r.daten) {
        zeigeNeuesBuch(r.isbn, r.daten, r.fehlend,
          (r.fehlend.length ? "Gefunden! Gelb markierte Angaben fehlen, du kannst sie ergänzen. [Enter] speichert." : "Gefunden! Bitte kurz prüfen. [Enter] speichert.")
          + (r.code ? ` Das Exemplar bekommt den Mediencode ${r.code}.` : ""));
      } else {
        zeigeNeuesBuch(r.isbn, null, ["titel"], "Dieses Buch wurde online nicht gefunden. Bitte die Daten von Hand eintragen.");
      }
    } finally {
      feld.disabled = false;
      if ($("#new-book-card").classList.contains("hidden")) feld.focus();
    }
  });
});

$("#manual-btn").addEventListener("click", () => zeigeNeuesBuch("", null, [], "ISBN und Buchdaten von Hand eintragen."));
$("#nb-cancel").addEventListener("click", schliesseNeuesBuch);
$("#new-book-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const b = await post("book_create", formDaten(e.target));
    toast(`„${b.titel}“ gespeichert`);
    if (wartenderCode) ladeCodesStatus();
    const platz = funktionenAn.regale ? b.standort_soll || b.standort : "";
    logEintrag(`<b>${esc(b.titel)}</b> neu hinzugefügt (${b.anzahl_gesamt}×)${platz ? ` · ${IK_ORT}${esc(platz)}` : ""}`
      + (b.umstellen && funktionenAn.regale ? ` · ${b.umstellen} ${b.umstellen === 1 ? "Buch" : "Bücher"} umstellen (Tab „Regale“)` : ""));
    zeigePlatz(b);
    schliesseNeuesBuch();
    if (b.serie) katalogHolen().catch(() => {});
  });
});

// --- Mediencodes & Etiketten ---
async function ladeCodesStatus() {
  const st = await get("codes_status").catch(() => null);
  if (!st) return;
  const teile = [`${st.mit_code} Exemplar${st.mit_code === 1 ? " hat" : "e haben"} einen Mediencode`];
  if (st.ohne_code) teile.push(`${st.ohne_code} noch keinen`);
  if (st.ungedruckt) teile.push(`${st.ungedruckt} Etikett${st.ungedruckt === 1 ? "" : "en"} noch nicht gedruckt`);
  $("#codes-status").textContent = teile.join(", ") + ".";
  $("#codes-erzeugen").disabled = !st.ohne_code;
  $("#etiketten-drucken").disabled = !st.ungedruckt;
}
$("#codes-erzeugen").addEventListener("click", () => {
  if (!confirm("Mediencodes für alle Exemplare ohne Code erzeugen?")) return;
  versuche(async () => {
    const r = await post("codes_erzeugen");
    toast(`${r.codes.length} Mediencode${r.codes.length === 1 ? "" : "s"} erzeugt`);
    ladeCodesStatus();
  });
});
$("#etiketten-drucken").addEventListener("click", () => {
  const frei = prompt("Wie viele Etiketten auf dem ersten Bogen sind schon verbraucht? (0 = neuer Bogen)", "0");
  if (frei === null) return;
  drucken("etiketten", { frei });
  setTimeout(ladeCodesStatus, 4000);
});

// --- Katalog ---
const offeneSerien = new Set();
$("#serien-gruppieren").checked = speicherLesen("serienGruppieren", "1") === "1";

function buchZeile(b, alsBand = false) {
  const titel = alsBand
    ? `${b.band ? `<span class="band-nr">${esc(b.band)}</span>` : ""}<b>${esc(b.titel)}</b>`
    : `<b>${esc(b.titel)}</b>${b.serie ? `<div class="serie-tag">${esc(serieText(b.serie, b.band, b.staffel))}</div>` : ""}`;
  const verlag = !alsBand && b.verlag && !LEERWERTE.includes(b.verlag) ? `${esc(b.verlag)} · ` : "";
  return `
      <tr class="clickable${alsBand ? " band-zeile" : ""}" data-isbn="${esc(b.isbn)}">
        <td class="titel-zelle">${titel}<div class="sub">${verlag}${esc(b.isbn)}</div>${b.standort ? `<div class="ort-mobil">${ortHtml(b.standort, b.geplant)}</div>` : ""}</td>
        <td>${esc(b.autor)}</td>
        <td class="num">${esc(b.jahr)}</td>
        <td>${katGenreHtml(b.kategorie, b.genre)}</td>
        <td class="f-regale">${ortHtml(b.standort, b.geplant)}</td>
        <td class="num"><span class="badge ${b.verfuegbar > 0 ? "ok" : "danger"}">${b.verfuegbar} von ${b.gesamt}</span></td>
      </tr>`;
}
function katGenreHtml(kategorie, genre) {
  const g = LEERWERTE.includes(genre) ? "" : genre;
  if (!kategorie) return esc(g);
  return `<span class="kat-name">${katPunkt(kategorie)}${esc(kategorie)}</span>${g ? `<span class="genre-klein">${esc(g)}</span>` : ""}`;
}
function ortHtml(text, geplant = false) {
  if (!text || !funktionenAn.regale) return "";
  return `<span class="ort${geplant ? " geplant" : ""}" title="${geplant ? "Geplanter Platz, noch nicht eingeräumt" : "Steht hier im Regal"}">${IK_ORT}${esc(text)}${geplant ? " (geplant)" : ""}</span>`;
}
// Serie: ein gemeinsamer Platz, sonst das Regal oder „mehrere Regale“
function serienOrt(baende) {
  const orte = [...new Set(baende.map((b) => b.standort).filter(Boolean))];
  if (orte.length <= 1) return ortHtml(orte[0] || "", baende.some((b) => b.standort && b.geplant));
  const regale = [...new Set(baende.map((b) => b.regal).filter(Boolean))];
  return ortHtml(regale.length === 1 ? `${regale[0]}, mehrere Fächer` : "mehrere Regale");
}

function serienZeilen(g, offen) {
  const autoren = [...new Set(g.baende.map((b) => b.autor))];
  const jahre = g.baende.map((b) => parseInt(b.jahr, 10)).filter((j) => !Number.isNaN(j));
  const von = Math.min(...jahre), bis = Math.max(...jahre);
  const verfuegbar = g.baende.reduce((n, b) => n + b.verfuegbar, 0);
  const gesamt = g.baende.reduce((n, b) => n + b.gesamt, 0);
  const genres = [...new Set(g.baende.map((b) => b.genre).filter((x) => !LEERWERTE.includes(x)))];
  const kategorien = [...new Set(g.baende.map((b) => b.kategorie).filter(Boolean))];
  return `
      <tr class="clickable serie-zeile${offen ? " offen" : ""}" data-serie="${esc(g.schluessel)}">
        <td class="titel-zelle"><span class="pfeil">▸</span> <b>${esc(g.serie)}</b><div class="sub">${g.baende.length} Bände${staffelAnzahl(g.baende) > 1 ? ` · ${staffelAnzahl(g.baende)} Staffeln` : ""} · ${offen ? "zuklappen" : "aufklappen"}</div></td>
        <td>${esc(autoren.length > 2 ? autoren.slice(0, 2).join(", ") + " u. a." : autoren.join(", "))}</td>
        <td class="num">${jahre.length ? (von === bis ? von : `${von}–${bis}`) : ""}</td>
        <td>${katGenreHtml(kategorien[0] || "", genres.length > 1 ? genres[0] + " …" : genres[0] || "")}</td>
        <td class="f-regale">${serienOrt(g.baende)}</td>
        <td class="num"><span class="badge ${verfuegbar > 0 ? "ok" : "danger"}">${verfuegbar} von ${gesamt}</span></td>
      </tr>` + (offen ? mitStaffeln(g.baende, (t) => `<tr class="staffel-zeile"><td colspan="6">${esc(t)}</td></tr>`, (b) => buchZeile(b, true)) : "");
}

// Cover-Ansicht: gemaltes Cover in der Farbe des Genres, darüber das echte, sobald es geladen ist
const COVER_FARBEN = [["#5a3d9a", "#8e5ccf"], ["#d65a2e", "#f29a52"], ["#1f86b5", "#4cc3e8"], ["#2b2d42", "#55597a"], ["#2e8b57", "#5cc189"],
  ["#b83227", "#e2665a"], ["#7a6650", "#a8907a"], ["#1d4e89", "#3a7bd5"], ["#a83c66", "#e07a9f"], ["#2f6f69", "#5faea4"]];
function coverFarbe(text) {
  let h = 0;
  for (const z of String(text).toLowerCase()) h = (h * 31 + z.codePointAt(0)) >>> 0;
  const [c1, c2] = COVER_FARBEN[h % COVER_FARBEN.length];
  return `--c1:${c1};--c2:${c2}`;
}
function coverHtml(b, titel, autor, band = "") {
  const genre = LEERWERTE.includes(b.genre) ? "" : b.genre;
  const [erste, ...weitere] = coverQuellen(b);
  const bild = erste ? `<img src="${esc(erste)}" data-quellen="${esc(weitere.join(" "))}" alt="" loading="lazy" onerror="coverWeiter(this)" onload="if (this.naturalWidth < 20) coverWeiter(this)">` : "";
  return `<div class="cover${band ? " mit-band" : ""}" style="${coverFarbe(genre || titel)}"><div class="cover-text"><span class="cover-titel">${esc(titel)}</span><span class="cover-autor">${esc(autor)}</span></div>${bild}${band ? `<span class="cover-band">${esc(band)}</span>` : ""}</div>`;
}
function buchKachel(b, alsBand = false) {
  const da = b.verfuegbar > 0 ? `${b.verfuegbar} von ${b.gesamt} da` : "alle ausgeliehen";
  return `
      <button class="kachel${alsBand ? " band" : ""}" type="button" data-isbn="${esc(b.isbn)}" title="${esc(b.titel)}">
        ${coverHtml(b, b.titel, b.autor, b.band ? `${!alsBand && /^\d+$/.test(b.staffel) ? `St. ${b.staffel} · ` : ""}Bd. ${b.band}` : "")}
        <div class="kachel-titel">${katPunkt(b.kategorie)}${esc(b.titel)}</div>
        <div class="kachel-sub"><i class="punkt${b.verfuegbar > 0 ? "" : " weg"}"></i>${da}</div>
        ${b.standort && funktionenAn.regale ? `<div class="kachel-sub" title="${esc(b.standort)}">${IK_ORT}${esc(b.standort)}${b.geplant ? " (geplant)" : ""}</div>` : ""}
      </button>`;
}
function serienKacheln(g, offen) {
  const verfuegbar = g.baende.reduce((n, b) => n + b.verfuegbar, 0);
  const gesamt = g.baende.reduce((n, b) => n + b.gesamt, 0);
  const erster = g.baende[0];
  return `
      <button class="kachel serie" type="button" data-serie="${esc(g.schluessel)}" title="${esc(g.serie)}">
        <div class="stapel" style="${coverFarbe(g.serie)}">${coverHtml({ ...erster, genre: "" }, g.serie, erster.autor, `${g.baende.length} Bände`)}</div>
        <div class="kachel-titel">${katPunkt(erster.kategorie)}${esc(g.serie)}</div>
        <div class="kachel-sub"><i class="punkt${verfuegbar > 0 ? "" : " weg"}"></i>${verfuegbar} von ${gesamt} da · ${offen ? "zuklappen" : "aufklappen"}</div>
      </button>` + (offen ? mitStaffeln(g.baende, (t) => `<div class="staffel-trenner">${esc(t)}</div>`, (b) => buchKachel(b, true)) +
        (staffelAnzahl(g.baende) ? `<div class="staffel-trenner ende"></div>` : "") : "");
}

// Der Katalog wird einmal geladen und dann im Browser durchsucht – das geht ohne Wartezeit
let katalog = [], katalogGeladen = false, katalogFilter = "alle", regalFilter = "alle", kategorieFilter = "alle";
let katalogAnsicht = speicherLesen("katalogAnsicht", "cover") === "liste" ? "liste" : "cover";
const katalogZiel = () => $(katalogAnsicht === "cover" ? "#katalog-wand" : "#katalog-body");
// Suchtext vereinheitlichen: Groß/Klein, Umlaute (ü = ue), Akzente, ß, Bindestriche und Satzzeichen.
// Daten aus der DNB kommen oft „zerlegt“ (u + Trema statt ü) – ohne normalize() findet „Müller“ sie nicht.
function suchForm(text, umlautAlsE = true) {
  return String(text ?? "").normalize("NFD").toLowerCase()
    .replace(/([aou])\u0308/g, umlautAlsE ? "$1e" : "$1")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/ß/g, "ss")
    .replace(/[-\u2010-\u2015'\u2018\u2019`´.]/g, "")
    .replace(/[^\p{L}\p{N}]+/gu, " ");
}
// „Müller“ steht im Suchtext als „mueller“ und „muller“ – so passt jede Schreibweise
function suchText(b) {
  if (b._such === undefined) {
    const roh = [b.titel, b.autoren, b.autor, b.kategorie, b.genre, b.isbn, b.verlag, b.serie, b.staffel && `staffel ${b.staffel}`, b.band && `band ${b.band}`, b.standort, b.codes].join(" ");
    const mitE = suchForm(roh);
    const ohneE = suchForm(roh, false);
    b._such = mitE === ohneE ? mitE : `${mitE} | ${ohneE}`;
  }
  return b._such;
}
function suchWorte(suche) {
  return suchForm(suche).split(" ").filter(Boolean);
}
function passtZurSuche(b, worte) {
  const text = suchText(b);
  return worte.every((w) => text.includes(w));
}
const passtZumFilter = (b) =>
  (katalogFilter === "alle" || (katalogFilter === "da" ? b.verfuegbar > 0 : b.verfuegbar === 0)) &&
  (regalFilter === "alle" || (regalFilter === "ohne" ? !b.regal : "r:" + b.regal === regalFilter)) &&
  (kategorieFilter === "alle" || (kategorieFilter === "ohne" ? !b.kategorie : b.kategorie.toLowerCase() === kategorieFilter));
function zeichneKatalog(behalten = false) {
  const suche = $("#katalog-suche").value.trim().toLowerCase();
  const worte = suchWorte(suche);
  zeichneRegalFilter();
  zeichneKategorieFilter();
  const treffer = worte.length ? katalog.filter((b) => passtZurSuche(b, worte)) : katalog;
  const liste = treffer.filter(passtZumFilter);
  // Ein aktiver Filter (z. B. ein Regal oder „Verfügbar“) versteckt sonst still Treffer – darauf hinweisen
  const versteckt = treffer.length - liste.length;
  const box = $("#katalog-versteckt");
  box.classList.toggle("hidden", !(worte.length && versteckt));
  if (worte.length && versteckt) {
    box.innerHTML = `<div class="grow">${versteckt} weitere${versteckt === 1 ? "r" : ""} Treffer ${versteckt === 1 ? "wird" : "werden"} durch den Filter ausgeblendet.</div>` +
      `<button class="btn small secondary" type="button" id="filter-zuruecksetzen">Überall suchen</button>`;
  }
  $("#katalog-anzahl").textContent = liste.length === katalog.length ? `${katalog.length} Titel` : `${liste.length} von ${katalog.length} Titeln`;
  const weg = katalog.filter((b) => b.verfuegbar === 0).length;
  $("#katalog-filter").innerHTML = [["alle", "Alle"], ["da", "Verfügbar"], ["weg", `Alle ausgeliehen${weg ? ` · ${weg}` : ""}`]]
    .map(([k, t]) => `<button class="chip ${k === katalogFilter ? "active" : ""}" type="button" data-filter="${k}">${t}</button>`).join("");
  let eintraege = liste;
  if ($("#serien-gruppieren").checked) {
    // Bände einer Serie an der Stelle des ersten Bandes zusammenfassen
    const gruppen = new Map();
    eintraege = [];
    for (const b of liste) {
      const schluessel = b.serie.trim().toLowerCase();
      if (!schluessel) { eintraege.push(b); continue; }
      if (!gruppen.has(schluessel)) {
        const g = { schluessel, serie: b.serie, baende: [] };
        gruppen.set(schluessel, g);
        eintraege.push(g);
      }
      gruppen.get(schluessel).baende.push(b);
    }
    eintraege = eintraege.map((e) => (e.baende && e.baende.length === 1 ? e.baende[0] : e));
  }
  const wand = katalogAnsicht === "cover";
  $("#katalog-tabelle").classList.toggle("hidden", wand);
  $("#katalog-wand").classList.toggle("hidden", !wand);
  $("#katalog-ansicht").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.ansicht === katalogAnsicht));
  const zeile = (e) => {
    if (!e.baende) return wand ? buchKachel(e) : buchZeile(e);
    e.baende.sort(nachBand);
    const offen = Boolean(suche) || offeneSerien.has(e.schluessel);
    return wand ? serienKacheln(e, offen) : serienZeilen(e, offen);
  };
  const hinweis = suche || katalogFilter !== "alle" || regalFilter !== "alle" || kategorieFilter !== "alle" ? "Keine Treffer." : "Der Katalog ist leer. Scanne dein erstes Buch unter „Erfassen“.";
  const leer = wand ? `<div class="empty">${hinweis}</div>` : `<tr><td colspan="6" class="empty">${hinweis}</td></tr>`;
  $(wand ? "#katalog-body" : "#katalog-wand").innerHTML = "";
  stueckweise(katalogZiel(), $("#katalog-mehr"), eintraege, zeile, leer, behalten);
}

// Regal-Filter: nur sichtbar, wenn Regale angelegt sind; Reihenfolge wie im Tab „Regale“
function zeichneRegalFilter() {
  const regale = [...new Map(katalog.filter((b) => b.regal).map((b) => [b.regal, b.regal_nr])).entries()]
    .sort((a, b) => a[1] - b[1]).map(([name]) => name);
  if (regalFilter.startsWith("r:") && !regale.includes(regalFilter.slice(2))) regalFilter = "alle";
  const ohne = katalog.filter((b) => !b.regal).length;
  if (regalFilter === "ohne" && !ohne) regalFilter = "alle";
  const box = $("#regal-filter");
  box.classList.toggle("hidden", !regale.length);
  if (!regale.length) return;
  const chips = [["alle", "Alle Regale"], ...regale.map((r) => ["r:" + r, r]), ...(ohne ? [["ohne", `Ohne Platz · ${ohne}`]] : [])];
  box.innerHTML = chips.map(([k, t]) =>
    `<button class="chip ${k === regalFilter ? "active" : ""}" type="button" data-regal="${esc(k)}">${esc(t)}</button>`).join("");
}

// Kategorie-Filter: Auswahlmenü mit Anzahl Bücher je Kategorie (nur, wenn es Kategorien gibt)
function zeichneKategorieFilter() {
  const sel = $("#katalog-kategorie");
  const zahl = new Map();
  for (const b of katalog) { const k = (b.kategorie || "").toLowerCase(); zahl.set(k, (zahl.get(k) || 0) + 1); }
  const namen = [...kategorienListe.map((k) => k.name)];
  for (const b of katalog) if (b.kategorie && !namen.some((n) => n.toLowerCase() === b.kategorie.toLowerCase())) namen.push(b.kategorie);
  const zeigen = namen.length > 0 && katalog.length > 0;
  sel.classList.toggle("hidden", !zeigen);
  if (!zeigen) { kategorieFilter = "alle"; return; }
  const ohne = zahl.get("") || 0;
  sel.innerHTML = `<option value="alle">Alle Kategorien</option>` +
    namen.map((n) => `<option value="${esc(n.toLowerCase())}">● ${esc(n)} · ${zahl.get(n.toLowerCase()) || 0}</option>`).join("") +
    (ohne ? `<option value="ohne">Ohne Kategorie · ${ohne}</option>` : "");
  if (![...sel.options].some((o) => o.value === kategorieFilter)) kategorieFilter = "alle";
  sel.value = kategorieFilter;
  sel.style.color = katFarbe(kategorieFilter) || "";
}

// Vorschläge für das Serien-Feld, damit derselbe Name immer gleich geschrieben wird
function setzeSerienListe(buecher) {
  const serien = [...new Set(buecher.map((b) => b.serie).filter(Boolean))].sort((a, b) => a.localeCompare(b, "de"));
  $("#serien-liste").innerHTML = serien.map((s) => `<option value="${esc(s)}">`).join("");
}

// Staffel-Auswahl: zeigt die Staffeln, die es in der eingetragenen Serie schon gibt, plus „Neue Staffel …“
function staffelnVon(serie) {
  const name = serie.trim().toLowerCase();
  return [...new Set(katalog.filter((b) => b.staffel && b.serie.trim().toLowerCase() === name).map((b) => b.staffel))];
}
function staffelAuswahl(form) {
  const wahl = form.querySelector(".staffel-wahl"), feld = form.staffel;
  const serie = form.serie.value.trim(), aktuell = feld.value.trim();
  const liste = staffelnVon(serie);
  if (aktuell && !liste.includes(aktuell)) liste.push(aktuell);
  liste.sort((a, b) => nachStaffel({ staffel: a }, { staffel: b }));
  wahl.innerHTML = `<option value="">${serie ? "Keine Staffel" : "Erst eine Serie eintragen"}</option>` +
    liste.map((s) => `<option value="${esc(s)}">${esc(staffelText(s))}</option>`).join("") +
    `<option value="__neu">＋ Neue Staffel …</option>`;
  wahl.disabled = !serie;
  wahl.value = aktuell;
  feld.classList.add("hidden");
}
for (const form of [$("#new-book-form"), $("#edit-form")]) {
  const wahl = form.querySelector(".staffel-wahl");
  wahl.addEventListener("change", () => {
    const neu = wahl.value === "__neu";
    form.staffel.value = neu ? "" : wahl.value;
    form.staffel.classList.toggle("hidden", !neu);
    if (neu) form.staffel.focus();
  });
  form.serie.addEventListener("input", () => {
    // Eine Staffel gehört zur Serie: passt sie nicht zur neuen Serie, wird sie geleert
    if (!form.staffel.classList.contains("hidden")) return;
    if (!staffelnVon(form.serie.value).includes(form.staffel.value)) form.staffel.value = "";
    staffelAuswahl(form);
  });
}

async function katalogHolen() {
  const neu = await getNeu("books");
  if (!neu) return false;
  katalog = neu;
  katalogGeladen = true;
  setzeSerienListe(katalog);
  return true;
}
async function ladeKatalog() {
  if (katalogGeladen) zeichneKatalog(true);  // sofort zeigen, was schon da ist, dann still abgleichen
  await versuche(async () => {
    if (await katalogHolen() || !katalogZiel().children.length) zeichneKatalog(true);
  });
  if (ich) zeigeNachladen(await get("refresh_status").catch(() => null));
}
$("#katalog-suche").addEventListener("input", debounce(() => zeichneKatalog(), 120));
$("#katalog-versteckt").addEventListener("click", (e) => {
  if (!e.target.closest("#filter-zuruecksetzen")) return;
  katalogFilter = "alle";
  regalFilter = "alle";
  kategorieFilter = "alle";
  zeichneKatalog();
});
$("#katalog-kategorie").addEventListener("change", (e) => {
  kategorieFilter = e.target.value;
  zeichneKatalog();
});
$("#katalog-filter").addEventListener("click", (e) => {
  if (!e.target.dataset.filter) return;
  katalogFilter = e.target.dataset.filter;
  zeichneKatalog();
});
$("#regal-filter").addEventListener("click", (e) => {
  const chip = e.target.closest("[data-regal]");
  if (!chip) return;
  regalFilter = chip.dataset.regal;
  zeichneKatalog();
});
$("#serien-gruppieren").addEventListener("change", (e) => {
  speicherSchreiben("serienGruppieren", e.target.checked ? "1" : "0");
  zeichneKatalog();
});
$("#katalog-ansicht").addEventListener("click", (e) => {
  const knopf = e.target.closest("[data-ansicht]");
  if (!knopf || knopf.dataset.ansicht === katalogAnsicht) return;
  katalogAnsicht = knopf.dataset.ansicht;
  speicherSchreiben("katalogAnsicht", katalogAnsicht);
  zeichneKatalog(true);
});
$("#katalog-wand").addEventListener("click", (e) => {
  const serie = e.target.closest("[data-serie]");
  if (serie) {
    const s = serie.dataset.serie;
    offeneSerien.has(s) ? offeneSerien.delete(s) : offeneSerien.add(s);
    zeichneKatalog(true);
    return;
  }
  const kachel = e.target.closest("[data-isbn]");
  if (kachel) oeffneVorschau(kachel.dataset.isbn);
});
$("#katalog-body").addEventListener("click", (e) => {
  const serie = e.target.closest("tr[data-serie]");
  if (serie) {
    const s = serie.dataset.serie;
    offeneSerien.has(s) ? offeneSerien.delete(s) : offeneSerien.add(s);
    zeichneKatalog(true);
    return;
  }
  const zeile = e.target.closest("tr[data-isbn]");
  if (zeile) oeffneVorschau(zeile.dataset.isbn);
});

// --- Fehlende Angaben für den ganzen Katalog nachladen ---
let nachladenTimer = null;
function zeigeNachladen(st) {
  const box = $("#nachladen-box");
  if (!st) return;
  clearTimeout(nachladenTimer);
  const balken = $("#nachladen-balken");
  if (st.laeuft) {
    box.classList.remove("hidden");
    balken.classList.remove("hidden");
    balken.firstElementChild.style.width = `${st.gesamt ? Math.round(100 * st.erledigt / st.gesamt) : 0}%`;
    $("#nachladen-text").textContent = `Lade Cover, Beschreibung und Serie … ${st.erledigt} von ${st.gesamt}` + (st.titel ? ` (zuletzt: ${st.titel})` : "");
    $("#nachladen-btn").disabled = true;
    nachladenTimer = setTimeout(async () => {
      const neu = await get("refresh_status").catch(() => null);
      if (neu && !neu.laeuft) {
        toast(neu.fehler ? `Nachladen abgebrochen: ${neu.fehler}`
          : `Fertig: ${neu.gesamt} Bücher geprüft, bei ${neu.ergaenzt} Angaben ergänzt.`
            + (neu.offen ? ` Bei ${neu.offen} war eine Quelle nicht erreichbar, später noch einmal versuchen.` : ""), Boolean(neu.fehler));
        if ($("#tab-katalog").classList.contains("active")) { ladeKatalog(); return; }
      }
      zeigeNachladen(neu);
    }, 1500);
    return;
  }
  balken.classList.add("hidden");
  $("#nachladen-btn").disabled = false;
  box.classList.toggle("hidden", !st.offen);
  $("#nachladen-text").textContent = st.offen === 1
    ? "Für 1 Buch wurden Cover, Beschreibung und Serie noch nicht gesucht."
    : `Für ${st.offen} Bücher wurden Cover, Beschreibung und Serie noch nicht gesucht. Deine eigenen Angaben bleiben dabei unverändert.`;
}
$("#nachladen-btn").addEventListener("click", () => versuche(async () => zeigeNachladen(await post("refresh_all"))));

// --- Buchvorschau ---
let aktuelleIsbn = null;
// --- Funktionen ein/aus ---
let funktionenAn = { regale: true, bufdi: true, mahnbriefe: true, mail: true };
const FUNKTION_NAMEN = [["regale", "Regale und Standorte"], ["bufdi", "Bücherei-Kraft mit Zugang bis zum 31.07."], ["mahnbriefe", "Mahnbriefe"], ["mail", "E-Mail-Erinnerungen"]];
function setzeFunktionen(f) {
  if (!f) return;
  funktionenAn = f;
  for (const [k] of FUNKTION_NAMEN) document.body.classList.toggle("aus-" + k, !f[k]);
  $("#funktionen-liste").innerHTML = FUNKTION_NAMEN.map(([k, t]) =>
    `<div class="funktion"><label class="check"><input type="checkbox" data-funktion="${k}"${f[k] ? " checked" : ""}> ${esc(t)}</label></div>`).join("");
  if (!f.regale && $("#tab-regale").classList.contains("active")) zeigeTab("ausleihe");
}
$("#funktionen-liste").addEventListener("change", (e) => {
  const k = e.target.dataset.funktion;
  if (!k) return;
  versuche(async () => {
    const d = await post("funktionen", { werte: { [k]: e.target.checked } });
    setzeFunktionen(d.funktionen);
    toast(`${FUNKTION_NAMEN.find(([n]) => n === k)[1]} ${d.funktionen[k] ? "eingeschaltet" : "ausgeschaltet"}`);
    if (katalogGeladen) ladeKatalog();
    if (ich && ich.rolle !== "buecherei") ladeBenutzer().catch(() => {});
  });
});
// Eigener Bildlink, nur sichtbar, wenn kein Cover gefunden wurde
$("#nb-cover-feld").addEventListener("input", debounce(() => {
  const form = $("#new-book-form"), url = $("#nb-cover-feld").value.trim();
  if (url && !/^https?:\/\/\S+$/.test(url)) return;
  form.cover_url.value = url;
  zeigeCover($("#nb-vorschau .cover-box"), { cover_url: url });
}, 400));
$("#pv-cover-link").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    await post("book_cover", { isbn: aktuelleIsbn, cover_url: $("#pv-cover-feld").value });
    toast("Cover gespeichert");
    await oeffneVorschau(aktuelleIsbn);
    if (katalogGeladen) ladeKatalog();
  });
});
async function oeffneVorschau(isbn) {
  await versuche(async () => {
    const b = await get("book", { isbn });
    aktuelleIsbn = isbn;
    const leer = (w) => !w || LEERWERTE.includes(w);
    $("#pv-cover-link").classList.add("hidden");
    $("#pv-cover-feld").value = "";
    zeigeCover($("#pv-cover"), { ...b, isbn }, (da) => { if (!da && aktuelleIsbn === isbn) $("#pv-cover-link").classList.remove("hidden"); });
    $("#pv-titel").textContent = b.titel;
    $("#pv-autor").textContent = leer(b.autoren) ? "Autor unbekannt" : b.autoren;
    $("#pv-bestand").innerHTML = `<span class="badge ${b.anzahl_verfuegbar > 0 ? "ok" : "danger"}">${b.anzahl_verfuegbar} von ${b.anzahl_gesamt} verfügbar</span>`;
    const daten = [
      ["Standort", !funktionenAn.regale ? "" : b.standort ? (b.standort_soll ? `${b.standort} (umstellen nach ${b.standort_soll})` : b.standort + (b.platz.fest ? " (fest)" : ""))
        : (b.standort_soll ? `${b.standort_soll} (noch nicht eingeräumt)` : "")],
      ["Serie", serieText(b.serie, b.band, b.staffel)], ["Regal-Kategorie", b.kategorie], ["Genre", b.genre], ["Verlag", b.verlag],
      ["Erschienen", b.erscheinungsjahr], ["ISBN", isbn],
    ].filter(([, w]) => !leer(w));
    $("#pv-daten").innerHTML = daten.map(([k, w]) => `<dt>${k}</dt><dd>${esc(w)}</dd>`).join("");
    const beschreibung = $("#pv-beschreibung");
    beschreibung.textContent = b.beschreibung || (b.nachgeladen
      ? "Keine Beschreibung gefunden. Unter „Bearbeiten“ kannst du selbst eine eintragen."
      : "Noch keine Beschreibung. „Daten online nachladen“ sucht danach.");
    beschreibung.classList.toggle("leer", !b.beschreibung);

    const baende = b.serie_baende || [];
    $("#pv-baende-block").classList.toggle("hidden", baende.length < 2);
    $("#pv-baende-titel").textContent = `${b.serie}: ${baende.length} Bände im Katalog`;
    $("#pv-baende").innerHTML = mitStaffeln(baende, (t) => `<li class="staffel-kopf">${esc(t)}</li>`, (x) => `
      <li data-isbn="${esc(x.isbn)}" class="${x.isbn === isbn ? "aktuell" : ""}">
        <span class="band-nr">${esc(x.band || "–")}</span><span>${esc(x.titel)}</span>
        <span class="badge ${x.verfuegbar > 0 ? "ok" : "danger"}">${x.verfuegbar}/${x.gesamt}</span>
      </li>`);

    $("#pv-ausleihen-block").classList.toggle("hidden", !b.ausleihen.length);
    $("#pv-ausleihen").innerHTML = b.ausleihen.map((a) =>
      `<li><span>${esc(a.name)}</span>${a.exemplar ? codeHtml(a.exemplar) : ""}<span class="time">bis ${deDatum(a.bis)}</span>${statusBadge(a.tage)}</li>`).join("");
    zeigeCodes(b);
    zeigeVorschauPlatz(b.platz);

    const dlg = $("#preview-dialog");
    if (!dlg.open) dlg.showModal();
    dlg.querySelector(".dlg-body").scrollTop = 0;
  });
}
$("#pv-close").addEventListener("click", () => $("#preview-dialog").close());

function zeigeVorschauPlatz(p) {
  $("#pv-platz-block").classList.toggle("hidden", !p.regale.length);
  if (!p.regale.length) return;
  fachAuswahl($("#pv-regal"), $("#pv-fach"), p.regale, p.ist || p.soll || [p.regale[0].id, 1]);
  $("#pv-freigeben").classList.toggle("hidden", !p.fest);
  $("#pv-platz-hint").textContent = p.fest
    ? "Selbst festgelegt: Das Buch bleibt in diesem Fach. „Wieder automatisch“ lässt ScanBook es wieder selbst einsortieren."
    : "Wähle ein Fach, um das Buch selbst dorthin zu stellen. ScanBook lässt es dann dort stehen und sortiert die übrigen Bücher drumherum.";
}
async function platzGeaendert(text) {
  toast(text);
  await oeffneVorschau(aktuelleIsbn);
  if (katalogGeladen) ladeKatalog();
  if ($("#tab-regale").classList.contains("active")) ladeRegale();
}
$("#pv-festlegen").addEventListener("click", () => versuche(async () => {
  const ziel = gewaehltesFach($("#pv-regal"), $("#pv-fach"));
  await post("buecher_festlegen", { isbns: [aktuelleIsbn], ...ziel });
  await platzGeaendert(`Steht jetzt in ${$("#pv-regal").selectedOptions[0].text}, Fach ${ziel.fach}`);
}));
$("#pv-freigeben").addEventListener("click", () => versuche(async () => {
  await post("buecher_freigeben", { isbns: [aktuelleIsbn] });
  await platzGeaendert("Wird wieder automatisch einsortiert");
}));

function zeigeCodes(b) {
  const codes = b.exemplare;
  const ohne = Math.max(0, b.anzahl_gesamt - codes.length);
  const perIsbn = b.ausleihen.filter((a) => !a.exemplar).length;
  $("#pv-codes-titel").textContent = codes.length
    ? `Mediencodes: ${codes.length} von ${b.anzahl_gesamt} Exemplar${b.anzahl_gesamt === 1 ? "" : "en"}`
    : "Mediencodes";
  $("#pv-codes").innerHTML = codes.map((e) => `
    <li><span class="grow">${codeHtml(e.code)} <span class="time">${e.eigener ? "eigenes Etikett" : e.gedruckt ? "Etikett gedruckt" : "Etikett noch nicht gedruckt"}</span></span>
      ${e.ausgeliehen_an ? `<span class="badge warn">bei ${esc(e.ausgeliehen_an)}</span>` : `<span class="badge ok">da</span>`}
      <button class="btn small secondary" type="button" data-code-loeschen="${esc(e.code)}" title="Nur den Code entfernen, das Exemplar bleibt im Bestand">Code löschen</button>
      <button class="btn small danger" type="button" data-ausmustern="${esc(e.code)}" title="Exemplar ist verloren oder kaputt">Ausmustern</button>
    </li>`).join("") + (ohne ? `<li class="sub" style="color:var(--muted)">${ohne} Exemplar${ohne === 1 ? "" : "e"} noch ohne Code.</li>` : "")
    + (perIsbn && codes.length ? `<li class="sub" style="color:var(--muted)">${perIsbn} Ausleihe${perIsbn === 1 ? " wurde" : "n wurden"} per ISBN gebucht, darum ist nicht bekannt, welches Exemplar.</li>` : "");
  $("#pv-codes-erzeugen").disabled = !ohne;
  $("#pv-etiketten").disabled = !codes.some((e) => !e.eigener);
}
$("#pv-code-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const feld = $("#pv-code-neu");
  const code = feld.value.trim();
  if (!code) return;
  versuche(async () => {
    const r = await post("exemplar_neu", { isbn: aktuelleIsbn, code });
    feld.value = "";
    toast(`${r.code} zugeordnet` + (r.aufgestockt ? `, neues Exemplar, jetzt ${r.buch.anzahl_gesamt}×` : ""));
    await oeffneVorschau(aktuelleIsbn);
    feld.focus();
    if (r.aufgestockt) ladeKatalog();
  });
});
$("#pv-codes-erzeugen").addEventListener("click", () => versuche(async () => {
  const r = await post("codes_erzeugen", { isbn: aktuelleIsbn });
  toast(`${r.codes.length} Mediencode${r.codes.length === 1 ? "" : "s"} erzeugt`);
  await oeffneVorschau(aktuelleIsbn);
}));
$("#pv-etiketten").addEventListener("click", () => drucken("etiketten", { isbn: aktuelleIsbn }));
$("#pv-codes").addEventListener("click", (e) => {
  const d = e.target.dataset;
  if (d.codeLoeschen && confirm(`Mediencode ${d.codeLoeschen} löschen? Das Buch bleibt im Bestand.`)) {
    versuche(async () => { await post("exemplar_loeschen", { code: d.codeLoeschen }); toast("Code gelöscht"); await oeffneVorschau(aktuelleIsbn); });
  }
  if (d.ausmustern && confirm(`Exemplar ${d.ausmustern} ausmustern (verloren oder kaputt)? Der Bestand sinkt um eins.`)) {
    versuche(async () => {
      await post("exemplar_entfernen", { isbn: aktuelleIsbn, code: d.ausmustern });
      toast("Exemplar ausgemustert");
      await oeffneVorschau(aktuelleIsbn);
      ladeKatalog();
    });
  }
});
$("#pv-baende").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-isbn]");
  if (li && li.dataset.isbn !== aktuelleIsbn) oeffneVorschau(li.dataset.isbn);
});
$("#pv-edit").addEventListener("click", () => {
  $("#preview-dialog").close();
  oeffneBearbeiten(aktuelleIsbn);
});
$("#pv-refresh").addEventListener("click", () => versuche(async () => {
  const knopf = $("#pv-refresh");
  knopf.disabled = true;
  knopf.textContent = "Suche online …";
  try {
    const r = await post("book_refresh", { isbn: aktuelleIsbn });
    if (r.ergaenzt.length) toast("Fehlende Angaben ergänzt.");
    else if (r.nicht_erreichbar.length) toast(`Nicht erreichbar: ${r.nicht_erreichbar.join(", ")}. Bitte später noch einmal versuchen.`, true);
    else toast(r.gefunden ? "Nichts Neues gefunden." : "Online nicht gefunden.");
    await oeffneVorschau(aktuelleIsbn);
    ladeKatalog();
  } finally {
    knopf.disabled = false;
    knopf.textContent = "Daten online nachladen";
  }
}));

// --- Bearbeiten-Dialog ---
async function oeffneBearbeiten(isbn) {
  await versuche(async () => {
    const b = await get("book", { isbn });
    aktuelleIsbn = isbn;
    const form = $("#edit-form");
    for (const f of FELDER) form[f].value = LEERWERTE.includes(b[f]) ? "" : b[f];
    for (const f of [...SERIEN_FELDER, "beschreibung"]) form[f].value = b[f] || "";
    katWahl(form.kategorie, b.kategorie || "");
    staffelAuswahl(form);
    $("#edit-hint").textContent = `ISBN ${isbn} · Bestand: ${b.anzahl_verfuegbar}/${b.anzahl_gesamt} verfügbar`;
    $("#edit-dialog").showModal();
  });
}
$("#ed-close").addEventListener("click", () => $("#edit-dialog").close());
$("#edit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const b = await post("book_update", { isbn: aktuelleIsbn, ...formDaten(e.target) });
    toast(`„${b.titel}“ gespeichert`);
    $("#edit-dialog").close();
    ladeKatalog();
    oeffneVorschau(aktuelleIsbn);
  });
});
$("#ed-remove").addEventListener("click", () => versuche(async () => {
  const b = await post("book_remove_copy", { isbn: aktuelleIsbn });
  toast(`Ein Exemplar entfernt, jetzt ${b.anzahl_gesamt}×`);
  $("#edit-hint").textContent = `ISBN ${aktuelleIsbn} · Bestand: ${b.anzahl_verfuegbar}/${b.anzahl_gesamt} verfügbar`;
  ladeKatalog();
}));
$("#ed-delete").addEventListener("click", () => {
  const titel = $("#edit-form").titel.value;
  if (!confirm(`„${titel}“ samt Ausleih-Historie wirklich löschen?`)) return;
  versuche(async () => {
    await post("book_delete", { isbn: aktuelleIsbn });
    toast(`„${titel}“ gelöscht`);
    $("#edit-dialog").close();
    ladeKatalog();
  });
});

// --- Regale ---
let regalDaten = { regale: [], genres: [] };
let waehlen = false;
const auswahl = new Set();
// Regal- und Fach-Auswahl (für Vorschau, Verschieben und Einräumen per Scan)
function fachAuswahl(regalSel, fachSel, regale, wahl) {
  const alt = wahl || [Number(regalSel.value), Number(fachSel.value)];
  regalSel.innerHTML = regale.map((r) => `<option value="${r.id}">${esc(r.name)}</option>`).join("");
  if (regale.some((r) => r.id === alt[0])) regalSel.value = alt[0];
  const fachZeigen = (fach) => {
    const r = regale.find((x) => x.id === Number(regalSel.value));
    fachSel.innerHTML = r ? Array.from({ length: r.faecher }, (_, f) => `<option value="${f + 1}">Fach ${f + 1}</option>`).join("") : "";
    if (fach && r && fach <= r.faecher) fachSel.value = fach;
  };
  regalSel.onchange = () => fachZeigen(1);
  fachZeigen(alt[1]);
}
const gewaehltesFach = (regalSel, fachSel) => ({ regal_id: Number(regalSel.value), fach: Number(fachSel.value) });
function buchChip(b) {
  const mitSerie = b.serie && b.band && !b.titel.toLowerCase().includes(b.serie.toLowerCase());
  const folge = b.staffel ? serieText(b.serie, b.band, b.staffel) : `${b.serie} ${b.band}`;
  const titel = (mitSerie ? `${folge}: ` : "") + b.titel + (b.anzahl > 1 ? ` (${b.anzahl}×)` : "");
  const klasse = (b.neu ? "neu" : b.von ? "umstellen" : "") + (b.fest ? " fest" : "") + (auswahl.has(b.isbn) ? " gewaehlt" : "");
  const tipp = [b.autor, b.genre, b.neu ? "noch nicht eingeräumt" : b.von ? `steht noch in ${b.von}` : "",
    b.fest ? "selbst festgelegt" : ""].filter(Boolean).join(" · ");
  return `<span class="buch-chip ${klasse}" data-isbn="${esc(b.isbn)}" title="${esc(tipp)}">${katPunkt(b.kategorie)}${esc(titel)}</span>`;
}
function regalGenreText(r) {
  const eigene = r.fach_genres.map((g, f) => (g.length ? `Fach ${f + 1}: ${genresMitFarbe(g)}` : "")).filter(Boolean);
  const rest = r.fach_genres.some((g) => !g.length);
  const teile = [...eigene];
  if (rest) teile.push((eigene.length ? "sonst " : "") + (r.genres.length ? genresMitFarbe(r.genres) : "alle übrigen Bücher"));
  return teile.join(" · ");
}
// Regal-Suche: alle Wörter müssen vorkommen, Umlaute und ß egal (wie im Katalog)
function regalSuchTreffer(text, worte) {
  const mitE = suchForm(text), ohneE = suchForm(text, false);
  return worte.every((w) => mitE.includes(w) || ohneE.includes(w));
}
function zeichneRegale(d) {
  regalDaten = d;
  const worte = suchWorte($("#regal-suche").value);
  const suche = worte.length > 0;
  let fachTreffer = 0, regalTreffer = 0;
  const anzahl = d.regale.length;
  $("#regale-drucken").disabled = !anzahl;
  $("#regal-waehlen").disabled = $("#regal-scan").disabled = !anzahl;
  if (!anzahl) waehlen = false;
  $("#regale-liste").classList.toggle("waehlen", waehlen);
  $("#auswahl-leiste").classList.toggle("hidden", !waehlen);
  if (waehlen) {
    const alle = new Set(d.regale.flatMap((r) => r.inhalt.flat().map((b) => b.isbn)));
    for (const isbn of auswahl) if (!alle.has(isbn)) auswahl.delete(isbn);
    fachAuswahl($("#aw-regal"), $("#aw-fach"), d.regale);
    awKategorienFuellen();
    zeigeAuswahl();
  }
  $("#regale-liste").innerHTML = anzahl ? d.regale.map((r, i) => {
    // Beim Suchen nur passende Fächer zeigen: Genre des Fachs (oder geerbt vom Regal), Regalname oder ein Buch darin
    const nameTreffer = suche && regalSuchTreffer(r.name, worte);
    const zeigen = r.inhalt.map((fach, f) => {
      if (!suche || nameTreffer) return true;
      const genres = (r.fach_genres[f] || []).length ? r.fach_genres[f] : r.genres;
      return regalSuchTreffer(genres.join(" "), worte) || fach.some((b) => regalSuchTreffer(`${b.genre} ${b.titel} ${b.serie || ""} ${b.autor || ""}`, worte));
    });
    if (suche && !zeigen.some(Boolean)) return "";
    if (suche) { regalTreffer++; fachTreffer += zeigen.filter(Boolean).length; }
    const belegt = r.inhalt.flat().reduce((n, b) => n + b.anzahl, 0);
    const platz = r.fach_kap.reduce((a, k) => a + k, 0);
    const faecher = r.inhalt.map((fach, f) => {
      if (!zeigen[f]) return "";
      const n = fach.reduce((s, b) => s + b.anzahl, 0);
      const eigene = r.fach_genres[f] || [];
      const kap = r.fach_kap[f];
      // Beim Suchen auch die vom Regal geerbten Genres zeigen, damit man sieht, warum das Fach passt
      const genres = eigene.length ? eigene : suche ? r.genres : [];
      const genreTreffer = suche && regalSuchTreffer(genres.join(" "), worte);
      const chip = (b) => {
        const html = buchChip(b);
        return suche && !nameTreffer && !genreTreffer && regalSuchTreffer(`${b.genre} ${b.titel} ${b.serie || ""} ${b.autor || ""}`, worte)
          ? html.replace('class="buch-chip ', 'class="buch-chip treffer ') : html;
      };
      return `<div class="fach ${genreTreffer ? "treffer" : ""}"><div class="fach-nr">Fach ${f + 1}<span class="sub">${n}/${kap}</span>${genres.length ? `<span class="fach-genre ${eigene.length ? "" : "geerbt"}">${genresMitFarbe(genres, "<br>")}</span>` : ""}
          <button class="btn small secondary fach-scan" type="button" data-scan-regal="${r.id}" data-scan-fach="${f + 1}" title="Bücher scannen, die in dieses Fach sollen">Scannen</button>
          ${fach.length ? `<button class="btn small secondary fach-alle" type="button" data-alle-regal="${r.id}" data-alle-fach="${f}" title="Alle Bücher in diesem Fach auswählen bzw. abwählen">Ganzes Fach</button>` : ""}</div>
        <div><div class="balken ${n >= kap ? "voll" : ""}"><div style="width:${Math.min(100, Math.round(100 * n / kap))}%"></div></div>
        <div class="fach-buecher">${fach.map(chip).join("") || `<span class="sub" style="color:var(--muted)">leer</span>`}</div></div></div>`;
    }).join("");
    return `<div class="regal">
      <div class="regal-kopf">
        <div class="grow"><b class="${nameTreffer ? "treffer" : ""}">${esc(r.name)}</b>
          <div class="sub">${r.faecher} Fächer × ${r.fach_kapazitaet.some(Boolean) ? `${r.kapazitaet} Bücher (einzelne Fächer anders)` : `${r.kapazitaet} Bücher`} · belegt ${belegt}/${platz} · ${regalGenreText(r)}</div></div>
        <button class="btn small secondary" data-hoch="${r.id}" ${i === 0 ? "disabled" : ""} title="Nach vorne (wird bei gleicher Regal-Kategorie zuerst gefüllt)">↑</button>
        <button class="btn small secondary" data-runter="${r.id}" ${i === anzahl - 1 ? "disabled" : ""} title="Nach hinten">↓</button>
        <button class="btn small secondary" data-drucken="${r.id}" title="Dieses Regal als Liste drucken">Drucken</button>
        <button class="btn small secondary" data-bearbeiten="${r.id}">Bearbeiten</button>
        <button class="btn small danger" data-loeschen="${r.id}">Löschen</button>
      </div>
      <details ${suche || speicherLesen("regalOffen" + r.id, "1") === "1" ? "open" : ""} data-regal="${r.id}"><summary>Fächer anzeigen</summary>${faecher}</details>
    </div>`;
  }).join("") : `<p class="empty" style="padding-left:0">Noch keine Regale. Klicke auf „Regal hinzufügen“.</p>`;
  if (suche && anzahl && !regalTreffer) {
    $("#regale-liste").innerHTML = `<p class="empty" style="padding-left:0">Kein Fach passt zu „${esc($("#regal-suche").value.trim())}“.</p>`;
  }
  $("#regal-suche").closest(".row").classList.toggle("hidden", !anzahl);
  $("#regal-suche-info").textContent = suche && regalTreffer
    ? `${fachTreffer} ${fachTreffer === 1 ? "Fach" : "Fächer"} in ${regalTreffer} ${regalTreffer === 1 ? "Regal" : "Regalen"}` : "";

  const zuTun = d.umstellen.length + d.einraeumen;
  $("#regal-aufgaben").classList.toggle("hidden", !zuTun);
  const teile = [];
  if (d.einraeumen) teile.push(`${d.einraeumen} ${d.einraeumen === 1 ? "Buch" : "Bücher"} noch einräumen (grün markiert)`);
  if (d.umstellen.length) teile.push(`${d.umstellen.length} ${d.umstellen.length === 1 ? "Buch" : "Bücher"} umstellen (gelb markiert)`);
  $("#regal-aufgaben-text").textContent = teile.join(", ") + ". Tippe ein grünes oder gelbes Buch an, sobald es an seinem Platz steht, oder klicke auf „Erledigt“, wenn alles so steht wie unten angezeigt. Neue Bücher werden danach passend dazu einsortiert.";
  $("#regal-umstellen").innerHTML = d.umstellen.map((b) =>
    `<li data-isbn="${esc(b.isbn)}" style="cursor:pointer" title="Antippen, wenn umgestellt"><b>${esc(b.titel)}</b><span class="pfad">${esc(b.von)} → ${esc(b.nach)}</span></li>`).join("");

  zeichneKategorienKarte(d);
  $("#ohne-platz").classList.toggle("hidden", !d.ohne_platz.length);
  $("#ohne-platz-liste").innerHTML = d.ohne_platz.map((b) =>
    `<li><b>${esc(b.titel)}</b><span class="pfad">${b.grund === "voll" ? "passende Regale sind voll" : `kein Regal für: ${esc(b.genre || "ohne Genre")}`}</span></li>`).join("");
}
async function ladeRegale() {
  await versuche(async () => zeichneRegale(await get("regale")));
}
// Genre-Chips wirken auf das zuletzt angeklickte Feld (Regal oder ein Fach)
let genreFeld = null;
function zeichneFachGenres(werte, kapWerte) {
  const box = $("#rg-fach-genres");
  const alt = werte || [...box.querySelectorAll("input[data-fach]")].map((i) => i.value);
  const altKap = kapWerte || [...box.querySelectorAll("input[data-kap]")].map((i) => i.value);
  const anzahl = Math.min(50, Math.max(1, Number($("#rg-faecher").value) || 1));
  const standard = Number($("#rg-kapazitaet").value) || "";
  box.innerHTML = `<span></span><span class="kopf">Kategorie</span><span class="kopf">Bücher</span>` + Array.from({ length: anzahl }, (_, f) =>
    `<span>Fach ${f + 1}</span><span class="kat-feld"><i class="kat-punkt leer"></i><select data-kat="${f}" data-fuer-fach="${f}" aria-label="Kategorie für Fach ${f + 1}"></select></span>
     <input data-kap="${f}" type="number" min="1" placeholder="${standard}" aria-label="Bücher in Fach ${f + 1}" value="${esc(altKap[f] || "")}">
     <input data-fach="${f}" class="fach-kat hidden" placeholder="Eigene Genres, mit Komma getrennt" autocomplete="off" value="${esc(alt[f] || "")}">`).join("");
  box.querySelectorAll("select[data-kat]").forEach((sel) => katFeldAuswahl(sel, box.querySelector(`input[data-fach="${sel.dataset.kat}"]`), "wie das Regal"));
  if (genreFeld && !genreFeld.isConnected) genreFeld = $("#rg-genres");
}
// Kategorie-Auswahl für ein Regal oder Fach: eine Kategorie aus der Liste, „wie das Regal“ (leer) oder eigene Genres.
// Das Textfeld daneben enthält den gespeicherten Wert und ist nur bei „Eigene Genres …“ sichtbar.
function katFeldAuswahl(sel, feld, leer) {
  const wert = feld.value.trim();
  const kat = wert && !wert.includes(",") ? katFinden(wert) : undefined;
  sel.innerHTML = `<option value="">${esc(leer)}</option>` + kategorienListe.map((k) => `<option value="${esc(k.name)}">${esc(k.name)}</option>`).join("") +
    `<option value="__eigene">Eigene Genres …</option>`;
  sel.value = !wert ? "" : kat ? kat.name : "__eigene";
  zeigeEigeneGenres(sel, feld);
}
function zeigeEigeneGenres(sel, feld) {
  const eigene = sel.value === "__eigene";
  (feld.closest(".rg-genres-zeile") || feld).classList.toggle("hidden", !eigene);
  katPunktSetzen(sel);
  // Die Genre-Chips helfen nur bei „Eigene Genres …“
  const irgendwo = [...$("#regal-form").querySelectorAll("select")].some((s) => s.value === "__eigene");
  $("#rg-chips-hint").classList.toggle("hidden", !irgendwo);
  $("#rg-genre-chips").classList.toggle("hidden", !irgendwo);
}
$("#regal-form").addEventListener("change", (e) => {
  const sel = e.target;
  if (sel.id !== "rg-kat" && sel.dataset.kat === undefined) return;
  const feld = sel.id === "rg-kat" ? $("#rg-genres") : $(`#rg-fach-genres input[data-fach="${sel.dataset.kat}"]`);
  if (sel.value !== "__eigene") feld.value = sel.value;
  zeigeEigeneGenres(sel, feld);
  if (sel.value === "__eigene") { feld.focus(); genreFeld = feld; genreChips(); }
});
function genreChips() {
  const feld = genreFeld || $("#rg-genres");
  const gewaehlt = feld.value.split(",").map((g) => g.trim().toLowerCase()).filter(Boolean);
  $("#rg-genre-chips").innerHTML = regalDaten.genres.map((g) =>
    `<button type="button" class="chip ${gewaehlt.includes(g.toLowerCase()) ? "active" : ""}" data-genre="${esc(g)}">${esc(g)}</button>`).join("");
}
function oeffneRegal(r) {
  const form = $("#regal-form");
  form.regal_id.value = r?.id ?? "";
  form.name.value = r?.name ?? `Regal ${regalDaten.regale.length + 1}`;
  form.faecher.value = r?.faecher ?? 5;
  form.kapazitaet.value = r?.kapazitaet ?? 30;
  form.genres.value = r ? r.genres.join(", ") : "";
  $("#regal-dlg-titel").textContent = r ? "Regal bearbeiten" : "Neues Regal";
  const fachGenres = (r?.fach_genres || []).map((g) => g.join(", "));
  const fachKap = (r?.fach_kapazitaet || []).map((k) => k || "");
  zeichneFachGenres(fachGenres, fachKap);
  katFeldAuswahl($("#rg-kat"), form.genres, "Keine (alle übrigen Bücher)");
  $("#rg-fach-details").open = fachGenres.some(Boolean) || fachKap.some(Boolean);
  genreFeld = $("#rg-genres");
  genreChips();
  $("#regal-dialog").showModal();
  form.name.focus();
}
$("#regal-neu").addEventListener("click", () => oeffneRegal(null));
$("#regal-suche").addEventListener("input", debounce(() => zeichneRegale(regalDaten), 120));
$("#regal-suche").addEventListener("keydown", (e) => {
  if (e.key === "Escape" && e.target.value) { e.target.value = ""; zeichneRegale(regalDaten); }
});
$("#regale-drucken").addEventListener("click", () => drucken("regale"));
$("#rg-close").addEventListener("click", () => $("#regal-dialog").close());
$("#regal-form").addEventListener("focusin", (e) => {
  if (e.target.id === "rg-genres" || e.target.dataset.fach !== undefined) { genreFeld = e.target; genreChips(); }
});
$("#regal-form").addEventListener("input", (e) => {
  if (e.target === genreFeld) genreChips();
  if (e.target.id === "rg-faecher" || e.target.id === "rg-kapazitaet") zeichneFachGenres();
});
$("#rg-genre-chips").addEventListener("click", (e) => {
  const g = e.target.dataset.genre;
  if (!g) return;
  const feld = genreFeld || $("#rg-genres");
  const liste = feld.value.split(",").map((x) => x.trim()).filter(Boolean);
  const pos = liste.findIndex((x) => x.toLowerCase() === g.toLowerCase());
  pos >= 0 ? liste.splice(pos, 1) : liste.push(g);
  feld.value = liste.join(", ");
  genreChips();
});
$("#regal-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const daten = formDaten(e.target);
    const fach_genres = [...$("#rg-fach-genres").querySelectorAll("input[data-fach]")].map((i) => i.value);
    // Gleich viel wie das Regal = keine eigene Anzahl
    const fach_kapazitaet = [...$("#rg-fach-genres").querySelectorAll("input[data-kap]")]
      .map((i) => (Number(i.value) === Number(daten.kapazitaet) ? 0 : Number(i.value) || 0));
    zeichneRegale(await post("regal_save", { ...daten, fach_genres, fach_kapazitaet, id: Number(daten.regal_id) || null }));
    $("#regal-dialog").close();
    toast("Regal gespeichert");
  });
});
// --- Regal-Kategorien: Liste, bearbeiten, alte Bücher zuordnen ---
function zeichneKategorienKarte(d) {
  if (d.kategorien) setzeKategorien(d.kategorien);
  const zahl = new Map();
  for (const b of d.regale.flatMap((r) => r.inhalt.flat()).concat(d.ohne_platz)) {
    const k = (b.kategorie || "").toLowerCase();
    zahl.set(k, (zahl.get(k) || 0) + 1);
  }
  const ohne = d.ohne_kategorie ?? 0;
  $("#kategorien-liste").innerHTML = kategorienListe.length
    ? kategorienListe.map((k) => `<span>${katPunkt(k.name)}${esc(k.name)}<span class="sub">${zahl.get(k.name.toLowerCase()) || 0}</span></span>`).join("")
    : `<span class="sub" style="color:var(--muted)">Noch keine Kategorien.</span>`;
  $("#kategorien-hint").textContent = ohne
    ? `${ohne} ${ohne === 1 ? "Buch hat" : "Bücher haben"} noch keine Regal-Kategorie. „Zuordnen“ schlägt anhand des Genres eine vor. Damit die Bücher nach Kategorie einsortiert werden, wähle bei „Bearbeiten“ für jedes Regal oder Fach eine Kategorie.`
    : "Alle Bücher haben eine Regal-Kategorie. Wähle bei „Bearbeiten“ für jedes Regal oder Fach eine Kategorie, dann sortiert ScanBook die Bücher passend ein.";
  $("#kategorien-zuordnen").classList.toggle("hidden", !ohne || !kategorienListe.length);
  $("#kategorien-zuordnen").textContent = `${ohne} ${ohne === 1 ? "Buch" : "Bücher"} ohne Kategorie zuordnen`;
}
function katZeile(k = { name: "", farbe: "" }, nr = 0) {
  const farbe = k.farbe || ["#d6457f", "#7b4fd6", "#e07020", "#2f8fd6", "#2e9d5b", "#d6402f", "#1b9a9a", "#5d8a2e"][nr % 8];
  return `<input type="color" value="${esc(farbe)}" aria-label="Farbe">
    <input class="kat-name-feld" value="${esc(k.name)}" data-alt="${esc(k.name)}" maxlength="40" placeholder="Name der Kategorie" autocomplete="off">
    <button class="btn small secondary kat-weg" type="button" title="Kategorie aus der Liste nehmen">✕</button>`;
}
$("#kategorien-bearbeiten").addEventListener("click", () => {
  $("#kat-zeilen").innerHTML = kategorienListe.map((k, i) => katZeile(k, i)).join("");
  $("#kategorien-dialog").showModal();
});
$("#kat-neu").addEventListener("click", () => {
  const box = $("#kat-zeilen");
  box.insertAdjacentHTML("beforeend", katZeile(undefined, box.querySelectorAll(".kat-name-feld").length));
  [...box.querySelectorAll(".kat-name-feld")].pop().focus();
});
$("#kat-zeilen").addEventListener("click", (e) => {
  const weg = e.target.closest(".kat-weg");
  if (!weg) return;
  const name = weg.previousElementSibling, farbe = name.previousElementSibling;
  if (name.dataset.alt && !confirm(`„${name.dataset.alt}“ entfernen? Die Bücher behalten sie vorerst.`)) return;
  farbe.remove(); name.remove(); weg.remove();
});
$("#kat-close").addEventListener("click", () => $("#kategorien-dialog").close());
$("#kategorien-form").addEventListener("submit", (e) => {
  e.preventDefault();
  if ([...e.target.querySelectorAll(".kat-name-feld")].some((i) => i.value.includes(","))) {
    toast("Bitte kein Komma im Namen, nimm z. B. „·“ oder „&“.", true);
    return;
  }
  const liste = [...e.target.querySelectorAll(".kat-name-feld")].map((i) => ({ name: i.value, farbe: i.previousElementSibling.value, alt: i.dataset.alt }));
  versuche(async () => {
    const r = await post("kategorien", { kategorien: liste });
    setzeKategorien(r.kategorien);
    $("#kategorien-dialog").close();
    toast("Kategorien gespeichert");
    katalogGeladen = false;
    ladeRegale();
  });
});
$("#kategorien-zuordnen").addEventListener("click", () => versuche(async () => {
  const d = await get("kategorie_zuordnung");
  setzeKategorien(d.kategorien);
  const summe = d.gruppen.reduce((n, g) => n + g.anzahl, 0);
  $("#zo-info").textContent = `${summe} ${summe === 1 ? "Buch hat" : "Bücher haben"} noch keine Regal-Kategorie. Sie sind nach ihrem ersten Genre zusammengefasst. ScanBook hat schon passende Kategorien vorgeschlagen. Bitte prüfen und bei Bedarf ändern. „Nicht zuordnen“ lässt die Bücher, wie sie sind.`;
  $("#zo-body").innerHTML = d.gruppen.map((g, i) => `<tr><td>${g.genre ? esc(g.genre) : `<i style="color:var(--muted)">ohne Genre</i>`}</td><td class="num">${g.anzahl}</td>
    <td><span class="kat-feld"><i class="kat-punkt leer"></i><select data-genre="${esc(g.genre)}" aria-label="Kategorie für ${esc(g.genre || "Bücher ohne Genre")}">${katOptionen("", "Nicht zuordnen")}</select></span></td></tr>`).join("");
  $("#zo-body").querySelectorAll("select").forEach((sel, i) => { sel.value = d.gruppen[i].vorschlag || ""; katPunktSetzen(sel); });
  $("#zuordnung-dialog").showModal();
}));
$("#zo-close").addEventListener("click", () => $("#zuordnung-dialog").close());
$("#zuordnung-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const zuordnung = Object.fromEntries([...$("#zo-body").querySelectorAll("select")].filter((s) => s.value).map((s) => [s.dataset.genre, s.value]));
  versuche(async () => {
    const r = await post("kategorien_zuordnen", { zuordnung });
    $("#zuordnung-dialog").close();
    toast(`${r.geaendert} ${r.geaendert === 1 ? "Buch hat" : "Bücher haben"} jetzt eine Regal-Kategorie`);
    katalogGeladen = false;
    ladeRegale();
  });
});

function zeigeAuswahl() {
  const n = auswahl.size;
  $("#auswahl-zahl").textContent = n ? `${n} ${n === 1 ? "Buch" : "Bücher"} ausgewählt` : "Bücher antippen, um sie auszuwählen";
  ["#aw-verschieben", "#aw-freigeben", "#aw-eingeraeumt", "#aw-fest", "#aw-kat-setzen", "#aw-keine"].forEach((id) => { $(id).disabled = !n; });
}
const buecherText = (n) => `${n} ${n === 1 ? "Buch" : "Bücher"}`;
// Auswahl ändern und die Chips neu markieren, ohne die Regale neu zu zeichnen
function markiereAuswahl() {
  $("#regale-liste").querySelectorAll(".buch-chip[data-isbn]").forEach((c) => c.classList.toggle("gewaehlt", auswahl.has(c.dataset.isbn)));
  zeigeAuswahl();
}
function awKategorienFuellen() {
  const sel = $("#aw-kat"), alt = sel.value;
  sel.innerHTML = `<option value="">Keine Kategorie</option>` +
    (regalDaten.kategorien || []).map((k) => `<option value="${esc(k.name)}">${esc(k.name)}</option>`).join("");
  if ([...sel.options].some((o) => o.value === alt)) sel.value = alt;
}
$("#aw-alle").addEventListener("click", () => {
  $("#regale-liste").querySelectorAll(".buch-chip[data-isbn]").forEach((c) => auswahl.add(c.dataset.isbn));
  markiereAuswahl();
});
$("#aw-keine").addEventListener("click", () => { auswahl.clear(); markiereAuswahl(); });
$("#aw-mehr").addEventListener("click", () => {
  const offen = $("#auswahl-leiste").classList.toggle("offen");
  $("#aw-mehr").textContent = offen ? "Weniger ▴" : "Mehr ▾";
  $("#aw-mehr").setAttribute("aria-expanded", offen);
});
$("#aw-eingeraeumt").addEventListener("click", () => versuche(async () => {
  const d = await post("buecher_eingeraeumt", { isbns: [...auswahl] });
  auswahl.clear();
  zeichneRegale(d);
  toast(d.geaendert ? `${buecherText(d.geaendert)} als eingeräumt gespeichert` : "Die Bücher standen schon an ihrem Platz");
}));
$("#aw-fest").addEventListener("click", () => versuche(async () => {
  const d = await post("buecher_hier_festlegen", { isbns: [...auswahl] });
  auswahl.clear();
  zeichneRegale(d);
  toast(`${buecherText(d.geaendert)} bleiben jetzt fest in ihrem Fach`);
}));
$("#aw-kat-setzen").addEventListener("click", () => versuche(async () => {
  const kat = $("#aw-kat").value;
  const d = await post("buecher_kategorie", { isbns: [...auswahl], kategorie: kat });
  auswahl.clear();
  zeichneRegale(d);
  katalogGeladen = false;
  toast(`${buecherText(d.geaendert)}: Regal-Kategorie ${kat ? `„${kat}“` : "entfernt"}`);
}));
$("#regal-waehlen").addEventListener("click", () => {
  waehlen = !waehlen;
  auswahl.clear();
  zeichneRegale(regalDaten);
  if (waehlen) $("#auswahl-leiste").scrollIntoView({ behavior: "smooth", block: "nearest" });
});
$("#aw-ende").addEventListener("click", () => { waehlen = false; auswahl.clear(); zeichneRegale(regalDaten); });
$("#aw-verschieben").addEventListener("click", () => versuche(async () => {
  const n = auswahl.size;
  const ziel = gewaehltesFach($("#aw-regal"), $("#aw-fach"));
  const d = await post("buecher_festlegen", { isbns: [...auswahl], ...ziel });
  auswahl.clear();
  zeichneRegale(d);
  toast(`${n} ${n === 1 ? "Buch" : "Bücher"} nach ${$("#aw-regal").selectedOptions[0].text}, Fach ${ziel.fach} gestellt`);
}));
$("#aw-freigeben").addEventListener("click", () => versuche(async () => {
  const n = auswahl.size;
  const d = await post("buecher_freigeben", { isbns: [...auswahl] });
  auswahl.clear();
  zeichneRegale(d);
  toast(`${n} ${n === 1 ? "Buch wird" : "Bücher werden"} wieder automatisch einsortiert`);
}));

// Fach per Scan einräumen
function oeffneFachScan(regalId, fach) {
  fachAuswahl($("#fs-regal"), $("#fs-fach"), regalDaten.regale, regalId ? [regalId, fach] : null);
  $("#fs-log").innerHTML = "";
  $("#fach-scan-dialog").showModal();
  $("#fs-code").focus();
}
$("#regal-scan").addEventListener("click", () => oeffneFachScan());
$("#fs-close").addEventListener("click", () => $("#fach-scan-dialog").close());
$("#fach-scan-dialog").addEventListener("close", () => ladeRegale());
$("#fs-fach").addEventListener("change", () => $("#fs-code").focus());
$("#fs-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const feld = $("#fs-code");
  const code = feld.value.trim();
  feld.value = "";
  feld.focus();
  if (!code) return;
  versuche(async () => {
    const r = await post("fach_scan", { code, ...gewaehltesFach($("#fs-regal"), $("#fs-fach")) });
    const von = r.vorher && r.vorher !== r.jetzt ? ` <span class="time">vorher ${esc(r.vorher)}</span>` : "";
    $("#fs-log").insertAdjacentHTML("afterbegin", `<li><span>${IK_PIN}<b>${esc(r.titel)}</b> → ${esc(r.jetzt)}</span>${von}</li>`);
  });
});

// --- Versteckt: Umstell-Liste als Text kopieren (lange auf „Zu tun“ drücken, am PC auch Doppelklick) ---
let utZeilen = [];
async function ladeUmstellText() {
  const r = await get("umstell_text", { von: $("#ut-von").value, bis: $("#ut-bis").value });
  utZeilen = r.zeilen;
  $("#ut-text").value = utZeilen.map((z) => z.text).join("\n");
  $("#ut-info").textContent = utZeilen.length ? `${utZeilen.length} ${utZeilen.length === 1 ? "Buch" : "Bücher"}` : "In diesen Regalen muss nichts umgestellt werden.";
  $("#ut-kopieren").disabled = !utZeilen.length;
}
async function oeffneUmstellText() {
  const r = await get("umstell_text");
  const optionen = r.regale.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
  $("#ut-von").innerHTML = optionen;
  $("#ut-bis").innerHTML = optionen;
  if (r.regale.length) $("#ut-bis").value = r.regale[r.regale.length - 1].id;
  await ladeUmstellText();
  $("#umstell-text-dialog").showModal();
}
{
  const titel = $("#zu-tun-titel");
  let timer = null;
  const stopp = () => clearTimeout(timer);
  titel.addEventListener("pointerdown", () => { stopp(); timer = setTimeout(() => versuche(oeffneUmstellText), 800); });
  ["pointerup", "pointerleave", "pointercancel"].forEach((ev) => titel.addEventListener(ev, stopp));
  titel.addEventListener("dblclick", () => { stopp(); versuche(oeffneUmstellText); });
  titel.addEventListener("contextmenu", (e) => e.preventDefault());
}
["#ut-von", "#ut-bis"].forEach((sel) => $(sel).addEventListener("change", () => versuche(ladeUmstellText)));
$("#ut-close").addEventListener("click", () => $("#umstell-text-dialog").close());
$("#ut-kopieren").addEventListener("click", () => versuche(async () => {
  const text = $("#ut-text").value;
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const feld = $("#ut-text");
    feld.focus();
    feld.select();
    if (!document.execCommand("copy")) throw new Error("Kopieren hat nicht geklappt. Bitte den Text markieren und selbst kopieren.");
  }
  const anzahl = utZeilen.length;
  zeichneRegale(await post("buecher_eingeraeumt", { isbns: utZeilen.map((z) => z.isbn) }));
  $("#umstell-text-dialog").close();
  toast(`${anzahl} ${anzahl === 1 ? "Zeile" : "Zeilen"} kopiert und als erledigt markiert`);
}));

// --- Regalliste exportieren / importieren ---
let importDatei = null;
const FELD_NAMEN = { kategorie: "Kategorie", genre: "Genre", serie: "Serie", staffel: "Staffel", band: "Band" };
$("#umstellen-drucken").addEventListener("click", () => drucken("umstellen"));
$("#regalliste-import").addEventListener("click", () => $("#regalliste-datei").click());
$("#regalliste-datei").addEventListener("change", (e) => {
  const datei = e.target.files[0];
  e.target.value = "";
  if (!datei) return;
  const leser = new FileReader();
  leser.onload = () => {
    importDatei = leser.result.split(",", 2)[1] || "";
    versuche(async () => zeigeImport(await post("regalliste_import", { datei: importDatei })));
  };
  leser.readAsDataURL(datei);
});
function zeigeImport(r) {
  const n = r.aenderungen.length;
  $("#ir-info").textContent = `${r.buecher} ${r.buecher === 1 ? "Buch" : "Bücher"} in der Datei gefunden. ` + (n
    ? `${r.umstellen} ${r.umstellen === 1 ? "Buch bekommt" : "Bücher bekommen"} einen neuen Platz, bei ${r.angaben} ändern sich Kategorie oder Angaben. ` +
      "Vor dem Übernehmen wird automatisch eine Sicherung gemacht."
    : "Es ändert sich nichts, alles ist schon so wie in der Datei.");
  $("#ir-meldungen").innerHTML = [...r.warnungen.map((w) => `<li>Hinweis: ${esc(w)}</li>`), ...r.fehler.map((f) => `<li class="fehler">Fehler: ${esc(f)}</li>`)].join("");
  $("#ir-body").innerHTML = r.aenderungen.map((a) => {
    const teile = [];
    if (a.nach) teile.push(`${esc(a.von)} → <b>${esc(a.nach)}</b>`);
    a.felder.forEach((f) => teile.push(`${FELD_NAMEN[f.feld] || esc(f.feld)}: ${esc(f.alt || "–")} → <b>${esc(f.neu || "–")}</b>`));
    return `<tr><td><b>${esc(a.titel)}</b><div class="sub">${esc(a.autor)}</div></td><td>${teile.join("<br>")}</td></tr>`;
  }).join("") + (n > r.aenderungen.length ? `<tr><td colspan="2">… und ${n - r.aenderungen.length} weitere</td></tr>` : "");
  $("#ir-body").closest(".table-wrap").classList.toggle("hidden", !n);
  $("#ir-uebernehmen").classList.toggle("hidden", !n);
  $("#import-regale-dialog").showModal();
}
$("#ir-close").addEventListener("click", () => $("#import-regale-dialog").close());
$("#ir-uebernehmen").addEventListener("click", () => versuche(async () => {
  const r = await post("regalliste_import", { datei: importDatei, uebernehmen: true });
  $("#import-regale-dialog").close();
  toast(r.umstellen ? `Übernommen. ${r.umstellen} ${r.umstellen === 1 ? "Buch hat" : "Bücher haben"} einen neuen Platz (siehe „Zu tun“).` : "Übernommen.");
  await ladeRegale();
  $("#regal-aufgaben").scrollIntoView({ behavior: "smooth", block: "start" });
}));

$("#regale-liste").addEventListener("click", (e) => {
  const d = e.target.dataset;
  if (d.isbn && waehlen) {
    auswahl.has(d.isbn) ? auswahl.delete(d.isbn) : auswahl.add(d.isbn);
    e.target.classList.toggle("gewaehlt", auswahl.has(d.isbn));
    return zeigeAuswahl();
  }
  if (d.isbn) return e.target.matches(".neu, .umstellen") ? fragEingeraeumt(d.isbn) : oeffneVorschau(d.isbn);
  if (d.alleRegal) {
    const fach = regalDaten.regale.find((r) => r.id === Number(d.alleRegal)).inhalt[Number(d.alleFach)];
    const alleDrin = fach.every((b) => auswahl.has(b.isbn));
    fach.forEach((b) => (alleDrin ? auswahl.delete(b.isbn) : auswahl.add(b.isbn)));
    return markiereAuswahl();
  }
  if (d.scanRegal) return oeffneFachScan(Number(d.scanRegal), Number(d.scanFach));
  if (d.drucken) return drucken("regale", { regal: d.drucken });
  if (d.bearbeiten) return oeffneRegal(regalDaten.regale.find((r) => r.id === Number(d.bearbeiten)));
  if (d.hoch || d.runter) return versuche(async () =>
    zeichneRegale(await post("regal_move", { id: Number(d.hoch || d.runter), richtung: d.hoch ? "hoch" : "runter" })));
  if (d.loeschen) {
    const r = regalDaten.regale.find((x) => x.id === Number(d.loeschen));
    if (confirm(`Regal „${r.name}“ löschen? Die Bücher kommen in die anderen Regale.`))
      versuche(async () => { zeichneRegale(await post("regal_delete", { id: r.id })); toast("Regal gelöscht"); });
  }
});
$("#regale-liste").addEventListener("toggle", (e) => {
  // Beim Suchen sind alle Treffer aufgeklappt – das nicht als Wahl merken
  if ($("#regal-suche").value.trim()) return;
  if (e.target.dataset.regal) speicherSchreiben("regalOffen" + e.target.dataset.regal, e.target.open ? "1" : "0");
}, true);
// Grünes/gelbes Buch antippen: bestätigen, dass es jetzt an seinem Platz steht
let eiIsbn = null;
function fragEingeraeumt(isbn) {
  const b = regalDaten.regale.flatMap((r) => r.inhalt.flat()).find((x) => x.isbn === isbn);
  if (!b) return oeffneVorschau(isbn);
  eiIsbn = isbn;
  $("#ei-titel").textContent = b.neu ? "Eingeräumt?" : "Umgestellt?";
  $("#ei-text").innerHTML = b.neu
    ? `Hast du <b>${esc(b.titel)}</b> in <b>${esc(b.nach)}</b> gestellt?`
    : `Hast du <b>${esc(b.titel)}</b> von ${esc(b.von)} nach <b>${esc(b.nach)}</b> umgestellt?`;
  $("#ei-ja").textContent = b.neu ? "Ja, steht drin" : "Ja, umgestellt";
  $("#eingeraeumt-dialog").showModal();
  $("#ei-ja").focus();
}
$("#ei-abbrechen").addEventListener("click", () => $("#eingeraeumt-dialog").close());
$("#ei-ansehen").addEventListener("click", () => { $("#eingeraeumt-dialog").close(); oeffneVorschau(eiIsbn); });
$("#ei-ja").addEventListener("click", () => versuche(async () => {
  zeichneRegale(await post("buecher_eingeraeumt", { isbns: [eiIsbn] }));
  $("#eingeraeumt-dialog").close();
  toast("Gespeichert");
}));
$("#regal-umstellen").addEventListener("click", (e) => {
  const li = e.target.closest("[data-isbn]");
  if (li) fragEingeraeumt(li.dataset.isbn);
});

$("#regal-uebernehmen").addEventListener("click", () => versuche(async () => {
  zeichneRegale(await post("regale_uebernehmen"));
  toast("Gespeichert. So stehen die Bücher jetzt im Regal");
}));

// --- Programm-Update ---
function zeigeUpdate(r) {
  $("#update-text").textContent = r.neu
    ? `Version ${r.verfuegbar} ist verfügbar (installiert: ${r.installiert}). Deine Daten bleiben beim Update erhalten, ScanBook startet danach von selbst neu.`
    : `ScanBook ist auf dem neuesten Stand (Version ${r.installiert}).`;
  $("#update-install").classList.toggle("hidden", !r.neu);
  $("#update-install").textContent = r.neu ? `Version ${r.verfuegbar} installieren` : "";
  $("#update-hinweis").classList.toggle("hidden", !r.neu);
  $("#update-hinweis").textContent = `Update auf ${r.verfuegbar}`;
}
$("#update-check").addEventListener("click", () => versuche(async () => {
  const knopf = $("#update-check");
  knopf.disabled = true;
  knopf.textContent = "Suche …";
  try { zeigeUpdate(await get("update_check")); } finally { knopf.disabled = false; knopf.textContent = "Nach Updates suchen"; }
}));
$("#update-hinweis").addEventListener("click", () => {
  zeigeTab("verwaltung");
  $("#update-karte").scrollIntoView({ behavior: "smooth" });
});
$("#update-install").addEventListener("click", () => {
  if (!confirm("Update installieren? ScanBook startet neu.")) return;
  versuche(async () => {
    const knopf = $("#update-install");
    knopf.disabled = true;
    knopf.textContent = "Installiere …";
    const alt = info.version;
    const r = await post("update_install");
    $("#update-text").textContent = `Version ${r.version} installiert. ScanBook startet neu …`;
    // Warten, bis der neu gestartete Server antwortet, dann die Seite neu laden
    for (let i = 0; i < 40; i++) {
      await new Promise((ok) => setTimeout(ok, 1000));
      const neu = await get("info").catch(() => null);
      if (neu && neu.version !== alt) { location.reload(); return; }
    }
    knopf.disabled = false;
    knopf.textContent = "Jetzt installieren";
    toast("ScanBook antwortet nicht. Bitte im Terminal neu starten und die Seite neu laden.", true);
  });
});

// --- Ausleihe ---
let ausleihen = [];
let markierteIsbn = null;

async function ladeNamen() {
  const [namen, sc] = await Promise.all([get("borrowers").catch(() => []), get("schueler").catch(() => ({ schueler: [] }))]);
  // Schüler mit Klasse, dazu frühere Namen (z. B. Lehrkräfte), die kein Schüler sind
  const schuelerNamen = new Set(sc.schueler.map((x) => x.name.toLowerCase()));
  const vorschlaege = [...sc.schueler.map((x) => x.klasse ? `${x.name} (${x.klasse})` : x.name),
    ...namen.filter((n) => !schuelerNamen.has(n.toLowerCase()))];
  $("#namen-liste").innerHTML = vorschlaege.map((n) => `<option value="${esc(n)}">`).join("");
}

let ausleihStatus = "alle";
const AUSLEIH_STATUS = { alle: () => true, ueber: (a) => a.tage < 0, bald: (a) => a.tage >= 0 && a.tage <= 2 };
async function ladeAusleihen() {
  await versuche(async () => {
    const neu = await getNeu("loans");
    if (!neu && $("#loans-body").children.length) return;  // nichts geändert
    if (neu) ausleihen = neu;
    const anzahl = (k) => ausleihen.filter(AUSLEIH_STATUS[k]).length;
    const ueber = anzahl("ueber"), bald = anzahl("bald");
    const personen = new Set(ausleihen.map((a) => a.ausleiher.toLowerCase())).size;
    $("#ausleihe-tiles").innerHTML = [
      [ausleihen.length, "Ausgeliehen", "alle", ""],
      [ueber, "Überfällig", "ueber", ueber ? "alert" : ""],
      [bald, "Bald fällig", "bald", bald ? "warn" : ""],
      [personen, personen === 1 ? "Person mit Büchern" : "Personen mit Büchern", "", ""],
    ].map(([wert, label, status, art]) =>
      `<div class="tile ${art}" ${status ? `data-status="${status}" role="button" tabindex="0"` : ""}><div class="value">${wert}</div><div class="label">${label}</div></div>`).join("");
    $("#anz-alle").textContent = ausleihen.length;
    $("#anz-ueber").textContent = ueber;
    $("#anz-bald").textContent = bald;
    zeichneAusleihen();
  });
}

function setzeAusleihStatus(status) {
  ausleihStatus = status;
  document.querySelectorAll("#loans-status button").forEach((b) => b.classList.toggle("active", b.dataset.status === status));
  zeichneAusleihen();
}
$("#loans-status").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-status]");
  if (b) setzeAusleihStatus(b.dataset.status);
});
$("#ausleihe-tiles").addEventListener("click", (e) => {
  const t = e.target.closest("[data-status]");
  if (!t) return;
  setzeAusleihStatus(t.dataset.status);
  $("#loans-status").scrollIntoView({ behavior: "smooth", block: "start" });
});

function ausleihZeile(a) {
  return `
    <tr class="${markierteIsbn ? "highlight" : ""}">
      <td><b>${esc(a.titel)}</b><div class="sub">${esc(a.autor)}${a.exemplar ? ` · ${esc(a.exemplar)}` : ""}</div></td>
      <td>${esc(a.ausleiher)}${a.klasse ? `<div class="sub">Klasse ${esc(a.klasse)}</div>` : ""}</td>
      <td class="num">${deDatum(a.ausgeliehen_am)}</td>
      <td class="num">${deDatum(a.rueckgabe_bis)}${ich?.rolle === "admin" ? ` <button class="btn-icon datum-aendern" type="button" data-datum="${a.id}" title="Rückgabedatum ändern" aria-label="Rückgabedatum ändern"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4L19 9l-4-4L4 16z"/></svg></button>` : ""}${a.verlaengerungen ? `<div class="sub">${a.verlaengerungen}× verlängert</div>` : ""}</td>
      <td>${statusBadge(a.tage)}</td>
      <td style="white-space:nowrap">
        <button class="btn small" data-return="${a.id}">Zurückgeben</button>
        <button class="btn small secondary" data-extend="${a.id}">Verlängern</button>
      </td>
    </tr>`;
}
function zeichneAusleihen() {
  const filter = $("#loans-filter").value.trim().toLowerCase();
  const liste = ausleihen.filter((a) =>
    (!markierteIsbn || a.isbn === markierteIsbn) &&
    (markierteIsbn || AUSLEIH_STATUS[ausleihStatus](a)) &&
    (!filter || [a.ausleiher, a.titel, a.klasse, a.exemplar].some((x) => x.toLowerCase().includes(filter))));
  const leer = `<tr><td colspan="6" class="empty">${ausleihen.length ? "Keine passenden Ausleihen." : "Keine Bücher ausgeliehen, alle Exemplare sind in der Bücherei."}</td></tr>`;
  stueckweise($("#loans-body"), $("#loans-mehr"), liste, ausleihZeile, leer, true);
}
$("#loans-filter").addEventListener("input", zeichneAusleihen);
$("#mahnbriefe-btn").addEventListener("click", () => drucken("mahnbriefe"));
$("#mahnbriefe-btn2").addEventListener("click", () => drucken("mahnbriefe"));

async function zurueckgeben(id) {
  await versuche(async () => {
    const r = await post("return", { id });
    toast(`„${r.titel}“ von ${r.ausleiher} zurückgegeben` + (r.verspaetung ? `, ${r.verspaetung} Tag(e) zu spät` : ""));
    markierteIsbn = null;
    $("#re-info").textContent = "Oder unten in der Liste auswählen.";
    $("#re-info").classList.remove("error");
    await ladeAusleihen();
    $("#re-isbn").focus();
  });
}
async function verlaengern(id) {
  const eingabe = prompt("Um wie viele Tage verlängern?", info.standard_leihdauer);
  if (eingabe === null) return;
  await versuche(async () => {
    const r = await post("extend", { id, tage: eingabe });
    toast(`„${r.titel}“ verlängert bis ${deDatum(r.rueckgabe_bis)}`);
    await ladeAusleihen();
  });
}
function datumAendern(id) {
  const a = ausleihen.find((x) => x.id === id);
  if (!a) return;
  const form = $("#datum-form");
  form.id.value = id;
  form.datum.value = a.rueckgabe_bis;
  $("#datum-info").textContent = `„${a.titel}“ bei ${a.ausleiher}. Ein Datum in der Vergangenheit macht die Ausleihe sofort überfällig.`;
  $("#datum-dialog").showModal();
  form.datum.focus();
}
$("#datum-close").addEventListener("click", () => $("#datum-dialog").close());
$("#datum-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const form = e.target;
  versuche(async () => {
    const r = await post("rueckgabedatum", { id: Number(form.id.value), datum: form.datum.value });
    toast(`„${r.titel}“: Rückgabe jetzt bis ${deDatum(r.rueckgabe_bis)}`);
    $("#datum-dialog").close();
    await ladeAusleihen();
  });
});
$("#loans-body").addEventListener("click", (e) => {
  if (e.target.dataset.datum) datumAendern(Number(e.target.dataset.datum));
  if (e.target.dataset.return) zurueckgeben(Number(e.target.dataset.return));
  if (e.target.dataset.extend) verlaengern(Number(e.target.dataset.extend));
});

// Ausleihen: erst die Person (Ausweis oder Name), dann beliebig viele Bücher
let ausleihPerson = null;
function zeigeAusleihPerson(p) {
  ausleihPerson = p;
  const box = $("#co-person");
  box.classList.remove("error");
  $("#co-isbn").disabled = !p;
  $("#co-fertig").disabled = !p;
  if (!p) { box.textContent = "Noch niemand ausgewählt."; return; }
  const ueber = (p.ausleihen || []).filter((a) => a.tage < 0).length;
  const anzahl = (p.ausleihen || []).length;
  const kuerzel = p.name.split(/\s+/).map((t) => t[0] || "").slice(0, 2).join("").toUpperCase();
  box.innerHTML = `<div class="person-box"><div class="avatar">${esc(kuerzel)}</div><div>
    <b>${esc(p.name)}</b>${p.klasse ? ` · Klasse ${esc(p.klasse)}` : ""}${p.ausweis ? ` · ${codeHtml(p.ausweis)}` : ""}
    <div class="sub">${p.id ? (anzahl ? `Hat ${anzahl} ${anzahl === 1 ? "Buch" : "Bücher"} ausgeliehen` : "Hat gerade nichts ausgeliehen") : "Kein Schüler aus der Liste, wird als Name eingetragen"}</div>
    ${ueber ? `<span class="badge danger">${ueber} überfällig</span>` : ""}</div></div>`;
}
async function waehlePerson(eingabe) {
  eingabe = eingabe.trim();
  $("#co-log").innerHTML = "";
  if (!eingabe) { zeigeAusleihPerson(null); return; }
  try {
    const r = await get("code", { c: eingabe });
    if (r.typ === "schueler") { zeigeAusleihPerson(r.schueler); return true; }
    throw new Error("Das ist ein Buch, kein Ausweis. Bitte zuerst den Schülerausweis scannen.");
  } catch (e) {
    if (!/weder ein Schülerausweis/.test(e.message)) {
      zeigeAusleihPerson(null);
      $("#co-person").classList.add("error");
      $("#co-person").textContent = e.message;
      return false;
    }
  }
  // Kein Ausweis: Schüler aus der Vorschlagsliste ("Name (Klasse)") oder ein frei eingegebener Name
  const sc = await get("schueler", { q: eingabe.replace(/\s*\([^()]*\)$/, "") }).catch(() => ({ schueler: [] }));
  const treffer = sc.schueler.filter((x) => [x.name, `${x.name} (${x.klasse})`].some((n) => n.toLowerCase() === eingabe.toLowerCase()));
  if (treffer.length === 1) {
    const r = await get("code", { c: treffer[0].ausweis });
    zeigeAusleihPerson(r.schueler);
  } else {
    zeigeAusleihPerson({ name: eingabe });
  }
  return true;
}
$("#person-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (await waehlePerson($("#co-name").value)) $("#co-isbn").focus();
});
$("#co-name").addEventListener("change", () => waehlePerson($("#co-name").value));
// Das Formular hat zwei Felder und keinen Absenden-Knopf, darum [Enter] im Buchfeld selbst abfangen
$("#co-isbn").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("#checkout-form").requestSubmit(); }
});
$("#co-fertig").addEventListener("click", () => {
  $("#co-name").value = "";
  zeigeAusleihPerson(null);
  $("#co-log").innerHTML = "";
  $("#co-name").focus();
});
$("#checkout-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const feld = $("#co-isbn");
  const code = feld.value.trim();
  if (!code || !ausleihPerson) return;
  feld.value = "";
  versuche(async () => {
    // Nächsten Ausweis gescannt? Dann einfach die Person wechseln
    const was = await get("code", { c: code });
    if (was.typ === "schueler") {
      $("#co-name").value = was.schueler.ausweis;
      zeigeAusleihPerson(was.schueler);
      $("#co-log").innerHTML = "";
      return;
    }
    if (was.ausgeliehen_an) throw new Error(`Das Exemplar ${was.exemplar} ist noch an ${was.ausgeliehen_an} ausgeliehen. Bitte erst zurückgeben.`);
    const r = await post("checkout", { code, ausleiher: ausleihPerson.ausweis || ausleihPerson.name, tage: $("#co-tage").value });
    toast(`„${r.titel}“ an ${r.ausleiher} ausgeliehen, bis ${deDatum(r.rueckgabe_bis)}`);
    $("#co-log").insertAdjacentHTML("afterbegin",
      `<li><span><b>${esc(r.titel)}</b>${r.exemplar ? " " + codeHtml(r.exemplar) : ""}</span><span class="time">bis ${deDatum(r.rueckgabe_bis)}</span></li>`);
    if (ausleihPerson.ausweis) zeigeAusleihPerson((await get("code", { c: ausleihPerson.ausweis })).schueler);
    await ladeAusleihen();
  }).finally(() => feld.focus());
});

// Rückgabe per Scan
$("#return-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const feld = $("#re-isbn");
  const isbn = feld.value.trim();
  const infoBox = $("#re-info");
  feld.value = "";
  infoBox.classList.remove("error");
  if (!isbn) { markierteIsbn = null; zeichneAusleihen(); return; }
  versuche(async () => {
    try {
      const treffer = await get("loans", { code: isbn });
      if (treffer.length === 1 && treffer[0].exemplar.toLowerCase() === isbn.replace(/[ßẞ]/g, "-").toLowerCase()) {
        return zurueckgeben(treffer[0].id);  // Mediencode: eindeutig, ohne Rückfrage
      }
      if (!treffer.length) {
        markierteIsbn = null;
        infoBox.classList.add("error");
        infoBox.textContent = "Für dieses Buch gibt es keine aktive Ausleihe.";
      } else if (treffer.length === 1) {
        const a = treffer[0];
        if (confirm(`„${a.titel}“ von ${a.ausleiher} zurückgeben?`)) return zurueckgeben(a.id);
        markierteIsbn = a.isbn;
        infoBox.textContent = "Ausleihe unten hervorgehoben.";
      } else {
        markierteIsbn = treffer[0].isbn;
        infoBox.innerHTML = `<b>${esc(treffer[0].titel)}</b> ist ${treffer.length}× ausgeliehen. Bitte unten die richtige Person wählen.`;
      }
      zeichneAusleihen();
    } catch (err) {
      infoBox.classList.add("error");
      infoBox.textContent = err.message;
    }
  });
});

// --- Schüler ---
let schuelerDaten = { schueler: [], klassen: [] };
let schuelerAnsicht = "liste";
function zeigeSchuelerAnsicht(ansicht, laden = true) {
  schuelerAnsicht = ansicht;
  document.querySelectorAll("#schueler-ansicht button").forEach((b) => b.classList.toggle("active", b.dataset.ansicht === ansicht));
  $("#ansicht-liste").classList.toggle("hidden", ansicht !== "liste");
  $("#ansicht-verlauf").classList.toggle("hidden", ansicht !== "verlauf");
  if (laden) LADER.schueler();
}
$("#schueler-ansicht").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ansicht]");
  if (b) zeigeSchuelerAnsicht(b.dataset.ansicht);
});
let aktiveKlasse = null;
async function ladeSchueler() {
  await versuche(async () => {
    const params = { q: $("#schueler-suche").value };
    if (aktiveKlasse !== null) params.klasse = aktiveKlasse;
    schuelerDaten = await get("schueler", params);
    if (aktiveKlasse !== null && !schuelerDaten.klassen.includes(aktiveKlasse)) { aktiveKlasse = null; return ladeSchueler(); }
    const liste = schuelerDaten.schueler;
    $("#klassen-chips").innerHTML = schuelerDaten.klassen.length
      ? [`<button class="chip ${aktiveKlasse === null ? "active" : ""}" data-alle="1">Alle</button>`,
        ...schuelerDaten.klassen.map((k) => `<button class="chip ${k === aktiveKlasse ? "active" : ""}" data-klasse="${esc(k)}">${k ? esc(k) : "ohne Klasse"}</button>`)].join("")
      : "";
    $("#klassen-liste").innerHTML = schuelerDaten.klassen.filter(Boolean).map((k) => `<option value="${esc(k)}">`).join("");
    $("#schueler-anzahl").textContent = liste.length
      ? `${liste.length} Schüler${aktiveKlasse ? ` in Klasse ${aktiveKlasse}` : ""}. Klicke auf einen Namen zum Bearbeiten.`
      : "";
    $("#ausweise-drucken").disabled = !liste.length;
    $("#ausweise-drucken").textContent = aktiveKlasse ? `Ausweise Klasse ${aktiveKlasse} drucken` : "Alle Ausweise drucken";
    const leer = `<tr><td colspan="5" class="empty">${$("#schueler-suche").value.trim() ? "Niemand gefunden." : "Noch keine Schüler. Lege sie einzeln an oder importiere eine Klassenliste."}</td></tr>`;
    stueckweise($("#schueler-body"), $("#schueler-mehr"), liste, (x) => `
      <tr class="clickable" data-id="${x.id}">
        <td><b>${esc(x.nachname)}</b>, ${esc(x.vorname)}</td>
        <td>${esc(x.klasse)}</td>
        <td>${codeHtml(x.ausweis)}</td>
        <td>${x.aktiv ? `${x.aktiv} ${x.aktiv === 1 ? "Buch" : "Bücher"}` : `<span class="sub">–</span>`}${x.ueberfaellig ? ` <span class="badge danger">${x.ueberfaellig} überfällig</span>` : ""}</td>
        <td style="text-align:right"><button class="btn small secondary" type="button" data-ausweis="${x.id}">Ausweis</button></td>
      </tr>`, leer);
  });
}
$("#schueler-suche").addEventListener("input", debounce(ladeSchueler));
$("#klassen-chips").addEventListener("click", (e) => {
  const d = e.target.dataset;
  if (d.alle) aktiveKlasse = null;
  else if (d.klasse !== undefined) aktiveKlasse = d.klasse;
  else return;
  ladeSchueler();
});
$("#ausweise-drucken").addEventListener("click", () =>
  drucken("ausweise", aktiveKlasse !== null ? { klasse: aktiveKlasse } : {}));
$("#schueler-body").addEventListener("click", (e) => {
  if (e.target.dataset.ausweis) return drucken("ausweise", { ids: e.target.dataset.ausweis });
  const zeile = e.target.closest("tr[data-id]");
  if (zeile) oeffneSchueler(schuelerDaten.schueler.find((x) => x.id === Number(zeile.dataset.id)));
});
async function oeffneSchueler(x) {
  const form = $("#schueler-form");
  form.reset();
  form.id.value = x?.id ?? "";
  for (const f of ["vorname", "nachname", "klasse", "ausweis", "email"]) form[f].value = x?.[f] ?? "";
  if (!x && aktiveKlasse) form.klasse.value = aktiveKlasse;
  $("#schueler-dlg-titel").textContent = x ? x.name : "Neuer Schüler";
  $("#sc-drucken").classList.toggle("hidden", !x);
  $("#sc-loeschen").classList.toggle("hidden", !x);
  $("#sc-ausleihen-block").classList.add("hidden");
  $("#schueler-dialog").showModal();
  form.vorname.focus();
  if (x?.aktiv) {
    const r = await get("code", { c: x.ausweis }).catch(() => null);
    if (!r) return;
    $("#sc-ausleihen").innerHTML = r.schueler.ausleihen.map((a) =>
      `<li><span>${esc(a.titel)}</span>${a.exemplar ? codeHtml(a.exemplar) : ""}<span class="time">bis ${deDatum(a.bis)}</span>${statusBadge(a.tage)}</li>`).join("");
    $("#sc-ausleihen-block").classList.remove("hidden");
  }
}
$("#schueler-neu").addEventListener("click", () => oeffneSchueler(null));
$("#sc-close").addEventListener("click", () => $("#schueler-dialog").close());
$("#sc-drucken").addEventListener("click", () => drucken("ausweise", { ids: $("#schueler-form").id.value }));
$("#schueler-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const daten = formDaten(e.target);
    const neu = !daten.id;
    const x = await post("schueler_save", { ...daten, id: Number(daten.id) || null });
    toast(`${x.name} gespeichert, Ausweis ${x.ausweis}`);
    if (neu) {
      // Gleich den nächsten Schüler derselben Klasse erfassen
      const form = $("#schueler-form");
      for (const f of ["vorname", "nachname", "ausweis", "email"]) form[f].value = "";
      form.vorname.focus();
    } else {
      $("#schueler-dialog").close();
    }
    ladeSchueler();
  });
});
$("#sc-loeschen").addEventListener("click", () => {
  const form = $("#schueler-form");
  if (!confirm(`${form.vorname.value} ${form.nachname.value} löschen? Frühere Ausleihen bleiben im Verlauf.`)) return;
  versuche(async () => {
    await post("schueler_delete", { id: Number(form.id.value) });
    toast("Schüler gelöscht");
    $("#schueler-dialog").close();
    ladeSchueler();
  });
});
$("#schueler-import-btn").addEventListener("click", () => {
  $("#import-form").reset();
  $("#import-dialog").showModal();
  $("#import-text").focus();
});
$("#import-close").addEventListener("click", () => $("#import-dialog").close());
$("#import-datei").addEventListener("change", async (e) => {
  const datei = e.target.files[0];
  if (!datei) return;
  const bytes = new Uint8Array(await datei.arrayBuffer());
  // Excel speichert CSV oft als Windows-1252 statt UTF-8
  let inhalt;
  try { inhalt = new TextDecoder("utf-8", { fatal: true }).decode(bytes); } catch { inhalt = new TextDecoder("windows-1252").decode(bytes); }
  $("#import-text").value = inhalt;
});
$("#import-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const r = await post("schueler_import", { text: $("#import-text").value });
    toast(`${r.neu} Schüler importiert` + (r.vorhanden ? `, ${r.vorhanden} gab es schon` : "")
      + (r.mails ? `, bei ${r.mails} die E-Mail ergänzt` : ""), false);
    if (r.fehler.length) alert("Diese Zeilen wurden nicht übernommen:\n\n" + r.fehler.slice(0, 20).join("\n") + (r.fehler.length > 20 ? `\n… und ${r.fehler.length - 20} weitere` : ""));
    else $("#import-dialog").close();
    ladeSchueler();
  });
});

// --- Ausleiher ---
let aktivePerson = null;
async function ladePersonen() {
  await versuche(async () => {
    const namen = await get("borrowers", { q: $("#personen-suche").value });
    const zeigen = namen.slice(0, 40);
    $("#personen-liste").innerHTML = namen.length
      ? zeigen.map((n) => `<button class="chip ${n === aktivePerson ? "active" : ""}" data-name="${esc(n)}">${esc(n)}</button>`).join("")
        + (namen.length > zeigen.length ? `<span class="hint" style="align-self:center;margin:0">… und ${namen.length >= 500 ? "viele" : namen.length - zeigen.length} weitere. Tippe einen Namen ein.</span>` : "")
      : `<span class="hint">Niemand gefunden.</span>`;
  });
}
$("#personen-suche").addEventListener("input", debounce(ladePersonen));
$("#personen-liste").addEventListener("click", (e) => {
  if (e.target.dataset.name) zeigePerson(e.target.dataset.name);
});
async function zeigePerson(name) {
  aktivePerson = name;
  document.querySelectorAll("#personen-liste .chip").forEach((c) => c.classList.toggle("active", c.dataset.name === name));
  await versuche(async () => {
    const p = await get("borrower", { name });
    const aktivZeilen = p.aktiv.map((a) => `
      <tr><td><b>${esc(a.titel)}</b></td><td class="num">${deDatum(a.ausgeliehen_am)}</td><td class="num">${deDatum(a.rueckgabe_bis)}</td><td>${statusBadge(a.tage)}</td></tr>`).join("");
    const frueherZeilen = p.frueher.map((a) => `
      <tr><td>${esc(a.titel)}</td><td class="num">${deDatum(a.ausgeliehen_am)}</td><td class="num">${deDatum(a.zurueckgegeben_am)}</td></tr>`).join("");
    $("#person-detail").innerHTML = `
      <div class="card">
        <h2>${esc(p.name)}</h2>
        <h3 style="margin-top:16px">Aktuell ausgeliehen (${p.aktiv.length})</h3>
        ${p.aktiv.length ? `<div class="table-wrap" style="margin-bottom:0"><table><thead><tr><th>Buch</th><th>Geliehen am</th><th>Rückgabe bis</th><th>Status</th></tr></thead><tbody>${aktivZeilen}</tbody></table></div>` : `<p class="hint">Nichts.</p>`}
      </div>
      <div class="card">
        <h3>Frühere Ausleihen (${p.frueher.length})</h3>
        ${p.frueher.length ? `<div class="table-wrap"><table><thead><tr><th>Buch</th><th>Geliehen am</th><th>Zurückgegeben am</th></tr></thead><tbody>${frueherZeilen}</tbody></table></div>` : `<p class="hint">Keine.</p>`}
      </div>`;
  });
}

// --- Statistik ---
async function ladeStatistik() {
  await versuche(async () => {
    const s = await get("stats");
    const tiles = [
      [s.titel, "Verschiedene Titel"],
      [s.exemplare, "Exemplare gesamt"],
      [s.verfuegbar, "Davon verfügbar"],
      [s.aktiv, `Aktive Ausleihen (${s.personen} Person${s.personen === 1 ? "" : "en"})`],
      [s.ueberfaellig, "Überfällig", s.ueberfaellig > 0],
    ];
    $("#stat-tiles").innerHTML = tiles.map(([wert, label, alarm]) =>
      `<div class="tile ${alarm ? "alert" : ""}"><div class="value">${wert}</div><div class="label">${label}</div></div>`).join("");
    $("#stat-top").innerHTML = s.top.length
      ? `<ol class="top">${s.top.map((t) => `<li>${esc(t.titel)} <span class="sub" style="color:var(--muted)">(${t.anzahl}×)</span></li>`).join("")}</ol>`
      : `<p class="hint">Noch keine Ausleihen.</p>`;
  });
}
$("#backup-btn").addEventListener("click", () => versuche(async () => {
  const r = await post("backup");
  toast("Backup gespeichert: " + r.pfad.split(/[\\/]/).slice(-2).join("/"));
  ladeBackups();
}));
function zeigeBackups(d) {
  const zeit = d.letztes ? new Date(d.letztes).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
  $("#backup-info").textContent = `ScanBook sichert einmal am Tag automatisch, die letzten ${d.behalten} Tage bleiben erhalten. `
    + (zeit ? `Letztes Backup: ${zeit} · ${d.anzahl} Backup${d.anzahl === 1 ? "" : "s"} im Ordner „backups“.` : "Noch kein Backup vorhanden.");
  if (document.activeElement !== $("#backup-ordner")) $("#backup-ordner").value = d.zweiter_ordner;
  $("#backup-warnung").classList.toggle("hidden", !d.kopie_fehler);
  $("#backup-warnung").textContent = d.kopie_fehler ? `Kopie in den zweiten Ordner hat nicht geklappt: ${d.kopie_fehler}` : "";
}
async function ladeBackups() {
  await versuche(async () => zeigeBackups(await get("backups")));
}
$("#backup-ordner-btn").addEventListener("click", () => versuche(async () => {
  const d = await post("backup_ordner", { ordner: $("#backup-ordner").value.trim() });
  zeigeBackups(d);
  toast(d.zweiter_ordner ? "Backups werden ab jetzt auch dorthin kopiert" : "Es wird nur noch im Ordner „backups“ gesichert");
}));

// --- Einstellungen ---
async function ladeEinstellungen() {
  await versuche(async () => {
    const liste = await get("settings");
    $("#settings-fields").innerHTML = liste.map((e) => `
      <div><label for="st-${e.key}">${esc(e.label)}</label>
      <input id="st-${e.key}" name="${e.key}" value="${esc(e.wert)}" ${e.zahl ? 'type="number" min="0"' : ""}></div>`).join("");
  });
}
function zeigeLogoEinstellung(adresse, gast) {
  setzeLogo(adresse);
  $("#logo-vorschau").replaceChildren(logoElement(adresse));
  $("#logo-text").textContent = !adresse ? "Gerade wird das ScanBook-Logo verwendet."
    : adresse.startsWith("/logo") ? "Gerade wird dein hochgeladenes Bild verwendet." : "Gerade wird das Bild von diesem Link verwendet: " + adresse;
  if (document.activeElement !== $("#logo-link")) $("#logo-link").value = adresse.startsWith("/logo") ? "" : adresse;
  if (gast !== undefined) $("#gast-katalog").checked = gast;
}
async function ladeLogoEinstellung() {
  const d = await get("anmeldung");
  zeigeLogoEinstellung(d.logo, d.gast_katalog);
}
$("#logo-hochladen").addEventListener("click", () => $("#logo-datei").click());
$("#logo-datei").addEventListener("change", (e) => {
  const datei = e.target.files[0];
  e.target.value = "";
  if (!datei) return;
  if (datei.size > 1024 * 1024) { toast("Das Bild ist zu groß (höchstens 1 MB).", true); return; }
  const leser = new FileReader();
  leser.onload = () => versuche(async () => {
    zeigeLogoEinstellung((await post("logo", { art: "datei", daten: leser.result })).logo);
    toast("Neues Logo gespeichert");
  });
  leser.readAsDataURL(datei);
});
$("#logo-link-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    zeigeLogoEinstellung((await post("logo", { art: "link", url: $("#logo-link").value.trim() })).logo);
    toast("Logo-Link gespeichert");
  });
});
$("#logo-standard").addEventListener("click", () => versuche(async () => {
  zeigeLogoEinstellung((await post("logo", { art: "standard" })).logo);
  toast("Wieder das ScanBook-Logo");
}));
$("#gast-katalog").addEventListener("change", (e) => versuche(async () => {
  const d = await post("gast", { an: e.target.checked });
  toast(d.gast_katalog ? "Gäste können den Katalog jetzt ohne Anmeldung ansehen" : "Gast-Ansicht ausgeschaltet");
}));
$("#settings-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    await post("settings", { werte: formDaten(e.target) });
    toast("Einstellungen gespeichert");
    await ladeInfo();
  });
});

// --- E-Mail-Versand ---
function zeigePasswortInfo(d) {
  $("#mail-passwort-info").textContent = d.passwort_gespeichert
    ? "Das Passwort ist auf diesem PC gespeichert, verschlüsselt mit deinem Windows-Konto. Auf einem anderen PC oder in einem Backup lässt es sich nicht lesen. Beim Senden wird es nicht mehr abgefragt."
    : !d.speichern_moeglich
      ? "Sicher speichern geht nur unter Windows. Das Passwort wird beim ersten Senden abgefragt und gilt bis zum Beenden von ScanBook."
      : d.passwort_gesetzt
        ? "Das Passwort ist eingegeben und gilt bis zum Beenden von ScanBook. Wenn du es hier speicherst, fragt ScanBook nicht mehr danach."
        : "Noch kein Passwort gespeichert. Du kannst es hier speichern (verschlüsselt mit deinem Windows-Konto) oder beim Senden jedes Mal eingeben.";
  $("#mail-passwort-zeile").classList.toggle("hidden", !d.speichern_moeglich);
  $("#mail-pw-speichern-btn").textContent = d.passwort_gespeichert ? "Neues Passwort speichern" : "Passwort speichern";
  $("#mail-vergessen-btn").classList.toggle("hidden", !d.passwort_gesetzt && !d.passwort_gespeichert);
}
async function ladeMailEinstellungen() {
  await versuche(async () => {
    const d = await get("mail_settings");
    $("#ml-smtp_sicherheit").innerHTML = Object.entries(d.sicherheit).map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
    for (const f of d.felder) {
      const feld = $("#ml-" + f.key);
      feld.value = f.wert;
      if (f.hinweis && feld.tagName === "INPUT" && !feld.placeholder) feld.placeholder = f.hinweis;
    }
    zeigePasswortInfo(d);
  });
}
async function mailSpeichern() {
  const werte = formDaten($("#mail-form"));
  delete werte.passwort;
  zeigePasswortInfo(await post("mail_settings", { werte }));
}
$("#ml-smtp_sicherheit").addEventListener("change", (e) => {
  const port = $("#ml-smtp_port");
  if (e.target.value === "ssl" && port.value === "587") port.value = "465";
  if (e.target.value === "starttls" && port.value === "465") port.value = "587";
});
$("#mail-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => { await mailSpeichern(); toast("E-Mail-Einstellungen gespeichert"); });
});
$("#mail-test-btn").addEventListener("click", () => versuche(async () => {
  await mailSpeichern();
  const status = await get("mail_settings");
  let passwort = "";
  if (!status.passwort_gesetzt) {
    passwort = prompt("Passwort des Mail-Kontos (wird nicht gespeichert):") || "";
    if (!passwort) return;
  }
  toast("Test-Mail wird gesendet …");
  const d = await post("mail_test", { passwort });
  zeigePasswortInfo(d);
  toast(`Test-Mail an ${d.an} gesendet. Schau in dein Postfach.`);
}));
$("#mail-vergessen-btn").addEventListener("click", () => versuche(async () => {
  if (!confirm("Passwort löschen? Danach wird es beim Senden wieder abgefragt.")) return;
  zeigePasswortInfo(await post("mail_passwort_vergessen"));
  toast("Passwort gelöscht");
}));
$("#mail-pw-speichern-btn").addEventListener("click", () => versuche(async () => {
  const passwort = $("#ml-passwort").value;
  if (!passwort) { toast("Bitte das Passwort eingeben.", true); $("#ml-passwort").focus(); return; }
  zeigePasswortInfo(await post("mail_passwort_speichern", { passwort }));
  $("#ml-passwort").value = "";
  toast("Das Passwort ist gespeichert. Schick am besten gleich eine Test-Mail.");
}));

// Adressen nach Muster vorschlagen
let vorschlaege = [];
$("#mail-vorschlaege-btn").addEventListener("click", () => versuche(async () => {
  await mailSpeichern();
  const d = await get("mail_vorschlaege");
  if (!d.muster) { toast("Bitte zuerst ein Muster eintragen, z. B. vorname.nachname@meine-schule.de", true); return; }
  vorschlaege = d.vorschlaege;
  if (!vorschlaege.length) { toast("Alle Schüler haben schon eine E-Mail-Adresse."); return; }
  $("#vs-info").textContent = `Für ${vorschlaege.length} Schüler ohne Adresse, nach dem Muster ${d.muster}. Du kannst jede Adresse vor dem Übernehmen noch ändern, z. B. bei Doppelnamen.`;
  $("#vs-body").innerHTML = vorschlaege.map((v, i) => `<tr>
    <td><input type="checkbox" data-i="${i}" checked></td><td>${esc(v.name)}</td><td>${esc(v.klasse)}</td>
    <td><input type="email" data-i="${i}" value="${esc(v.vorschlag)}"></td></tr>`).join("");
  $("#vs-alle").checked = true;
  $("#vorschlag-dialog").showModal();
}));
$("#vs-alle").addEventListener("change", (e) => {
  for (const c of $("#vs-body").querySelectorAll("input[type=checkbox]")) c.checked = e.target.checked;
});
$("#vs-close").addEventListener("click", () => $("#vorschlag-dialog").close());
$("#vorschlag-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    const eintraege = [...$("#vs-body").querySelectorAll("input[type=checkbox]:checked")].map((c) => ({
      id: vorschlaege[c.dataset.i].id,
      email: $("#vs-body").querySelector(`input[type=email][data-i="${c.dataset.i}"]`).value.trim(),
    }));
    if (!eintraege.length) { toast("Nichts ausgewählt.", true); return; }
    const d = await post("mail_adressen", { eintraege });
    toast(`${d.anzahl} E-Mail-Adresse(n) übernommen`);
    $("#vorschlag-dialog").close();
    ladeSchueler();
  });
});

// Erinnerungen senden
let mailDaten = null;
function deZeit(wert) {
  if (!wert) return "–";
  const [tag, zeit] = wert.split(" ");
  return deDatum(tag) + (zeit ? ", " + zeit.slice(0, 5) : "");
}
async function oeffneMailDialog() {
  const d = mailDaten = await get("mail_erinnerungen");
  const mit = d.personen.filter((p) => p.email), ohne = d.personen.filter((p) => !p.email);
  $("#md-info").textContent = !d.personen.length ? "Keine überfälligen Bücher, es gibt nichts zu erinnern."
    : !d.eingerichtet ? "Der Mailversand ist noch nicht eingerichtet. Ein Admin trägt die Zugangsdaten unter Verwaltung → E-Mail-Versand ein."
    : `${mit.length} von ${d.personen.length} Person(en) mit überfälligen Büchern haben eine E-Mail-Adresse. Wer in den letzten ${d.sperre_tage} Tagen schon erinnert wurde, ist nicht angehakt.`;
  $("#md-vorlage").innerHTML = (d.vorlagen.length ? d.vorlagen : ["Mahnbrief.html"]).map((n) => `<option>${esc(n)}</option>`).join("");
  $("#md-body").innerHTML = mit.map((p) => `<tr>
    <td><input type="checkbox" data-id="${p.schueler_id}" ${p.vorausgewaehlt ? "checked" : ""}></td>
    <td><b>${esc(p.name)}</b>${p.klasse ? " · " + esc(p.klasse) : ""} <span class="adresse">${esc(p.email)}</span>
      ${p.zuletzt ? `<span class="badge warn">zuletzt erinnert ${deZeit(p.zuletzt)}</span>` : ""}
      <div class="buecher">${p.buecher.map(esc).join("<br>")}</div></td></tr>`).join("")
    || `<tr><td colspan="2" class="hint">Niemand mit überfälligen Büchern hat eine E-Mail-Adresse.</td></tr>`;
  $("#md-ohne").textContent = ohne.length ? `Ohne E-Mail-Adresse (bitte Brief drucken): ${ohne.map((p) => p.name + (p.klasse ? " (" + p.klasse + ")" : "")).join(", ")}` : "";
  $("#md-briefe").classList.toggle("hidden", !ohne.length);
  $("#md-passwort-zeile").classList.toggle("hidden", d.passwort_gesetzt);
  $("#md-passwort").value = "";
  $("#md-alle").checked = mit.length > 0 && mit.every((p) => p.vorausgewaehlt);
  $("#md-senden").disabled = !mit.length || !d.eingerichtet;
  if (!$("#mail-dialog").open) $("#mail-dialog").showModal();
}
$("#mailerinnern-btn").addEventListener("click", () => versuche(oeffneMailDialog));
$("#md-alle").addEventListener("change", (e) => {
  for (const c of $("#md-body").querySelectorAll("input[type=checkbox]")) c.checked = e.target.checked;
});
$("#md-close").addEventListener("click", () => $("#mail-dialog").close());
$("#md-briefe").addEventListener("click", () => drucken("mahnbriefe"));
$("#mail-senden-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const ids = [...$("#md-body").querySelectorAll("input[type=checkbox]:checked")].map((c) => Number(c.dataset.id));
  if (!ids.length) { toast("Bitte mindestens einen Schüler anhaken.", true); return; }
  if (!mailDaten.passwort_gesetzt && !$("#md-passwort").value) { toast("Bitte das Passwort des Mail-Kontos eingeben.", true); $("#md-passwort").focus(); return; }
  if (!confirm(`${ids.length} Erinnerung(en) per E-Mail senden?`)) return;
  const knopf = $("#md-senden");
  knopf.disabled = true;
  knopf.textContent = "Wird gesendet …";
  versuche(async () => {
    const r = await post("mail_senden", { ids, vorlage: $("#md-vorlage").value, passwort: $("#md-passwort").value });
    toast(`${r.gesendet.length} Erinnerung(en) gesendet`, false);
    if (r.fehler.length) alert("Diese Mails konnten nicht gesendet werden:\n\n" + r.fehler.join("\n"));
    await oeffneMailDialog();
  }).finally(() => {
    knopf.textContent = "Senden";
    knopf.disabled = !mailDaten.eingerichtet || !mailDaten.personen.some((p) => p.email);
  });
});

// --- Eigenes Logo ---
const STANDARD_LOGO = $(".brand .logo").cloneNode(true);
const STANDARD_FAVICON = $("#favicon").href;
$("#anm-logo").replaceWith(STANDARD_LOGO.cloneNode(true));
function logoElement(adresse) {
  if (!adresse) return STANDARD_LOGO.cloneNode(true);
  const img = document.createElement("img");
  img.className = "logo";
  img.alt = "";
  img.referrerPolicy = "no-referrer";
  img.onerror = () => img.replaceWith(STANDARD_LOGO.cloneNode(true));  // Link kaputt → ScanBook-Logo
  img.src = adresse;
  return img;
}
let logoAdresse = null;
function setzeLogo(adresse) {
  if (adresse === logoAdresse) return;
  logoAdresse = adresse;
  for (const alt of [$(".brand .logo"), $(".anmelde-kopf .logo")]) alt.replaceWith(logoElement(adresse));
  $("#favicon").href = adresse || STANDARD_FAVICON;
}

// --- Anmeldung ---
let ich = null, gestartet = false;
const KATALOG_SUCHE_TEXT = $("#katalog-suche").placeholder;
// Gast-Ansicht: nur der Katalog, ohne Anmeldung
function alsGast() {
  ich = null;
  delete document.body.dataset.rolle;
  document.body.classList.add("gast");
  document.body.classList.remove("abgemeldet");
  $("#anmeldung").classList.add("hidden");
  $("#konto-name").textContent = "Gast";
  $("#konto-rolle").textContent = "nur Katalog ansehen";
  $("#katalog-suche").placeholder = "Suchen nach Titel, Autor, Serie, Genre, Verlag, Regal oder ISBN …";
  ladeInfo().catch(() => {});
  zeigeTab("katalog");
}
$("#konto-an").addEventListener("click", () => zeigeAnmeldung("login"));
$("#gast-anmelden").addEventListener("click", () => zeigeAnmeldung("login"));
$("#anm-gast-link").addEventListener("click", alsGast);
function anmeldeAnsicht(name) {
  document.querySelectorAll("#anmeldung .ansicht").forEach((el) => el.classList.toggle("hidden", el.dataset.ansicht !== name));
  setTimeout(() => $(`#anmeldung [data-ansicht="${name}"] input`)?.focus(), 30);
}
async function zeigeAnmeldung(ansicht) {
  if (!$("#anmeldung").classList.contains("hidden") && !ansicht) return;
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  document.body.classList.add("abgemeldet");
  $("#anmeldung").classList.remove("hidden");
  const d = await get("anmeldung");
  setzeLogo(d.logo);
  setzeFunktionen(d.funktionen);
  document.body.classList.toggle("gast-moeglich", d.gast_katalog && d.eingerichtet);
  $("#anm-bib").textContent = d.bib_name;
  $("#anm-bufdi-link").classList.toggle("hidden", !d.bufdi_frei);
  $("#anm-notfall-link").classList.toggle("hidden", !d.lokal);
  $("#anm-bufdi-text").textContent = `Leg dir hier deinen eigenen Zugang an. Er gilt bis zum ${deDatum(d.stichtag)}, dann übernimmt deine Nachfolge die Bücherei.`;
  anmeldeAnsicht(d.eingerichtet ? (ansicht || "login") : "einrichten");
}
function angemeldetAls(b) {
  ich = b;
  document.body.classList.remove("gast");
  $("#katalog-suche").placeholder = KATALOG_SUCHE_TEXT;
  document.body.dataset.rolle = b.rolle;
  $("#konto-name").textContent = b.name;
  $("#konto-rolle").textContent = b.rolle_text + (b.gueltig_bis ? ` · bis ${deDatum(b.gueltig_bis)}` : "");
  $("#anmeldung").classList.add("hidden");
  document.body.classList.remove("abgemeldet");
  document.querySelectorAll("#anmeldung form").forEach((f) => f.reset());
  if (b.passwort_aendern) { zeigePasswortDialog(true); return; }
  if (!gestartet) {
    gestartet = true;
    ladeInfo().catch((e) => toast(e.message, true));
    katalogHolen().catch(() => {});
    zeigeTab(location.hash.slice(1));
    get("update_check").then(zeigeUpdate).catch(() => {});  // still im Hintergrund, Fehler nicht anzeigen
  } else {
    zeigeTab(location.hash.slice(1));
  }
}
async function anmeldungPruefen() {
  const d = await get("anmeldung");
  setzeLogo(d.logo);
  setzeFunktionen(d.funktionen);
  if (d.benutzer) angemeldetAls(d.benutzer);
  else if (d.gast_katalog && d.eingerichtet && !d.benutzer) alsGast();
  else zeigeAnmeldung();
}
function gleichePasswoerter(form, a = "passwort", b = "passwort2") {
  if (form.elements[a].value === form.elements[b].value) return true;
  toast("Die Passwörter stimmen nicht überein.", true);
  form.elements[b].focus();
  return false;
}
let nachCode = null;
function zeigeNotfallCode(code, text, weiter) {
  $("#anm-code").textContent = code;
  $("#anm-code-text").textContent = text;
  nachCode = weiter;
  document.body.classList.add("abgemeldet");
  $("#anmeldung").classList.remove("hidden");
  anmeldeAnsicht("code");
}
$("#anm-code-weiter").addEventListener("click", () => { $("#anm-code").textContent = ""; (nachCode || anmeldungPruefen)(); });
$("#anm-code-drucken").addEventListener("click", () => {
  const w = window.open("", "_blank");
  if (!w) return;
  w.document.write(`<!doctype html><meta charset="utf-8"><title>ScanBook Notfall-Code</title>
    <body style="font-family:sans-serif;padding:40px"><h1>ScanBook: Notfall-Code</h1>
    <p>Damit lässt sich am Bücherei-PC unter „Admin-Passwort vergessen?“ ein neues Admin-Passwort setzen.</p>
    <p style="font:700 28px monospace;letter-spacing:.06em;border:2px solid #000;padding:16px;display:inline-block">${esc($("#anm-code").textContent)}</p>
    <p>Erstellt am ${new Date().toLocaleDateString("de-DE")}. Ein neuer Code macht diesen ungültig. Sicher aufbewahren.</p>`);
  w.document.close();
  w.print();
});
document.querySelectorAll("#anmeldung [data-zu]").forEach((b) => b.addEventListener("click", () => anmeldeAnsicht(b.dataset.zu)));
$("#anm-login").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => { await post("login", formDaten(e.target)); await anmeldungPruefen(); });
});
$("#anm-einrichten").addEventListener("submit", (e) => {
  e.preventDefault();
  if (!gleichePasswoerter(e.target)) return;
  versuche(async () => {
    const r = await post("einrichten", formDaten(e.target));
    zeigeNotfallCode(r.notfall_code, "Damit kannst du ein neues Admin-Passwort setzen, falls du deins vergisst.");
  });
});
$("#anm-bufdi").addEventListener("submit", (e) => {
  e.preventDefault();
  if (!gleichePasswoerter(e.target)) return;
  versuche(async () => {
    const r = await post("bufdi_anlegen", formDaten(e.target));
    toast(`Willkommen! Dein Zugang gilt bis ${deDatum(r.gueltig_bis)}.`);
    await anmeldungPruefen();
  });
});
$("#anm-notfall").addEventListener("submit", (e) => {
  e.preventDefault();
  if (!gleichePasswoerter(e.target)) return;
  versuche(async () => {
    const r = await post("notfall", formDaten(e.target));
    zeigeNotfallCode(r.notfall_code, `Neues Passwort für „${r.benutzername}“ gespeichert. Der alte Notfall-Code gilt nicht mehr, hier ist der neue:`);
  });
});
$("#konto-ab").addEventListener("click", () => versuche(async () => { await post("logout"); location.reload(); }));

// --- Passwort ändern ---
let pwPflicht = false;
function zeigePasswortDialog(pflicht = false) {
  pwPflicht = pflicht;
  const dlg = $("#pw-dialog");
  $("#pw-form").reset();
  $("#pw-hint").textContent = pflicht ? "Dein Zugang wurde mit einem Startpasswort angelegt. Bitte leg jetzt ein eigenes Passwort fest, das nur du kennst." : "";
  $("#pw-alt-label").textContent = pflicht ? "Startpasswort" : "Bisheriges Passwort";
  $("#pw-abbrechen").classList.toggle("hidden", pflicht);
  if (!dlg.open) dlg.showModal();
}
$("#pw-dialog").addEventListener("cancel", (e) => { if (pwPflicht) e.preventDefault(); });
$("#pw-abbrechen").addEventListener("click", () => $("#pw-dialog").close());
$("#konto-pw").addEventListener("click", () => zeigePasswortDialog(false));
$("#pw-form").addEventListener("submit", (e) => {
  e.preventDefault();
  if (!gleichePasswoerter(e.target, "neu", "neu2")) return;
  versuche(async () => {
    await post("passwort_aendern", formDaten(e.target));
    pwPflicht = false;
    $("#pw-dialog").close();
    toast("Neues Passwort gespeichert");
    await anmeldungPruefen();
  });
});

// --- Benutzer verwalten ---
let benutzerListe = [];
function benutzerStatus(b) {
  if (b.gesperrt) return '<span class="badge danger">Gesperrt</span>';
  if (b.abgelaufen) return '<span class="badge warn">Abgelaufen</span>';
  if (b.passwort_aendern) return '<span class="badge warn">Startpasswort</span>';
  return '<span class="badge ok">Aktiv</span>';
}
function zeitText(iso) {
  return iso ? new Date(iso).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" }) : "";
}
function zeigeBenutzer(d) {
  benutzerListe = d.benutzer;
  const neu = d.benutzer.filter((b) => b.selbst_angelegt && !b.bestaetigt && !b.gesperrt && !b.abgelaufen);
  $("#benutzer-neu").innerHTML = neu.map((b) => `<div class="benutzer-neu"><b>Neue Bücherei-Kraft:</b> ${esc(b.name)} (${esc(b.benutzername)})
    hat sich am ${esc(zeitText(b.angelegt_am))} selbst einen Zugang angelegt. Falls das nicht die richtige Person ist, bitte sperren.
    <div class="actions"><button class="btn small" type="button" data-aktion="bestaetigen" data-id="${b.id}">Passt so</button>
    <button class="btn small danger" type="button" data-aktion="sperren" data-id="${b.id}">Sperren</button></div></div>`).join("");
  $("#benutzer-liste").innerHTML = d.benutzer.map((b) => {
    const knoepfe = !b.darf_bearbeiten ? "" : [
      `<button class="btn small secondary" type="button" data-aktion="passwort" data-id="${b.id}">Passwort zurücksetzen</button>`,
      b.rolle === "buecherei" ? `<button class="btn small secondary" type="button" data-aktion="verlaengern" data-id="${b.id}">+1 Jahr</button>` : "",
      b.ich ? "" : b.gesperrt
        ? `<button class="btn small secondary" type="button" data-aktion="entsperren" data-id="${b.id}">Entsperren</button>`
        : `<button class="btn small secondary" type="button" data-aktion="sperren" data-id="${b.id}">Sperren</button>`,
      b.ich ? "" : `<button class="btn small danger" type="button" data-aktion="loeschen" data-id="${b.id}">Löschen</button>`,
    ].join("");
    return `<tr><td><b>${esc(b.name)}</b>${b.ich ? " (du)" : ""}<div class="sub">${esc(b.benutzername)}${b.letzte_anmeldung ? " · zuletzt " + esc(zeitText(b.letzte_anmeldung)) : ""}</div></td>
      <td>${esc(b.rolle_text)}</td><td class="num">${b.gueltig_bis ? deDatum(b.gueltig_bis) : "dauerhaft"}</td>
      <td>${benutzerStatus(b)}</td><td><div class="aktionen">${knoepfe}</div></td></tr>`;
  }).join("") || '<tr><td colspan="5" class="empty">Noch keine Zugänge.</td></tr>';
  const bufdi = funktionenAn.bufdi ? [["buecherei", "Bücherei-Kraft (bis " + deDatum(d.stichtag) + ")"]] : [];
  const rollen = ich.rolle === "admin" ? [...bufdi, ["lehrkraft", "Lehrkraft (dauerhaft)"], ["admin", "Admin (dauerhaft)"]] : bufdi;
  const gewaehlt = $("#bn-rolle").value;
  $("#benutzer-neu-anlegen").classList.toggle("hidden", !rollen.length);
  $("#bn-rolle").innerHTML = rollen.map(([w, t]) => `<option value="${w}"${w === gewaehlt ? " selected" : ""}>${esc(t)}</option>`).join("");
}
async function ladeBenutzer() {
  await versuche(async () => zeigeBenutzer(await get("benutzer")));
}
$("#benutzer-karte").addEventListener("click", (e) => {
  const knopf = e.target.closest("button[data-aktion]");
  if (!knopf) return;
  const b = benutzerListe.find((x) => x.id === Number(knopf.dataset.id));
  const body = { id: b.id, aktion: knopf.dataset.aktion };
  if (body.aktion === "passwort") {
    const pw = prompt(`Neues Startpasswort für ${b.name} (mind. 8 Zeichen). Beim nächsten Anmelden muss ein eigenes Passwort festgelegt werden:`);
    if (!pw) return;
    body.passwort = pw;
  }
  if (body.aktion === "loeschen" && !confirm(`Zugang von ${b.name} wirklich löschen?`)) return;
  versuche(async () => {
    zeigeBenutzer(await post("benutzer_aendern", body));
    toast({ passwort: "Startpasswort gesetzt", sperren: "Zugang gesperrt", entsperren: "Zugang entsperrt", verlaengern: "Zugang verlängert",
      loeschen: "Zugang gelöscht", bestaetigen: "Danke, ist vermerkt" }[body.aktion]);
  });
});
$("#benutzer-form").addEventListener("submit", (e) => {
  e.preventDefault();
  versuche(async () => {
    zeigeBenutzer(await post("benutzer_anlegen", formDaten(e.target)));
    toast("Zugang angelegt");
    e.target.reset();
  });
});
$("#notfall-neu").addEventListener("click", () => {
  if (!confirm("Neuen Notfall-Code erzeugen? Der bisherige Code gilt dann nicht mehr.")) return;
  versuche(async () => {
    const r = await post("notfall_neu");
    zeigeNotfallCode(r.notfall_code, "Der bisherige Notfall-Code gilt ab jetzt nicht mehr.", () => {
      $("#anmeldung").classList.add("hidden");
      document.body.classList.remove("abgemeldet");
    });
  });
});

// --- Start ---
anmeldungPruefen().catch((e) => toast(e.message, true));
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
