"""Lokale Finanz-Auswertung (Alternative zu Finanzguru).
Flask + SQLite, keine Cloud, keine externen Abhängigkeiten zur Laufzeit außer Flask.
"""
import bisect
import calendar
import csv
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from flask import Flask, abort, g, has_request_context, redirect, render_template, request, session, url_for, flash, jsonify, Response
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FINANZ_DB", os.path.join(BASE, "daten", "finanzen.db"))

try:
    with open(os.path.join(BASE, "VERSION"), encoding="utf-8") as _v:
        VERSION = _v.read().strip()
except OSError:
    VERSION = "?"
UPDATE_DIR = os.environ.get("FINANZ_UPDATE_DIR", "")   # gesetzt im Home-Assistant-Add-on: dorthin werden Updates abgelegt

app = Flask(__name__)


def _geheimnis():
    """Zufälliger Schlüssel für Login-Sitzungen, einmalig erzeugt und neben der Datenbank gespeichert."""
    pfad = os.path.join(os.path.dirname(DB_PATH), "secret.key")
    try:
        with open(pfad, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        k = os.urandom(32).hex()
        with open(pfad, "w", encoding="utf-8") as f:
            f.write(k)
        try:
            os.chmod(pfad, 0o600)
        except OSError:
            pass
        return k


app.secret_key = _geheimnis()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)


# Sprachen --------------------------------------------------------------
# Deutsch ist die Ausgangssprache: static/i18n/<sprache>.json enthält {"deutscher Text": "Übersetzung"}.
# Die Dateien liegen unter static/, damit sie auch mit dem Update per ZIP und im Dockerfile mitkommen.
def _uebersetzungen_laden():
    texte = {}
    ordner = os.path.join(BASE, "static", "i18n")
    try:
        dateien = sorted(os.listdir(ordner))
    except OSError:
        return texte
    for datei in dateien:
        if datei.endswith(".json"):
            try:
                with open(os.path.join(ordner, datei), encoding="utf-8") as f:
                    texte[datei[:-5]] = json.load(f)
            except (OSError, ValueError):
                pass
    return texte


UEBERSETZUNGEN = _uebersetzungen_laden()
SPRACHEN = {"de": "Deutsch", **{code: d.get("_name", code) for code, d in UEBERSETZUNGEN.items()}}
_PLATZHALTER = re.compile(r"\{(\w+)\}")
# Texte, die charts.js und maske.js im Browser brauchen
JS_TEXTE = ["Ausgaben", "{a} der Ausgaben · {e} der Einnahmen", "% Ausg.", "% Einn.",
            "Anteil an allen Ausgaben", "Anteil an den Einnahmen", "Keine Daten vorhanden.", "Klick: Buchungen anzeigen", "Buchungen dieser Kategorie anzeigen", "keine Werte",
            "Summe", "Noch keine Stände vorhanden.", "Woher", "Verfügbar", "Wohin", "← seitlich wischen →", "Diagramm", "Liste",
            "{p} von „{n}“", "Gesamt", "Werte zeigen", "Werte verbergen",
            "Darstellung: Auto", "Darstellung: Hell", "Darstellung: Dunkel", "Seiten", "Kategorien", "Buchungen",
            "Alle Buchungen mit „{q}“ anzeigen", "Nichts gefunden.", "Strg K"]


def sprache():
    """Sprache der Anfrage: Einstellung der Person, sonst Sitzung, sonst Browser."""
    if not has_request_context():
        return "de"
    p = g.get("person")
    if p is not None:
        try:
            if p["sprache"] in SPRACHEN:
                return p["sprache"]
        except (IndexError, KeyError):
            pass
    s = session.get("sprache")
    if s in SPRACHEN:
        return s
    return request.accept_languages.best_match(list(SPRACHEN), default="de")


def _fuellen(text, werte, wandel=str):
    if not werte:
        return text
    return _PLATZHALTER.sub(lambda m: wandel(werte[m.group(1)]) if m.group(1) in werte else m.group(0), text)


def tr(text, **werte):
    """Übersetzt einen deutschen Text. Unbekannte Texte (z. B. eigene Kategorien) bleiben unverändert."""
    return _fuellen(UEBERSETZUNGEN.get(sprache(), {}).get(text, text), werte)


def _tr_html(text, **werte):
    """Für Templates: Der Text selbst darf HTML enthalten, eingesetzte Werte werden maskiert."""
    return Markup(_fuellen(UEBERSETZUNGEN.get(sprache(), {}).get(text, text), werte, lambda v: str(escape(v))))


def _tr_js(text, **werte):
    """Für JavaScript in HTML-Attributen, z. B. onsubmit="return confirm(...)"."""
    return escape(json.dumps(tr(text, **werte), ensure_ascii=False))


def konto_name(name):
    """Vorangelegte Konten übersetzt anzeigen; eigene Kontonamen bleiben unverändert."""
    if name in ("Girokonto", "Tagesgeld", "Depot", "Bargeld"):
        return tr(name)
    if name and name.startswith("Bargeld "):        # Bargeld-Konto einer Person, z. B. „Bargeld Alex“
        return f"{tr('Bargeld')} {name[8:]}"
    return name


app.jinja_env.globals.update(_=_tr_html, _js=_tr_js, tr=tr)
app.jinja_env.filters["konto"] = konto_name
app.jinja_env.filters["kat"] = lambda x: tr(x) if x else x
app.jinja_env.filters["kat_paare"] = lambda liste: [[k, tr(k)] for k in liste]


@app.context_processor
def global_vars():
    return {"version": VERSION, "update_moeglich": bool(UPDATE_DIR), "person": g.get("person"), "ist_admin": ist_admin(),
            "personen_modus": personen_aktiv(), "ausgleich_nav": ausgleich_nav(), "haus_nav": haus_nav(),
            "sprache": sprache(), "sprachen": SPRACHEN, "js_texte": {k: tr(k) for k in JS_TEXTE}}

def haus_nav():
    try:
        return bool(g.get("person") or not personen_aktiv()) and haus_zugriff()
    except sqlite3.Error:
        return False


def ausgleich_nav():
    """Menüpunkt „Ausgleich“: sobald Personen angelegt sind; nach der Einrichtung nur für die beiden Beteiligten (und Admins)."""
    try:
        if not personen_aktiv() or not g.get("person"):
            return False
        conf = ausgleich_conf()
        return conf is None or ausgleich_darf(conf) or ist_admin()
    except sqlite3.Error:
        return False


# Home-Assistant-Add-on: Einstellungen stehen in /data/options.json (sonst Umgebungsvariablen)
PASSWORT = os.environ.get("FINANZ_PASSWORT", "")
try:
    with open("/data/options.json", encoding="utf-8") as _f:
        PASSWORT = json.load(_f).get("passwort", "") or PASSWORT
except (OSError, ValueError):
    pass
NOTFALL = ""
if PASSWORT.startswith("reset:"):
    NOTFALL, PASSWORT = PASSWORT[6:], ""


# Kategorien ------------------------------------------------------------
FOKUS = ["Lebensmittel", "Gesundheit", "Urlaub", "Einrichtung", "Freizeit / Shopping", "Geschenke"]
WEITERE = ["Wohnen & Kredit", "Mobilität", "Versicherung & Gebühren", "Gemeinsame Freizeit", "Gemeinsame Geschenke",
           "Für den anderen", "Sonstiges"]
AUSGABEN = FOKUS + WEITERE
SPEZIAL = ["Gehalt", "Einnahmen", "Sparen", "Umbuchung", "Unkategorisiert"]
EINNAHME_KATS = ("Gehalt", "Einnahmen")
ALLE_KATEGORIEN = AUSGABEN + SPEZIAL

# Startregeln: Stichwort (klein geschrieben, Teilstring) -> Kategorie
START_REGELN = [
    # Lebensmittel
    ("baecker", "Lebensmittel"), ("bäcker", "Lebensmittel"), ("rewe", "Lebensmittel"),
    ("edeka", "Lebensmittel"), ("aldi", "Lebensmittel"), ("lidl", "Lebensmittel"),
    ("kaufland", "Lebensmittel"), ("penny", "Lebensmittel"), ("netto", "Lebensmittel"),
    ("metzger", "Lebensmittel"), ("fleischerei", "Lebensmittel"), ("marktkauf", "Lebensmittel"),
    ("dm drogerie", "Gesundheit"), ("rossmann", "Gesundheit"),
    # Gesundheit
    ("apotheke", "Gesundheit"), ("arzt", "Gesundheit"), ("zahnarzt", "Gesundheit"),
    ("physio", "Gesundheit"), ("optik", "Gesundheit"), ("fielmann", "Gesundheit"),
    # Urlaub
    ("booking.com", "Urlaub"), ("airbnb", "Urlaub"), ("lufthansa", "Urlaub"),
    ("ryanair", "Urlaub"), ("easyjet", "Urlaub"), ("tui", "Urlaub"), ("hotel", "Urlaub"),
    ("expedia", "Urlaub"), ("ferien", "Urlaub"),
    # Einrichtung
    ("ikea", "Einrichtung"), ("hornbach", "Einrichtung"), ("obi", "Einrichtung"),
    ("bauhaus", "Einrichtung"), ("toom", "Einrichtung"), ("poco", "Einrichtung"),
    ("roller", "Einrichtung"), ("xxxlutz", "Einrichtung"), ("home24", "Einrichtung"),
    # Freizeit / Shopping
    ("amazon", "Freizeit / Shopping"), ("zalando", "Freizeit / Shopping"),
    ("netflix", "Freizeit / Shopping"), ("spotify", "Freizeit / Shopping"),
    ("disney", "Freizeit / Shopping"), ("steam", "Freizeit / Shopping"),
    ("kino", "Freizeit / Shopping"), ("restaurant", "Freizeit / Shopping"),
    ("mcdonald", "Freizeit / Shopping"), ("burger king", "Freizeit / Shopping"),
    ("h&m", "Freizeit / Shopping"), ("mediamarkt", "Freizeit / Shopping"),
    ("saturn", "Freizeit / Shopping"), ("paypal", "Freizeit / Shopping"),
    # Mobilität
    ("shell", "Mobilität"), ("aral", "Mobilität"), ("esso", "Mobilität"),
    ("total", "Mobilität"), ("deutsche bahn", "Mobilität"), ("db vertrieb", "Mobilität"),
    ("tankstelle", "Mobilität"),
    # Wohnen & Kredit
    ("miete", "Wohnen & Kredit"), ("darlehen", "Wohnen & Kredit"), ("kredit", "Wohnen & Kredit"),
    ("stadtwerke", "Wohnen & Kredit"), ("strom", "Wohnen & Kredit"),
    # Versicherung & Gebühren
    ("versicherung", "Versicherung & Gebühren"), ("allianz", "Versicherung & Gebühren"),
    ("huk", "Versicherung & Gebühren"), ("vodafone", "Versicherung & Gebühren"),
    ("telekom", "Versicherung & Gebühren"), ("o2", "Versicherung & Gebühren"),
    ("rundfunk", "Versicherung & Gebühren"),
    # Einnahmen
    ("gehalt", "Gehalt"), ("lohn", "Gehalt"), ("kindergeld", "Einnahmen"),
    # Sparen
    ("tagesgeld", "Sparen"), ("depot", "Sparen"), ("sparplan", "Sparen"),
    ("trade republic", "Sparen"), ("scalable", "Sparen"), ("comdirect", "Sparen"),
]

# Datenbank -------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS konten (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, typ TEXT NOT NULL  -- giro | tagesgeld | depot
);
CREATE TABLE IF NOT EXISTS buchungen (
    id INTEGER PRIMARY KEY, konto_id INTEGER NOT NULL, datum TEXT NOT NULL,
    gegenpartei TEXT, zweck TEXT, betrag REAL NOT NULL, hash TEXT UNIQUE NOT NULL,
    kategorie TEXT NOT NULL DEFAULT 'Unkategorisiert', manuell INTEGER NOT NULL DEFAULT 0,
    topf_id INTEGER, topf_manuell INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_b_datum ON buchungen(datum);
CREATE TABLE IF NOT EXISTS regeln (
    id INTEGER PRIMARY KEY, stichwort TEXT UNIQUE NOT NULL, kategorie TEXT NOT NULL,
    feld TEXT NOT NULL DEFAULT 'alle',  -- alle | gegenpartei | zweck
    topf_id INTEGER, steuer TEXT
);
CREATE TABLE IF NOT EXISTS toepfe (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, konto_id INTEGER NOT NULL, ziel REAL,
    start REAL NOT NULL DEFAULT 0, notgroschen INTEGER NOT NULL DEFAULT 0, angelegt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS topf_bewegungen (
    id INTEGER PRIMARY KEY, topf_id INTEGER NOT NULL, datum TEXT NOT NULL, betrag REAL NOT NULL, notiz TEXT
);
CREATE TABLE IF NOT EXISTS depot_positionen (
    datum TEXT NOT NULL, depotnummer TEXT NOT NULL DEFAULT '', name TEXT, wkn TEXT, isin TEXT NOT NULL,
    einstieg REAL, kurs REAL, stueck REAL, gewinn_abs REAL, gewinn_rel REAL, assetklasse TEXT,
    wert REAL NOT NULL, einstand REAL,
    PRIMARY KEY (datum, depotnummer, isin)
);
CREATE TABLE IF NOT EXISTS personen (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE, pw_hash TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS person_konten (
    person_id INTEGER NOT NULL, konto_id INTEGER NOT NULL, PRIMARY KEY (person_id, konto_id)
);
CREATE TABLE IF NOT EXISTS salden (
    konto_id INTEGER NOT NULL, datum TEXT NOT NULL, saldo REAL NOT NULL,
    PRIMARY KEY (konto_id, datum)
);
CREATE TABLE IF NOT EXISTS darlehen (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, betrag REAL NOT NULL, zins REAL NOT NULL, rate REAL NOT NULL, start TEXT NOT NULL,
    zinsbindung_bis TEXT, folgezins REAL, notiz TEXT, konto_id INTEGER, sonder_monatlich REAL
);
CREATE TABLE IF NOT EXISTS darlehen_sonder (
    id INTEGER PRIMARY KEY, darlehen_id INTEGER NOT NULL, datum TEXT NOT NULL, betrag REAL NOT NULL, notiz TEXT, buchung_id INTEGER
);
CREATE TABLE IF NOT EXISTS darlehen_staende (
    id INTEGER PRIMARY KEY, darlehen_id INTEGER NOT NULL, datum TEXT NOT NULL, rest REAL NOT NULL, UNIQUE(darlehen_id, datum)
);
CREATE TABLE IF NOT EXISTS haus_anteile (person_id INTEGER PRIMARY KEY, eigentum REAL NOT NULL DEFAULT 0, darlehen REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS importe (
    id INTEGER PRIMARY KEY, zeit TEXT NOT NULL, konto_id INTEGER NOT NULL, dateiname TEXT, art TEXT NOT NULL DEFAULT 'csv',
    neu INTEGER NOT NULL DEFAULT 0, doppelt INTEGER NOT NULL DEFAULT 0, von TEXT, bis TEXT,
    saldo_datum TEXT, saldo_alt REAL, saldo_neu REAL, person TEXT, rueckgaengig INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS einstellungen (schluessel TEXT PRIMARY KEY, wert TEXT);
CREATE TABLE IF NOT EXISTS fix_ausblenden (schluessel TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS luecken_ok (schluessel TEXT PRIMARY KEY, konto TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS auffaellig_ok (schluessel TEXT PRIMARY KEY, text TEXT, zeit TEXT);
CREATE TABLE IF NOT EXISTS bankprofile (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE, daten TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kategorien_eigen (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sonder_nein (schluessel TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ausgleiche (
    monat TEXT PRIMARY KEY, faktor REAL, status TEXT NOT NULL DEFAULT 'offen', betrag REAL,
    von_id INTEGER, an_id INTEGER, bezahlt_am TEXT, snapshot TEXT
);
"""


def db():
    if "db" not in g:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


# Personen, Anmeldung, Zugriff auf Konten -------------------------------------------------
def personen_aktiv():
    return db().execute("SELECT COUNT(*) FROM personen").fetchone()[0] > 0


def ist_admin():
    """Ohne angelegte Personen (alter Betrieb) darf jeder alles; sonst nur Administratoren."""
    try:
        if not personen_aktiv():
            return True
    except sqlite3.Error:
        return True
    p = g.get("person")
    return bool(p and p["admin"])


def kids():
    """IDs der Konten, die der angemeldeten Person zugeordnet sind (ohne Personen: alle Konten)."""
    if "kids" not in g:
        if not personen_aktiv():
            g.kids = [r[0] for r in db().execute("SELECT id FROM konten")]
        elif g.get("person"):
            g.kids = [r[0] for r in db().execute("SELECT konto_id FROM person_konten WHERE person_id=?", (g.person["id"],))]
        else:
            g.kids = []
    return g.kids


TOPF_KONTO_SQL = "COALESCE(k.topf_nutzen, CASE WHEN k.typ='tagesgeld' AND k.haus=0 THEN 1 ELSE 0 END)=1"


def topf_konto(k):
    """Ob ein Konto für Spartöpfe genutzt wird: eingestellt unter Import → Konten, sonst Standard (Sparkonto, kein Haus-Konto)."""
    if k["topf_nutzen"] is not None:
        return bool(k["topf_nutzen"])
    return k["typ"] == "tagesgeld" and not k["haus"]


def kin(spalte="k.id"):
    """SQL-Teil 'spalte IN (...)' mit den sichtbaren Konten (nur ganze Zahlen, daher unbedenklich)."""
    return f"{spalte} IN ({','.join(str(int(i)) for i in kids()) or '-1'})"


def kids_ein():
    """Konten, die für Übersicht, Auswertung und Vermögen mitgerechnet werden (pro Person unter „Personen“ einstellbar)."""
    if "kids_ein" not in g:
        if not personen_aktiv():
            g.kids_ein = [r[0] for r in db().execute("SELECT id FROM konten WHERE haus=0")]
        elif g.get("person"):
            g.kids_ein = [r[0] for r in db().execute("SELECT konto_id FROM person_konten WHERE person_id=? AND einrechnen=1", (g.person["id"],))]
        else:
            g.kids_ein = []
    return g.kids_ein


def kein(spalte="k.id"):
    return f"{spalte} IN ({','.join(str(int(i)) for i in kids_ein()) or '-1'})"


def admin_noetig(f):
    from functools import wraps

    @wraps(f)
    def innen(*a, **kw):
        if not ist_admin():
            abort(403)
        return f(*a, **kw)
    return innen


_fehlversuche = {}
_letzte_sicherung = {"tag": None}


@app.before_request
def zugang_und_sicherung():
    """Anmeldung (Personen) bzw. optionales Gesamtpasswort, Schutz vor fremden Formularen, tägliche Sicherung."""
    if request.method == "POST":
        o = request.headers.get("Origin")
        if o and o.split("://", 1)[-1] != request.host:
            abort(403)
    if request.endpoint in ("static", "favicon"):
        return None
    if personen_aktiv():
        g.person = None
        if session.get("pid"):
            g.person = db().execute("SELECT * FROM personen WHERE id=?", (session["pid"],)).fetchone()
        if not g.person:
            session.pop("pid", None)
            if request.endpoint not in ("login", "sprache_setzen"):
                return redirect(url_for("login", weiter=request.full_path.rstrip("?") if request.method == "GET" else ""))
    elif PASSWORT:
        a = request.authorization
        if not a or not hmac.compare_digest((a.password or "").encode(), PASSWORT.encode()):
            return Response(tr("Bitte anmelden (Benutzername beliebig)."), 401, {"WWW-Authenticate": 'Basic realm="Finanzen"'})
    if _letzte_sicherung["tag"] != date.today():
        _letzte_sicherung["tag"] = date.today()
        try:
            sicherung_anlegen()
        except sqlite3.Error:
            pass


def sicherung_anlegen():
    """Eine Sicherungskopie pro Tag beim Start (die letzten 14 bleiben erhalten)."""
    if not os.path.exists(DB_PATH):
        return
    ziel_dir = os.path.join(os.path.dirname(DB_PATH), "backup")
    os.makedirs(ziel_dir, exist_ok=True)
    ziel = os.path.join(ziel_dir, f"finanzen-{date.today().isoformat()}.db")
    if not os.path.exists(ziel):
        quelle = sqlite3.connect(DB_PATH)
        kopie = sqlite3.connect(ziel)
        quelle.backup(kopie)
        kopie.close()
        quelle.close()
    alte = sorted(f for f in os.listdir(ziel_dir) if f.startswith("finanzen-") and f.endswith(".db"))
    for f in alte[:-14]:
        os.remove(os.path.join(ziel_dir, f))


def eigene_kategorien_laden(c):
    """Selbst angelegte Kategorien (Ausgaben) zu den eingebauten hinzufügen."""
    for (n,) in c.execute("SELECT name FROM kategorien_eigen ORDER BY rowid"):
        if n not in AUSGABEN:
            AUSGABEN.append(n)
    ALLE_KATEGORIEN[:] = AUSGABEN + SPEZIAL


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    sicherung_anlegen()
    c = sqlite3.connect(DB_PATH)
    c.executescript(SCHEMA)
    def spalten(tabelle):
        return [r[1] for r in c.execute(f"PRAGMA table_info({tabelle})")]
    if "verknuepft" not in spalten("buchungen"):
        c.execute("ALTER TABLE buchungen ADD COLUMN verknuepft INTEGER")
    if "feld" not in spalten("regeln"):
        c.execute("ALTER TABLE regeln ADD COLUMN feld TEXT NOT NULL DEFAULT 'alle'")
    if "topf_id" not in spalten("regeln"):
        c.execute("ALTER TABLE regeln ADD COLUMN topf_id INTEGER")
    if "topf_id" not in spalten("buchungen"):
        c.execute("ALTER TABLE buchungen ADD COLUMN topf_id INTEGER")
    if "konto_id" not in spalten("depot_positionen"):
        c.execute("ALTER TABLE depot_positionen ADD COLUMN konto_id INTEGER")
    c.execute("""UPDATE depot_positionen SET konto_id=(SELECT id FROM konten WHERE typ='depot' ORDER BY id LIMIT 1)
                 WHERE konto_id IS NULL""")
    if "topf_manuell" not in spalten("buchungen"):
        c.execute("ALTER TABLE buchungen ADD COLUMN topf_manuell INTEGER NOT NULL DEFAULT 0")
    for sp_, typ_ in [("iban", "TEXT"), ("import_id", "INTEGER"), ("steuer", "TEXT"), ("steuer_notiz", "TEXT"),
                      ("teil_von", "INTEGER"), ("betrag_orig", "REAL")]:
        if sp_ not in spalten("buchungen"):
            c.execute(f"ALTER TABLE buchungen ADD COLUMN {sp_} {typ_}")
    if "topf_nutzen" not in spalten("konten"):
        c.execute("ALTER TABLE konten ADD COLUMN topf_nutzen INTEGER")
    if "konto_id" not in spalten("darlehen"):
        c.execute("ALTER TABLE darlehen ADD COLUMN konto_id INTEGER")
    if "sonder_monatlich" not in spalten("darlehen"):
        c.execute("ALTER TABLE darlehen ADD COLUMN sonder_monatlich REAL")
    if "sprache" not in spalten("personen"):
        c.execute("ALTER TABLE personen ADD COLUMN sprache TEXT")
    if "einrechnen" not in spalten("person_konten"):
        c.execute("ALTER TABLE person_konten ADD COLUMN einrechnen INTEGER NOT NULL DEFAULT 1")
    if "haus" not in spalten("konten"):
        c.execute("ALTER TABLE konten ADD COLUMN haus INTEGER NOT NULL DEFAULT 0")
        # bestehendes Baukonto gleich als Haus-Konto markieren und aus Übersicht/Auswertung/Vermögen herausnehmen
        c.execute("UPDATE konten SET haus=1 WHERE lower(name) LIKE '%baukonto%' OR lower(name) LIKE '%hauskonto%'")
        c.execute("UPDATE person_konten SET einrechnen=0 WHERE konto_id IN (SELECT id FROM konten WHERE haus=1)")
    if "steuer" not in spalten("regeln"):
        c.execute("ALTER TABLE regeln ADD COLUMN steuer TEXT")
    if "steuer_manuell" not in spalten("buchungen"):
        c.execute("ALTER TABLE buchungen ADD COLUMN steuer_manuell INTEGER NOT NULL DEFAULT 0")
        c.execute("UPDATE buchungen SET steuer_manuell=1 WHERE steuer IS NOT NULL AND steuer != ''")   # bisher von Hand gesetzt
    if "steuer_status" not in spalten("buchungen"):
        # Version 1.8: Steuer-Check. Bisher markierte Buchungen (von Hand oder per Regel) gelten als bestätigt.
        c.execute("ALTER TABLE buchungen ADD COLUMN steuer_status TEXT")
        c.execute("UPDATE buchungen SET steuer_status='ja' WHERE steuer IS NOT NULL AND steuer != ''")
    if "iban" not in spalten("konten"):
        c.execute("ALTER TABLE konten ADD COLUMN iban TEXT")
    if "ziel_modus" not in spalten("konten"):
        c.execute("ALTER TABLE konten ADD COLUMN ziel_modus TEXT NOT NULL DEFAULT 'sparen'")
    # Version 1.3: Gehalt ist eine eigene Kategorie (vorher Einnahmen)
    c.execute("UPDATE regeln SET kategorie='Gehalt' WHERE stichwort IN ('gehalt','lohn') AND kategorie='Einnahmen'")
    for name, typ in [("Girokonto", "giro"), ("Tagesgeld", "tagesgeld"), ("Depot", "depot")]:
        c.execute("INSERT OR IGNORE INTO konten(name, typ) VALUES (?,?)", (name, typ))
    if c.execute("SELECT COUNT(*) FROM regeln").fetchone()[0] == 0:
        c.executemany("INSERT OR IGNORE INTO regeln(stichwort, kategorie) VALUES (?,?)", START_REGELN)
        # Dauerauftrag Giro -> Tagesgeld: Verwendungszweck enthält "sparen"
        c.execute("INSERT OR REPLACE INTO regeln(stichwort, kategorie, feld) VALUES ('sparen','Sparen','zweck')")
    eigene_kategorien_laden(c)
    # Haus-Konten haben keine Spartöpfe: automatisch gesetzte Topf-Zuordnungen entfernen (manuelle bleiben)
    c.execute("UPDATE buchungen SET topf_id=NULL WHERE topf_manuell=0 AND topf_id IS NOT NULL AND konto_id IN (SELECT id FROM konten WHERE haus=1)")
    # Vereinfachte Spartöpfe (ab 1.5.21): Buchungen zählen nicht mehr mit – der bisherige Stand wird als Betrag übernommen
    if not c.execute("SELECT 1 FROM einstellungen WHERE schluessel='topf_einfach'").fetchone():
        for t in c.execute("SELECT id, konto_id, start FROM toepfe").fetchall():
            summe = c.execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE topf_id=? AND konto_id=?", (t[0], t[1])).fetchone()[0]
            if abs(summe) > 0.004:
                c.execute("UPDATE toepfe SET start=? WHERE id=?", (round((t[2] or 0) + summe, 2), t[0]))
        c.execute("INSERT OR REPLACE INTO einstellungen(schluessel, wert) VALUES ('topf_einfach','1')")
    c.commit()
    c.close()
    with app.app_context():
        neu_zuordnen()


# Kategorisierung -------------------------------------------------------
def iban_norm(s):
    return re.sub(r"\s+", "", s or "").upper()


MODI = {"sparen": "Sparen (Rücklage, zählt als gespart)",
        "ausgabe": "Ausgabe in „Wohnen & Kredit“ (z. B. Baukonto)",
        "umbuchung": "Reine Umbuchung (wird nicht mitgezählt)"}
MODUS_KAT = {"sparen": "Sparen", "ausgabe": "Wohnen & Kredit", "umbuchung": "Umbuchung"}


class Ziele(dict):
    """{normierte IBAN: (konto_id, Modus)}; .haus = IDs der Haus-Konten."""
    haus = frozenset()


def iban_ziele():
    """{normierte IBAN: (konto_id, Modus)} aller Konten mit hinterlegter IBAN. Überweisungen AUF ein Haus-Konto zählen
    (solange nichts anderes eingestellt ist) als Ausgabe „Wohnen & Kredit“ – das Haus-Konto selbst ist aus allen anderen Rechnungen raus."""
    z = Ziele()
    haus = set()
    for r in db().execute("SELECT id, iban, ziel_modus, haus FROM konten WHERE iban IS NOT NULL AND iban != ''").fetchall():
        if not iban_norm(r["iban"]):
            continue
        modus = r["ziel_modus"]
        if r["haus"]:
            haus.add(r["id"])
            if modus == "sparen":
                modus = "ausgabe"
        z[iban_norm(r["iban"])] = (r["id"], modus)
    z.haus = frozenset(haus | {r[0] for r in db().execute("SELECT id FROM konten WHERE haus=1")})
    return z


KOMBI_SEP = "\x1f"   # Kombi-Regel: Stichwort = "<Gegenpartei><SEP><Verwendungszweck>", beide müssen passen
EXAKT = "\x1e"       # Präfix vor einem Text: das Feld muss genau diesem Text entsprechen (sonst: enthält)


def _teil_passt(muster, text):
    if muster.startswith(EXAKT):
        return text.strip() == muster[1:]
    return muster in text


def regel_passt(stich, feld, gp, zw):
    """gp/zw bereits klein geschrieben."""
    if feld == "kombi":
        a, _, b = stich.partition(KOMBI_SEP)
        return _teil_passt(a, gp) and _teil_passt(b, zw)
    if feld == "gegenpartei":
        return _teil_passt(stich, gp)
    if feld == "zweck":
        return _teil_passt(stich, zw)
    return stich in f"{gp} {zw}"


def _teil_sql(spalte, muster):
    if muster.startswith(EXAKT):
        return f"lower(trim({spalte})) = ?", muster[1:]
    return f"lower({spalte}) LIKE ?", f"%{muster}%"


def regel_sql(stich, feld):
    """(WHERE-Teil, Parameter) für Buchungen, auf die eine Regel passt."""
    stich = stich.lower()
    if feld == "kombi":
        a, _, b = stich.partition(KOMBI_SEP)
        w1, p1 = _teil_sql("gegenpartei", a)
        w2, p2 = _teil_sql("zweck", b)
        return f"{w1} AND {w2}", [p1, p2]
    if feld in ("gegenpartei", "zweck"):
        w, p = _teil_sql(feld, stich)
        return w, [p]
    return "lower(gegenpartei || ' ' || zweck) LIKE ?", [f"%{stich}%"]


def regel_stichwort(feld, st, st2="", genau1=False, genau2=False):
    """Normalisiert die Eingabe: (feld, stichwort) oder (None, None). Bei Kombi: st = Gegenpartei, st2 = Verwendungszweck.
    genau1/genau2: der jeweilige Text muss das ganze Feld sein (nicht nur enthalten)."""
    st, st2 = re.sub(r"\s+", " ", (st or "").strip().lower()), re.sub(r"\s+", " ", (st2 or "").strip().lower())
    if feld == "kombi":
        if st and st2:
            return "kombi", (EXAKT if genau1 else "") + st + KOMBI_SEP + (EXAKT if genau2 else "") + st2
        feld, st, genau1 = ("gegenpartei", st, genau1) if st else ("zweck", st2, genau2)
    if feld in ("gegenpartei", "zweck") and st:
        return feld, (EXAKT if genau1 else "") + st
    return ("alle", st) if feld == "alle" and st else (None, None)


def regel_anzeige(stich, feld):
    def t(x):
        return f"„{x[1:]}“ ({tr('genau')})" if x.startswith(EXAKT) else x
    if feld == "kombi":
        a, _, b = stich.partition(KOMBI_SEP)
        return f"{t(a)}  +  {t(b)}"
    return t(stich)


def kategorisiere(gegenpartei, zweck, betrag, regeln, iban=None, konto_id=None, ziele=None):
    """Liefert (Kategorie, Spartopf-ID oder None). Eine IBAN eines eigenen Kontos hat Vorrang vor Stichwort-Regeln."""
    if iban and ziele:
        z = ziele.get(iban_norm(iban))
        if z and z[0] != konto_id:
            if konto_id in getattr(ziele, "haus", ()):    # Buchungen auf dem Haus-Konto selbst: reine Umbuchung, zählt nirgends
                return "Umbuchung", None
            kat0, topf0 = kategorisiere(gegenpartei, zweck, betrag, regeln)
            return MODUS_KAT[z[1]], (topf0 if z[1] == "sparen" and kat0 == "Sparen" else None)
    gp, zw = (gegenpartei or "").lower(), (zweck or "").lower()
    alle = f"{gp} {zw}"
    # längere Stichworte zuerst -> spezifischere Regel gewinnt
    kat, topf = None, None
    for stich, k, feld, t, _st in regeln:
        if not regel_passt(stich, feld, gp, zw):
            continue
        if kat is None:
            kat = k
        # Der Spartopf kommt aus der spezifischsten passenden Topf-Regel, auch wenn eine längere
        # Regel ohne Topf (z. B. "sparen") die Kategorie bestimmt.
        if topf is None and t is not None and k == "Sparen":
            topf = t
    return (kat or "Unkategorisiert"), (topf if kat == "Sparen" else None)


def lade_regeln():
    rows = db().execute("SELECT stichwort, kategorie, feld, topf_id, steuer FROM regeln").fetchall()
    return sorted([(r["stichwort"], r["kategorie"], r["feld"], r["topf_id"], r["steuer"]) for r in rows], key=lambda x: (EXAKT not in x[0], -len(x[0])))


def neu_zuordnen():
    """Wendet alle Regeln an. Manuell gesetzte Kategorien und Töpfe bleiben unverändert."""
    regeln = lade_regeln()
    ziele = iban_ziele()
    haus_ids = {r[0] for r in db().execute("SELECT id FROM konten WHERE haus=1")}   # Haus-Konten haben keine Spartöpfe
    n = 0
    for b in db().execute("SELECT id, konto_id, iban, gegenpartei, zweck, betrag, kategorie, manuell, topf_id, topf_manuell FROM buchungen"):
        k, t = kategorisiere(b["gegenpartei"], b["zweck"], b["betrag"], regeln, b["iban"], b["konto_id"], ziele)
        if k == "Unkategorisiert" and b["betrag"] > 0:
            k = "Einnahmen"
        kat = b["kategorie"] if b["manuell"] else k
        if b["topf_manuell"]:
            topf = b["topf_id"]
        elif kat == "Sparen":
            topf = t if k == "Sparen" else b["topf_id"]
        else:
            topf = None
        if b["konto_id"] in haus_ids and not b["topf_manuell"]:
            topf = None
        if kat != b["kategorie"] or topf != b["topf_id"]:
            db().execute("UPDATE buchungen SET kategorie=?, topf_id=? WHERE id=?", (kat, topf, b["id"]))
            n += 1
    db().commit()
    return n


# CSV-Import (DKB) --------------------------------------------------------
def zahl(s):
    s = (s or "").replace("€", "").replace("%", "").replace(" ", "").replace("\xa0", "")
    if not s:
        return None
    if "," in s:                       # deutsches Format: 1.234,56
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):   # 1.234 = Tausenderpunkt
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def datum_iso(s):
    s = s.strip()
    for fmt in ("%d.%m.%y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(tr("Unbekanntes Datum: {s}", s=s))


def saldo_zahl(text):
    """Kontostand wie '1.234,56', '-12,30' oder '1.234,56 S' (S = Soll = negativ, H = Haben)."""
    t = (text or "").strip()
    m = re.fullmatch(r"(.*?)\s*([SH])?", t)
    v = zahl(m.group(1)) if m else None
    if v is not None and m.group(2) == "S":
        v = -abs(v)
    return v


def ist_volksbank_export(inhalt):
    erste = next((z for z in inhalt.lstrip("﻿").splitlines() if z.strip()), "")
    return erste.strip().strip('"').startswith("Bezeichnung Auftragskonto")


def ist_sparkasse_export(inhalt):
    erste = next((z for z in inhalt.lstrip("\ufeff").splitlines() if z.strip()), "")
    return "Auftragskonto" in erste and "Beguenstigter/Zahlungspflichtiger" in erste and "Bezeichnung Auftragskonto" not in erste


def parse_sparkasse(zeilen):
    """Sparkasse (CSV-CAMT): Spalten 'Auftragskonto', 'Buchungstag', 'Beguenstigter/Zahlungspflichtiger', 'Betrag' …"""
    kopf = next((i for i, z in enumerate(zeilen) if "Buchungstag" in [c.strip() for c in z] and "Betrag" in [c.strip() for c in z]), None)
    if kopf is None:
        raise ValueError(tr("Keine Sparkassen-Kopfzeile ('Buchungstag', 'Betrag') gefunden."))
    idx = {name.strip(): j for j, name in enumerate(zeilen[kopf])}

    def feld(z, name):
        j = idx.get(name)
        return z[j].strip() if j is not None and j < len(z) else ""

    rows, fiban = [], None
    for z in zeilen[kopf + 1:]:
        if not z or not feld(z, "Buchungstag"):
            continue
        if "vorgemerkt" in feld(z, "Info").lower():     # noch nicht gebucht: kommt beim nächsten Export endgültig
            continue
        betrag = saldo_zahl(feld(z, "Betrag"))
        if betrag is None:
            continue
        datum = datum_iso(feld(z, "Buchungstag"))
        fiban = fiban or iban_norm(feld(z, "Auftragskonto")) or None
        text = feld(z, "Buchungstext")
        gp = feld(z, "Beguenstigter/Zahlungspflichtiger") or text
        zweck = feld(z, "Verwendungszweck") or text
        gegen = iban_norm(feld(z, "Kontonummer/IBAN"))
        rows.append({"datum": datum, "betrag": betrag, "gp": gp, "zweck": zweck,
                     "ref": feld(z, "Mandatsreferenz") or feld(z, "Kundenreferenz (End-to-End)"),
                     "iban": gegen if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", gegen or "") else ""})
    return {"rows": rows, "saldo": None, "saldo_datum": None, "iban": fiban, "format": "Sparkasse"}


def parse_dkb(zeilen):
    kopf = None
    saldo = saldo_datum = None
    for i, z in enumerate(zeilen):
        if z and z[0].startswith("Kontostand vom"):
            m = re.search(r"(\d{2}\.\d{2}\.\d{4})", z[0])
            saldo_datum = datum_iso(m.group(1)) if m else None
            saldo = zahl(z[1]) if len(z) > 1 else None
        if z and z[0] == "Buchungsdatum":
            kopf = i
            break
    if kopf is None:
        raise ValueError(tr("Keine DKB-Kopfzeile ('Buchungsdatum') gefunden – ist das ein DKB-Export?"))
    idx = {name: j for j, name in enumerate(zeilen[kopf])}
    rows = []
    for z in zeilen[kopf + 1:]:
        if not z or not z[0].strip():
            continue
        betrag = zahl(z[idx["Betrag (€)"]])
        if betrag is None:
            continue
        gp = z[idx["Zahlungsempfänger*in"]] if betrag < 0 else z[idx["Zahlungspflichtige*r"]]
        ref = z[idx["Kundenreferenz"]] if "Kundenreferenz" in idx and len(z) > idx["Kundenreferenz"] else ""
        iban = iban_norm(z[idx["IBAN"]]) if "IBAN" in idx and len(z) > idx["IBAN"] else ""
        rows.append({"datum": datum_iso(z[idx["Buchungsdatum"]]), "betrag": betrag, "gp": gp, "zweck": z[idx["Verwendungszweck"]],
                     "ref": ref, "iban": iban})
    return {"rows": rows, "saldo": saldo, "saldo_datum": saldo_datum, "iban": None, "format": "DKB"}


def parse_volksbank(zeilen):
    """Volksbank/Raiffeisenbank (Atruvia): Spalten 'Buchungstag', 'Name Zahlungsbeteiligter', 'Saldo nach Buchung' …"""
    kopf = next((i for i, z in enumerate(zeilen) if "Buchungstag" in [c.strip() for c in z]), None)
    if kopf is None:
        raise ValueError(tr("Keine Volksbank-Kopfzeile ('Buchungstag') gefunden."))
    idx = {name.strip(): j for j, name in enumerate(zeilen[kopf])}
    for pflicht in ("Buchungstag", "Betrag"):
        if pflicht not in idx:
            raise ValueError(tr("Spalte '{p}' fehlt – ist das ein Volksbank-Export?", p=pflicht))

    def feld(z, name):
        j = idx.get(name)
        return z[j].strip() if j is not None and j < len(z) else ""

    rows, tage, fiban = [], [], None
    for z in zeilen[kopf + 1:]:
        if not z or not feld(z, "Buchungstag"):
            continue
        betrag = saldo_zahl(feld(z, "Betrag"))
        if betrag is None:
            continue
        datum = datum_iso(feld(z, "Buchungstag"))
        fiban = fiban or iban_norm(feld(z, "IBAN Auftragskonto")) or None
        text = feld(z, "Buchungstext")
        gp = feld(z, "Name Zahlungsbeteiligter") or text
        zweck = feld(z, "Verwendungszweck") or text
        rows.append({"datum": datum, "betrag": betrag, "gp": gp, "zweck": zweck, "ref": feld(z, "Mandatsreferenz"),
                     "iban": iban_norm(feld(z, "IBAN Zahlungsbeteiligter"))})
        sal = saldo_zahl(feld(z, "Saldo nach Buchung"))
        # Abschluss-Zeilen (Monatsabschluss) zeigen bei Baukonto+Darlehen einen Gesamtsaldo (Darlehen minus
        # Baukonto) – der ist kein Kontostand dieses Kontos und wird nicht als Saldo verwendet
        if sal is not None and not text.strip().lower().startswith("abschluss"):
            tage.append((datum, betrag, sal))
    saldo, saldo_datum = saldo_aus_buchungen(tage)
    return {"rows": rows, "saldo": saldo, "saldo_datum": saldo_datum, "iban": fiban, "format": "Volksbank"}


def saldo_aus_buchungen(tage):
    """Letzter Kontostand aus Zeilen mit „Saldo nach Buchung“: tage = [(datum, betrag, saldo), …]."""
    saldo = saldo_datum = None
    if tage:
        saldo_datum = max(t[0] for t in tage)
        tag = [(b, sv) for d, b, sv in tage if d == saldo_datum]
        starts = {round(sv - b, 2) for b, sv in tag}
        enden = [sv for b, sv in tag if round(sv, 2) not in starts]
        if len(tag) == 1 or len(enden) == 1:
            saldo = tag[0][1] if len(tag) == 1 else enden[0]
        else:   # Reihenfolge nicht ableitbar: neueste Zeile zuerst (üblich) bzw. zuletzt
            saldo = tag[0][1] if tage[0][0] >= tage[-1][0] else tag[-1][1]
    return saldo, saldo_datum


# Bankprofile: weitere Banken ohne Änderung am Code --------------------------------------
# Ein Profil enthält nur Spaltennamen und Formate, nie Umsätze, und lässt sich deshalb als JSON teilen.
TRENNZEICHEN = {";": "Semikolon ( ; )", ",": "Komma ( , )", "\t": "Tabulator", "|": "Senkrechter Strich ( | )"}
DATUMSFORMATE = {"TT.MM.JJJJ": ("%d.%m.%Y", "%d.%m.%y"), "JJJJ-MM-TT": ("%Y-%m-%d",), "TT/MM/JJJJ": ("%d/%m/%Y", "%d/%m/%y"),
                 "MM/TT/JJJJ": ("%m/%d/%Y", "%m/%d/%y"), "TT-MM-JJJJ": ("%d-%m-%Y", "%d-%m-%y")}
ZAHLENFORMATE = {"de": "1.234,56", "en": "1,234.56"}
# (Schlüssel, Beschriftung, typische Spaltennamen zum Vorbelegen); die Reihenfolge ist auch die der Vorbelegung
PROFIL_FELDER = [
    ("konto_iban", "IBAN des eigenen Kontos", ("auftragskonto", "iban auftragskonto", "account iban", "kontonummer")),
    ("datum", "Buchungsdatum", ("buchungstag", "buchungsdatum", "buchung", "datum", "booking date", "date")),
    ("betrag", "Betrag", ("betrag", "umsatz", "amount", "betrag (eur)", "betrag (€)", "umsatz in eur")),
    ("soll", "Ausgang / Soll (wenn getrennte Spalten)", ("soll", "belastung", "ausgang", "debit")),
    ("haben", "Eingang / Haben (wenn getrennte Spalten)", ("haben", "gutschrift", "eingang", "credit")),
    ("vorzeichen", "Soll/Haben-Kennzeichen (S/H)", ("s/h", "soll/haben", "soll-haben", "kennzeichen")),
    ("saldo", "Kontostand nach Buchung", ("saldo", "kontostand", "saldo nach buchung", "balance")),
    ("iban", "IBAN der Gegenseite", ("iban", "gegenkonto", "iban zahlungsbeteiligter", "counterparty iban")),
    ("gegenpartei", "Gegenpartei", ("empfänger", "auftraggeber/empfänger", "zahlungsempfänger", "zahlungsempfänger*in", "name", "payee",
                                    "counterparty", "begünstigter", "beguenstigter/zahlungspflichtiger", "name zahlungsbeteiligter")),
    ("gegenpartei_eingang", "Gegenpartei bei Eingängen (wenn eigene Spalte)", ("zahlungspflichtiger", "zahlungspflichtige*r", "auftraggeber", "payer")),
    ("zweck", "Verwendungszweck", ("verwendungszweck", "zweck", "beschreibung", "description", "reference", "memo", "text")),
    ("referenz", "Referenz", ("kundenreferenz", "referenz", "mandatsreferenz", "end-to-end-referenz")),
    ("buchungstext", "Buchungstext (Ersatz für leere Felder)", ("buchungstext", "umsatzart", "vorgang", "type", "transaction type")),
    ("vorgemerkt", "Spalte für vorgemerkte Umsätze", ("status", "info")),
]
PROFIL_SPALTEN = tuple(f[0] for f in PROFIL_FELDER)


def csv_zeilen(inhalt, trenner=";"):
    try:
        return list(csv.reader(io.StringIO(inhalt.lstrip("\ufeff")), delimiter=trenner))
    except csv.Error as e:
        raise ValueError(tr("Die CSV-Datei konnte nicht gelesen werden: {e}", e=e))


def profil_pruefen(d):
    """Prüft ein Profil (Formular oder fremde JSON-Datei) und gibt nur bekannte, gültige Felder zurück."""
    if not isinstance(d, dict):
        raise ValueError(tr("Das ist kein gültiges Bankprofil."))
    name = d.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
        raise ValueError(tr("Bitte einen Namen mit höchstens 40 Zeichen angeben."))
    if d.get("trennzeichen") not in TRENNZEICHEN or d.get("datumsformat") not in DATUMSFORMATE or d.get("zahlenformat") not in ZAHLENFORMATE:
        raise ValueError(tr("Das ist kein gültiges Bankprofil."))
    roh = d.get("spalten")
    if not isinstance(roh, dict):
        raise ValueError(tr("Das ist kein gültiges Bankprofil."))
    spalten = {}
    for k in PROFIL_SPALTEN:
        v = roh.get(k)
        if v in (None, ""):
            continue
        if not isinstance(v, str) or len(v) > 120:
            raise ValueError(tr("Das ist kein gültiges Bankprofil."))
        if v.strip():
            spalten[k] = v.strip()
    if "datum" not in spalten:
        raise ValueError(tr("Bitte die Spalte für das Buchungsdatum wählen."))
    if not ("betrag" in spalten or "soll" in spalten or "haben" in spalten):
        raise ValueError(tr("Bitte die Spalte für den Betrag wählen (oder getrennte Spalten für Ausgang und Eingang)."))
    if not ("gegenpartei" in spalten or "zweck" in spalten):
        raise ValueError(tr("Bitte mindestens eine Spalte für Gegenpartei oder Verwendungszweck wählen."))
    text = d.get("vorgemerkt_text") or ""
    if not isinstance(text, str) or len(text) > 40:
        raise ValueError(tr("Das ist kein gültiges Bankprofil."))
    out = {"name": name.strip(), "trennzeichen": d["trennzeichen"], "datumsformat": d["datumsformat"],
           "zahlenformat": d["zahlenformat"], "spalten": spalten}
    if text.strip() and "vorgemerkt" in spalten:
        out["vorgemerkt_text"] = text.strip()
    return out


def betrag_lesen(text, zahlenformat="de"):
    """Liest '1.234,56', '1,234.56', '-12,30', '12,30-', '12,30 S', '(12,30)' oder '12,30 EUR'."""
    t = re.sub(r"(?i)\b(eur|usd|chf|gbp)\b|[€$£\s\xa0']", "", text or "").replace("−", "-")
    if not t:
        return None
    negativ = False
    if t.startswith("(") and t.endswith(")"):
        negativ, t = True, t[1:-1]
    m = re.fullmatch(r"(.*\d)([SsDdHhCc+-])", t)
    if m:
        t = m.group(1)
        negativ = m.group(2).upper() in ("S", "D", "-")
    if t[:1] in "+-":
        negativ = negativ or t[0] == "-"
        t = t[1:]
    # Streng prüfen: Mit falschem Zahlenformat würde aus 20,50 sonst still 2.050,00
    tausender, komma = (".", ",") if zahlenformat == "de" else (",", ".")
    muster = rf"(\d+|\d{{1,3}}(?:{re.escape(tausender)}\d{{3}})+)(?:{re.escape(komma)}\d{{1,4}})?"
    if not re.fullmatch(muster, t):
        return None
    wert = round(float(t.replace(tausender, "").replace(komma, ".")), 2)
    return -wert if negativ else wert


def datum_lesen(text, datumsformat):
    teil = re.split(r"[\sT]", (text or "").strip(), maxsplit=1)[0]
    for fmt in DATUMSFORMATE[datumsformat]:
        try:
            return datetime.strptime(teil, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _kopf_finden(zeilen, noetig):
    for i, z in enumerate(zeilen):
        vorhanden = {c.strip() for c in z}
        if noetig <= vorhanden:
            return i
    return None


def parse_bankprofil(inhalt, profil):
    zeilen = csv_zeilen(inhalt, profil["trennzeichen"])
    sp = profil["spalten"]
    noetig = set(sp.values())
    kopf = _kopf_finden(zeilen, noetig)
    if kopf is None:
        raise ValueError(tr("Im Profil „{n}“ genannte Spalten fehlen in der Datei.", n=profil["name"]))
    idx = {}
    for j, name in enumerate(zeilen[kopf]):
        idx.setdefault(name.strip(), j)

    def feld(z, schluessel):
        j = idx.get(sp.get(schluessel))
        return z[j].strip() if j is not None and j < len(z) else ""

    zf, df = profil["zahlenformat"], profil["datumsformat"]
    vorgemerkt = (profil.get("vorgemerkt_text") or "").lower()
    rows, tage, fiban, uebersprungen = [], [], None, 0
    gueltig = r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}"
    for nr, z in enumerate(zeilen[kopf + 1:], kopf + 2):
        if not any(c.strip() for c in z):
            continue
        if vorgemerkt and vorgemerkt in feld(z, "vorgemerkt").lower():
            continue
        betrag = betrag_lesen(feld(z, "betrag"), zf)
        if betrag is None:
            soll, haben = betrag_lesen(feld(z, "soll"), zf), betrag_lesen(feld(z, "haben"), zf)
            if soll:
                betrag = -abs(soll)
            elif haben:
                betrag = abs(haben)
            elif soll is not None or haben is not None:
                betrag = 0.0
        tag_text = feld(z, "datum")
        if betrag is None or not tag_text:      # z. B. Summenzeilen am Dateiende
            uebersprungen += 1
            continue
        kenn = feld(z, "vorzeichen").upper()
        if kenn:
            betrag = -abs(betrag) if kenn in ("S", "SOLL", "D", "DEBIT", "DEBET", "-", "BELASTUNG") else abs(betrag)
        datum = datum_lesen(tag_text, df)
        if not datum:
            raise ValueError(tr("Zeile {n}: Das Datum „{d}“ passt nicht zum Format {f}.", n=nr, d=tag_text, f=df))
        ki = iban_norm(feld(z, "konto_iban"))
        if not fiban and re.fullmatch(gueltig, ki):
            fiban = ki
        text = feld(z, "buchungstext")
        gp = (feld(z, "gegenpartei_eingang") if betrag > 0 else "") or feld(z, "gegenpartei") or text
        gegen = iban_norm(feld(z, "iban"))
        rows.append({"datum": datum, "betrag": betrag, "gp": gp, "zweck": feld(z, "zweck") or text, "ref": feld(z, "referenz"),
                     "iban": gegen if re.fullmatch(gueltig, gegen) else ""})
        sal = betrag_lesen(feld(z, "saldo"), zf)
        if sal is not None:
            tage.append((datum, betrag, sal))
    saldo, saldo_datum = saldo_aus_buchungen(tage)
    return {"rows": rows, "saldo": saldo, "saldo_datum": saldo_datum, "iban": fiban, "format": profil["name"], "uebersprungen": uebersprungen}


def bankprofile_laden():
    out = []
    for r in db().execute("SELECT id, daten FROM bankprofile ORDER BY name"):
        try:
            out.append(dict(profil_pruefen(json.loads(r["daten"])), id=r["id"]))
        except ValueError:
            pass
    return out


def bankprofil_finden(inhalt):
    """Das passende Profil: alle genannten Spalten kommen vor; bei mehreren gewinnt das genaueste."""
    beste = None
    for p in bankprofile_laden():
        if _kopf_finden(csv_zeilen(inhalt, p["trennzeichen"]), set(p["spalten"].values())) is not None:
            if beste is None or len(p["spalten"]) > len(beste["spalten"]):
                beste = p
    return beste


def fest_eingebautes_format(inhalt):
    if ist_volksbank_export(inhalt):
        return "Volksbank"
    if ist_sparkasse_export(inhalt):
        return "Sparkasse"
    if any(z and z[0] == "Buchungsdatum" and "Betrag (€)" in z for z in csv_zeilen(inhalt)):
        return "DKB"
    return None


def csv_analyse(inhalt):
    """Schätzt Trennzeichen, Kopfzeile und Formate einer unbekannten Datei und belegt die Spalten vor."""
    beste = None
    for t in TRENNZEICHEN:
        zeilen = csv_zeilen(inhalt, t)
        haeufig = Counter(len(z) for z in zeilen if len(z) >= 3).most_common(1)
        if haeufig and (beste is None or haeufig[0][::-1] > beste[0]):
            beste = (haeufig[0][::-1], t, zeilen, haeufig[0][0])
    if beste is None:
        raise ValueError(tr("In der Datei wurden keine Spalten erkannt."))
    _, trenner, zeilen, breite = beste
    sieht_nach_wert_aus = re.compile(r"^\s*[-+]?[\d.,/ -]*\d[\d.,/ -]*(€|EUR)?\s*$")
    kandidaten = [i for i, z in enumerate(zeilen) if len(z) == breite]
    kopf = next((i for i in kandidaten if not any(sieht_nach_wert_aus.match(c) for c in zeilen[i]) and sum(bool(c.strip()) for c in zeilen[i]) >= 3), kandidaten[0])
    spalten = []
    for c in zeilen[kopf]:
        c = c.strip()
        if c and c not in spalten:
            spalten.append(c)
    frei, belegt = list(spalten), {}
    for schluessel, _, namen in PROFIL_FELDER:
        if schluessel in ("soll", "haben") and "betrag" in belegt:
            continue
        treffer = next((c for n in namen for c in frei if c.lower() == n), None) or next((c for n in namen if len(n) > 4 for c in frei if n in c.lower()), None)
        if treffer:
            belegt[schluessel] = treffer
            frei.remove(treffer)
    daten = [z for z in zeilen[kopf + 1:] if len(z) == breite][:20]
    idx = {c.strip(): j for j, c in reversed(list(enumerate(zeilen[kopf])))}
    werte = lambda k: [z[idx[belegt[k]]].strip() for z in daten if k in belegt and z[idx[belegt[k]]].strip()]
    tage = werte("datum")
    # Das Format mit den meisten Treffern: Summenzeilen am Dateiende dürfen die Erkennung nicht kippen
    datumsformat = max(DATUMSFORMATE, key=lambda f: sum(bool(datum_lesen(x, f)) for x in tage))
    betraege = werte("betrag") + werte("soll") + werte("haben")
    en = sum(bool(re.search(r"\.\d{1,2}\D*$", b)) for b in betraege)
    de = sum(bool(re.search(r",\d{1,2}\D*$", b)) for b in betraege)
    return {"trennzeichen": trenner, "datumsformat": datumsformat, "zahlenformat": "en" if en > de else "de", "spalten": belegt, "alle_spalten": spalten}


def darlehen_stand_setzen(konto_id, datum, rest):
    """Kontostand eines Darlehenskontos = Restschuld: als Stand beim verknüpften Darlehen eintragen (rest=None: entfernen)."""
    k = db().execute("SELECT typ FROM konten WHERE id=?", (konto_id,)).fetchone()
    if not k or k["typ"] != "darlehen":
        return
    for d in db().execute("SELECT id FROM darlehen WHERE konto_id=?", (konto_id,)).fetchall():
        if rest is None:
            db().execute("DELETE FROM darlehen_staende WHERE darlehen_id=? AND datum=?", (d["id"], datum))
        else:
            db().execute("INSERT OR REPLACE INTO darlehen_staende(darlehen_id, datum, rest) VALUES (?,?,?)", (d["id"], datum, rest))
    db().commit()


def import_csv(inhalt: str, konto_id: int, dateiname: str = ""):
    """Importiert eine Umsatzliste (DKB oder Volksbank, wird erkannt). Liefert ein Dict mit neu, doppelt, saldo, umbuchungen, import_id, von, bis."""
    zeilen = csv_zeilen(inhalt)
    fest = fest_eingebautes_format(inhalt)
    if fest:
        p = {"Volksbank": parse_volksbank, "Sparkasse": parse_sparkasse, "DKB": parse_dkb}[fest](zeilen)
    else:
        profil = bankprofil_finden(inhalt)
        if not profil:
            raise ValueError(tr("Das Format dieser Datei ist nicht bekannt. Lege dafür unter Import → Bankprofile ein Profil an."))
        p = parse_bankprofil(inhalt, profil)
    saldo, saldo_datum = p["saldo"], p["saldo_datum"]
    # Gehört die Datei zum gewählten Konto? (Volksbank-Export enthält die IBAN des Kontos)
    iban_gesetzt = False
    if p["iban"]:
        k = db().execute("SELECT name, iban FROM konten WHERE id=?", (konto_id,)).fetchone()
        anderes = next((x for x in db().execute("SELECT id, name, iban FROM konten WHERE id!=?", (konto_id,))
                        if iban_norm(x["iban"]) == p["iban"]), None)
        if k["iban"] and iban_norm(k["iban"]) != p["iban"]:
            raise ValueError(tr("Die Datei gehört zur IBAN {i}, das gewählte Konto „{k}“ hat aber {j}. Bitte das richtige Konto wählen (oder die IBAN unter Import > Konten korrigieren).",
                                i=p["iban"], k=konto_name(k["name"]), j=iban_norm(k["iban"])))
        if anderes:
            raise ValueError(tr("Die Datei gehört zum Konto „{k}“ (IBAN {i}) – bitte dieses Konto wählen.", k=konto_name(anderes["name"]), i=p["iban"]))
        if not k["iban"]:
            db().execute("UPDATE konten SET iban=? WHERE id=?", (p["iban"], konto_id))
            iban_gesetzt = True
    regeln = lade_regeln()
    ziele = iban_ziele()
    # Protokolleintrag zuerst anlegen, damit jede neue Buchung ihrem Import zugeordnet werden kann
    alt = None
    if saldo is not None and saldo_datum:
        r = db().execute("SELECT saldo FROM salden WHERE konto_id=? AND datum=?", (konto_id, saldo_datum)).fetchone()
        alt = r["saldo"] if r else None
    imp = db().execute("""INSERT INTO importe(zeit, konto_id, dateiname, art, saldo_datum, saldo_alt, saldo_neu, person)
        VALUES (?,?,?,?,?,?,?,?)""", (datetime.now().strftime("%Y-%m-%d %H:%M"), konto_id, dateiname, "csv",
                                      saldo_datum if saldo is not None else None, alt, saldo,
                                      g.person["name"] if g.get("person") else None)).lastrowid
    neu = doppelt = umb = 0
    haus_konto = bool(db().execute("SELECT haus FROM konten WHERE id=?", (konto_id,)).fetchone()["haus"])
    vorkommen = {}
    daten_alle = []
    for r in p["rows"]:
        betrag, gp, zweck, datum, ref, iban = r["betrag"], r["gp"], r["zweck"], r["datum"], r["ref"], r["iban"]
        daten_alle.append(datum)
        basis = f"{konto_id}|{datum}|{betrag}|{gp}|{zweck}|{ref}"
        # Die CSV ist maßgeblich: mehrfach vorkommende identische Zeilen werden durchnummeriert und alle übernommen.
        # Die erste Zeile behält den bisherigen Fingerabdruck, ein erneuter Import derselben Datei bleibt also folgenlos.
        vorkommen[basis] = vorkommen.get(basis, 0) + 1
        if vorkommen[basis] > 1:
            basis += f"|#{vorkommen[basis]}"
        h = hashlib.sha256(basis.encode()).hexdigest()
        kat, topf = kategorisiere(gp, zweck, betrag, regeln, iban, konto_id, ziele)
        if haus_konto:
            topf = None
        if kat == "Unkategorisiert" and betrag > 0:
            kat = "Einnahmen"
        try:
            db().execute(
                "INSERT INTO buchungen(konto_id, datum, gegenpartei, zweck, betrag, hash, kategorie, topf_id, iban, import_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (konto_id, datum, gp, zweck, betrag, h, kat, topf if kat == "Sparen" else None, iban or None, imp))
            neu += 1
            if kat in MODUS_KAT.values() and iban and iban in ziele:
                umb += 1
        except sqlite3.IntegrityError:
            doppelt += 1
            if iban:   # frühere Importe kannten die IBAN noch nicht: nachtragen (für die Umbuchungs-Erkennung)
                db().execute("UPDATE buchungen SET iban=? WHERE hash=? AND iban IS NULL", (iban, h))
    von, bis = (min(daten_alle), max(daten_alle)) if daten_alle else (None, None)
    db().execute("UPDATE importe SET neu=?, doppelt=?, von=?, bis=? WHERE id=?", (neu, doppelt, von, bis, imp))
    if saldo is not None and saldo_datum:
        db().execute("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)",
                     (konto_id, saldo_datum, saldo))
    db().commit()
    angelegt = None
    if saldo is not None and saldo_datum:
        darlehen_stand_setzen(konto_id, saldo_datum, abs(saldo))
    angelegt = darlehen_aus_konto(konto_id)
    sonder_sync_alle()
    nachtrag = neu_zuordnen() if ziele else 0   # nachgetragene IBANs können bestehende Buchungen zu Umbuchungen machen
    return {"neu": neu, "doppelt": doppelt, "saldo": saldo is not None, "umbuchungen": umb, "nachtrag": nachtrag,
            "import_id": imp, "von": von, "bis": bis, "format": p["format"], "iban_gesetzt": iban_gesetzt, "darlehen_neu": angelegt, "uebersprungen": p.get("uebersprungen", 0)}


def datum_flex(text):
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text or "")
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text or "")
    if m:
        return m.group(0)
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{2})\b", text or "")
    if m:
        return f"20{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return None


def ist_depot_export(inhalt):
    erste = next((z for z in inhalt.lstrip("\ufeff").splitlines() if z.strip()), "")
    return erste.strip().strip('"').startswith("Datum der Erstellung")


def import_depot(inhalt, dateiname=""):
    zeilen = [z for z in csv.reader(io.StringIO(inhalt.lstrip("\ufeff")), delimiter=";") if any(c.strip() for c in z)]
    kopf = next((i for i, z in enumerate(zeilen) if z[0].strip().startswith("Datum der Erstellung")), None)
    if kopf is None:
        raise ValueError(tr("Keine Depot-Kopfzeile ('Datum der Erstellung') gefunden."))
    idx = {n.strip(): j for j, n in enumerate(zeilen[kopf])}

    def feld(z, name):
        j = idx.get(name)
        return z[j].strip() if j is not None and j < len(z) else ""

    pos, abweichend, datum = [], 0, None
    for z in zeilen[kopf + 1:]:
        isin = feld(z, "ISIN")
        stueck, kurs = zahl(feld(z, "Stückzahl")), zahl(feld(z, "Bewertungskurs"))
        if not isin or stueck is None or kurs is None:
            continue
        datum = datum or datum_flex(feld(z, "Datum der Erstellung"))
        einstieg, gewinn = zahl(feld(z, "Einstiegskurs")), zahl(feld(z, "Absoluter Gewinn"))
        wert = round(stueck * kurs, 2)
        einstand = round(stueck * einstieg, 2) if einstieg is not None else None
        if gewinn is not None and einstand is not None and abs((wert - einstand) - gewinn) > max(1.0, 0.02 * abs(wert)):
            abweichend += 1
        pos.append((feld(z, "Depotnummer"), feld(z, "Wertpapierbezeichnung"), feld(z, "WKN"), isin, einstieg, kurs,
                    stueck, gewinn, zahl(feld(z, "Relativer Gewinn")), feld(z, "Assetklasse") or "Sonstige", wert, einstand))
    if not pos:
        raise ValueError(tr("Keine Positionen gefunden (erwartet: ISIN, Stückzahl, Bewertungskurs)."))
    datum = datum or datum_flex(dateiname) or date.today().isoformat()
    konto = db().execute(f"SELECT id FROM konten k WHERE typ='depot' AND {kin()} ORDER BY id LIMIT 1").fetchone()
    if not konto:
        raise ValueError(tr("Dir ist kein Depot-Konto zugeordnet (Konto unter Import anlegen oder bei Personen zuordnen)."))
    konto = konto["id"]
    db().execute("DELETE FROM depot_positionen WHERE datum=? AND konto_id=?", (datum, konto))
    db().executemany("""INSERT OR REPLACE INTO depot_positionen(datum, depotnummer, name, wkn, isin, einstieg, kurs, stueck,
        gewinn_abs, gewinn_rel, assetklasse, wert, einstand, konto_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       [(datum,) + p + (konto,) for p in pos])
    summe = round(sum(p[10] for p in pos), 2)
    db().execute("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)", (konto, datum, summe))
    db().execute("""INSERT INTO importe(zeit, konto_id, dateiname, art, neu, von, bis, saldo_datum, saldo_neu, person)
        VALUES (?,?,?,?,?,?,?,?,?,?)""", (datetime.now().strftime("%Y-%m-%d %H:%M"), konto, dateiname, "depot", len(pos), datum, datum,
                                          datum, summe, g.person["name"] if g.get("person") else None))
    db().commit()
    msg = tr("Depot-Stand {d}: {n} Positionen, Gesamtwert {w}", d=f"{datum[8:]}.{datum[5:7]}.{datum[:4]}", n=len(pos), w=eur(summe))
    if abweichend:
        msg += ". " + tr("Hinweis: Bei {n} Position(en) passt Stückzahl × Kurs nicht zum angegebenen absoluten Gewinn – bitte Gesamtwert gegen dein Depot prüfen.", n=abweichend)
    return msg


def depot_pdf_text(roh):
    """Text des PDFs mit pdftotext (poppler-utils) im Layout-Modus."""
    import shutil, subprocess
    exe = shutil.which("pdftotext")
    if not exe:
        raise ValueError(tr("Für PDF-Import fehlt das Programm „pdftotext“. Im Add-on bitte einmalig neu bauen (Dockerfile mit poppler-utils, siehe LIESMICH) – oder weiter die CSV-Datei verwenden."))
    r = subprocess.run([exe, "-layout", "-", "-"], input=roh, capture_output=True, timeout=60)
    if r.returncode != 0:
        raise ValueError(tr("Das PDF konnte nicht gelesen werden."))
    return r.stdout.decode("utf-8", "replace")


ZAHL_RE = r"\d{1,3}(?:\.\d{3})*,\d+|\d+,\d+"
ISIN_RE = r"\b([A-Z]{2}[A-Z0-9]{9}\d)\b(?:\s*\(([A-Z0-9]{6})\))?"


def parse_depot_pdf(text):
    """Liest Positionen aus einem DKB-Depotauszug: Zeilen 'Stück <Anzahl> <Name> … ISIN (WKN) … Kurs … Kurswert EUR'."""
    zeilen = text.splitlines()
    datum = None
    for z in zeilen[:80]:
        m = re.search(r"(?:zum|per|Stichtag|vom)\D{0,25}(\d{2})\.(\d{2})\.(\d{4})", z)
        if m:
            datum = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            break
    depotnr = ""
    m = re.search(r"Depot(?:nummer|-Nr\.?)?\s*:?\s*(\d[\d ]{5,})", text)
    if m:
        depotnr = m.group(1).replace(" ", "")
    starts = [i for i, z in enumerate(zeilen) if re.match(r"^\s*St(?:ü|u|ue)ck\s+[\d.]+(?:,\d+)?\b", z)]
    pos, kursdaten = [], []
    klasse, bisher = "Sonstige", 0
    for n, i in enumerate(starts):
        ende = starts[n + 1] if n + 1 < len(starts) else len(zeilen)
        block = []
        for z in zeilen[i:min(ende, i + 14)]:
            if re.search(r"\bPosten\b|^\s*Summe|Gesamt", z) and z is not zeilen[i]:
                break
            block.append(z)
        txt = "\n".join(block)
        im = re.search(ISIN_RE, txt)
        sm = re.match(r"^\s*St\S+\s+([\d.]+(?:,\d+)?)\s*(.*)$", block[0])
        if not im or not sm:
            continue
        stueck = zahl(sm.group(1))
        # Name: erste Spalte der Zeilen bis zur ISIN-Zeile
        namen = []
        for k, z in enumerate(block):
            rest = sm.group(2) if k == 0 else z.strip()
            teile = re.split(r"\s{2,}", rest.strip())
            if im.group(1) in z:
                break
            if teile and teile[0]:
                namen.append(teile[0])
        name = " ".join(namen).strip()
        rest_txt = txt.replace(sm.group(1), " ", 1)
        for d in re.findall(r"\d{2}\.\d{2}\.\d{4}", rest_txt):
            kursdaten.append(f"{d[6:]}-{d[3:5]}-{d[:2]}")
        rest_txt = re.sub(r"\d{2}\.\d{2}\.\d{2,4}", " ", rest_txt)
        rest_txt = re.sub(ISIN_RE, " ", rest_txt)
        zahlen = [zahl(x) for x in re.findall(ZAHL_RE, rest_txt)]
        zahlen = [x for x in zahlen if x is not None]
        if not zahlen or not stueck:
            continue
        wert = max(zahlen)
        # Überschrift (Assetklasse): letzte Zeile über dem Block ohne Ziffern
        for z in reversed(zeilen[max(bisher, i - 6):i]):
            if z.strip() and not re.search(r"\d", z) and len(z.strip()) < 40:
                klasse = z.strip()
                break
        bisher = i + len(block)
        pos.append({"isin": im.group(1), "wkn": im.group(2) or "", "name": name, "stueck": stueck,
                    "wert": round(wert, 2), "kurs": round(wert / stueck, 4), "klasse": klasse})
    if not datum and kursdaten:
        datum = max(kursdaten)
    return datum, depotnr, pos


def import_depot_pdf(roh, dateiname=""):
    datum, depotnr, pos = parse_depot_pdf(depot_pdf_text(roh))
    if not pos:
        raise ValueError(tr("Keine Positionen im PDF gefunden (erwartet werden Zeilen mit „Stück“, ISIN und Kurswert)."))
    datum = datum or datum_flex(dateiname) or date.today().isoformat()
    konto = db().execute(f"SELECT id FROM konten k WHERE typ='depot' AND {kin()} ORDER BY id LIMIT 1").fetchone()
    if not konto:
        raise ValueError(tr("Dir ist kein Depot-Konto zugeordnet (Konto unter Import anlegen oder bei Personen zuordnen)."))
    konto = konto["id"]
    alt = {r["isin"]: r for r in db().execute("SELECT * FROM depot_positionen WHERE datum=? AND konto_id=?", (datum, konto))}
    db().execute("DELETE FROM depot_positionen WHERE datum=? AND konto_id=?", (datum, konto))
    rows = []
    for p in pos:
        a = alt.get(p["isin"])
        einstieg = a["einstieg"] if a else None
        einstand = round(p["stueck"] * einstieg, 2) if einstieg is not None else (a["einstand"] if a else None)
        gewinn = round(p["wert"] - einstand, 2) if einstand is not None else None
        rows.append((datum, depotnr or (a["depotnummer"] if a else ""), p["name"], p["wkn"], p["isin"], einstieg, p["kurs"], p["stueck"],
                     gewinn, (round(gewinn / einstand * 100, 2) if gewinn is not None and einstand else None),
                     (a["assetklasse"] if a and a["assetklasse"] else p["klasse"]), p["wert"], einstand, konto))
    db().executemany("""INSERT OR REPLACE INTO depot_positionen(datum, depotnummer, name, wkn, isin, einstieg, kurs, stueck,
        gewinn_abs, gewinn_rel, assetklasse, wert, einstand, konto_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    summe = round(sum(p["wert"] for p in pos), 2)
    db().execute("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)", (konto, datum, summe))
    db().execute("""INSERT INTO importe(zeit, konto_id, dateiname, art, neu, von, bis, saldo_datum, saldo_neu, person)
        VALUES (?,?,?,?,?,?,?,?,?,?)""", (datetime.now().strftime("%Y-%m-%d %H:%M"), konto, dateiname, "depot", len(pos), datum, datum,
                                          datum, summe, g.person["name"] if g.get("person") else None))
    db().commit()
    return tr("Depot-Stand {d} aus PDF: {n} Positionen, Gesamtwert {w} – bitte Positionen und Gesamtwert gegen den Auszug prüfen.",
              d=f"{datum[8:]}.{datum[5:7]}.{datum[:4]}", n=len(pos), w=eur(summe))


# Auswertungen ------------------------------------------------------------
MONATE = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]


def monat_label(m):
    y, mm = m.split("-")
    return f"{tr(MONATE[int(mm) - 1])} {y[2:]}"


def naechster_monat(m):
    y, mm = map(int, m.split("-"))
    return f"{y + (mm == 12):04d}-{1 if mm == 12 else mm + 1:02d}"


def lang_datum(iso):
    return f"{iso[8:]}.{iso[5:7]}.{iso[2:4]}"


@app.template_filter("eur")
def eur(v):
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{s} €"


def giro_buchungen():
    return db().execute("""SELECT b.datum, b.betrag, b.kategorie FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND """ + kein() + " ORDER BY b.datum").fetchall()


def perioden(modus, rows):
    """Auswertungszeiträume. 'gehalt': von Gehaltseingang zu Gehaltseingang, 'monat': Kalendermonate.
    Liefert (tatsächlicher Modus, Liste). Ohne Gehaltsbuchungen wird auf Kalendermonate ausgewichen."""
    if not rows:
        return modus, []
    erste, letzte = rows[0]["datum"], rows[-1]["datum"]
    res = []
    if modus == "gehalt":
        starts = []
        for r in rows:
            if r["kategorie"] == "Gehalt" and r["betrag"] > 0:
                # Zahlungen im Abstand < 10 Tagen (z. B. Bonus) beginnen keine neue Periode
                if not starts or (date.fromisoformat(r["datum"]) - date.fromisoformat(starts[-1])).days >= 10:
                    starts.append(r["datum"])
        if starts:
            teil_erste = erste < starts[0]
            grenzen = ([erste] if teil_erste else []) + starts
            for i, st in enumerate(grenzen):
                offen = i == len(grenzen) - 1
                ende = letzte if offen else (date.fromisoformat(grenzen[i + 1]) - date.resolution).isoformat()
                label = f"{lang_datum(st)} – {lang_datum(ende)}"
                res.append({"start": st, "end": ende, "offen": offen, "teil": teil_erste and i == 0,
                            "kurz": f"{st[8:]}.{st[5:7]}.",
                            "label": label + (" · " + tr("läuft") if offen else "") + (" · " + tr("unvollständig") if teil_erste and i == 0 else "")})
            return "gehalt", res
        modus = "monat"
    m = erste[:7]
    while m <= letzte[:7]:
        res.append({"start": f"{m}-01", "end": monatsende(m), "offen": m == letzte[:7], "teil": False,
                    "kurz": monat_label(m), "label": monat_label(m) + (" · " + tr("läuft") if m == letzte[:7] else "")})
        m = naechster_monat(m)
    return "monat", res


def perioden_stats(rows, pers):
    """Pro Periode (Schlüssel = Startdatum): Einnahmen, Gehalt, Ausgaben, Sparen, Kategorien."""
    starts = [p["start"] for p in pers]
    out = {st: {"einnahmen": 0.0, "gehalt": 0.0, "ausgaben": 0.0, "sparen": 0.0, "umb": 0.0, "kat": defaultdict(float)} for st in starts}
    for r in rows:
        i = bisect.bisect_right(starts, r["datum"]) - 1
        if i < 0:
            continue
        d, k, sm = out[starts[i]], r["kategorie"], r["betrag"]
        if k == "Umbuchung":          # Übertrag zwischen eigenen Konten: weder Einnahme noch Ausgabe
            d["umb"] += -sm
        elif k == "Sparen":
            d["sparen"] += -sm
        elif (k in EINNAHME_KATS or k == "Unkategorisiert") and sm > 0:
            d["einnahmen"] += sm
            if k == "Gehalt":
                d["gehalt"] += sm
        else:
            d["ausgaben"] += -sm
            d["kat"][k] += -sm
    return out


# Kontostand, Sparen im Detail, Geldfluss (Sankey) --------------------------------------
KAT_FARBE = {"Lebensmittel": "var(--c1)", "Gesundheit": "var(--c2)", "Urlaub": "var(--c3)", "Einrichtung": "var(--c4)",
             "Freizeit / Shopping": "var(--c5)", "Geschenke": "var(--c6)", "Wohnen & Kredit": "var(--c8)",
             "Mobilität": "var(--c9)", "Versicherung & Gebühren": "var(--c10)", "Sonstiges": "var(--c7)",
             "Gemeinsame Freizeit": "var(--c5)", "Gemeinsame Geschenke": "var(--c6)", "Für den anderen": "var(--c11)",
             "Unkategorisiert": "var(--warn)"}
EIGENE_FARBEN = ["var(--c12)", "var(--c13)", "var(--c14)", "var(--c15)"]


def kat_farbe(k):
    """Feste Farbe je Kategorie, überall gleich (Diagramme, Tabellen). Eigene Kategorien: stabil aus dem Namen."""
    if k in KAT_FARBE:
        return KAT_FARBE[k]
    return EIGENE_FARBEN[int(hashlib.md5(k.encode("utf-8")).hexdigest(), 16) % len(EIGENE_FARBEN)]


app.jinja_env.globals["kat_farbe"] = kat_farbe


def naechster_anker(konto_id, datum):
    """Bekannter Kontostand, der `datum` am nächsten liegt (None: keiner bekannt)."""
    anker = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum", (konto_id,)).fetchall()
    return min(anker, key=lambda x: abs((date.fromisoformat(x["datum"]) - date.fromisoformat(datum)).days), default=None)


def saldo_am(konto_id, datum):
    """Kontostand am Ende des Tages `datum`: vom nächstliegenden bekannten Kontostand aus mit den Buchungen zurück-/vorgerechnet."""
    k = db().execute("SELECT typ FROM konten WHERE id=?", (konto_id,)).fetchone()
    if k and k["typ"] == "bargeld":   # Bargeld: reine Summe der Buchungen
        return db().execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id=? AND datum<=?", (konto_id, datum)).fetchone()[0]
    a = naechster_anker(konto_id, datum)
    if a is None:
        return None
    if a["datum"] >= datum:
        s = db().execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id=? AND datum>? AND datum<=?",
                         (konto_id, datum, a["datum"])).fetchone()[0]
        return a["saldo"] - s
    s = db().execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id=? AND datum>? AND datum<=?",
                     (konto_id, a["datum"], datum)).fetchone()[0]
    return a["saldo"] + s


def giro_stand(von, bis):
    """(Kontostand vor Beginn, Kontostand am Ende) aller Girokonten, oder None wenn kein Kontostand bekannt ist."""
    vortag = (date.fromisoformat(von) - date.resolution).isoformat()
    konten = db().execute(f"SELECT id FROM konten k WHERE typ='giro' AND {kein()}").fetchall()
    if not konten:
        return None
    anfang = ende = 0.0
    for k in konten:
        s0, s1 = saldo_am(k["id"], vortag), saldo_am(k["id"], bis)
        if s0 is None or s1 is None:
            return None
        anfang += s0
        ende += s1
    return anfang, ende


def saldo_abweichungen(konto_id):
    """Stellen, an denen zwei aufeinanderfolgende Kontostände nicht zu den Buchungen dazwischen passen."""
    anker = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum", (konto_id,)).fetchall()
    out = []
    for a1, a2 in zip(anker, anker[1:]):
        s_ = db().execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id=? AND datum>? AND datum<=?",
                          (konto_id, a1["datum"], a2["datum"])).fetchone()[0]
        diff = round((a2["saldo"] - a1["saldo"]) - s_, 2)
        if abs(diff) > 0.01:
            out.append({"von": a1["datum"], "bis": a2["datum"], "diff": diff, "key": f"{konto_id}|saldo|{a1['datum']}|{a2['datum']}|{diff}"})
    return out


def luecken_bestaetigt():
    return {r["schluessel"] for r in db().execute("SELECT schluessel FROM luecken_ok")}


def giro_abweichung(stand, rest, von, bis):
    """Betrag, der laut Kontoständen im Zeitraum fehlt (0 = alles passt). In der Lücken-Prüfung bestätigte Abweichungen zählen nicht mit."""
    if not stand:
        return 0.0
    ok = luecken_bestaetigt()
    vortag = (date.fromisoformat(von) - date.resolution).isoformat()
    bestaetigt = 0.0
    for k in db().execute(f"SELECT id FROM konten k WHERE typ='giro' AND {kein()}").fetchall():
        # giro_stand rechnet von diesen beiden Kontoständen aus: genau die Abweichungen dazwischen stecken im Ergebnis
        a0, a1 = naechster_anker(k["id"], vortag), naechster_anker(k["id"], bis)
        bestaetigt += sum(x["diff"] for x in saldo_abweichungen(k["id"])
                          if x["key"] in ok and x["von"] >= a0["datum"] and x["bis"] <= a1["datum"])
    return round(stand[1] - stand[0] - rest - bestaetigt, 2)


def sparen_detail(von, bis):
    """Alle Sparbuchungen der Girokonten im Zeitraum: Einzahlungen (Geld geht weg) und Rückbuchungen (Geld kommt zurück)."""
    rows = db().execute("""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.topf_id, t.name topf FROM buchungen b
        JOIN konten k ON k.id=b.konto_id LEFT JOIN toepfe t ON t.id=b.topf_id
        WHERE k.typ='giro' AND b.kategorie='Sparen' AND b.datum BETWEEN ? AND ? AND """ + kein() + " ORDER BY b.datum DESC, b.id DESC", (von, bis)).fetchall()
    ein = sum(-r["betrag"] for r in rows if r["betrag"] < 0)
    zurueck = sum(r["betrag"] for r in rows if r["betrag"] > 0)
    je = {}
    for r in rows:
        e = je.setdefault(r["topf_id"], {"name": r["topf"] or tr("ohne Topf"), "id": r["topf_id"], "wert": 0.0})
        e["wert"] += -r["betrag"]
    return {"rows": rows, "ein": ein, "zurueck": zurueck, "netto": ein - zurueck,
            "je_topf": sorted(je.values(), key=lambda x: -x["wert"])}


def sankey_daten(einnahmen, gehalt, kat, sparen, je_topf, rest, von, bis, umb=0.0):
    """Knoten und Flüsse: Quellen -> 'Verfügbar' -> Kategorien / Sparen (-> Töpfe) / bleibt auf dem Konto.
    Bilanz: Einnahmen + Erstattungen + Entnahme aus Sparen + Guthaben aus Vorperiode = Ausgaben + Sparen + Rest."""
    eps = 0.005
    erstattung = sum(-v for v in kat.values() if v < -eps)
    quellen = [("Gehalt", gehalt, "var(--pos)", None), ("Sonstige Einnahmen", einnahmen - gehalt, "var(--pos)", None),
               ("Erstattungen", erstattung, "var(--pos)", None), ("Entnahme aus Sparen", -sparen, "var(--c11)", None),
               ("Guthaben aus Vorperiode", -rest, "var(--muted)", None),
               ("Interne Umbuchung", -umb, "var(--muted)", None)]
    quellen = [q for q in quellen if q[1] > eps]
    ziele = [(k, v, kat_farbe(k), url_for("buchungen", kategorie=k, von=von, bis=bis))
             for k, v in sorted(kat.items(), key=lambda x: -x[1]) if v > eps]
    if sparen > eps:
        ziele.append(("Sparen", sparen, "var(--c11)", url_for("buchungen", kategorie="Sparen", von=von, bis=bis, typ="giro")))
    if umb > eps:
        ziele.append(("Interne Umbuchung", umb, "var(--muted)", url_for("buchungen", kategorie="Umbuchung", von=von, bis=bis, typ="giro")))
    if rest > eps:
        ziele.append(("Bleibt auf dem Konto", rest, "var(--muted)", None))
    nodes, links = [], []
    for i, (n, v, f, h) in enumerate(quellen):
        nodes.append({"id": f"q{i}", "name": tr(n), "col": 0, "farbe": f, "href": h})
        links.append({"s": f"q{i}", "t": "hub", "wert": round(v, 2), "farbe": f})
    nodes.append({"id": "hub", "name": tr("Verfügbar"), "col": 1, "farbe": "var(--muted)", "href": None})
    for i, (n, v, f, h) in enumerate(ziele):
        nodes.append({"id": f"z{i}", "name": tr(n), "col": 2, "farbe": f, "href": h})
        links.append({"s": "hub", "t": f"z{i}", "wert": round(v, 2), "farbe": f})
        if n == "Sparen":
            split = [e for e in je_topf if abs(e["wert"]) > eps]
            # Aufteilung auf Töpfe nur, wenn sie die Summe sauber ergibt (keine Rückbuchungen pro Topf) und es echte Töpfe gibt
            if (split and all(e["wert"] > eps for e in split) and abs(sum(e["wert"] for e in split) - v) < 0.01
                    and any(e["id"] for e in split)):
                for j, e in enumerate(split):
                    tid = f"t{j}"
                    nodes.append({"id": tid, "name": e["name"], "col": 3, "farbe": f, "href": url_for(
                        "buchungen", kategorie="Sparen", von=von, bis=bis, typ="giro", topf=str(e["id"]) if e["id"] else "ohne")})
                    links.append({"s": f"z{i}", "t": tid, "wert": round(e["wert"], 2), "farbe": f})
    return {"nodes": nodes, "links": links}


@app.route("/")
def dashboard():
    """Startseite: Kontostand mit Vorschau, Summen der Periode und die letzten Buchungen. Alles Weitere steht in der Auswertung."""
    rows = giro_buchungen()
    wunsch = request.args.get("modus", "gehalt")
    modus, pers = perioden(wunsch, rows)
    if not pers:
        return render_template("dashboard.html", leer=True, aktiv="dash")
    stats = perioden_stats(rows, pers)
    cur = next((p for p in pers if p["start"] == request.args.get("periode")), pers[-1])
    d = stats[cur["start"]]
    unkat = db().execute("""SELECT COUNT(*) c FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE k.typ='giro' AND b.kategorie='Unkategorisiert' AND """ + kein()).fetchone()["c"]
    letzte = db().execute("SELECT b.datum, b.gegenpartei, b.zweck, b.kategorie, b.betrag FROM buchungen b JOIN konten k ON k.id=b.konto_id WHERE "
                          + kin() + " AND k.haus=0 AND k.typ!='darlehen' ORDER BY b.datum DESC, b.id DESC LIMIT 5").fetchall()
    rest = d["einnahmen"] - d["ausgaben"] - d["sparen"] - d["umb"]
    stand = giro_stand(cur["start"], cur["end"])
    vorschau = prognose()
    daten = {}
    if vorschau:
        daten["vorschau"] = {"ist": vorschau["ist"], "seit": vorschau["seit_import"], "punkte": vorschau["punkte"], "heute": vorschau["heute"]}
    return render_template("dashboard.html", leer=False, aktiv="dash", modus=modus, ausgleich_hinweis=ausgleich_hinweis(), lang_datum=lang_datum,
                           abweichung=giro_abweichung(stand, rest, cur["start"], cur["end"]), vorschau=vorschau, auffaellig=auffaelligkeiten(),
                           hinweis_kein_gehalt=(wunsch == "gehalt" and modus != "gehalt"),
                           pers=pers[::-1], cur=cur, d=d, daten=daten, unkat=unkat, letzte=letzte,
                           rest=rest)


@app.route("/analyse")
def analyse():
    """Eine Seite für Monat, Jahr und Gesamtzeitraum: ohne Parameter der aktuelle Monat, mit z=JJJJ/gesamt der Zeitraum,
    mit ansicht=periode eine einzelne Gehaltsperiode."""
    if request.args.get("ansicht") == "periode":
        return analyse_periode()
    return analyse_zeitraum() if request.args.get("z") else analyse_monat()


def analyse_periode():
    """Auswertung einer einzelnen Periode (Gehalt zu Gehalt oder Kalendermonat), Standard: die laufende."""
    rows = giro_buchungen()
    wunsch = request.args.get("modus", "gehalt")
    modus, pers = perioden(wunsch, rows)
    if not pers:
        return render_template("periode.html", leer=True, aktiv="analyse", zw=zeit_links("periode"))
    stats = perioden_stats(rows, pers)
    cur = next((p for p in pers if p["start"] == request.args.get("periode")), pers[-1])
    d = stats[cur["start"]]
    i = pers.index(cur)
    verlauf = pers[max(0, i - 11): i + 1]
    jahr = cur["end"][:4]
    ytd = defaultdict(float)
    for r in rows:
        k = r["kategorie"]
        # gleiche Logik wie perioden_stats: Erstattungen mindern die Ausgaben der Kategorie
        if (r["datum"].startswith(jahr) and k not in ("Sparen", "Umbuchung") and k not in EINNAHME_KATS
                and not (k == "Unkategorisiert" and r["betrag"] > 0)):
            ytd[k] += -r["betrag"]
    fokus = [{"name": k, "monat": d["kat"].get(k, 0.0), "jahr": ytd[k],
              "werte": [stats[p["start"]]["kat"].get(k, 0.0) for p in verlauf]} for k in FOKUS]
    # Alle übrigen Kategorien mit Ausgaben (diese Periode oder dieses Jahr), größte zuerst
    weitere = sorted([{"name": k, "monat": d["kat"].get(k, 0.0), "jahr": ytd[k]}
                      for k in set(d["kat"]) | set(ytd) if k not in FOKUS and (d["kat"].get(k, 0.0) > 0 or ytd[k] > 0)],
                     key=lambda x: (-x["monat"], -x["jahr"]))
    donut = sorted([(k, v) for k, v in d["kat"].items() if v > 0], key=lambda x: -x[1])
    sparquote = (d["sparen"] / d["einnahmen"] * 100) if d["einnahmen"] > 0 else 0
    daten = {
        "donut": [{"label": tr(k), "wert": round(v, 2), "farbe": kat_farbe(k),
                   "href": url_for("buchungen", kategorie=k, von=cur["start"], bis=cur["end"])} for k, v in donut],
        "donut_einnahmen": round(d["einnahmen"], 2),
        "verlauf": {
            "labels": [p["kurz"] for p in verlauf],
            "einnahmen": [round(stats[p["start"]]["einnahmen"], 2) for p in verlauf],
            "ausgaben": [round(stats[p["start"]]["ausgaben"], 2) for p in verlauf],
            "sparen": [round(stats[p["start"]]["sparen"], 2) for p in verlauf],
        },
        "fokus": {"labels": [p["kurz"] for p in verlauf],
                  "serien": [{"name": tr(f["name"]), "farbe": kat_farbe(f["name"]), "werte": [round(w, 2) for w in f["werte"]]} for f in fokus]},
    }
    rest = d["einnahmen"] - d["ausgaben"] - d["sparen"] - d["umb"]
    stand = giro_stand(cur["start"], cur["end"])
    sp = sparen_detail(cur["start"], cur["end"])
    daten["sankey"] = sankey_daten(d["einnahmen"], d["gehalt"], d["kat"], d["sparen"], sp["je_topf"], rest, cur["start"], cur["end"], d["umb"])
    return render_template("periode.html", leer=False, aktiv="analyse", modus=modus, sp=sp, lang_datum=lang_datum,
                           zw=zeit_links("periode", modus, sorted({p["start"][:4] for p in pers}, reverse=True)),
                           von=cur["start"], bis=cur["end"], stand=stand, abweichung=giro_abweichung(stand, rest, cur["start"], cur["end"]),
                           hinweis_kein_gehalt=(wunsch == "gehalt" and modus != "gehalt"),
                           pers=pers[::-1], cur=cur, d=d, fokus=fokus, weitere=weitere, daten=daten,
                           sparquote=sparquote, rest=rest, jahr=jahr)


def analyse_zeitraum():
    """Auswertung wie die Übersicht, aber über mehrere Perioden: gesamter Zeitraum oder ein Jahr."""
    rows = giro_buchungen()
    wunsch = request.args.get("modus", "gehalt")
    modus, alle = perioden(wunsch, rows)
    if not alle:
        return render_template("analyse.html", leer=True, aktiv="analyse", zw=zeit_links("jahr"))
    stats = perioden_stats(rows, alle)
    jahre = sorted({p["start"][:4] for p in alle}, reverse=True)
    z = request.args.get("z") or (str(date.today().year) if str(date.today().year) in jahre else jahre[0])
    if z == "gesamt":
        pers = alle
    else:
        z = z if z in jahre else jahre[0]
        pers = [p for p in alle if p["start"][:4] == z]
    summe = {"einnahmen": 0.0, "gehalt": 0.0, "ausgaben": 0.0, "sparen": 0.0, "umb": 0.0}
    kat, katv = defaultdict(float), defaultdict(float)
    voll = [p for p in pers if not p["offen"] and not p["teil"]] or pers   # Basis für Durchschnitte
    for p in pers:
        st = stats[p["start"]]
        for k in summe:
            summe[k] += st[k]
        for c, v in st["kat"].items():
            kat[c] += v
            if p in voll:
                katv[c] += v
    n = len(voll)
    schnitt = {"ausgaben": sum(stats[p["start"]]["ausgaben"] for p in voll) / n,
               "sparen": sum(stats[p["start"]]["sparen"] for p in voll) / n,
               "einnahmen": sum(stats[p["start"]]["einnahmen"] for p in voll) / n}
    von, bis = pers[0]["start"], pers[-1]["end"]
    zeilen = [{"name": k, "summe": kat.get(k, 0.0), "schnitt": katv.get(k, 0.0) / n} for k in FOKUS]
    weitere = sorted([{"name": k, "summe": v, "schnitt": katv.get(k, 0.0) / n}
                      for k, v in kat.items() if k not in FOKUS and abs(v) > 0.004], key=lambda x: -x["summe"])
    donut = sorted([(k, v) for k, v in kat.items() if v > 0], key=lambda x: -x[1])
    # Gleiche wiederkehrende Zahlungen (z. B. Kreditrate) zu einer Zeile zusammenfassen, damit Einmalausgaben sichtbar bleiben
    gross = db().execute("""SELECT MAX(b.datum) datum, b.gegenpartei, b.zweck, b.kategorie, b.betrag, COUNT(*) n FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND b.datum BETWEEN ? AND ? AND b.betrag < 0 AND """ + kein() + """
        AND b.kategorie NOT IN ('Sparen','Umbuchung') GROUP BY b.gegenpartei, b.zweck, b.kategorie, b.betrag ORDER BY b.betrag LIMIT 8""", (von, bis)).fetchall()
    lang = z == "gesamt" and modus == "gehalt"        # mehrere Jahre: Datum mit Jahr beschriften
    labels = [lang_datum(p["start"]) if lang else p["kurz"] for p in pers]
    daten = {
        "donut": [{"label": tr(k), "wert": round(v, 2), "farbe": kat_farbe(k), "href": url_for("buchungen", kategorie=k, von=von, bis=bis)} for k, v in donut],
        "donut_einnahmen": round(summe["einnahmen"], 2),
        "verlauf": {"labels": labels,
                    "einnahmen": [round(stats[p["start"]]["einnahmen"], 2) for p in pers],
                    "ausgaben": [round(stats[p["start"]]["ausgaben"], 2) for p in pers],
                    "sparen": [round(stats[p["start"]]["sparen"], 2) for p in pers]},
        "fokus": {"labels": labels, "serien": [{"name": tr(k), "farbe": kat_farbe(k), "werte": [round(stats[p["start"]]["kat"].get(k, 0.0), 2) for p in pers]} for k in FOKUS]},
    }
    rest = summe["einnahmen"] - summe["ausgaben"] - summe["sparen"] - summe["umb"]
    sp = sparen_detail(von, bis)
    daten["sankey"] = sankey_daten(summe["einnahmen"], summe["gehalt"], kat, summe["sparen"], sp["je_topf"], rest, von, bis, summe["umb"])
    ktz, kges, kvor, kbis = konten_tabelle(von, bis)
    stand = giro_stand(von, bis)
    return render_template("analyse.html", leer=False, aktiv="analyse", modus=modus, zw=zeit_links("gesamt" if z == "gesamt" else "jahr", modus, jahre),
                           zeilen_k=ktz, gesamt=kges, vortag=kvor, bis_eff=kbis, sp=sp, stand=stand, abweichung=giro_abweichung(stand, rest, von, bis), hinweis_kein_gehalt=(wunsch == "gehalt" and modus != "gehalt"),
                           jahre=jahre, z=z, pers=pers, anzahl=len(pers), n=n, von=von, bis=bis, summe=summe, schnitt=schnitt,
                           zeilen=zeilen, weitere=weitere, gross=gross, daten=daten, lang_datum=lang_datum,
                           rest=rest,
                           sparquote=(summe["sparen"] / summe["einnahmen"] * 100) if summe["einnahmen"] > 0 else 0)


def konto_stand(k, datum):
    """(Stand am Ende des Tages `datum`, Datum des Stichtags falls vom gewünschten Tag abweichend) oder (None, None)."""
    if k["typ"] == "depot":   # Depot: nächster Stichtag aus den Depot-Exporten, keine Rückrechnung
        a = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=?", (k["id"],)).fetchall()
        if not a:
            return None, None
        b = min(a, key=lambda x: abs((date.fromisoformat(x["datum"]) - date.fromisoformat(datum)).days))
        return b["saldo"], (b["datum"] if b["datum"] != datum else None)
    return saldo_am(k["id"], datum), None


def konten_tabelle(von, bis):
    """Kontostände je Konto am Vortag von `von` und am Ende von `bis` (höchstens heute): (Zeilen, Gesamt oder None, Vortag, effektives Ende)."""
    heute = date.today().isoformat()
    bis_eff = min(bis, heute) if von <= heute else bis
    vortag = (date.fromisoformat(von) - date.resolution).isoformat()
    zeilen, s0, s1, vollstaendig = [], 0.0, 0.0, True
    for k in db().execute(f"SELECT * FROM konten k WHERE {kein()} ORDER BY id").fetchall():
        a, ha = konto_stand(k, vortag)
        e, he = konto_stand(k, bis_eff)
        if a is None or e is None:
            vollstaendig = False
        else:
            s0 += a
            s1 += e
        zeilen.append({"name": k["name"], "typ": k["typ"], "anfang": a, "ende": e, "ha": ha, "he": he,
                       "diff": (e - a) if a is not None and e is not None else None})
    return zeilen, ((s0, s1) if vollstaendig else None), vortag, bis_eff


def zeit_links(aktiv, modus="gehalt", jahre=None):
    """Umschalter Periode | Monat | Jahr | Gesamt der Auswertung."""
    j = jahre[0] if jahre else str(date.today().year)
    if jahre and str(date.today().year) in jahre:
        j = str(date.today().year)
    return {"aktiv": aktiv, "periode": url_for("analyse", ansicht="periode"), "monat": url_for("analyse"), "jahr": url_for("analyse", z=j, modus=modus),
            "gesamt": url_for("analyse", z="gesamt", modus=modus)}


@app.route("/monate")
def monate():
    return redirect(url_for("analyse", m=request.args.get("m")) if request.args.get("m") else url_for("analyse"))


def analyse_monat():
    """Monatsauswertung: Kontostände am Monatsanfang/-ende je Konto plus Kategorien, Sparen und Geldfluss des Kalendermonats."""
    rows = giro_buchungen()
    _, pers = perioden("monat", rows)
    if not pers:
        return render_template("monate.html", leer=True, aktiv="analyse", zw=zeit_links("monat"))
    stats = perioden_stats(rows, pers)
    heute_m = date.today().strftime("%Y-%m")
    standard = next((p for p in pers if p["start"][:7] == heute_m), pers[-1])
    cur = next((p for p in pers if p["start"][:7] == request.args.get("m")), standard)
    i = pers.index(cur)
    d = stats[cur["start"]]
    von = cur["start"]
    zeilen, gesamt, vortag, bis = konten_tabelle(von, cur["end"])
    rest = d["einnahmen"] - d["ausgaben"] - d["sparen"] - d["umb"]
    sp = sparen_detail(von, cur["end"])
    donut = sorted([(k, v) for k, v in d["kat"].items() if v > 0], key=lambda x: -x[1])
    daten = {"donut": [{"label": tr(k), "wert": round(v, 2), "farbe": kat_farbe(k), "href": url_for("buchungen", kategorie=k, von=von, bis=cur["end"])} for k, v in donut],
             "donut_einnahmen": round(d["einnahmen"], 2),
             "sankey": sankey_daten(d["einnahmen"], d["gehalt"], d["kat"], d["sparen"], sp["je_topf"], rest, von, cur["end"], d["umb"])}
    kats = sorted([(k, v) for k, v in d["kat"].items() if abs(v) > 0.004], key=lambda x: -x[1])
    anteil_basis = d["ausgaben"]
    return render_template("monate.html", leer=False, aktiv="analyse", zw=zeit_links("monat", jahre=sorted({p["start"][:4] for p in pers}, reverse=True)), cur=cur, monate=pers[::-1], d=d, rest=rest,
                           vor=pers[i - 1]["start"][:7] if i > 0 else None,
                           nach=pers[i + 1]["start"][:7] if i + 1 < len(pers) else None,
                           zeilen_k=zeilen, gesamt=gesamt, vortag=vortag, bis_eff=bis, von=von, bis=cur["end"],
                           sp=sp, lang_datum=lang_datum, daten=daten, kats=kats, anteil_basis=anteil_basis,
                           sparquote=(d["sparen"] / d["einnahmen"] * 100) if d["einnahmen"] > 0 else 0)


def topf_optionen():
    return db().execute(f"SELECT t.id, t.name FROM toepfe t JOIN konten k ON k.id=t.konto_id WHERE {kin()} ORDER BY t.name").fetchall()


@app.route("/suche")
def suche():
    """Schnellsuche (⌘K): passende Kategorien und die neuesten passenden Buchungen als JSON. Seiten sucht der Browser selbst."""
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify({"kategorien": [], "buchungen": []})
    ql = q.lower()
    kats = [{"name": tr(k), "farbe": kat_farbe(k), "href": url_for("buchungen", kategorie=k)}
            for k in ALLE_KATEGORIEN if ql in k.lower() or ql in tr(k).lower()][:5]
    rows = db().execute("""SELECT b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE """ + kin() + """ AND k.haus=0 AND k.typ!='darlehen' AND (lower(b.gegenpartei) LIKE ? OR lower(b.zweck) LIKE ?)
        ORDER BY b.datum DESC, b.id DESC LIMIT 8""", [f"%{ql}%"] * 2).fetchall()
    buch = [{"datum": lang_datum(r["datum"]), "name": r["gegenpartei"] or r["zweck"] or "–", "zweck": r["zweck"] if r["gegenpartei"] else "",
             "betrag": eur(r["betrag"]), "neg": r["betrag"] < 0, "kat": tr(r["kategorie"]), "farbe": kat_farbe(r["kategorie"]),
             "href": url_for("buchungen", q=r["gegenpartei"] or r["zweck"] or "", von=r["datum"], bis=r["datum"])} for r in rows]
    return jsonify({"kategorien": kats, "buchungen": buch, "alle": url_for("buchungen", q=q)})


@app.route("/buchungen")
def buchungen():
    monat = request.args.get("monat", "")
    kat = request.args.get("kategorie", "")
    konto = request.args.get("konto", "")
    typ = request.args.get("typ", "")
    typ = typ if typ in ("giro", "tagesgeld", "depot", "darlehen", "bargeld") else ""
    topf = request.args.get("topf", "")
    von, bis = request.args.get("von", ""), request.args.get("bis", "")
    q = request.args.get("q", "").strip()
    # Haus-Konten (Baukonto, Darlehen) stehen nur auf der Haus-Seite, nicht in der normalen Buchungsliste
    zeige_haus = request.args.get("haus") == "1" and haus_zugriff()
    hausfilter = "" if zeige_haus else " AND k.haus=0 AND k.typ!='darlehen'"
    sql = """SELECT b.*, k.name konto, k.typ konto_typ, t.name topf_name, (""" + TOPF_KONTO_SQL + """) konto_topf FROM buchungen b
        JOIN konten k ON k.id=b.konto_id LEFT JOIN toepfe t ON t.id=b.topf_id WHERE """ + kin() + hausfilter
    par = []
    if monat:
        sql += " AND substr(b.datum,1,7)=?"
        par.append(monat)
    if von and bis:
        sql += " AND b.datum BETWEEN ? AND ?"
        par += [von, bis]
    if kat:
        sql += " AND b.kategorie=?"
        par.append(kat)
    if konto.isdigit():
        sql += " AND b.konto_id=?"
        par.append(int(konto))
    if typ in ("giro", "tagesgeld", "depot", "darlehen", "bargeld"):
        sql += " AND k.typ=?"
        par.append(typ)
    if topf == "ohne":
        sql += " AND b.topf_id IS NULL"
    elif topf.isdigit():
        sql += " AND b.topf_id=?"
        par.append(int(topf))
    if q:
        sql += " AND (lower(b.gegenpartei) LIKE ? OR lower(b.zweck) LIKE ?)"
        par += [f"%{q.lower()}%"] * 2
    sql += " ORDER BY b.datum DESC, b.id DESC LIMIT 500"
    rows = db().execute(sql, par).fetchall()
    # Buchungen an ein eigenes Konto: Kategorie kommt aus der Kontoeinstellung (Import → Konten), nicht aus Regeln
    ziele = iban_ziele()
    knamen = {r["id"]: r["name"] for r in db().execute("SELECT id, name FROM konten")}
    rows = [dict(r, via=(f"{konto_name(knamen.get(ziele[iban_norm(r['iban'])][0], '?'))}: {tr(MODUS_KAT[ziele[iban_norm(r['iban'])][1]])}"
                         if not r["manuell"] and r["iban"] and iban_norm(r["iban"]) in ziele and ziele[iban_norm(r["iban"])][0] != r["konto_id"] else None))
            for r in rows]
    alle_monate = [r["m"] for r in db().execute(
        "SELECT DISTINCT substr(datum,1,7) m FROM buchungen b JOIN konten k ON k.id=b.konto_id WHERE " + kin() + hausfilter + " ORDER BY m DESC")]
    konten = db().execute(f"SELECT id, name FROM konten k WHERE {kin()}{hausfilter} ORDER BY id").fetchall()
    return render_template("buchungen.html", rows=rows, aktiv="buch", kategorien=ALLE_KATEGORIEN,
                           monate=alle_monate, monat=monat, kat=kat, q=q, monat_label=monat_label,
                           konten=konten, konto=konto, typ=typ, topf=topf, toepfe=[], zeige_haus=zeige_haus,
                           heute=date.today().isoformat(), gestern=(date.today() - timedelta(days=1)).isoformat(),
                           von=von, bis=bis, lang_datum=lang_datum)


@app.route("/kategorie", methods=["POST"])
def kategorie_setzen():
    bid = int(request.form["id"])
    neu = request.form["kategorie"]
    if neu not in ALLE_KATEGORIEN:
        return "ungültig", 400
    ids = ",".join(map(str, kids())) or "-1"
    if not db().execute(f"UPDATE buchungen SET kategorie=?, manuell=1 WHERE id=? AND konto_id IN ({ids})", (neu, bid)).rowcount:
        abort(404)
    db().commit()
    gespeichert = db().execute("SELECT kategorie, manuell FROM buchungen WHERE id=?", (bid,)).fetchone()
    print(f"[kategorie] Buchung {bid}: gewünscht={neu!r} gespeichert={gespeichert['kategorie']!r} manuell={gespeichert['manuell']}", flush=True)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, kategorie=gespeichert["kategorie"], manuell=gespeichert["manuell"])
    return redirect(request.referrer or url_for("buchungen"))


def buchung_teilen_ausfuehren(b, teile):
    """Setzt die Aufteilung um: erster Teil bleibt die Ursprungsbuchung, weitere Teile werden eigene Zeilen."""
    vz = 1 if b["betrag"] > 0 else -1
    db().execute("UPDATE buchungen SET betrag=?, kategorie=?, manuell=1, betrag_orig=?, topf_id=NULL WHERE id=?",
                 (vz * teile[0][0], teile[0][1], b["betrag"], b["id"]))
    for n, (bt, k) in enumerate(teile[1:], 2):
        h = hashlib.sha256(f"{b['hash']}|teil{n}".encode()).hexdigest()
        db().execute("""INSERT INTO buchungen(konto_id, datum, gegenpartei, zweck, betrag, hash, kategorie, manuell, iban, import_id,
            steuer, steuer_notiz, steuer_status, teil_von) VALUES (?,?,?,?,?,?,?,1,?,?,?,?,?,?)""",
                     (b["konto_id"], b["datum"], b["gegenpartei"], b["zweck"], vz * bt, h, k, b["iban"], b["import_id"],
                      b["steuer"], b["steuer_notiz"], b["steuer_status"], b["id"]))


@app.route("/buchung/<int:bid>/teilen", methods=["POST"])
def buchung_teilen(bid):
    """Teilt eine Buchung in mehrere Teile mit eigener Kategorie. Die Summe bleibt gleich (Kontostand, Lücken-Prüfung);
    die Ursprungsbuchung behält Datum und Fingerabdruck (ein erneuter Import legt sie nicht noch einmal an)."""
    b = db().execute(f"SELECT * FROM buchungen b WHERE id=? AND {kin('b.konto_id')}", (bid,)).fetchone()
    if not b:
        abort(404)
    if b["teil_von"] or b["betrag_orig"] is not None:
        flash(tr("Diese Buchung ist schon aufgeteilt – erst die Aufteilung aufheben."))
        return redirect(request.referrer or url_for("buchungen"))
    betraege = [zahl(x) for x in request.form.getlist("betrag")]
    kats = request.form.getlist("kategorie")
    teile = [(round(bt, 2), k) for bt, k in zip(betraege, kats) if bt]
    gesamt = round(abs(b["betrag"]), 2)
    if len(teile) < 2 or any(bt <= 0 or k not in ALLE_KATEGORIEN for bt, k in teile):
        flash(tr("Bitte mindestens zwei Teile mit Betrag und Kategorie angeben."))
    elif abs(sum(bt for bt, _ in teile) - gesamt) > 0.005:
        flash(tr("Die Teile ergeben {a}, die Buchung hat aber {b}.", a=eur(sum(bt for bt, _ in teile)), b=eur(gesamt)))
    else:
        buchung_teilen_ausfuehren(b, teile)
        db().commit()
        flash(tr("Buchung vom {d} in {n} Teile aufgeteilt.", d=lang_datum(b["datum"]), n=len(teile)))
    return redirect(request.referrer or url_for("buchungen"))


@app.route("/buchungen/mehrfach", methods=["POST"])
def buchungen_mehrfach():
    """Sammelaktionen für markierte Buchungen: Kategorie, Steuer-Art oder gleiche Aufteilung (letzter Teil = Rest)."""
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    aktion = request.form.get("aktion", "")
    if not ids:
        flash(tr("Keine Buchungen ausgewählt."))
        return redirect(request.referrer or url_for("buchungen"))
    zeilen = db().execute(f"SELECT * FROM buchungen b WHERE b.id IN ({','.join('?' * len(ids))}) AND {kin('b.konto_id')}", ids).fetchall()
    if aktion == "kategorie":
        kat = request.form.get("kategorie", "")
        if kat not in ALLE_KATEGORIEN:
            abort(400)
        for b in zeilen:
            db().execute("UPDATE buchungen SET kategorie=?, manuell=1 WHERE id=?", (kat, b["id"]))
        flash(tr("{n} Buchung(en) auf „{k}“ gesetzt.", n=len(zeilen), k=tr(kat)))
    elif aktion == "teilen":
        roh = request.form.getlist("betrag")
        kats = request.form.getlist("kategorie")
        if len(kats) < 2 or len(roh) != len(kats) or any(k not in ALLE_KATEGORIEN for k in kats):
            flash(tr("Bitte mindestens zwei Teile mit Kategorie angeben."))
            return redirect(request.referrer or url_for("buchungen"))
        fest = [zahl(x) for x in roh[:-1]]
        if any(not x or x <= 0 for x in fest):
            flash(tr("Alle Teile außer dem letzten brauchen einen Betrag (der letzte bekommt den Rest)."))
            return redirect(request.referrer or url_for("buchungen"))
        ok, uebersprungen = 0, 0
        for b in zeilen:
            gesamt = round(abs(b["betrag"]), 2)
            rest = round(gesamt - sum(fest), 2)
            if b["teil_von"] or b["betrag_orig"] is not None or rest <= 0:
                uebersprungen += 1
                continue
            buchung_teilen_ausfuehren(b, [(x, k) for x, k in zip(fest, kats)] + [(rest, kats[-1])])
            ok += 1
        flash(tr("{n} Buchung(en) aufgeteilt.", n=ok) + (" " + tr("{n} übersprungen (schon aufgeteilt oder Betrag zu klein).", n=uebersprungen) if uebersprungen else ""))
    else:
        abort(400)
    db().commit()
    return redirect(request.referrer or url_for("buchungen"))


@app.route("/buchung/<int:bid>/teilen_aufheben", methods=["POST"])
def buchung_teilen_aufheben(bid):
    b = db().execute(f"SELECT * FROM buchungen b WHERE id=? AND {kin('b.konto_id')}", (bid,)).fetchone()
    if not b:
        abort(404)
    pid = b["teil_von"] or b["id"]
    p = db().execute("SELECT * FROM buchungen WHERE id=? AND betrag_orig IS NOT NULL", (pid,)).fetchone()
    if p:
        db().execute("DELETE FROM buchungen WHERE teil_von=?", (pid,))
        db().execute("UPDATE buchungen SET betrag=betrag_orig, betrag_orig=NULL, manuell=0 WHERE id=?", (pid,))
        db().commit()
        neu_zuordnen()
        flash(tr("Aufteilung aufgehoben."))
    return redirect(request.referrer or url_for("buchungen"))


def regel_treffer(stich, feld):
    wo, par = regel_sql(stich, feld)
    return db().execute(f"""SELECT COUNT(*) c, SUM(CASE WHEN manuell=1 AND teil_von IS NULL AND betrag_orig IS NULL THEN 1 ELSE 0 END) m
        FROM buchungen b WHERE {wo} AND {kin('b.konto_id')}""", par).fetchone()


def manuelle_freigeben(stich, feld):
    """Gibt von Hand gesetzte Kategorien/Töpfe der zur Regel passenden Buchungen frei (aufgeteilte Buchungen bleiben unberührt),
    damit die Regel sie beim anschließenden Neu-Zuordnen überschreibt. Buchungen an ein eigenes Konto (IBAN) bleiben außen vor:
    dort entscheidet die Kontoeinstellung, die Regel könnte nichts ändern – die Handeinstellung ginge nur verloren."""
    wo, par = regel_sql(stich, feld)
    ids = ",".join(map(str, kids())) or "-1"
    ziele = iban_ziele()
    for b in db().execute(f"""SELECT id, iban, konto_id FROM buchungen WHERE {wo} AND manuell=1 AND teil_von IS NULL
            AND betrag_orig IS NULL AND konto_id IN ({ids})""", par).fetchall():
        z = ziele.get(iban_norm(b["iban"])) if b["iban"] else None
        if z and z[0] != b["konto_id"]:
            continue
        db().execute("UPDATE buchungen SET manuell=0, topf_manuell=0 WHERE id=?", (b["id"],))


@app.route("/regel/vorschau")
def regel_vorschau():
    feld, st = regel_stichwort(request.args.get("feld", "alle"), request.args.get("stichwort", ""), request.args.get("stichwort2", ""), request.args.get("genau1") == "1", request.args.get("genau2") == "1")
    if not st:
        return jsonify(treffer=0, manuell=0)
    r = regel_treffer(st, feld)
    wo, par = regel_sql(st, feld)
    ziele = iban_ziele()
    # Buchungen an ein eigenes Konto (IBAN hinterlegt) richten sich nach der Einstellung dieses Kontos, nicht nach Regeln
    per_iban = sum(1 for b in db().execute(f"SELECT iban, konto_id FROM buchungen b WHERE {wo} AND iban IS NOT NULL AND {kin('b.konto_id')}", par)
                   if ziele.get(iban_norm(b["iban"])) and ziele[iban_norm(b["iban"])][0] != b["konto_id"])
    return jsonify(treffer=r["c"], manuell=r["m"] or 0, per_iban=per_iban)


@app.route("/regel/neu", methods=["POST"])
def regel_neu():
    feld, st = regel_stichwort(request.form.get("feld", "alle"), request.form.get("stichwort", ""), request.form.get("stichwort2", ""), request.form.get("genau1") == "1", request.form.get("genau2") == "1")
    kat = request.form["kategorie"]
    if not st or kat not in ALLE_KATEGORIEN:
        return jsonify(ok=False), 400
    topf = request.form.get("topf", "")
    topf = int(topf) if topf.isdigit() and kat == "Sparen" and int(topf) in [t["id"] for t in topf_optionen()] else None
    db().execute("INSERT OR REPLACE INTO regeln(stichwort, kategorie, feld, topf_id) VALUES (?,?,?,?)", (st, kat, feld, topf))
    if request.form.get("ueberschreiben"):
        manuelle_freigeben(st, feld)
    db().commit()
    return jsonify(ok=True, angepasst=neu_zuordnen())


def monatsende(m):
    y, mm = map(int, m.split("-"))
    return f"{m}-{calendar.monthrange(y, mm)[1]:02d}"


def rekonstruiere(anker, txs, taeglich_ab=None):
    """Monatsendstände aus Kontostand-Ankern + Buchungen (vorwärts und rückwärts gerechnet).
    Mit `taeglich_ab` (ISO-Datum) zusätzlich ein Stand pro Tag ab diesem Datum."""
    if not anker or not txs:
        return list(anker)
    txs = sorted(txs)
    punkte = {a["datum"]: a["saldo"] for a in anker}
    m, letzter = txs[0][0][:7], max(a["datum"] for a in anker)
    while m <= letzter[:7]:
        d = min(monatsende(m), letzter)
        a = min(anker, key=lambda a: abs((date.fromisoformat(a["datum"]) - date.fromisoformat(d)).days))
        if a["datum"] >= d:
            sal = a["saldo"] - sum(b for t, b in txs if d < t <= a["datum"])
        else:
            sal = a["saldo"] + sum(b for t, b in txs if a["datum"] < t <= d)
        punkte.setdefault(d, round(sal, 2))
        y, mm = map(int, m.split("-"))
        m = f"{y + (mm == 12):04d}-{1 if mm == 12 else mm + 1:02d}"
    if taeglich_ab:   # zusätzlich Tagesstände (für Zeiträume wie „1 Woche“), über Präfixsummen statt Einzelsummen
        tage = [t for t, _ in txs]
        praefix = [0.0]
        for _, b in txs:
            praefix.append(praefix[-1] + b)
        S = lambda d: praefix[bisect.bisect_right(tage, d)]
        ad = sorted(a["datum"] for a in anker)
        av = {a["datum"]: a["saldo"] for a in anker}
        tag = max(date.fromisoformat(taeglich_ab), date.fromisoformat(min([txs[0][0]] + [a["datum"] for a in anker])))
        ende = date.fromisoformat(letzter)
        while tag <= ende:
            d = tag.isoformat()
            i = bisect.bisect_left(ad, d)
            nah = min(ad[max(0, i - 1):i + 1], key=lambda x: abs((date.fromisoformat(x) - tag).days))
            punkte.setdefault(d, round(av[nah] + S(d) - S(nah), 2))
            tag += timedelta(days=1)
    return [{"datum": d, "saldo": v} for d, v in sorted(punkte.items())]


def gesamt_verlauf(reihen, taeglich_ab=None):
    """Summe über alle Konten auf Monatsendbasis (Werte werden fortgeschrieben).
    Ab `taeglich_ab` kommt jeder Tag dazu, an dem irgendein Konto einen Stand hat."""
    reihen = [r for r in reihen if r]
    if not reihen:
        return []
    start = max(r[0]["datum"] for r in reihen)          # ab hier haben alle Konten Werte
    ende = max(r[-1]["datum"] for r in reihen)
    daten, m = set(), start[:7]
    while m <= ende[:7]:
        d = min(monatsende(m), ende)
        if d >= start:
            daten.add(d)
        y, mm = map(int, m.split("-"))
        m = f"{y + (mm == 12):04d}-{1 if mm == 12 else mm + 1:02d}"
    daten.add(ende)
    if taeglich_ab:
        daten |= {p["datum"] for r in reihen for p in r if p["datum"] >= max(start, taeglich_ab)}
    idx = [[p["datum"] for p in r] for r in reihen]
    out = []
    for d in sorted(daten):
        tot = 0.0
        for r, ds in zip(reihen, idx):
            i = bisect.bisect_right(ds, d)
            tot += r[i - 1]["saldo"] if i else 0
        out.append({"datum": d, "saldo": round(tot, 2)})
    return out


# Fixkosten & Abos -------------------------------------------------------------
RHYTHMEN = [(1, "monatlich", 25, 36), (3, "vierteljährlich", 80, 102), (6, "halbjährlich", 170, 196), (12, "jährlich", 350, 381)]


def monate_addieren(d, n):
    y, m = d.year, d.month - 1 + n
    y, m = y + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def rhythmus_von(daten):
    """Passender Rhythmus (Monate, Name), wenn die Abstände der Buchungsdaten überwiegend dazu passen."""
    n = len(daten)
    if n < 2:
        return None
    luecken_ = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(daten, daten[1:])]
    for mon, name, lo, hi in RHYTHMEN:
        if n < (2 if mon == 12 else 3):
            continue
        passend = sum(1 for x in luecken_ if lo <= x <= hi)
        if passend / len(luecken_) >= 0.6:
            return mon, name
    return None


def zweck_kern(zweck):
    """Verwendungszweck ohne Zahlen/Daten/Sonderzeichen, klein geschrieben (für Regel-Vorschläge)."""
    t = re.sub(r"\d{1,2}\.\d{1,2}\.(\d{2,4})?", " ", (zweck or "").lower())
    t = re.sub(r"[\d\W_]+", " ", t).strip()
    return t[:40].strip()


def dauerauftraege_erkennen():
    """Regelmäßige Zahlungen mit gleichem Betrag an dieselbe Gegenpartei (≥ 3 Mal), für die noch keine Regel passt."""
    rows = db().execute(f"""SELECT b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND b.kategorie!='Umbuchung' AND {kein()} ORDER BY b.datum""").fetchall()
    if not rows:
        return []
    ref = date.fromisoformat(max(r["datum"] for r in rows))
    gruppen = defaultdict(list)
    for r in rows:
        gp = re.sub(r"\s+", " ", (r["gegenpartei"] or "").strip().lower())
        if gp:
            gruppen[(gp, round(r["betrag"], 2))].append(r)
    regeln = lade_regeln()
    out = []
    for (gp, betrag), liste in gruppen.items():
        if len(liste) < 3:
            continue
        daten = sorted({r["datum"] for r in liste})
        rh = rhythmus_von(daten)
        if not rh:
            continue
        mon, rname = rh
        if (ref - date.fromisoformat(daten[-1])).days > {1: 70, 3: 140, 6: 230, 12: 400}[mon]:
            continue    # läuft nicht mehr
        neueste = max(liste, key=lambda r: r["datum"])
        if any(regel_passt(st, fd, gp, (neueste["zweck"] or "").lower()) for st, _k, fd, _t, _s in regeln):
            continue
        kerne = {zweck_kern(r["zweck"]) for r in liste}
        kern = kerne.pop() if len(kerne) == 1 else ""
        out.append({"name": (neueste["gegenpartei"] or "")[:60], "zweck": (neueste["zweck"] or "")[:70], "betrag": betrag,
                    "rhythmus": rname, "anzahl": len(daten), "kat": Counter(r["kategorie"] for r in liste).most_common(1)[0][0],
                    "letzte": daten[-1], "st": gp[:40], "st2": kern})
    out.sort(key=lambda x: (x["betrag"] > 0, -abs(x["betrag"])))
    return out


def fixkosten_erkennen():
    rows = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND b.betrag < 0 AND b.kategorie NOT IN ('Sparen','Umbuchung')
        AND {kein()} ORDER BY b.datum""").fetchall()
    if not rows:
        return [], None
    out, ref = wiederkehrende_zahlungen(rows)
    aus = {r["schluessel"] for r in db().execute("SELECT schluessel FROM fix_ausblenden")}
    out = [e for e in out if e["key"] not in aus]
    out.sort(key=lambda x: -x["pro_monat"])
    return out, ref


def wiederkehrende_zahlungen(rows):
    """Regelmäßige Zahlungen (gleiche Gegenpartei in festem Rhythmus) aus Buchungen gleichen Vorzeichens.
    Beträge sind positiv; jede Gruppe kennt ihre Buchungs-IDs."""
    ref = date.fromisoformat(max(r["datum"] for r in rows))
    gruppen = defaultdict(list)
    for r in rows:
        gp = re.sub(r"\s+", " ", (r["gegenpartei"] or "").strip().lower()) or re.sub(r"\s+", " ", (r["zweck"] or "").strip().lower())[:30]
        gruppen[gp].append(r)

    def auswerten(name, liste):
        tage = defaultdict(float)
        for r in liste:
            tage[r["datum"]] += abs(r["betrag"])
        daten = sorted(tage)
        rh = rhythmus_von(daten)
        if not rh:
            return None
        mon, rname = rh
        betraege = [tage[d] for d in daten]
        letzte6 = betraege[-6:]
        mittel = statistics.median(letzte6)     # Median: Urlaubs-/Weihnachtsgeld oder eine Nachzahlung heben den Wert nicht an
        schwankend = mittel > 0 and (max(letzte6) - min(letzte6)) / mittel > 0.10
        vorige = betraege[-6:-1]
        if schwankend and len(vorige) >= 2 and max(vorige) - min(vorige) <= 0.005 * max(vorige):
            schwankend = False      # vorher immer gleich, nur der letzte Betrag anders: Preisänderung, keine Schwankung
        letzter = date.fromisoformat(daten[-1])
        naechste = monate_addieren(letzter, mon)
        aktiv = (ref - letzter).days <= {1: 50, 3: 120, 6: 215, 12: 400}[mon]
        vorher = betraege[-2] if len(betraege) > 1 else None
        kat = Counter(r["kategorie"] for r in liste).most_common(1)[0][0]
        anzeige = max(liste, key=lambda r: r["datum"])
        return {"key": name, "name": (anzeige["gegenpartei"] or anzeige["zweck"] or name)[:60], "zweck": (anzeige["zweck"] or "")[:70],
                "kat": kat, "rhythmus": rname, "monate": mon, "betrag": betraege[-1], "mittel": mittel, "schwankend": schwankend,
                "pro_monat": (mittel if schwankend else betraege[-1]) / mon, "letzte": daten[-1], "naechste": naechste.isoformat(),
                "anzahl": len(daten), "aktiv": aktiv, "vorher": vorher if (vorher and not schwankend and abs(betraege[-1] - vorher) > 0.005 * vorher) else None,
                "suche": (anzeige["gegenpartei"] or anzeige["zweck"] or name)[:40], "ids": [r["id"] for r in liste]}

    out = []
    for name, liste in gruppen.items():
        if len(liste) < 2:
            continue
        e = auswerten(name, liste)
        if e:
            out.append(e)
            continue
        # z. B. mehrere Abos über denselben Zahlungsdienstleister: nach Verwendungszweck weiter aufteilen
        sub = defaultdict(list)
        for r in liste:
            sub[re.sub(r"[\d\W_]+", " ", (r["zweck"] or "").lower()).strip()[:40]].append(r)
        gefunden = False
        if len(sub) > 1:
            for sn, sl in sub.items():
                if sn and len(sl) >= 2:
                    e = auswerten(sn, sl)
                    if e:
                        out.append(e)
                        gefunden = True
        if not gefunden:
            # z. B. Sparrate und unregelmäßige Überweisungen an dasselbe Konto, Abo neben Einzelkäufen: nach gleichem Betrag
            je_betrag = defaultdict(list)
            for r in liste:
                je_betrag[round(abs(r["betrag"]), 2)].append(r)
            if len(je_betrag) > 1:
                for b, bl in je_betrag.items():
                    if len(bl) >= 3:
                        e = auswerten(f"{name}|{b:.2f}", bl)
                        if e:
                            out.append(e)
    return out, ref


@app.route("/fixkosten")
def fixkosten():
    liste, ref = fixkosten_erkennen()
    aktiv = [f for f in liste if f["aktiv"]]
    beendet = [f for f in liste if not f["aktiv"]]
    je_kat = defaultdict(float)
    for f in aktiv:
        je_kat[f["kat"]] += f["pro_monat"]
    heute = date.today().isoformat()
    bald = sorted([f for f in aktiv if f["naechste"] <= (date.today() + timedelta(days=30)).isoformat()], key=lambda x: x["naechste"])
    ausgeblendet = db().execute("SELECT * FROM fix_ausblenden ORDER BY name").fetchall()
    return render_template("fixkosten.html", aktiv_=aktiv, beendet=beendet, aktiv="fix", lang_datum=lang_datum, ausgeblendet=ausgeblendet,
                           summe_monat=sum(f["pro_monat"] for f in aktiv), je_kat=sorted(je_kat.items(), key=lambda x: -x[1]),
                           bald=bald, ref=ref, heute=heute)


@app.route("/fixkosten/ausblenden", methods=["POST"])
def fix_ausblenden():
    key, name = request.form.get("key", "").strip(), request.form.get("name", "").strip()[:60]
    if request.form.get("wieder"):
        db().execute("DELETE FROM fix_ausblenden WHERE schluessel=?", (key,))
        flash(tr("Wieder als Fixkosten zugelassen."))
    elif key:
        db().execute("INSERT OR REPLACE INTO fix_ausblenden(schluessel, name) VALUES (?,?)", (key, name or key))
        flash(tr("„{n}“ zählt nicht mehr als Fixkosten.", n=name or key))
    db().commit()
    return redirect(url_for("fixkosten"))


# Vorschau: voraussichtlicher Kontostand der Girokonten ------------------------------
# Start = Kontostand am letzten Buchungstag. Regelmäßige Zahlungen (Gehalt, Miete, Daueraufträge, auch aufs Tagesgeld)
# kommen zu ihrem erwarteten Termin; alles Übrige wird als gleichmäßige tägliche Veränderung angenommen:
# Saldo aller übrigen Buchungen des Girokontos (Abgänge UND Eingänge, also auch Geld vom Tagesgeld zurück, Ausgleich,
# Erstattungen) ohne einmalige große Beträge, Median der letzten bis zu sechs 30-Tage-Zeiträume.
VORSCHAU_TAGE = 60
VORSCHAU_MAX_ALT = 90     # liegt der letzte Import länger zurück, wird nicht bis heute hochgerechnet (zu unsicher)
VORSCHAU_BLOECKE = 6      # bis zu sechs 30-Tage-Zeiträume (soweit Daten da sind), davon der Median
VORSCHAU_EINMALIG = 1000  # unregelmäßige Einzelbuchungen ab diesem Betrag gelten als Einmal-Ereignis


def prognose(tage=VORSCHAU_TAGE, heute=None):
    """Vom letzten bekannten Kontostand aus bis heute weitergerechnet (Termine seit dem Import gelten als gebucht),
    dann `tage` Tage ab heute."""
    konten = [r[0] for r in db().execute(f"SELECT id FROM konten k WHERE typ='giro' AND {kein()}")]
    if not konten:
        return None
    rows = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND {kein()} ORDER BY b.datum""").fetchall()
    if not rows:
        return None
    ref = date.fromisoformat(rows[-1]["datum"])
    staende = [saldo_am(k, ref.isoformat()) for k in konten]
    if any(s is None for s in staende):
        return None
    start = sum(staende)
    heute = max(heute or date.today(), ref)
    zu_alt = (heute - ref).days > VORSCHAU_MAX_ALT
    if zu_alt:
        heute = ref
    versatz = (heute - ref).days
    ausgeblendet = {r["schluessel"] for r in db().execute("SELECT schluessel FROM fix_ausblenden")}
    regelmaessig, ids = [], set()
    for vz, teil in ((-1, [r for r in rows if r["betrag"] < 0]), (1, [r for r in rows if r["betrag"] > 0])):
        if not teil:
            continue
        for e in wiederkehrende_zahlungen(teil)[0]:
            if not e["aktiv"] or (vz < 0 and e["key"] in ausgeblendet):
                continue
            regelmaessig.append((vz, e))
            ids.update(e["ids"])
    # Termine im Vorschau-Zeitraum
    ende = heute + timedelta(days=tage)
    termine = []
    for vz, e in regelmaessig:
        betrag = vz * (e["mittel"] if e["schwankend"] else e["betrag"])
        basis = date.fromisoformat(e["naechste"])
        i = 0
        while True:
            d = monate_addieren(basis, i * e["monate"])
            i += 1
            if d > ende:
                break
            if d <= ref:
                if (ref - d).days > 7:
                    continue          # deutlich überfällig: dieser Termin ist wohl ausgefallen
                d = ref + timedelta(days=1)   # knapp überfällig: kommt vermutlich gleich
            termine.append({"datum": d.isoformat(), "betrag": betrag, "name": e["name"], "kat": e["kat"]})
    termine.sort(key=lambda t: (t["datum"], t["betrag"]))
    # Übrige Buchungen pro Tag: Abgänge minus Eingänge, die zu keiner regelmäßigen Zahlung gehören.
    # Einzelne große Beträge (Autokauf, Geld dafür vom Tagesgeld …) sind Einmal-Ereignisse und werden ausgeklammert.
    # Große Beträge, die bei derselben Gegenpartei in mindestens 3 verschiedenen Monaten vorkommen (z. B. Überweisung vom
    # Partner mit wechselndem Datum/Betrag), sind nicht einmalig, auch wenn sie keinen festen Rhythmus haben.
    gross_monate = defaultdict(set)
    for r in rows:
        if r["id"] not in ids and abs(r["betrag"]) >= VORSCHAU_EINMALIG:
            gross_monate[(gp_norm(r["gegenpartei"]), r["betrag"] > 0)].add(r["datum"][:7])

    def ist_einmalig(r):
        return r["id"] not in ids and abs(r["betrag"]) >= VORSCHAU_EINMALIG and len(gross_monate[(gp_norm(r["gegenpartei"]), r["betrag"] > 0)]) < 3
    def zeitraum(von, bis_ohne):
        """Übrige Buchungen von `von` bis vor `bis_ohne`: Abgänge, Eingänge, Saldo, ausgeklammerte Einmal-Beträge."""
        teil = [r for r in rows if r["id"] not in ids and von <= r["datum"] < bis_ohne]
        einmalig = [r for r in teil if ist_einmalig(r)]
        normal = [r for r in teil if not ist_einmalig(r)]
        aus, ein = sum(-r["betrag"] for r in normal if r["betrag"] < 0), sum(r["betrag"] for r in normal if r["betrag"] > 0)
        return {"von": von, "bis": (date.fromisoformat(bis_ohne) - timedelta(days=1)).isoformat(),
                "tage": (date.fromisoformat(bis_ohne) - date.fromisoformat(von)).days, "aus": aus, "ein": ein, "netto": aus - ein,
                "mitte": False, "einmalig": [{"datum": r["datum"], "name": (r["gegenpartei"] or r["zweck"] or "?")[:40], "betrag": r["betrag"]}
                                             for r in sorted(einmalig, key=lambda r: r["datum"])]}

    # Alles Übrige: Durchschnitt über ganze Zyklen des größten regelmäßigen Eingangs (Gehalt bis Tag vor dem nächsten
    # Gehalt, bis zu 6 Zyklen). So liegt in jedem Zeitraum genau ein Monat, unabhängig vom Gehaltstermin.
    # Ohne erkennbaren Gehaltsrhythmus: Median der letzten 30-Tage-Zeiträume ab dem Import.
    haupt = max((e for v, e in regelmaessig if v > 0 and e["monate"] == 1), key=lambda e: e["betrag"], default=None)
    termine_h = sorted({r["datum"] for r in rows if r["id"] in set(haupt["ids"])})[-(VORSCHAU_BLOECKE + 1):] if haupt else []
    if len(termine_h) >= 3:
        rechenart = "zyklen"
        bloecke = [zeitraum(x, y) for x, y in zip(termine_h, termine_h[1:])]
        uebrig_monat = statistics.mean(b["netto"] for b in bloecke)
        pro_tag = sum(b["netto"] for b in bloecke) / sum(b["tage"] for b in bloecke)
    else:
        rechenart = "bloecke"
        bloecke = []
        for k in range(VORSCHAU_BLOECKE):
            bis_, von_ = ref - timedelta(days=30 * k), ref - timedelta(days=30 * (k + 1))
            if von_ < date.fromisoformat(rows[0]["datum"]) - timedelta(days=1):
                break
            bloecke.append(zeitraum((von_ + timedelta(days=1)).isoformat(), (bis_ + timedelta(days=1)).isoformat()))
        pro_tag = statistics.median([b["netto"] for b in bloecke]) / 30 if bloecke else 0.0
        uebrig_monat = pro_tag * 30
        werte = sorted(b["netto"] for b in bloecke)
        mittlere = set(werte[(len(werte) - 1) // 2: len(werte) // 2 + 1])    # einer, bei gerader Anzahl die zwei mittleren
        for b in bloecke:
            b["mitte"] = b["netto"] in mittlere
    # Monatsbilanz: womit die Vorschau pro Monat rechnet, verglichen mit dem echten Verlauf über dieselben Zyklen
    def posten(vz):
        return sorted(({"name": e["name"], "kat": e["kat"], "rhythmus": e["rhythmus"],
                        "monat": (e["mittel"] if e["schwankend"] else e["betrag"]) / e["monate"]} for v, e in regelmaessig if v == vz),
                      key=lambda x: -x["monat"])
    ein_posten, aus_posten = posten(1), posten(-1)
    tats = None
    if rechenart == "zyklen":
        im = [r for r in rows if termine_h[0] <= r["datum"] < termine_h[-1]]
        zyklen = len(termine_h) - 1
        einmal = sum(r["betrag"] for r in im if ist_einmalig(r))
        roh = sum(r["betrag"] for r in im)
        tats = {"monate": zyklen, "von": termine_h[0], "bis": termine_h[-1], "roh": roh / zyklen, "ohne": (roh - einmal) / zyklen, "einmal": einmal,
                "ein": sum(r["betrag"] for r in im if r["id"] in ids and r["betrag"] > 0) / zyklen,
                "aus": sum(-r["betrag"] for r in im if r["id"] in ids and r["betrag"] < 0) / zyklen}
    bilanz = {"ein": ein_posten, "aus": aus_posten, "summe_ein": sum(p["monat"] for p in ein_posten),
              "summe_aus": sum(p["monat"] for p in aus_posten), "uebrig": uebrig_monat, "tats": tats, "rechenart": rechenart}
    bilanz["ergebnis"] = bilanz["summe_ein"] - bilanz["summe_aus"] - bilanz["uebrig"]
    bilanz["abweichung"] = bool(tats) and abs(bilanz["ergebnis"] - tats["ohne"]) > max(150.0, 0.05 * bilanz["summe_ein"])
    # Tagesverlauf
    je_tag, je_tag_info = defaultdict(float), defaultdict(list)
    for t in termine:
        je_tag[t["datum"]] += t["betrag"]
        je_tag_info[t["datum"]].append(f"{t['name'][:30]} {'+' if t['betrag'] > 0 else ''}{eur(t['betrag'])}")
    punkte, stand = [{"datum": ref.isoformat(), "saldo": round(start, 2)}], start
    for n in range(1, versatz + tage + 1):
        d = (ref + timedelta(days=n)).isoformat()
        stand += je_tag.get(d, 0.0) - pro_tag
        punkte.append({"datum": d, "saldo": round(stand, 2), "info": je_tag_info.get(d, [])})
    seit_import, punkte = punkte[:versatz + 1], punkte[versatz:]     # ref..heute geschätzt, ab heute Vorschau
    tiefst = min(((p["saldo"], p["datum"]) for p in punkte), key=lambda x: x[0])
    # Bisheriger Verlauf, Tag für Tag vom Stand beim Import zurückgerechnet (mit den größeren Buchungen des Tages)
    an_tag = defaultdict(list)
    for r in rows:
        if r["datum"] > (ref - timedelta(days=31)).isoformat():
            an_tag[r["datum"]].append(r)

    def info(d):
        gross = sorted((r for r in an_tag.get(d, []) if abs(r["betrag"]) >= 50), key=lambda r: -abs(r["betrag"]))
        return [f"{(r['gegenpartei'] or r['zweck'] or '?')[:30]} {'+' if r['betrag'] > 0 else ''}{eur(r['betrag'])}" for r in gross[:4]]
    ist, stand = [], start
    for n in range(0, 31):
        d = (ref - timedelta(days=n)).isoformat()
        ist.append({"datum": d, "saldo": round(stand, 2), "info": info(d)})
        stand -= sum(r["betrag"] for r in an_tag.get(d, []))
    ist.reverse()
    # Bis zum nächsten Gehalt (größter regelmäßiger Eingang)
    eingaenge = [t for t in termine if t["betrag"] > 0 and t["datum"] > heute.isoformat()]
    gehalt = next((t for t in eingaenge if t["kat"] == "Gehalt"), None) or (max(eingaenge, key=lambda t: t["betrag"]) if eingaenge else None)
    vor_gehalt = None
    if gehalt:
        tag_davor = (date.fromisoformat(gehalt["datum"]) - timedelta(days=1)).isoformat()
        vor_gehalt = next((p["saldo"] for p in punkte if p["datum"] == tag_davor), punkte[0]["saldo"])
    minus_ab = next((p["datum"] for p in punkte if p["saldo"] < 0), None)
    h = heute.isoformat()
    return {"ref": ref.isoformat(), "heute": h, "versatz": versatz, "zu_alt": zu_alt, "start": start, "heute_stand": punkte[0]["saldo"],
            "punkte": punkte, "seit_import": seit_import if versatz else [], "ist": ist, "tiefst": tiefst, "minus_ab": minus_ab,
            "gehalt": gehalt, "vor_gehalt": vor_gehalt, "pro_tag": pro_tag, "bloecke": bloecke[::-1], "ende": punkte[-1],
            "termine": [t for t in termine if h < t["datum"] <= (heute + timedelta(days=30)).isoformat()],
            "termine_seit": [t for t in termine if t["datum"] <= h],
            "alt_tage": (date.today() - ref).days, "bilanz": bilanz}


# Auffälligkeiten ---------------------------------------------------------------------
# Hinweise auf der Übersicht: doppelte Abbuchung, neue regelmäßige Zahlung, Preiserhöhung, ungewöhnlich hohe Ausgabe,
# ausbleibender regelmäßiger Eingang. Bezugstag ist der letzte Buchungstag (was danach kam, kennt das Tool nicht).
AUFF_TAGE = 45            # so weit zurück wird geschaut
AUFF_DOPPELT_MIN = 15.0   # doppelte Abbuchung erst ab diesem Betrag (zwei Brötchen am selben Tag sind normal), höchstens 2 Tage Abstand
AUFF_HOCH_MIN = 250.0
AUFF_HOCH_FAKTOR = 4.0


def auffaelligkeiten():
    rows = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie, b.teil_von, b.betrag_orig FROM buchungen b
        JOIN konten k ON k.id=b.konto_id WHERE k.typ='giro' AND b.kategorie NOT IN ('Umbuchung') AND {kein()} ORDER BY b.datum, b.id""").fetchall()
    if not rows:
        return []
    ref = date.fromisoformat(rows[-1]["datum"])
    ab = (ref - timedelta(days=AUFF_TAGE)).isoformat()
    out = []

    def link(r):
        return url_for("buchungen", q=(r["gegenpartei"] or "")[:40], von=(date.fromisoformat(r["datum"]) - timedelta(days=7)).isoformat(),
                       bis=(date.fromisoformat(r["datum"]) + timedelta(days=7)).isoformat())

    # 1. Doppelte Abbuchung (nicht, wenn derselbe Betrag dort ohnehin regelmäßig vorkommt, z. B. Kantine oder Wocheneinkauf)
    haeufig = Counter((gp_norm(r["gegenpartei"]), round(r["betrag"], 2)) for r in rows)
    letzte = {}
    for r in rows:
        if r["betrag"] > -AUFF_DOPPELT_MIN or r["datum"] < (ref - timedelta(days=AUFF_TAGE + 3)).isoformat() or r["teil_von"] or r["betrag_orig"] is not None:
            continue
        k = (gp_norm(r["gegenpartei"]), round(r["betrag"], 2))
        if not k[0] or haeufig[k] >= 4:
            continue
        v = letzte.get(k)
        if v and (date.fromisoformat(r["datum"]) - date.fromisoformat(v["datum"])).days <= 2 and r["datum"] >= ab:
            out.append({"key": f"doppelt|{v['id']}|{r['id']}", "art": "doppelt", "datum": r["datum"], "link": link(r),
                        "text": tr("Doppelt abgebucht? {n}: zweimal {b} ({a} und {c})", n=r["gegenpartei"], b=eur(-r["betrag"]),
                                   a=lang_datum(v["datum"]), c=lang_datum(r["datum"]))})
        letzte[k] = r
    # 2.–3. Regelmäßige Zahlungen: neu, teurer, ausbleibend
    for vz, teil in ((-1, [r for r in rows if r["betrag"] < 0 and r["kategorie"] != "Sparen"]), (1, [r for r in rows if r["betrag"] > 0])):
        if not teil:
            continue
        for e in wiederkehrende_zahlungen(teil)[0]:
            ids = set(e["ids"])
            erste = min(r["datum"] for r in teil if r["id"] in ids)
            if vz < 0 and e["aktiv"] and e["monate"] == 1 and erste >= (ref - timedelta(days=100)).isoformat() \
                    and rows[0]["datum"] <= (date.fromisoformat(erste) - timedelta(days=60)).isoformat():   # nicht bloß Beginn der Daten
                out.append({"key": f"neu|{e['key']}", "art": "neu", "datum": erste, "link": url_for("buchungen", q=e["suche"]),
                            "text": tr("Neue regelmäßige Zahlung seit {d}: {n}, {b} im Monat", d=lang_datum(erste), n=e["name"], b=eur(e["betrag"]))})
            if vz < 0 and e["vorher"] and e["betrag"] > e["vorher"] and e["letzte"] >= ab:
                out.append({"key": f"preis|{e['key']}|{e['letzte']}", "art": "preis", "datum": e["letzte"], "link": url_for("buchungen", q=e["suche"]),
                            "text": tr("Teurer geworden: {n} kostet jetzt {b} statt {a} (+{p} %)", n=e["name"], b=eur(e["betrag"]), a=eur(e["vorher"]),
                                       p=f"{(e['betrag'] / e['vorher'] - 1) * 100:.0f}")})
            if vz > 0 and e["aktiv"] and e["monate"] == 1 and e["betrag"] >= 100:
                faellig = date.fromisoformat(e["naechste"])
                if (ref - faellig).days >= 6:
                    out.append({"key": f"fehlt|{e['key']}|{e['naechste']}", "art": "fehlt", "datum": e["naechste"], "link": url_for("buchungen", q=e["suche"]),
                                "text": tr("Noch nicht eingegangen: {n} ({b}) war um den {d} erwartet", n=e["name"], b=eur(e["betrag"]), d=lang_datum(e["naechste"]))})
    # 4. Ungewöhnlich hohe Ausgabe (im Vergleich zur eigenen Kategorie im letzten Jahr)
    je_kat = defaultdict(list)
    jahr_ab = (ref - timedelta(days=365)).isoformat()
    for r in rows:
        if r["betrag"] < 0 and r["datum"] >= jahr_ab and r["kategorie"] not in ("Sparen", "Wohnen & Kredit"):
            je_kat[r["kategorie"]].append(-r["betrag"])
    for r in rows:
        if r["betrag"] >= 0 or r["datum"] < ab or r["kategorie"] in ("Sparen", "Wohnen & Kredit") or len(je_kat[r["kategorie"]]) < 5:
            continue
        typisch = statistics.median(je_kat[r["kategorie"]])
        if -r["betrag"] >= max(AUFF_HOCH_MIN, AUFF_HOCH_FAKTOR * typisch):
            out.append({"key": f"hoch|{r['id']}", "art": "hoch", "datum": r["datum"], "link": link(r),
                        "text": tr("Ungewöhnlich hoch: {b} bei {n} am {d} (sonst in „{k}“ meist um {t})", b=eur(-r["betrag"]), n=r["gegenpartei"] or "?",
                                   d=lang_datum(r["datum"]), k=tr(r["kategorie"]), t=eur(typisch))})
    ok = {r[0] for r in db().execute("SELECT schluessel FROM auffaellig_ok")}
    out = [h for h in out if h["key"] not in ok]
    out.sort(key=lambda h: h["datum"], reverse=True)
    return out


@app.route("/auffaellig/ok", methods=["POST"])
def auffaellig_ok():
    key = request.form.get("key", "")[:300]
    if not key:
        abort(400)
    db().execute("INSERT OR REPLACE INTO auffaellig_ok(schluessel, text, zeit) VALUES (?,?,?)",
                 (key, request.form.get("text", "")[:300], datetime.now().strftime("%Y-%m-%d %H:%M")))
    db().commit()
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True)
    return redirect(request.referrer or url_for("dashboard"))


# Steuer-Check ---------------------------------------------------------------------
# Das Tool schlägt steuerlich relevante Buchungen anhand eingebauter Stichworte vor (ohne Internet, ohne KI);
# bestätigt oder abgelehnt wird auf der Steuer-Seite. buchungen.steuer_status: 'ja' (steuer = Art) | 'nein' | NULL (offen).
# Entscheidungen gelten künftig für dieselbe Gegenpartei (außer bei Händlern wie Amazon, dort wird jedes Mal gefragt).
STEUER_ARTEN = ["Werbungskosten / Arbeitsmittel", "Spenden", "Handwerkerleistungen", "Haushaltsnahe Dienstleistungen",
                "Krankheitskosten", "Versicherungsbeiträge", "Kapitalerträge", "Kinderbetreuung / Schule", "Sonstiges"]

# (Steuer-Art, Muster, Sicherheit, Erklärung). Sicherheit: "sicher" = fast immer relevant, "prüfen" = kommt darauf an.
# Reihenfolge zählt: der erste Treffer gewinnt. Muster werden auf "Gegenpartei Verwendungszweck" (klein) angewendet.
STEUER_WISSEN = [
    ("Sonstiges", r"kirchgeld|kirchensteuer", "sicher", "Kirchgeld/Kirchensteuer: Sonderausgabe"),
    ("Spenden", r"\bspende|zuwendungsbest|unicef|caritas|diakonie|misereor|brot für die welt|ärzte ohne grenzen|aerzte ohne grenzen"
                r"|sos[- ]kinderd|greenpeace|\bwwf\b|\bnabu\b|amnesty|rotes kreuz|\bdrk\b|malteser|johanniter|welthungerhilfe"
                r"|save the children|plan international|wikimedia|\bdlrg\b|tierschutz|tierheim|\btafel\b", "sicher",
     "Spende an eine gemeinnützige Organisation"),
    ("Spenden", r"\be\.\s?v\b|\bev\b|stiftung|kirchengemeinde|pfarr", "prüfen",
     "Verein/Kirche: Spenden zählen, Mitgliedsbeiträge an Sport- und Freizeitvereine nicht"),
    ("Krankheitskosten", r"zahnarzt|zahnärzt|kieferorthop|dr\.\s?med|arztpraxis|hausarzt|facharzt|klinik|krankenhaus|physiothera"
                         r"|ergothera|logopäd|psychothera|orthopäd|heilpraktik|zuzahlung|hörgerät|hoerger|hörakustik|hoerakustik",
     "sicher", "Arzt, Therapie oder Klinik"),
    ("Krankheitskosten", r"apotheke|optik|optiker|fielmann|brille|kontaktlinse", "prüfen",
     "Zählt nur mit Rezept bzw. ärztlicher Verordnung"),
    ("Handwerkerleistungen", r"schornsteinfeger|kaminkehrer", "sicher", "Schornsteinfeger: Handwerkerleistung"),
    ("Handwerkerleistungen", r"sanitär|sanitaer|heizung|elektro(?!nik|markt)|elektrik|dachdecker|malerbetrieb|malermeister|maler und"
                             r"|tischlerei|schreinerei|fliesen|installateur|klempner|zimmerei|rohrreinigung|schlüsseldienst"
                             r"|handwerk|bodenleger|parkett|glaserei|fensterbau|rollladen|rolladen|wartung|reparatur", "prüfen",
     "Handwerker: nur der Arbeitsanteil zählt, nicht Material, nicht Neubau"),
    ("Haushaltsnahe Dienstleistungen", r"nebenkostenabrechnung|betriebskostenabrechnung|hausmeister|treppenhausreinigung"
                                       r"|gebäudereinigung|gebaeudereinigung|fensterputz|haushaltshilfe|putzhilfe|reinigungskraft"
                                       r"|gartenpflege|gartenservice|winterdienst|minijob-zentrale|minijobzentrale|knappschaft"
                                       r"|umzugsunternehmen|umzugsservice|pflegedienst|tiersitter|hundesitter", "prüfen",
     "Haushaltsnahe Dienstleistung: nur der Arbeitsanteil zählt"),
    ("Werbungskosten / Arbeitsmittel", r"gewerkschaft|ver\.di|\bverdi\b|ig metall|ig bce|\bgew\b|berufsverband|kammerbeitrag"
                                       r"|lohnsteuerhilfe|steuerberat|\bwiso\b|smartsteuer|taxfix|steuersparerklärung", "sicher",
     "Beruflich veranlasst (Gewerkschaft, Berufsverband, Steuerberatung)"),
    ("Werbungskosten / Arbeitsmittel", r"fachbuch|fachliteratur|fortbildung|weiterbildung|seminar|schulung|lehrgang|bewerbung"
                                       r"|arbeitskleidung|berufskleidung|arbeitsmittel|jobticket|deutschlandticket|bahncard", "prüfen",
     "Nur wenn beruflich veranlasst"),
    ("Versicherungsbeiträge", r"hausrat|wohngebäude|wohngebaeude|gebäudeversicherung|glasversicherung|reiseversicherung"
                              r"|handyversicherung|reiserücktritt", None, ""),   # nicht absetzbar: nie vorschlagen
    ("Versicherungsbeiträge", r"haftpflicht|berufsunfähig|berufsunfaehig|unfallversicherung|risikolebens|risiko-lebens"
                              r"|krankenzusatz|zahnzusatz|pflegezusatz|riester|rürup|ruerup|basisrente", "sicher",
     "Vorsorgeaufwand"),
    ("Versicherungsbeiträge", r"versicherung|rechtsschutz|kfz-vers|autoversich", "prüfen",
     "Versicherung: Haftpflicht, Unfall, BU, Kfz-Haftpflicht zählen; Hausrat, Kasko, Reise nicht"),
]
STEUER_WISSEN_RE = [(a, re.compile(m), s, e) for a, m, s, e in STEUER_WISSEN]
KAPITAL_RE = re.compile(r"zinsgutschrift|habenzins|\bzinsen\b|zinsertrag|dividende|ausschüttung|ausschuettung|ertragsgutschrift|kapitalertrag")
KAPITAL_NICHT_RE = re.compile(r"sollzins|dispo|überziehung|ueberziehung|kredit|darlehen|tilgung")
# Händler und Zahlungsdienste: dort kauft man alles Mögliche, eine Entscheidung gilt nicht für künftige Käufe
STEUER_GENERISCH = re.compile(r"\b(amazon|paypal|ebay|otto\b|klarna|zalando|mediamarkt|media markt|saturn|lidl|aldi|rewe|edeka|kaufland"
                              r"|dm-drogerie|rossmann|ikea|obi\b|bauhaus|hornbach|toom|real\b|apple|google|sumup|visa|mastercard)")

# Was zählt, Grenzen (Stand 2026), Formular. Zahlen bitte jährlich prüfen.
STEUER_INFO = {
    "Werbungskosten / Arbeitsmittel": {"formular": "Anlage N", "text": "Jeder Ehepartner hat automatisch 1.230 € Arbeitnehmer-Pauschbetrag. Nur was darüber liegt, wirkt sich aus. Dazu kommen Wege zur Arbeit und Homeoffice-Tage, die nicht in den Buchungen stehen."},
    "Spenden": {"formular": "Anlage Sonderausgaben", "text": "Bis 300 € je Spende reicht der Kontoauszug, darüber braucht es eine Zuwendungsbestätigung. Mitgliedsbeiträge an Sport- und Freizeitvereine zählen nicht."},
    "Handwerkerleistungen": {"formular": "Anlage Haushaltsnahe Aufwendungen", "text": "Nur Arbeits-, Fahrt- und Maschinenkosten laut Rechnung, nicht das Material. Nur per Überweisung, nicht für einen Neubau. 20 % davon werden direkt von der Steuer abgezogen, höchstens 1.200 € im Jahr."},
    "Haushaltsnahe Dienstleistungen": {"formular": "Anlage Haushaltsnahe Aufwendungen", "text": "Nur der Arbeitsanteil, per Überweisung. 20 % davon werden direkt von der Steuer abgezogen, höchstens 4.000 € im Jahr. Auch die Nebenkostenabrechnung enthält oft solche Anteile (Hausmeister, Treppenhaus, Garten)."},
    "Krankheitskosten": {"formular": "Anlage Außergewöhnliche Belastungen", "text": "Wirkt sich erst über der zumutbaren Belastung aus. Erstattungen der Krankenkasse abziehen. Medikamente und Brillen nur mit Rezept bzw. Verordnung."},
    "Versicherungsbeiträge": {"formular": "Anlage Vorsorgeaufwand", "text": "Bei Arbeitnehmern ist der Höchstbetrag (1.900 € je Person) meist schon durch Kranken- und Pflegeversicherung ausgeschöpft, Haftpflicht, Unfall oder BU wirken sich dann nicht mehr aus. Riester gehört in die Anlage AV, Rürup/Basisrente zählt als Altersvorsorge."},
    "Kapitalerträge": {"formular": "Anlage KAP", "text": "Als Ehepaar habt ihr zusammen 2.000 € Sparer-Pauschbetrag. Hat die Bank Steuer einbehalten, obwohl ihr darunter liegt (kein oder zu kleiner Freistellungsauftrag), holt die Anlage KAP sie zurück."},
    "Kinderbetreuung / Schule": {"formular": "Anlage Kind", "text": "Kinderbetreuung und Schulgeld sind teilweise absetzbar."},
    "Sonstiges": {"formular": "", "text": "Bitte selbst einordnen. Kirchgeld und Kirchensteuer-Nachzahlungen sind Sonderausgaben."},
}

STEUER_CHECKLISTE = [
    "Lohnsteuerbescheinigungen von euch beiden",
    "Arbeitstage und einfache Entfernung zur Arbeit (Entfernungspauschale)",
    "Homeoffice-Tage (6 € je Tag, höchstens 1.260 € im Jahr)",
    "Nebenkostenabrechnung: Anteile für haushaltsnahe Dienstleistungen und Handwerker",
    "Zuwendungsbestätigungen für Spenden über 300 €",
    "Jahressteuerbescheinigungen der Banken (Kapitalerträge) und Bescheinigungen zu Riester/Rürup",
]


def zumutbare_belastung(gde):
    """Zumutbare Belastung (§ 33 Abs. 3 EStG) für zusammen veranlagte Ehepaare ohne Kinder: 4/5/6 %, stufenweise berechnet."""
    stufen = [(15340, 0.04), (51130, 0.05), (float("inf"), 0.06)]
    rest, unten, summe = max(gde, 0.0), 0.0, 0.0
    for oben, satz in stufen:
        teil = min(rest, oben - unten)
        if teil <= 0:
            break
        summe += teil * satz
        rest -= teil
        unten = oben
    return round(summe, 2)


# Behinderung (§ 33b EStG, Stand 2026): Pauschbeträge stehen in keiner Buchung, sie hängen nur an GdB und Merkzeichen
BEHINDERT_PAUSCH = {20: 384, 30: 620, 40: 860, 50: 1140, 60: 1440, 70: 1780, 80: 2120, 90: 2460, 100: 2840}
MERKZEICHEN = ["G", "aG", "H", "Bl", "TBl"]


def behinderung_steuer(gdb, mz):
    """Pauschbeträge und Hinweise für eine Person mit Grad der Behinderung `gdb` und Merkzeichen `mz`."""
    mz = set(mz or [])
    if gdb not in BEHINDERT_PAUSCH and not mz & {"H", "Bl", "TBl"}:
        return None
    pausch = 7400 if mz & {"H", "Bl", "TBl"} else BEHINDERT_PAUSCH[gdb]
    if mz & {"aG", "Bl", "TBl", "H"}:
        fahrt = 4500
    elif gdb >= 80 or (gdb >= 70 and "G" in mz):
        fahrt = 900
    else:
        fahrt = 0
    hinweise = []
    if gdb >= 70 or (gdb >= 50 and "G" in mz):
        hinweise.append(tr("Arbeitsweg: statt Entfernungspauschale die tatsächlichen Kosten oder pauschal 0,30 € je gefahrenem Kilometer (Hin- und Rückweg)."))
    if gdb >= 50:
        hinweise.append(tr("Schwerbehindert: Krankheitskosten zählen zusätzlich zum Pauschbetrag."))
    return {"pausch": pausch, "fahrt": fahrt, "hinweise": hinweise}


def behinderung_laden(jahr):
    """Angaben für das Jahr; fehlen sie, gelten die des letzten Vorjahres mit Angaben (der Bescheid gilt meist weiter)."""
    for j in range(int(jahr), int(jahr) - 30, -1):
        roh = einst(f"steuer_gdb_{j}")
        if roh is not None:
            try:
                daten = json.loads(roh)
            except ValueError:
                return [], None
            return daten, (str(j) if str(j) != jahr else None)
    return [], None


def behinderung_auswertung(jahr):
    personen, aus_jahr = behinderung_laden(jahr)
    out = []
    for p in personen:
        e = behinderung_steuer(p.get("gdb", 0), p.get("mz", []))
        if e:
            out.append(dict(p, **e))
    return out, personen, aus_jahr


def gp_norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def steuer_vorschlag(b):
    """(Art, Sicherheit, Erklärung) nach Stichworten und Kategorie, sonst None."""
    text = f"{(b['gegenpartei'] or '').lower()} {(b['zweck'] or '').lower()}"
    if b["betrag"] > 0:
        if KAPITAL_RE.search(text) and not KAPITAL_NICHT_RE.search(text):
            return "Kapitalerträge", "sicher", "Zinsen oder Dividenden"
        return None
    for art, muster, sicher, erkl in STEUER_WISSEN_RE:
        if muster.search(text):
            return (art, sicher, erkl) if sicher else None
    if b["kategorie"] == "Gesundheit":
        return "Krankheitskosten", "prüfen", "Kategorie Gesundheit: zählt nur mit Rezept bzw. Verordnung"
    return None


def steuer_gedaechtnis():
    """{Gegenpartei: Art oder None (= abgelehnt)} aus allen Entscheidungen; die jüngste gilt. Händler bleiben außen vor."""
    out = {}
    for r in db().execute(f"""SELECT b.gegenpartei, b.steuer, b.steuer_status FROM buchungen b JOIN konten k ON k.id=b.konto_id
            WHERE b.steuer_status IN ('ja','nein') AND {kin()} ORDER BY b.datum, b.id"""):
        g_ = gp_norm(r["gegenpartei"])
        if g_ and not STEUER_GENERISCH.search(g_):
            out[g_] = r["steuer"] if r["steuer_status"] == "ja" else None
    return out


def steuer_auswertung(jahr):
    """Alle Buchungen des Jahres eingeteilt in bestätigt (von Hand oder automatisch), Vorschläge und abgelehnt."""
    ziele = iban_ziele()
    merk = steuer_gedaechtnis()
    rows = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie, b.iban, b.konto_id, b.steuer, b.steuer_status,
            b.steuer_notiz, k.name konto FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE substr(b.datum,1,4)=? AND b.betrag != 0 AND b.kategorie != 'Umbuchung' AND {kin()} ORDER BY b.datum, b.id""", (jahr,)).fetchall()
    bestaetigt, vorschlaege, abgelehnt = [], [], []
    for r in rows:
        e = dict(r)
        if r["steuer_status"] == "ja" and r["steuer"]:
            bestaetigt.append(dict(e, art=r["steuer"], auto=False))
            continue
        if r["steuer_status"] == "nein":
            abgelehnt.append(dict(e, auto=False))
            continue
        z = ziele.get(iban_norm(r["iban"])) if r["iban"] else None
        if z and z[0] != r["konto_id"]:
            continue    # Überweisung zwischen eigenen Konten
        g_ = gp_norm(r["gegenpartei"])
        if g_ in merk:
            if merk[g_]:
                bestaetigt.append(dict(e, art=merk[g_], auto=True))
            else:
                abgelehnt.append(dict(e, auto=True))
            continue
        v = steuer_vorschlag(r)
        if v:
            vorschlaege.append(dict(e, art=v[0], sicherheit=v[1], grund=v[2]))
    return {"bestaetigt": bestaetigt, "vorschlaege": vorschlaege, "abgelehnt": abgelehnt}


def steuer_betrag(r):
    """Betrag aus Steuersicht: Ausgaben positiv, bei Kapitalerträgen der Ertrag."""
    return r["betrag"] if r["art"] == "Kapitalerträge" else -r["betrag"]


def steuer_gruppen(liste):
    gruppen = {}
    for r in liste:
        e = gruppen.setdefault(r["art"], {"art": r["art"], "summe": 0.0, "rows": []})
        e["summe"] += steuer_betrag(r)
        e["rows"].append(r)
    return [gruppen[a] for a in STEUER_ARTEN if a in gruppen]


def steuer_einschaetzung(art, summe, gde):
    """Kurze Einschätzung, ob sich die Summe auswirkt (oder None)."""
    if art == "Werbungskosten / Arbeitsmittel":
        return tr("Liegt unter dem Pauschbetrag von 1.230 € je Person: wirkt sich nur zusammen mit Fahrtkosten und Homeoffice aus.") if summe < 1230 else \
            tr("Liegt über dem Pauschbetrag von 1.230 €: eintragen lohnt sich, wenn die Ausgaben auf eine Person entfallen.")
    if art in ("Handwerkerleistungen", "Haushaltsnahe Dienstleistungen"):
        grenze = 1200 if art == "Handwerkerleistungen" else 4000
        return tr("Höchstens etwa {b} Steuerersparnis (20 %, falls alles Arbeitskosten sind).", b=eur(min(summe * 0.2, grenze)))
    if art == "Spenden":
        return tr("Über dem Sonderausgaben-Pauschbetrag von 72 €: eintragen lohnt sich.") if summe > 72 else \
            tr("Unter dem Sonderausgaben-Pauschbetrag von 72 €: wirkt sich allein nicht aus.")
    if art == "Kapitalerträge":
        return tr("Unter dem Sparer-Pauschbetrag von 2.000 €: steuerfrei, sofern ein Freistellungsauftrag besteht.") if summe <= 2000 else \
            tr("Über dem Sparer-Pauschbetrag von 2.000 €: auf dem darüber liegenden Teil fällt Abgeltungsteuer an.")
    if art == "Krankheitskosten" and gde:
        zb = zumutbare_belastung(gde)
        return tr("Zumutbare Belastung bei {g} Einkünften: {z}. Absetzbar wären davon {a}.", g=eur(gde), z=eur(zb), a=eur(max(summe - zb, 0.0)))
    return None


def steuer_jahre():
    jahre = [r[0] for r in db().execute(
        f"SELECT DISTINCT substr(b.datum,1,4) j FROM buchungen b JOIN konten k ON k.id=b.konto_id WHERE {kin()} ORDER BY j DESC")]
    vorjahr = str(date.today().year - 1)
    wunsch = request.args.get("jahr") or request.form.get("jahr")
    jahr = wunsch if wunsch in jahre else (vorjahr if vorjahr in jahre else (jahre[0] if jahre else str(date.today().year)))
    return jahre, jahr


@app.route("/steuer/setzen", methods=["POST"])
def steuer_setzen():
    """aktion: ja (mit Art und optional Notiz) | nein | offen (Entscheidung zurücknehmen). Mehrere ids möglich;
    bei 'ja' gilt 'art' für alle, ohne 'art' die Art je Buchung aus 'art_<id>' (Mehrfachauswahl mit unterschiedlichen Vorschlägen)."""
    ids = [int(i) for i in request.form.getlist("id") if i.isdigit()]
    aktion = request.form.get("aktion", "ja")
    arten = {bid: request.form.get("art") or request.form.get(f"art_{bid}", "") for bid in ids}
    if not ids or aktion not in ("ja", "nein", "offen") or (aktion == "ja" and any(a not in STEUER_ARTEN for a in arten.values())):
        abort(400)
    erlaubt = ",".join(map(str, kids())) or "-1"
    notiz = request.form.get("notiz")
    n = 0
    for bid in ids:
        if aktion == "ja":
            sql, par = "steuer=?, steuer_status='ja'", [arten[bid]]
            if notiz is not None:
                sql += ", steuer_notiz=?"
                par.append(notiz.strip()[:200] or None)
        elif aktion == "nein":
            sql, par = "steuer=NULL, steuer_status='nein'", []
        else:
            sql, par = "steuer=NULL, steuer_status=NULL", []
        n += db().execute(f"UPDATE buchungen SET {sql} WHERE id=? AND konto_id IN ({erlaubt})", par + [bid]).rowcount
    if not n:
        abort(404)
    db().commit()
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True)
    return redirect(request.referrer or url_for("steuer"))


@app.route("/steuer/einkuenfte", methods=["POST"])
def steuer_einkuenfte():
    """Gesamtbetrag der Einkünfte des Jahres (optional) für die Berechnung der zumutbaren Belastung."""
    jahr = request.form.get("jahr", "")
    if not re.fullmatch(r"\d{4}", jahr):
        abort(400)
    wert = zahl(request.form.get("gde", ""))
    if wert is None:
        db().execute("DELETE FROM einstellungen WHERE schluessel=?", (f"steuer_gde_{jahr}",))
    else:
        einst_setzen(f"steuer_gde_{jahr}", round(wert, 2))
    db().commit()
    return redirect(url_for("steuer", jahr=jahr))


@app.route("/steuer/behinderung", methods=["POST"])
def steuer_behinderung():
    """GdB und Merkzeichen für bis zu zwei Personen (gemeinsame Veranlagung) für das Jahr speichern."""
    jahr = request.form.get("jahr", "")
    if not re.fullmatch(r"\d{4}", jahr):
        abort(400)
    personen = []
    for i in ("1", "2"):
        gdb = request.form.get(f"gdb_{i}", "0")
        gdb = int(gdb) if gdb.isdigit() and int(gdb) in BEHINDERT_PAUSCH else 0
        mz = [m for m in request.form.getlist(f"mz_{i}") if m in MERKZEICHEN]
        if gdb or mz:
            personen.append({"name": request.form.get(f"name_{i}", "").strip()[:40], "gdb": gdb, "mz": mz})
    einst_setzen(f"steuer_gdb_{jahr}", json.dumps(personen, ensure_ascii=False))   # leere Liste = "keine", gilt auch weiter
    db().commit()
    return redirect(url_for("steuer", jahr=jahr) + "#behinderung")


@app.route("/steuer")
def steuer():
    jahre, jahr = steuer_jahre()
    a = steuer_auswertung(jahr)
    gde_roh = einst(f"steuer_gde_{jahr}")
    gde = float(gde_roh) if gde_roh else None
    behinderung, beh_personen, beh_aus_jahr = behinderung_auswertung(jahr)
    gruppen = steuer_gruppen(a["bestaetigt"])
    for gr in gruppen:
        gr["info"] = STEUER_INFO.get(gr["art"], {})
        gr["einschaetzung"] = steuer_einschaetzung(gr["art"], gr["summe"], gde)
        if gr["art"] == "Krankheitskosten" and any(p["gdb"] >= 50 for p in behinderung):
            gr["einschaetzung"] = (gr["einschaetzung"] + " " if gr["einschaetzung"] else "") + tr("Sie zählen zusätzlich zum Behinderten-Pauschbetrag.")
    checkliste = STEUER_CHECKLISTE + (["Feststellungsbescheid bzw. Schwerbehindertenausweis (GdB und Merkzeichen)"] if behinderung else [])
    vorschlaege = steuer_gruppen(a["vorschlaege"])
    for gr in vorschlaege:
        gr["rows"].sort(key=lambda r: (r["sicherheit"] != "sicher", r["datum"]))
        gr["info"] = STEUER_INFO.get(gr["art"], {})
    # Suche nach weiteren Buchungen, die man selbst hinzufügen möchte
    q = request.args.get("q", "").strip()
    treffer = []
    if q:
        schon = {r["id"] for r in a["bestaetigt"]}
        treffer = [r for r in db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, k.name konto FROM buchungen b
                JOIN konten k ON k.id=b.konto_id WHERE substr(b.datum,1,4)=? AND b.betrag != 0 AND {kin()}
                AND (lower(b.gegenpartei) LIKE ? OR lower(b.zweck) LIKE ?) ORDER BY b.datum DESC LIMIT 50""",
                                                    (jahr, f"%{q.lower()}%", f"%{q.lower()}%")) if r["id"] not in schon]
    gehalt = db().execute(f"""SELECT COALESCE(SUM(b.betrag),0) FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE b.kategorie='Gehalt' AND substr(b.datum,1,4)=? AND {kin()}""", (jahr,)).fetchone()[0]
    return render_template("steuer.html", aktiv="steuer", jahre=jahre, jahr=jahr, gruppen=gruppen, vorschlaege=vorschlaege,
                           n_vorschlaege=len(a["vorschlaege"]), abgelehnt=a["abgelehnt"], arten=STEUER_ARTEN, lang_datum=lang_datum,
                           anzahl=len(a["bestaetigt"]) + len(behinderung), gehalt=gehalt, gde=gde, q=q, treffer=treffer, checkliste=checkliste,
                           steuer_betrag=steuer_betrag, behinderung=behinderung, beh_personen=beh_personen, beh_aus_jahr=beh_aus_jahr,
                           gdb_stufen=sorted(BEHINDERT_PAUSCH), merkzeichen=MERKZEICHEN)


@app.route("/steuer.csv")
def steuer_csv():
    _, jahr = steuer_jahre()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([tr(x) for x in ("Art", "Formular", "Datum", "Konto", "Gegenpartei", "Verwendungszweck", "Betrag", "Notiz")])
    for gr in steuer_gruppen(steuer_auswertung(jahr)["bestaetigt"]):
        for r in gr["rows"]:
            w.writerow([tr(r["art"]), tr(STEUER_INFO.get(r["art"], {}).get("formular", "")), r["datum"], konto_name(r["konto"]),
                        r["gegenpartei"], r["zweck"], f"{steuer_betrag(r):.2f}".replace(".", ","), r["steuer_notiz"] or ""])
    formular = tr("Anlage Außergewöhnliche Belastungen")
    for p in behinderung_auswertung(jahr)[0]:
        wer = p["name"] or tr("Person")
        info = f"GdB {p['gdb']}" + (" " + ", ".join(p["mz"]) if p["mz"] else "")
        w.writerow([tr("Behinderten-Pauschbetrag"), formular, "", "", wer, info, f"{p['pausch']:.2f}".replace(".", ","), ""])
        if p["fahrt"]:
            w.writerow([tr("Behinderungsbedingte Fahrtkostenpauschale"), formular, "", "", wer, info, f"{p['fahrt']:.2f}".replace(".", ","), ""])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=steuer_{jahr}.csv"})


# Ausgleich (gemeinsame Ausgaben nach Faktor aufteilen) ----------------------------------------
AUSGLEICH_NIE = ("Freizeit / Shopping",)   # persönliche Kategorie: gehört nicht in den Ausgleich
AUSGLEICH_KATS = ["Lebensmittel", "Gesundheit", "Gemeinsame Freizeit", "Einrichtung", "Urlaub", "Gemeinsame Geschenke"]
FUER_ANDEREN = "Für den anderen"


def einst(schluessel, standard=None):
    r = db().execute("SELECT wert FROM einstellungen WHERE schluessel=?", (schluessel,)).fetchone()
    return r["wert"] if r else standard


def einst_setzen(schluessel, wert):
    db().execute("INSERT OR REPLACE INTO einstellungen(schluessel, wert) VALUES (?,?)", (schluessel, str(wert)))


def ausgleich_conf():
    """Einstellungen des Ausgleichs oder None, solange keine zwei Personen festgelegt sind."""
    if not personen_aktiv():
        return None
    a, b = einst("ausgleich_a"), einst("ausgleich_b")
    if not (a and b and a.isdigit() and b.isdigit() and a != b):
        return None
    pa = db().execute("SELECT id, name FROM personen WHERE id=?", (int(a),)).fetchone()
    pb = db().execute("SELECT id, name FROM personen WHERE id=?", (int(b),)).fetchone()
    if not (pa and pb):
        return None
    try:
        kats = [k for k in json.loads(einst("ausgleich_kats", "")) if k in ALLE_KATEGORIEN and k != FUER_ANDEREN and k not in AUSGLEICH_NIE]
    except (ValueError, TypeError):
        kats = list(AUSGLEICH_KATS)
    try:
        faktor = min(100.0, max(0.0, float(einst("ausgleich_faktor", "50"))))
    except ValueError:
        faktor = 50.0
    ka = [r[0] for r in db().execute("""SELECT k.id FROM konten k JOIN person_konten pk ON pk.konto_id=k.id AND pk.person_id=?
        WHERE k.typ IN ('giro','bargeld') AND k.id NOT IN (SELECT konto_id FROM person_konten WHERE person_id=?)""", (pa["id"], pb["id"]))]
    kb = [r[0] for r in db().execute("""SELECT k.id FROM konten k JOIN person_konten pk ON pk.konto_id=k.id AND pk.person_id=?
        WHERE k.typ IN ('giro','bargeld') AND k.id NOT IN (SELECT konto_id FROM person_konten WHERE person_id=?)""", (pb["id"], pa["id"]))]
    return {"a": dict(pa), "b": dict(pb), "faktor": faktor, "kats": kats, "ka": ka, "kb": kb, "start": einst("ausgleich_start", "")}


def ausgleich_darf(conf):
    p = g.get("person")
    return bool(conf and p and p["id"] in (conf["a"]["id"], conf["b"]["id"]))


def ausgleich_rechnen(conf, monat, faktor):
    """Aufteilung eines Kalendermonats. A trägt `faktor` % der gemeinsamen Ausgaben, B den Rest;
    „Für den anderen“ wird ohne Faktor 1:1 verrechnet. Ergebnis: wer überweist wem wie viel."""
    ka, kb = set(conf["ka"]), set(conf["kb"])
    alle = ",".join(str(int(i)) for i in ka | kb) or "-1"
    kats = conf["kats"] + [FUER_ANDEREN]
    rows = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie, b.konto_id FROM buchungen b
        WHERE substr(b.datum,1,7)=? AND b.konto_id IN ({alle}) AND b.kategorie IN ({','.join('?' * len(kats))})
        ORDER BY b.datum, b.id""", [monat] + kats).fetchall()
    je = {k: {"a": 0.0, "b": 0.0} for k in kats}
    liste = []
    for r in rows:
        z = "a" if r["konto_id"] in ka else "b"
        je[r["kategorie"]][z] += -r["betrag"]
        liste.append({"id": r["id"], "datum": r["datum"], "gp": r["gegenpartei"], "zweck": r["zweck"], "betrag": r["betrag"],
                      "kat": r["kategorie"], "zahler": z})
    f = faktor / 100.0
    kz = []
    for k in conf["kats"]:
        ges = je[k]["a"] + je[k]["b"]
        kz.append({"name": k, "gesamt": ges, "a": je[k]["a"], "b": je[k]["b"], "anteil_a": ges * f, "anteil_b": ges * (1 - f)})
    T = sum(x["gesamt"] for x in kz)
    a_tot, b_tot = sum(x["a"] for x in kz), sum(x["b"] for x in kz)
    fa, fb = je[FUER_ANDEREN]["a"], je[FUER_ANDEREN]["b"]
    diff_a = a_tot - T * f                 # >0: A hat mehr bezahlt als sein Anteil
    netto_a = diff_a + fa - fb             # >0: B schuldet A
    netto_a = round(netto_a, 2)
    von, an = (conf["b"], conf["a"]) if netto_a > 0 else (conf["a"], conf["b"])
    return {"monat": monat, "faktor": faktor, "kats": kz, "gesamt": T, "a_tot": a_tot, "b_tot": b_tot, "anteil_a": T * f,
            "anteil_b": T * (1 - f), "diff_a": diff_a, "fuer_a": fa, "fuer_b": fb, "netto_a": netto_a, "betrag": abs(netto_a),
            "von": von["name"], "an": an["name"], "von_id": von["id"], "an_id": an["id"], "buchungen": liste,
            "a_name": conf["a"]["name"], "b_name": conf["b"]["name"]}


def ausgleich_monat(conf, monat):
    """(Ergebnis, Datenbankzeile): bezahlte Monate kommen eingefroren aus dem Snapshot, offene werden live berechnet."""
    z = db().execute("SELECT * FROM ausgleiche WHERE monat=?", (monat,)).fetchone()
    if z and z["status"] == "bezahlt" and z["snapshot"]:
        return json.loads(z["snapshot"]), z
    faktor = z["faktor"] if z and z["faktor"] is not None else conf["faktor"]
    return ausgleich_rechnen(conf, monat, faktor), z


def vormonat(heute=None):
    heute = heute or date.today()
    return (heute.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def ausgleich_monate(conf):
    alle = ",".join(str(int(i)) for i in conf["ka"] + conf["kb"]) or "-1"
    erster = db().execute(f"SELECT MIN(substr(datum,1,7)) FROM buchungen WHERE konto_id IN ({alle})").fetchone()[0]
    aktuell = date.today().strftime("%Y-%m")
    if not erster:
        return [aktuell]
    out, m = [], erster
    while m <= aktuell:
        out.append(m)
        m = naechster_monat(m)
    return out


def ausgleich_hinweis():
    """Hinweis für die Übersicht: Ausgleich des Vormonats, falls noch offen. Nur für die beiden beteiligten Personen."""
    conf = ausgleich_conf()
    if not ausgleich_darf(conf):
        return None
    m = vormonat()
    if conf["start"] and m < conf["start"]:
        return None
    erg, z = ausgleich_monat(conf, m)
    if (z and z["status"] == "bezahlt") or erg["betrag"] < 0.005:
        return None
    ich = g.person["id"]
    return {"monat": m, "label": monat_label(m), "betrag": erg["betrag"], "ich_zahle": erg["von_id"] == ich,
            "andere": erg["an"] if erg["von_id"] == ich else erg["von"]}


@app.route("/ausgleich")
def ausgleich():
    conf = ausgleich_conf()
    if not personen_aktiv():
        return render_template("ausgleich.html", aktiv="ausgleich", modus="keine_personen")
    personen_liste = db().execute("SELECT id, name FROM personen ORDER BY name").fetchall()
    if not conf:
        return render_template("ausgleich.html", aktiv="ausgleich", modus="einrichten", personen=personen_liste,
                               kats_alle=[k for k in ALLE_KATEGORIEN if k not in (FUER_ANDEREN, "Gehalt", "Einnahmen", "Sparen", "Umbuchung", "Unkategorisiert") + AUSGLEICH_NIE],
                               kats_an=AUSGLEICH_KATS, faktor=64, conf=None, ist_admin=ist_admin())
    if not ausgleich_darf(conf):
        if not ist_admin():
            abort(403)
        return render_template("ausgleich.html", aktiv="ausgleich", modus="fremd", conf=conf)
    monate_ = ausgleich_monate(conf)
    m = request.args.get("m", "")
    if not re.fullmatch(r"\d{4}-\d{2}", m) or m not in monate_:
        m = date.today().strftime("%Y-%m") if date.today().strftime("%Y-%m") in monate_ else monate_[-1]
    erg, z = ausgleich_monat(conf, m)
    ich = g.person["id"]
    i = monate_.index(m)
    verlauf = []
    for mm in monate_:
        if conf["start"] and mm < conf["start"] or mm >= date.today().strftime("%Y-%m"):
            continue
        e2, z2 = ausgleich_monat(conf, mm)
        verlauf.append({"monat": mm, "label": monat_label(mm), "betrag": e2["betrag"], "von": e2["von"], "an": e2["an"],
                        "bezahlt": bool(z2 and z2["status"] == "bezahlt"), "ich_zahle": e2["von_id"] == ich})
    return render_template("ausgleich.html", aktiv="ausgleich", modus="ansicht", conf=conf, erg=erg, z=z, m=m, label=monat_label(m),
                           monate=monate_[::-1], vor=monate_[i - 1] if i > 0 else None, nach=monate_[i + 1] if i + 1 < len(monate_) else None,
                           laeuft=m >= date.today().strftime("%Y-%m"), bezahlt=bool(z and z["status"] == "bezahlt"),
                           ich=ich, verlauf=verlauf[::-1], faktor_monat=(z["faktor"] if z and z["faktor"] is not None else None),
                           kats_alle=[k for k in ALLE_KATEGORIEN if k not in (FUER_ANDEREN, "Gehalt", "Einnahmen", "Sparen", "Umbuchung", "Unkategorisiert") + AUSGLEICH_NIE],
                           personen=personen_liste, lang_datum=lang_datum, ist_admin=ist_admin(), kats_an=conf["kats"])


@app.route("/ausgleich/einstellungen", methods=["POST"])
def ausgleich_einstellungen():
    if not personen_aktiv() or not g.get("person"):
        abort(403)
    conf = ausgleich_conf()
    if conf and not (ausgleich_darf(conf) or ist_admin()):
        abort(403)
    a, b = request.form.get("a", ""), request.form.get("b", "")
    ids = {str(r[0]) for r in db().execute("SELECT id FROM personen")}
    if a not in ids or b not in ids or a == b:
        flash(tr("Bitte zwei verschiedene Personen wählen."))
        return redirect(url_for("ausgleich"))
    try:
        faktor = float(request.form.get("faktor", "").replace(",", "."))
    except ValueError:
        faktor = -1
    if not 0 <= faktor <= 100:
        flash(tr("Der Anteil muss zwischen 0 und 100 % liegen."))
        return redirect(url_for("ausgleich"))
    kats = [k for k in request.form.getlist("kats") if k in ALLE_KATEGORIEN and k != FUER_ANDEREN and k not in AUSGLEICH_NIE]
    einst_setzen("ausgleich_a", a)
    einst_setzen("ausgleich_b", b)
    einst_setzen("ausgleich_faktor", round(faktor, 2))
    einst_setzen("ausgleich_kats", json.dumps(kats))
    if not einst("ausgleich_start"):
        einst_setzen("ausgleich_start", vormonat())   # ältere Monate gelten nicht als „offen“
    start = request.form.get("start", "")
    if re.fullmatch(r"\d{4}-\d{2}", start):
        einst_setzen("ausgleich_start", start)
    db().commit()
    flash(tr("Ausgleich gespeichert."))
    return redirect(url_for("ausgleich"))


def ausgleich_pruefen():
    conf = ausgleich_conf()
    if not ausgleich_darf(conf):
        abort(403)
    m = request.form.get("m", "")
    if not re.fullmatch(r"\d{4}-\d{2}", m):
        abort(400)
    return conf, m


@app.route("/ausgleich/faktor", methods=["POST"])
def ausgleich_faktor():
    conf, m = ausgleich_pruefen()
    z = db().execute("SELECT status FROM ausgleiche WHERE monat=?", (m,)).fetchone()
    if z and z["status"] == "bezahlt":
        flash(tr("Der Monat ist bereits als bezahlt eingefroren – erst wieder öffnen."))
        return redirect(url_for("ausgleich", m=m))
    roh = request.form.get("faktor", "").strip().replace(",", ".")
    val = None
    if roh:
        try:
            val = float(roh)
        except ValueError:
            val = -1
        if not 0 <= val <= 100:
            flash(tr("Der Anteil muss zwischen 0 und 100 % liegen."))
            return redirect(url_for("ausgleich", m=m))
    db().execute("INSERT INTO ausgleiche(monat, faktor) VALUES (?,?) ON CONFLICT(monat) DO UPDATE SET faktor=excluded.faktor", (m, val))
    db().commit()
    return redirect(url_for("ausgleich", m=m))


@app.route("/ausgleich/status", methods=["POST"])
def ausgleich_status():
    conf, m = ausgleich_pruefen()
    aktion = request.form.get("aktion")
    z = db().execute("SELECT * FROM ausgleiche WHERE monat=?", (m,)).fetchone()
    if aktion == "bezahlt":
        if m >= date.today().strftime("%Y-%m"):
            flash(tr("Der Monat läuft noch – abrechnen kannst du ihn ab dem 1. des Folgemonats."))
            return redirect(url_for("ausgleich", m=m))
        erg = ausgleich_rechnen(conf, m, z["faktor"] if z and z["faktor"] is not None else conf["faktor"])
        db().execute("""INSERT INTO ausgleiche(monat, faktor, status, betrag, von_id, an_id, bezahlt_am, snapshot) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(monat) DO UPDATE SET faktor=excluded.faktor, status=excluded.status, betrag=excluded.betrag, von_id=excluded.von_id,
            an_id=excluded.an_id, bezahlt_am=excluded.bezahlt_am, snapshot=excluded.snapshot""",
                     (m, erg["faktor"], "bezahlt", erg["betrag"], erg["von_id"], erg["an_id"], date.today().isoformat(), json.dumps(erg)))
        flash(tr("Ausgleich {m} als bezahlt eingefroren.", m=monat_label(m)))
    elif aktion == "offen":
        db().execute("UPDATE ausgleiche SET status='offen', snapshot=NULL, betrag=NULL, bezahlt_am=NULL WHERE monat=?", (m,))
        flash(tr("Ausgleich {m} wieder geöffnet (wird live berechnet).", m=monat_label(m)))
    db().commit()
    return redirect(url_for("ausgleich", m=m))


# Haus: Baukonto und Darlehen -------------------------------------------------------------
def haus_konten():
    return db().execute(f"SELECT * FROM konten k WHERE k.haus=1 AND {kin()} ORDER BY k.id").fetchall()


def haus_zugriff():
    return bool(haus_konten()) or ist_admin()


def monat_plus(m, n):
    y, mm = map(int, m.split("-"))
    t = y * 12 + mm - 1 + n
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def darlehen_plan(d, sonder, staende, extra_jahr=0.0, ab=None, monatlich=0.0):
    """Monatsweise Tilgungsplan: Zins = Restschuld × Sollzins / 12, Tilgung = Rate − Zins. Sondertilgungen mindern die Restschuld
    im Monat der Zahlung; ein eingetragener Restschuld-Stand (z. B. aus dem Jahreskontoauszug) ersetzt die Rechnung ab diesem Monat.
    Nach Ende der Zinsbindung gilt der „Folgezins“ (falls angegeben). extra_jahr: zusätzliche Sondertilgung jeden Dezember nach `ab`."""
    rest = d["betrag"]
    m = d["start"][:7]
    sm = defaultdict(float)
    for x in sonder:
        sm[x["datum"][:7]] += x["betrag"]
    am = {a["datum"][:7]: a["rest"] for a in sorted(staende, key=lambda a: a["datum"])}
    zb = d["zinsbindung_bis"][:7] if d["zinsbindung_bis"] else None
    plan, warnung = [], False
    for _ in range(12 * 70):
        if rest <= 0.005:
            break
        z = d["folgezins"] if (zb and m > zb and d["folgezins"] is not None) else d["zins"]
        zins = rest * z / 1200
        til = d["rate"] - zins
        if til <= 0:
            warnung = True
            break
        til = min(til, rest)
        rest -= til
        so = min(sm.get(m, 0.0), rest)
        rest -= so
        if monatlich and ab and m >= ab and sm.get(m, 0.0) == 0 and rest > 0:   # laufende monatliche Sondertilgung (Dauerauftrag)
            e = min(monatlich, rest)
            so += e
            rest -= e
        if extra_jahr and ab and m > ab and m[5:] == "12" and rest > 0:
            e = min(extra_jahr, rest)
            so += e
            rest -= e
        if m in am:
            rest = am[m]
        plan.append({"monat": m, "zins": zins, "tilgung": til, "sonder": so, "rest": max(rest, 0.0)})
        m = monat_plus(m, 1)
    return plan, warnung


def sonder_monatlich_auto(sonder):
    """Gleich hohe Sondertilgung in den letzten drei aufeinanderfolgenden Monaten = laufender Dauerauftrag."""
    je = defaultdict(float)
    for x in sonder:
        je[x["datum"][:7]] += x["betrag"]
    if not je:
        return None
    m3 = [monat_plus(max(je), -i) for i in (0, 1, 2)]
    w = [je.get(m, 0.0) for m in m3]
    return round(w[0], 2) if min(w) > 0 and (max(w) - min(w)) <= 0.01 * max(w) else None


def darlehen_auswerten(d, sonder, staende, extra=0.0):
    heute_m = date.today().strftime("%Y-%m")
    auto = sonder_monatlich_auto(sonder)
    mon = d["sonder_monatlich"] if d["sonder_monatlich"] is not None else (auto or 0.0)
    plan, warnung = darlehen_plan(d, sonder, staende, monatlich=mon, ab=heute_m)
    bis_heute = [p for p in plan if p["monat"] <= heute_m]
    rest_heute = bis_heute[-1]["rest"] if bis_heute else (d["betrag"] if d["start"][:7] > heute_m or not plan else 0.0)
    if plan and plan[-1]["monat"] < heute_m:
        rest_heute = 0.0
    jahre = {}
    for p in plan:
        j = jahre.setdefault(p["monat"][:4], {"jahr": p["monat"][:4], "zins": 0.0, "tilgung": 0.0, "sonder": 0.0, "rest": 0.0})
        j["zins"] += p["zins"]
        j["tilgung"] += p["tilgung"]
        j["sonder"] += p["sonder"]
        j["rest"] = p["rest"]
    zb = d["zinsbindung_bis"][:7] if d["zinsbindung_bis"] else None
    rest_zb = next((p["rest"] for p in plan if p["monat"] == zb), None) if zb else None
    if zb and rest_zb is None and plan and plan[-1]["monat"] < zb:
        rest_zb = 0.0
    punkte = [{"datum": monat_plus(d["start"][:7], -1) + "-28", "saldo": round(d["betrag"], 2)}] + \
             [{"datum": p["monat"] + "-28", "saldo": round(p["rest"], 2)} for p in plan]
    out = {"plan": plan, "warnung": warnung, "rest_heute": rest_heute, "getilgt": d["betrag"] - rest_heute,
           "prozent": (1 - rest_heute / d["betrag"]) * 100 if d["betrag"] else 0, "jahre": list(jahre.values()),
           "ende": plan[-1]["monat"] if plan and not warnung else None,
           "zins_bisher": sum(p["zins"] for p in bis_heute), "zins_gesamt": sum(p["zins"] for p in plan),
           "sonder_summe": sum(x["betrag"] for x in sonder), "rest_zb": rest_zb, "punkte": punkte,
           "gestartet": d["start"][:7] <= heute_m, "extra": None, "sonder_mon": mon, "sonder_mon_auto": d["sonder_monatlich"] is None and bool(auto)}
    if extra > 0 and plan and not warnung:
        p2, w2 = darlehen_plan(d, sonder, staende, extra, heute_m, mon)
        if p2 and not w2:
            m1, m2 = plan[-1]["monat"], p2[-1]["monat"]
            mon = (int(m1[:4]) - int(m2[:4])) * 12 + int(m1[5:]) - int(m2[5:])
            out["extra"] = {"betrag": extra, "ende": m2, "monate_frueher": mon,
                            "zins_gespart": out["zins_gesamt"] - sum(p["zins"] for p in p2),
                            "punkte": [{"datum": monat_plus(d["start"][:7], -1) + "-28", "saldo": round(d["betrag"], 2)}] +
                                      [{"datum": p["monat"] + "-28", "saldo": round(p["rest"], 2)} for p in p2]}
    return out


def sonder_sync_alle():
    """Sondertilgungen vom Darlehenskonto (Gutschriften mit „Sondertilg…“) automatisch übernehmen; gelöschte Buchungen entfernen."""
    db().execute("DELETE FROM darlehen_sonder WHERE buchung_id IS NOT NULL AND buchung_id NOT IN (SELECT id FROM buchungen)")
    for d in db().execute("SELECT id, konto_id FROM darlehen WHERE konto_id IS NOT NULL").fetchall():
        for b in db().execute("""SELECT id, datum, betrag FROM buchungen WHERE konto_id=? AND betrag > 0 AND
                (lower(zweck) LIKE '%sondertilg%' OR lower(gegenpartei) LIKE '%sondertilg%')
                AND id NOT IN (SELECT buchung_id FROM darlehen_sonder WHERE buchung_id IS NOT NULL)""", (d["konto_id"],)).fetchall():
            db().execute("INSERT INTO darlehen_sonder(darlehen_id, datum, betrag, notiz, buchung_id) VALUES (?,?,?,?,?)",
                         (d["id"], b["datum"], b["betrag"], "vom Darlehenskonto", b["id"]))
    db().commit()


def darlehen_aus_konto(konto_id):
    """Legt zu einem Darlehenskonto ohne Darlehen automatisch eines an – aus den importierten Buchungen:
    Name aus der Kontobezeichnung, Anfangsstand = Restschuld vor der ersten Buchung, Rate = übliche Tilgungsbuchung,
    Restschuld = Kontostand der Bank. Sollzins und Zinsbindung stehen nicht in der Datei (Zins 0 = „bitte eintragen“)."""
    k = db().execute("SELECT * FROM konten WHERE id=? AND typ='darlehen'", (konto_id,)).fetchone()
    if not k or db().execute("SELECT 1 FROM darlehen WHERE konto_id=?", (konto_id,)).fetchone():
        return None
    ersten = db().execute("SELECT MIN(datum) d, MAX(datum) m FROM buchungen WHERE konto_id=?", (konto_id,)).fetchone()
    if not ersten["d"]:
        return None
    vor = (date.fromisoformat(ersten["d"]) - date.resolution).isoformat()
    s0 = saldo_am(konto_id, vor)
    letzter = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum DESC LIMIT 1", (konto_id,)).fetchone()
    betrag = abs(s0) if s0 else (abs(letzter["saldo"]) if letzter else 0.0)
    if betrag <= 0:
        return None
    je_monat = db().execute("""SELECT substr(datum,1,7) m, SUM(betrag) s FROM buchungen WHERE konto_id=? AND betrag > 0
        AND (lower(gegenpartei) LIKE '%teilzahlung%' OR lower(gegenpartei) LIKE '%tilgung%' OR lower(zweck) LIKE '%tilgung%')
        AND lower(gegenpartei || ' ' || zweck) NOT LIKE '%sondertilg%' GROUP BY m ORDER BY m DESC LIMIT 3""", (konto_id,)).fetchall()
    # mehrere Tilgungsbuchungen im Monat (z. B. zwei Zahler) ergeben zusammen die Rate
    rate = round(statistics.median([r["s"] for r in je_monat]), 2) if je_monat else 0.0
    name = k["name"]
    neu_id = db().execute("INSERT INTO darlehen(name, betrag, zins, rate, start, konto_id, notiz) VALUES (?,?,?,?,?,?,?)",
                          (name, round(betrag, 2), 0.0, rate, ersten["d"][:7] + "-01", konto_id,
                           "automatisch aus dem Import angelegt – Sollzins und Zinsbindung bitte ergänzen")).lastrowid
    if letzter:
        db().execute("INSERT OR REPLACE INTO darlehen_staende(darlehen_id, datum, rest) VALUES (?,?,?)",
                     (neu_id, letzter["datum"], abs(letzter["saldo"])))
    db().commit()
    sonder_sync_alle()
    return name


def schluessel_frei(b, darlehen):
    """Schon als Sondertilgung erfasst (gleiches Datum und gleicher Betrag, auch aus der Gegenbuchung)?"""
    return not any(abs(s["betrag"] - abs(b["betrag"])) < 0.005 and s["datum"] == b["datum"] for x in darlehen for s in x["sonder"])


def zahl_oder_none(text):
    return zahl(text) if (text or "").strip() else None


@app.route("/haus")
def haus():
    if not haus_zugriff():
        abort(403)
    sonder_sync_alle()
    alle_haus = haus_konten()
    konten = [k for k in alle_haus if k["typ"] != "darlehen"]
    dkonten = {k["id"]: k for k in alle_haus if k["typ"] == "darlehen"}
    heute = date.today()
    heute_m = heute.strftime("%Y-%m")
    ids = [k["id"] for k in konten]
    idlist = ",".join(str(i) for i in ids) or "-1"
    # Kontostände und Verlauf
    stand, reihen = [], []
    for k in konten:
        st, ha = konto_stand(k, heute.isoformat())
        stand.append({"id": k["id"], "name": k["name"], "stand": st, "hinweis": ha})
        anker = [{"datum": r["datum"], "saldo": r["saldo"]} for r in
                 db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum", (k["id"],))]
        txs = [(r["datum"], r["betrag"]) for r in db().execute("SELECT datum, betrag FROM buchungen WHERE konto_id=?", (k["id"],))]
        r_ = rekonstruiere(anker, txs) if k["typ"] != "depot" else anker
        if r_:
            reihen.append(r_)
    verlauf = (reihen[0] if len(reihen) == 1 else gesamt_verlauf(reihen)) if reihen else []
    konto_summe = sum(s_["stand"] for s_ in stand if s_["stand"] is not None)
    # Kosten der letzten 12 vollständigen Monate
    erster = db().execute(f"SELECT MIN(substr(datum,1,7)) m FROM buchungen WHERE konto_id IN ({idlist})").fetchone()["m"]
    monate_ = []
    if erster:
        m = erster
        while m < heute_m:
            monate_.append(m)
            m = naechster_monat(m)
    fenster = monate_[-12:] or ([heute_m] if erster else [])
    n = max(1, len(fenster))
    kosten, einzahl = [], 0.0
    if fenster:
        ph = ",".join("?" * len(fenster))
        for r in db().execute(f"""SELECT kategorie, SUM(betrag) s FROM buchungen WHERE konto_id IN ({idlist}) AND betrag < 0
                AND substr(datum,1,7) IN ({ph}) GROUP BY kategorie ORDER BY s""", fenster):
            kosten.append({"name": r["kategorie"], "summe": -r["s"]})
        einzahl = db().execute(f"SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id IN ({idlist}) AND betrag > 0 AND substr(datum,1,7) IN ({ph})",
                               fenster).fetchone()[0]
    kosten_summe = sum(k_["summe"] for k_ in kosten)
    letzte = db().execute(f"""SELECT b.*, k.name konto FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE b.konto_id IN ({idlist}) ORDER BY b.datum DESC, b.id DESC LIMIT 15""").fetchall()
    # Darlehen
    extra_arg = {}
    for key, val in request.args.items():
        if key.startswith("extra_") and key[6:].isdigit():
            v = zahl(val)
            if v and v > 0:
                extra_arg[int(key[6:])] = v
    darlehen = []
    for d in db().execute("SELECT * FROM darlehen ORDER BY id").fetchall():
        sonder = db().execute("SELECT * FROM darlehen_sonder WHERE darlehen_id=? ORDER BY datum", (d["id"],)).fetchall()
        staende = db().execute("SELECT * FROM darlehen_staende WHERE darlehen_id=? ORDER BY datum", (d["id"],)).fetchall()
        dk = dkonten.get(d["konto_id"])
        bank, buchungen_d = None, []
        if dk:
            r_ = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum DESC LIMIT 1", (dk["id"],)).fetchone()
            bank = {"datum": r_["datum"], "rest": abs(r_["saldo"])} if r_ else None
            buchungen_d = db().execute("SELECT * FROM buchungen WHERE konto_id=? ORDER BY datum DESC, id DESC LIMIT 12", (dk["id"],)).fetchall()
        darlehen.append({"d": d, "sonder": sonder, "staende": staende, "konto": dk, "bank": bank, "buchungen": buchungen_d,
                         **darlehen_auswerten(d, sonder, staende, extra_arg.get(d["id"], 0.0))})
        if bank:   # maßgeblich ist, was die Bank nennt – nicht die eigene Rechnung
            x_ = darlehen[-1]
            x_["rest_heute"] = bank["rest"]
            x_["getilgt"] = d["betrag"] - bank["rest"]
            x_["prozent"] = (1 - bank["rest"] / d["betrag"]) * 100 if d["betrag"] else 0
    belegt = {r[0] for r in db().execute("SELECT buchung_id FROM darlehen_sonder WHERE buchung_id IS NOT NULL")}
    alle_ids = ",".join(str(k["id"]) for k in alle_haus) or "-1"
    nein = {r[0] for r in db().execute("SELECT schluessel FROM sonder_nein")}
    gesehen, vorschlaege = set(), []
    for b in (db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, k.typ FROM buchungen b JOIN konten k ON k.id=b.konto_id
            WHERE b.konto_id IN ({alle_ids}) AND (lower(b.zweck) LIKE '%sondertilg%' OR lower(b.gegenpartei) LIKE '%sondertilg%')
            ORDER BY b.datum DESC, (k.typ='darlehen') DESC""") if darlehen else []):
        schluessel = (b["datum"], round(abs(b["betrag"]), 2))     # Baukonto und Darlehenskonto buchen dieselbe Zahlung
        if b["id"] in belegt or schluessel in gesehen or f"{schluessel[0]}|{schluessel[1]}" in nein:
            continue
        gesehen.add(schluessel)
        vorschlaege.append(b)
    vorschlaege = [b for b in vorschlaege if schluessel_frei(b, darlehen)]
    rest_summe = sum(x["rest_heute"] for x in darlehen)
    rate_summe = sum(x["d"]["rate"] for x in darlehen if x["gestartet"] and x["rest_heute"] > 0.005)
    anteile = []
    if personen_aktiv():
        gespeichert = {r["person_id"]: r for r in db().execute("SELECT * FROM haus_anteile")}
        wert = zahl(einst("haus_wert", "")) if einst("haus_wert", "") else None
        for p in db().execute("SELECT id, name FROM personen ORDER BY name"):
            a = gespeichert.get(p["id"])
            e, dl = (a["eigentum"], a["darlehen"]) if a else (0.0, 0.0)
            anteile.append({"id": p["id"], "name": p["name"], "eigentum": e, "darlehen": dl, "rest": rest_summe * dl / 100,
                            "rate": rate_summe * dl / 100, "konto": konto_summe * dl / 100,
                            "eigenkapital": (wert * e / 100 - rest_summe * dl / 100) if wert else None})
    return render_template("haus.html", aktiv="haus", anteile=anteile, haus_wert=einst("haus_wert", ""), anteile_summe=(sum(a["eigentum"] for a in anteile), sum(a["darlehen"] for a in anteile)),
                           konten=konten, stand=stand, konto_summe=konto_summe, verlauf=verlauf,
                           kosten=kosten, kosten_summe=kosten_summe, einzahl=einzahl, n=n, fenster=fenster, letzte=letzte,
                           darlehen=darlehen, vorschlaege=vorschlaege, rest_summe=rest_summe, rate_summe=rate_summe, nein_anzahl=len(nein),
                           lang_datum=lang_datum, monat_label=monat_label, heute=heute.isoformat(), extra_arg=extra_arg, dkonten=list(dkonten.values()),
                           ohne_darlehen=[k for k in dkonten.values() if not any(x["d"]["konto_id"] == k["id"] for x in darlehen)])


def haus_pruefen():
    if not haus_zugriff():
        abort(403)


@app.route("/haus/anteile", methods=["POST"])
def haus_anteile():
    haus_pruefen()
    if not personen_aktiv():
        abort(404)
    f = request.form
    try:
        werte = []
        for p in db().execute("SELECT id FROM personen"):
            e, dl = zahl_oder_none(f.get(f"e_{p['id']}")) or 0.0, zahl_oder_none(f.get(f"d_{p['id']}")) or 0.0
            if not (0 <= e <= 100 and 0 <= dl <= 100):
                raise ValueError(tr("Anteile müssen zwischen 0 und 100 % liegen."))
            werte.append((p["id"], e, dl))
        wert = f.get("wert", "").strip()
        if wert and (zahl(wert) is None or zahl(wert) < 0):
            raise ValueError(tr("Bitte einen gültigen Immobilienwert eingeben."))
        for w in werte:
            db().execute("INSERT OR REPLACE INTO haus_anteile(person_id, eigentum, darlehen) VALUES (?,?,?)", w)
        einst_setzen("haus_wert", wert)
        db().commit()
        flash(tr("Anteile gespeichert."))
    except ValueError as e:
        db().rollback()
        flash(str(e))
    return redirect(url_for("haus"))


@app.route("/haus/aus_konto", methods=["POST"])
def haus_aus_konto():
    haus_pruefen()
    kid = int(request.form.get("konto", "0") or 0)
    if kid not in [k["id"] for k in haus_konten()]:
        abort(404)
    name = darlehen_aus_konto(kid)
    flash(tr("Darlehen „{n}“ aus den Buchungen angelegt. Bitte Sollzins und Zinsbindung ergänzen und die Werte prüfen.", n=name) if name
          else tr("Aus diesem Konto lässt sich noch kein Darlehen ableiten (Buchungen und Kontostand importieren)."))
    return redirect(url_for("haus") + "#darlehen")


@app.route("/haus/darlehen", methods=["POST"])
def haus_darlehen():
    haus_pruefen()
    f = request.form
    aktion = f.get("aktion")
    try:
        if aktion == "loeschen":
            did = int(f["id"])
            for t in ("darlehen_sonder", "darlehen_staende"):
                db().execute(f"DELETE FROM {t} WHERE darlehen_id=?", (did,))
            db().execute("DELETE FROM darlehen WHERE id=?", (did,))
            flash(tr("Darlehen gelöscht."))
        elif aktion in ("anlegen", "aendern"):
            name = f.get("name", "").strip()
            betrag, zins = zahl_oder_none(f.get("betrag")), zahl_oder_none(f.get("zins"))
            rate, tilg = zahl_oder_none(f.get("rate")), zahl_oder_none(f.get("tilgung"))
            start = f.get("start", "")
            date.fromisoformat(start)
            zb = f.get("zinsbindung_bis", "").strip() or None
            if zb:
                date.fromisoformat(zb)
            folge = zahl_oder_none(f.get("folgezins"))
            if not name or not betrag or betrag <= 0 or zins is None or not 0 <= zins <= 25:
                raise ValueError(tr("Bitte Name, Darlehensbetrag und Sollzins (0–25 %) angeben."))
            if not rate and tilg is not None:
                rate = betrag * (zins + tilg) / 1200      # Rate aus anfänglicher Tilgung (Annuität)
            if not rate or rate <= 0:
                raise ValueError(tr("Bitte die monatliche Rate oder die anfängliche Tilgung in % angeben."))
            if rate <= betrag * zins / 1200:
                raise ValueError(tr("Die Rate deckt nicht einmal die Zinsen – das Darlehen würde nie getilgt."))
            kid = f.get("konto", "")
            kid = int(kid) if kid.isdigit() and int(kid) in [k["id"] for k in haus_konten() if k["typ"] == "darlehen"] else None
            sm_ = zahl_oder_none(f.get("sonder_monatlich"))
            werte = (name, betrag, zins, round(rate, 2), start, zb, folge, f.get("notiz", "").strip()[:200] or None, kid, sm_)
            if aktion == "anlegen":
                neu_id = db().execute("INSERT INTO darlehen(name, betrag, zins, rate, start, zinsbindung_bis, folgezins, notiz, konto_id, sonder_monatlich) VALUES (?,?,?,?,?,?,?,?,?,?)", werte).lastrowid
                flash(tr("Darlehen „{n}“ angelegt.", n=name))
                if kid:
                    r_ = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum DESC LIMIT 1", (kid,)).fetchone()
                    if r_:
                        db().execute("INSERT OR REPLACE INTO darlehen_staende(darlehen_id, datum, rest) VALUES (?,?,?)", (neu_id, r_["datum"], abs(r_["saldo"])))
            else:
                db().execute("""UPDATE darlehen SET name=?, betrag=?, zins=?, rate=?, start=?, zinsbindung_bis=?, folgezins=?, notiz=?, konto_id=?, sonder_monatlich=? WHERE id=?""",
                             werte + (int(f["id"]),))
                flash(tr("Darlehen gespeichert."))
            if kid:   # bereits importierter Kontostand des Darlehenskontos gilt gleich als aktueller Restschuld-Stand
                r_ = db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum DESC LIMIT 1", (kid,)).fetchone()
                if r_:
                    darlehen_stand_setzen(kid, r_["datum"], abs(r_["saldo"]))
        db().commit()
    except ValueError as e:
        db().rollback()
        flash(str(e) if str(e) and not str(e).startswith("Invalid isoformat") else tr("Bitte gültige Daten eingeben (Datum, Zahlen)."))
    return redirect(url_for("haus") + "#darlehen")


@app.route("/haus/sonder", methods=["POST"])
def haus_sonder():
    haus_pruefen()
    f = request.form
    aktion = f.get("aktion")
    try:
        if aktion == "loeschen":
            db().execute("DELETE FROM darlehen_sonder WHERE id=?", (int(f["id"]),))
        elif aktion == "neu":
            betrag = zahl(f.get("betrag", ""))
            date.fromisoformat(f.get("datum", ""))
            if not betrag or betrag <= 0:
                raise ValueError(tr("Bitte einen Betrag eingeben."))
            db().execute("INSERT INTO darlehen_sonder(darlehen_id, datum, betrag, notiz) VALUES (?,?,?,?)",
                         (int(f["darlehen"]), f["datum"], betrag, f.get("notiz", "").strip()[:200] or None))
        elif aktion == "nein":
            b = db().execute(f"SELECT datum, betrag FROM buchungen b WHERE id=? AND {kin('b.konto_id')}", (int(f["buchung"]),)).fetchone()
            if not b:
                abort(404)
            db().execute("INSERT OR REPLACE INTO sonder_nein(schluessel) VALUES (?)", (f"{b['datum']}|{round(abs(b['betrag']), 2)}",))
        elif aktion == "nein_zurueck":
            db().execute("DELETE FROM sonder_nein")
        elif aktion == "buchung":
            b = db().execute(f"SELECT id, datum, betrag FROM buchungen b WHERE id=? AND {kin('b.konto_id')}", (int(f["buchung"]),)).fetchone()
            if not b:
                abort(404)
            db().execute("INSERT INTO darlehen_sonder(darlehen_id, datum, betrag, notiz, buchung_id) VALUES (?,?,?,?,?)",
                         (int(f["darlehen"]), b["datum"], abs(b["betrag"]), "aus Buchung übernommen", b["id"]))
        db().commit()
    except ValueError:
        db().rollback()
        flash(tr("Bitte Datum und Betrag prüfen."))
    return redirect(url_for("haus") + "#darlehen")


@app.route("/haus/stand", methods=["POST"])
def haus_stand():
    haus_pruefen()
    f = request.form
    try:
        if f.get("aktion") == "loeschen":
            db().execute("DELETE FROM darlehen_staende WHERE id=?", (int(f["id"]),))
        else:
            rest = zahl(f.get("rest", ""))
            date.fromisoformat(f.get("datum", ""))
            if rest is None or rest < 0:
                raise ValueError
            db().execute("INSERT OR REPLACE INTO darlehen_staende(darlehen_id, datum, rest) VALUES (?,?,?)", (int(f["darlehen"]), f["datum"], rest))
        db().commit()
    except ValueError:
        db().rollback()
        flash(tr("Bitte Datum und Restschuld prüfen."))
    return redirect(url_for("haus") + "#darlehen")


@app.route("/topf_setzen", methods=["POST"])
def topf_setzen():
    bid = int(request.form["id"])
    t = request.form.get("topf", "")
    eigene = ",".join(map(str, kids())) or "-1"
    if t.isdigit() and int(t) in [x["id"] for x in topf_optionen()]:
        n = db().execute(f"UPDATE buchungen SET topf_id=?, topf_manuell=1 WHERE id=? AND konto_id IN ({eigene})", (int(t), bid)).rowcount
    elif request.form.get("fest"):  # ausdrücklich aus dem Topf entfernt: Regeln ordnen sie nicht wieder zu
        n = db().execute(f"UPDATE buchungen SET topf_id=NULL, topf_manuell=1 WHERE id=? AND konto_id IN ({eigene})", (bid,)).rowcount
    else:  # "kein Topf": Regeln dürfen wieder zuordnen
        n = db().execute(f"UPDATE buchungen SET topf_id=NULL, topf_manuell=0 WHERE id=? AND konto_id IN ({eigene})", (bid,)).rowcount
    if not n:
        abort(404)
    db().commit()
    return jsonify(ok=True)


@app.route("/vermoegen/notgroschen", methods=["POST"])
def notgroschen_ausgaben():
    v = zahl(request.form.get("betrag", ""))
    if request.form.get("zurueck") or not v:
        einst_setzen("notg_ausgaben", "")
        flash(tr("Notgroschen rechnet wieder mit den Ausgaben aus den Buchungen."))
    elif v > 0:
        einst_setzen("notg_ausgaben", str(v))
        flash(tr("Eigene monatliche Ausgaben für den Notgroschen gespeichert."))
    db().commit()
    return redirect(url_for("vermoegen"))


VERM_REIHENFOLGE = {"giro": 0, "tagesgeld": 1, "depot": 2, "darlehen": 4}
AUSBLICK_RENDITE, AUSBLICK_ZINS, AUSBLICK_INFLATION = 5.0, 2.0, 2.0   # Standard-Annahmen in % pro Jahr (Depot, Tagesgeld, Inflation)


def ausblick_werte(aktuell, sparen_perioden):
    """Startwerte und Annahmen für den Vermögens-Ausblick. Eigene Werte (Einstellung „ausblick“) haben Vorrang.
    Sparrate: Median von „Sparen“ der letzten vollständigen Perioden. Anteil fürs Depot: wie stark der Einstand
    der Depots in den letzten 12 Monaten pro Monat gewachsen ist (= tatsächlich investiertes Geld)."""
    rate = max(0.0, statistics.median(sparen_perioden)) if sparen_perioden else 0.0
    depots = [a for a in aktuell if a["typ"] == "depot"]
    zuwachs, gemessen = 0.0, False
    for a in depots:
        e = a.get("einstand") or []
        if len(e) < 2:
            continue
        ab = (date.fromisoformat(e[-1]["datum"]) - timedelta(days=365)).isoformat()
        start = next(p for p in e if p["datum"] >= ab)
        tage = (date.fromisoformat(e[-1]["datum"]) - date.fromisoformat(start["datum"])).days
        if tage >= 28:
            zuwachs += max(0.0, e[-1]["saldo"] - start["saldo"]) / (tage / 30.44)
            gemessen = True
    rate = max(rate, zuwachs)     # Sparpläne, die nicht als „Sparen“ gebucht sind, trotzdem mitzählen
    if not depots:
        anteil = 0.0
    elif gemessen:
        anteil = min(1.0, zuwachs / rate) if rate > 0 else 0.0
    else:
        anteil = 0.5
    auto = {"sparrate": round(rate, 2), "anteil": round(anteil * 100), "rendite": AUSBLICK_RENDITE, "zins": AUSBLICK_ZINS,
            "inflation": AUSBLICK_INFLATION}
    gespeichert = ausblick_gespeichert()
    try:
        eigen = {k: float(v) for k, v in gespeichert.items() if k in auto}
    except (ValueError, TypeError):
        eigen = {}
    rente = gespeichert.get("rente") if rente_gueltig(gespeichert.get("rente")) else None
    start = {"depot": 0.0, "spar": 0.0, "rest": 0.0}
    for a in aktuell:
        topf = "depot" if a["typ"] == "depot" else "spar" if a["typ"] == "tagesgeld" else "rest"
        start[topf] += a["saldo"] or 0
    return dict(auto, **eigen, auto=auto, eigen=bool(eigen), hat_depot=bool(depots), heute=date.today().isoformat(),
                rente=rente, start={k: round(v, 2) for k, v in start.items()})


def ausblick_gespeichert():
    """Gespeicherte Ausblick-Einstellungen: eigene Annahmen und der Rentenbeginn („rente“, JJJJ-MM)."""
    try:
        werte = json.loads(einst("ausblick", "") or "{}")
    except ValueError:
        return {}
    return werte if isinstance(werte, dict) else {}


def rente_gueltig(wert):
    """Rentenbeginn als JJJJ-MM, frühestens dieser Monat und höchstens 60 Jahre in der Zukunft."""
    if not isinstance(wert, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", wert):
        return False
    heute = date.today()
    return f"{heute.year:04d}-{heute.month:02d}" <= wert <= f"{heute.year + 60:04d}-12"


@app.route("/vermoegen/ausblick", methods=["POST"])
def ausblick_speichern():
    rente = ausblick_gespeichert().get("rente")
    if request.form.get("zurueck"):       # Annahmen zurücksetzen, der Rentenbeginn bleibt
        einst_setzen("ausblick", json.dumps({"rente": rente}) if rente_gueltig(rente) else "")
        flash(tr("Ausblick rechnet wieder mit den automatisch ermittelten Werten."))
    else:
        grenzen = {"sparrate": (0, 1e7), "anteil": (0, 100), "rendite": (-50, 50), "zins": (-10, 20), "inflation": (-5, 20)}
        werte = {}
        for k, (lo, hi) in grenzen.items():
            v = zahl(request.form.get(k, ""))
            if v is not None:
                if not lo <= v <= hi:
                    flash(tr("Bitte die Werte für den Ausblick prüfen."))
                    return redirect(url_for("vermoegen") + "#ausblick")
                auto = zahl(request.form.get("auto_" + k, ""))
                if auto is None or abs(v - auto) > 0.005:   # unveränderte Werte bleiben automatisch
                    werte[k] = v
        rente = (request.form.get("rente") or "").strip()
        m = re.fullmatch(r"(\d{1,2})[./](\d{4})", rente)     # Browser ohne Monatsfeld: MM.JJJJ
        if m:
            rente = f"{m.group(2)}-{int(m.group(1)):02d}"
        if rente:
            if not rente_gueltig(rente):
                flash(tr("Bitte einen Rentenbeginn zwischen heute und in 60 Jahren eingeben."))
                return redirect(url_for("vermoegen") + "#ausblick")
            werte["rente"] = rente
        einst_setzen("ausblick", json.dumps(werte) if werte else "")
        flash(tr("Annahmen für den Ausblick gespeichert."))
    db().commit()
    return redirect(url_for("vermoegen") + "#ausblick")


@app.route("/vermoegen", methods=["GET", "POST"])
def vermoegen():
    if request.method == "POST":
        try:
            sal = zahl(request.form["saldo"])
            if sal is None:
                raise ValueError
            if int(request.form["konto"]) not in kids():
                abort(404)
            db().execute("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)",
                         (int(request.form["konto"]), request.form["datum"], sal))
            db().commit()
            flash(tr("Stand gespeichert."))
        except ValueError:
            flash(tr("Bitte einen gültigen Betrag eingeben (z. B. 12.345,67)."))
        return redirect(url_for("vermoegen"))
    # Bargeld zählt nicht zum Vermögen (eigene Seite „Bargeld“), sonst alle Konten außer denen vom Haus
    konten = sorted(db().execute(f"SELECT * FROM konten k WHERE typ != 'bargeld' AND {kein()} ORDER BY id").fetchall(),
                    key=lambda k: (VERM_REIHENFOLGE.get(k["typ"], 9), k["id"]))
    taeglich_ab = (date.today() - timedelta(days=400)).isoformat()
    reihen, aktuell = [], []
    for k in konten:
        anker = [{"datum": r["datum"], "saldo": r["saldo"]} for r in
                 db().execute("SELECT datum, saldo FROM salden WHERE konto_id=? ORDER BY datum", (k["id"],))]
        if k["typ"] in ("giro", "tagesgeld", "bargeld"):
            txs = [(r["datum"], r["betrag"]) for r in
                   db().execute("SELECT datum, betrag FROM buchungen WHERE konto_id=?", (k["id"],))]
            reihe = rekonstruiere(anker, txs, taeglich_ab)
        else:
            reihe = anker
        if reihe:
            reihen.append(reihe)
        a = {"id": k["id"], "name": k["name"], "typ": k["typ"], "reihe": reihe,
             "saldo": anker[-1]["saldo"] if anker else None, "datum": anker[-1]["datum"] if anker else None}
        if k["typ"] == "depot":
            a["einstand"] = [{"datum": r["datum"], "saldo": round(r["e"], 2)} for r in db().execute(
                """SELECT datum, SUM(einstand) e FROM depot_positionen WHERE konto_id=? GROUP BY datum
                   HAVING COUNT(einstand)=COUNT(*) AND e IS NOT NULL ORDER BY datum""", (k["id"],))]
            a["pos_datum"] = db().execute("SELECT MAX(datum) d FROM depot_positionen WHERE konto_id=?", (k["id"],)).fetchone()["d"]
            a["positionen"] = db().execute("SELECT * FROM depot_positionen WHERE datum=? AND konto_id=? ORDER BY wert DESC",
                                           (a["pos_datum"], k["id"])).fetchall() if a["pos_datum"] else []
            a["assets"] = [{"label": r["a"], "wert": round(r["w"], 2)} for r in db().execute(
                "SELECT assetklasse a, SUM(wert) w FROM depot_positionen WHERE datum=? AND konto_id=? GROUP BY a ORDER BY w DESC",
                (a["pos_datum"], k["id"]))] if a["pos_datum"] else []
            pos = a["positionen"]
            a["depot_wert"] = sum(p["wert"] for p in pos)
            a["depot_einstand"] = sum(p["einstand"] for p in pos) if pos and all(p["einstand"] is not None for p in pos) else None
        aktuell.append(a)
    summe = sum(a["saldo"] or 0 for a in aktuell)
    gesamt = gesamt_verlauf(reihen, taeglich_ab)
    verteilung = [{"label": konto_name(a["name"]), "wert": round(a["saldo"], 2)} for a in aktuell if a["saldo"] and a["saldo"] > 0]
    rows = giro_buchungen()
    _, pers = perioden("gehalt", rows)
    stats = perioden_stats(rows, pers)
    # Typische Monatsausgaben: Median der letzten bis zu 6 vollständigen Perioden. Der Median ist robust gegen
    # Einmalausgaben (z. B. Anschaffung, Sondertilgung), die einen Mittelwert stark nach oben ziehen würden.
    voll = [p for p in pers if not p["offen"] and not p["teil"]][-6:]
    werte = [stats[p["start"]]["ausgaben"] for p in voll]
    schnitt = statistics.median(werte) if werte else 0
    mittel = (sum(werte) / len(werte)) if werte else 0
    schnitt_auto = schnitt
    manuell = zahl(einst("notg_ausgaben", "") or "")
    if manuell and manuell > 0:      # eigener Wert statt der aus den Buchungen berechneten Ausgaben
        schnitt = mittel = manuell
    perioden_liste = [{"label": p["kurz"] + " – " + lang_datum(p["end"]), "wert": stats[p["start"]]["ausgaben"]} for p in voll]
    notg = [t for t in toepfe_liste() if t["notgroschen"]]
    tg = sum(t["stand"] for t in notg) if notg else next(
        (a["saldo"] for a in aktuell if a["typ"] == "tagesgeld" and a["saldo"] is not None), None)
    reichweite = (tg / schnitt) if (tg is not None and schnitt > 0) else None
    reichweite_mittel = (tg / mittel) if (tg is not None and mittel > 0) else None
    gross = max(werte) if werte else 0
    notg_konto = next((a["id"] for a in aktuell if a["typ"] == "tagesgeld"), None)  # Notgroschen-Karte steht dort

    def veraenderung(tage):
        if len(gesamt) < 2:
            return None
        ziel = (date.fromisoformat(gesamt[-1]["datum"]) - timedelta(days=tage)).isoformat()
        i = bisect.bisect_right([p["datum"] for p in gesamt], ziel)
        return round(gesamt[-1]["saldo"] - gesamt[i - 1]["saldo"], 2) if i else None

    ausblick = ausblick_werte(aktuell, [stats[p["start"]]["sparen"] for p in voll])
    daten = {"gesamt": gesamt, "verteilung": verteilung, "ausblick": ausblick,
             "konten": {a["id"]: {"punkte": a["reihe"], "einstand": a.get("einstand"), "assets": a.get("assets")} for a in aktuell}}
    return render_template("vermoegen.html", aktiv="verm", aktuell=aktuell, summe=summe, daten=daten, ausblick=ausblick,
                           konten=konten, heute=date.today().isoformat(), schnitt=schnitt, reichweite=reichweite,
                           notg_stand=tg, schnitt_auto=schnitt_auto, manuell=manuell if (manuell and manuell > 0) else None, perioden_liste=perioden_liste, mittel=mittel, reichweite_mittel=reichweite_mittel, anzahl=len(werte), gross=gross,
                           notg_konto=notg_konto, delta_monat=veraenderung(30), delta_jahr=veraenderung(365))

# Spartöpfe ---------------------------------------------------------------
def topf_ereignisse(t):
    """Betrag eines Topfes: Betrag/Anfangsbestand plus manuelle Einzahlungen und Entnahmen (Buchungen zählen nicht mit)."""
    ev = []
    for m in db().execute("SELECT datum, betrag, notiz FROM topf_bewegungen WHERE topf_id=?", (t["id"],)):
        ev.append((m["datum"], m["betrag"], m["notiz"] or "Manuelle Buchung"))
    if t["start"]:
        ev.append((min([t["angelegt"]] + [e[0] for e in ev]), t["start"], "Anfangsbestand"))
    return sorted(ev)


def topf_verlauf(ev):
    """Stand am Monatsende (bzw. heute) als Punkte für das Liniendiagramm."""
    if not ev:
        return []
    heute = date.today().isoformat()
    ende = max(ev[-1][0], heute)
    punkte, m = [], ev[0][0][:7]
    while m <= ende[:7]:
        d = min(monatsende(m), ende)
        punkte.append({"datum": d, "saldo": round(sum(b for dd, b, _ in ev if dd <= d), 2)})
        m = naechster_monat(m)
    return punkte


def toepfe_liste():
    res = []
    for t in db().execute("""SELECT t.*, k.name konto_name, k.typ konto_typ FROM toepfe t
            JOIN konten k ON k.id=t.konto_id WHERE """ + kin() + " ORDER BY t.id"):
        ev = topf_ereignisse(t)
        d = dict(t)
        d["ereignisse"] = ev
        d["buchungen"] = []
        d["stand"] = round(sum(e[1] for e in ev), 2)
        d["prozent"] = min(100, max(0, d["stand"] / t["ziel"] * 100)) if t["ziel"] else None
        res.append(d)
    return res


@app.route("/toepfe", methods=["GET", "POST"])
def toepfe_seite():
    if request.method == "POST":
        f, aktion = request.form, request.form.get("aktion")
        try:
            eigene_toepfe = [t["id"] for t in topf_optionen()]
            if aktion in ("anlegen", "aendern") and int(f["konto"]) not in kids():
                abort(404)
            if aktion in ("aendern", "loeschen", "bewegung") and int(f["id"]) not in eigene_toepfe:
                abort(404)
            if aktion == "anlegen":
                db().execute("INSERT INTO toepfe(name, konto_id, ziel, start, notgroschen, angelegt) VALUES (?,?,?,?,?,?)",
                             (f["name"].strip(), int(f["konto"]), zahl(f.get("ziel")), zahl(f.get("start")) or 0,
                              1 if f.get("notgroschen") else 0, date.today().isoformat()))
                flash(tr("Spartopf angelegt."))
            elif aktion == "aendern":
                db().execute("UPDATE toepfe SET name=?, konto_id=?, ziel=?, start=?, notgroschen=? WHERE id=?",
                             (f["name"].strip(), int(f["konto"]), zahl(f.get("ziel")), zahl(f.get("start")) or 0,
                              1 if f.get("notgroschen") else 0, int(f["id"])))
                flash(tr("Gespeichert."))
            elif aktion == "loeschen":
                tid = int(f["id"])
                db().execute("UPDATE buchungen SET topf_id=NULL, topf_manuell=0 WHERE topf_id=?", (tid,))
                db().execute("UPDATE regeln SET topf_id=NULL WHERE topf_id=?", (tid,))
                db().execute("DELETE FROM topf_bewegungen WHERE topf_id=?", (tid,))
                db().execute("DELETE FROM toepfe WHERE id=?", (tid,))
                flash(tr("Spartopf gelöscht. Zugeordnete Buchungen bleiben erhalten."))
            elif aktion == "bewegung":
                betrag = zahl(f["betrag"])
                if betrag is None:
                    raise ValueError(tr("Bitte einen Betrag eingeben."))
                db().execute("INSERT INTO topf_bewegungen(topf_id, datum, betrag, notiz) VALUES (?,?,?,?)",
                             (int(f["id"]), f["datum"], betrag, f.get("notiz", "").strip()))
                flash(tr("Bewegung gespeichert."))
            db().commit()
        except sqlite3.IntegrityError:
            flash(tr("Dieser Name ist schon vergeben."))
        except ValueError as e:
            flash(str(e))
        return redirect(url_for("toepfe_seite"))
    toepfe = toepfe_liste()
    alle_konten = db().execute(f"SELECT * FROM konten k WHERE {kin()} ORDER BY id").fetchall()
    belegt = {t["konto_id"] for t in toepfe}      # Konten mit bereits angelegten Töpfen bleiben wählbar
    konten = [k for k in alle_konten if topf_konto(k) or k["id"] in belegt]
    standard = next((k["id"] for k in konten if k["typ"] == "tagesgeld"), konten[0]["id"] if konten else None)
    je_konto = []
    for k in konten:
        eigene = [t for t in toepfe if t["konto_id"] == k["id"]]
        if not eigene:
            continue
        r = db().execute("SELECT saldo FROM salden WHERE konto_id=? ORDER BY datum DESC LIMIT 1", (k["id"],)).fetchone()
        saldo = r["saldo"] if r else None
        verteilt = sum(t["stand"] for t in eigene)
        je_konto.append({"id": k["id"], "name": k["name"], "saldo": saldo, "verteilt": verteilt,
                         "rest": (saldo - verteilt) if saldo is not None else None})
    ohne = 0
    daten = {"verteilung": [{"label": t["name"], "wert": t["stand"]} for t in toepfe if t["stand"] > 0],
             "verlauf": [{"name": t["name"], "punkte": topf_verlauf(t["ereignisse"])} for t in toepfe]}
    return render_template("toepfe.html", aktiv="toepfe", toepfe=toepfe, konten=konten, standard=standard,
                           je_konto=je_konto, ohne=ohne, daten=daten, heute=date.today().isoformat(),
                           summe=sum(t["stand"] for t in toepfe), lang_datum=lang_datum)


# Bargeld -------------------------------------------------------------------
def bargeld_konto(anlegen=False):
    """Das Bargeld-Konto der Person (wird beim ersten Buchen angelegt)."""
    k = db().execute(f"SELECT * FROM konten k WHERE typ='bargeld' AND {kin()} ORDER BY id LIMIT 1").fetchone()
    if k or not anlegen:
        return k
    name = "Bargeld"
    if g.get("person") and db().execute("SELECT 1 FROM konten WHERE name=?", (name,)).fetchone():
        name = f"Bargeld {g.person['name']}"
    nid = db().execute("INSERT INTO konten(name, typ, haus) VALUES (?,?,0)", (name, "bargeld")).lastrowid
    if g.get("person"):
        db().execute("INSERT OR IGNORE INTO person_konten(person_id, konto_id, einrechnen) VALUES (?,?,1)", (g.person["id"], nid))
    return db().execute("SELECT * FROM konten WHERE id=?", (nid,)).fetchone()


def bargeld_anker(kid):
    """Kontostand von Hand geführt: Summe aller Buchungen als einziger Stand (heute), damit Vermögen & Co. ihn kennen."""
    summe = db().execute("SELECT COALESCE(SUM(betrag),0) FROM buchungen WHERE konto_id=?", (kid,)).fetchone()[0]
    db().execute("DELETE FROM salden WHERE konto_id=?", (kid,))
    db().execute("INSERT INTO salden(konto_id, datum, saldo) VALUES (?,?,?)", (kid, date.today().isoformat(), round(summe, 2)))


@app.route("/bargeld", methods=["GET", "POST"])
def bargeld():
    heute = date.today().isoformat()
    if request.method == "POST":
        f, aktion = request.form, request.form.get("aktion")
        try:
            if aktion == "buchen":
                art = f.get("art")
                datum = f.get("datum") or heute
                date.fromisoformat(datum)
                betrag = zahl(f.get("betrag"))
                giro = None
                if art == "zu" and f.get("giro", "").isdigit():
                    giro = db().execute(f"SELECT * FROM buchungen b WHERE id=? AND {kin('b.konto_id')}", (int(f["giro"]),)).fetchone()
                    if not giro:
                        abort(404)
                    if betrag is None:
                        betrag = abs(giro["betrag"])
                if betrag is None or abs(betrag) < 0.005:
                    raise ValueError(tr("Bitte einen Betrag eingeben."))
                betrag = abs(betrag) * (1 if art == "zu" else -1)
                kat = f.get("kategorie") or ("Umbuchung" if art == "zu" else "Sonstiges")
                if giro:
                    kat = "Umbuchung"
                if kat not in ALLE_KATEGORIEN:
                    raise ValueError(tr("Unbekannte Kategorie."))
                text = (f.get("text") or "").strip() or (f"{tr('Abhebung')}: {giro['gegenpartei'] or giro['zweck'] or ''}".strip() if giro else ("Zubuchung" if art == "zu" else "Barzahlung"))
                k = bargeld_konto(anlegen=True)
                h = hashlib.sha256(f"bargeld|{k['id']}|{datetime.now().isoformat()}|{text}|{betrag}|{os.urandom(8).hex()}".encode()).hexdigest()
                db().execute("""INSERT INTO buchungen(konto_id, datum, gegenpartei, zweck, betrag, hash, kategorie, manuell, verknuepft)
                    VALUES (?,?,?,?,?,?,?,1,?)""", (k["id"], datum, text, "", betrag, h, kat, giro["id"] if giro else None))
                if giro:
                    db().execute("UPDATE buchungen SET kategorie='Umbuchung', manuell=1 WHERE id=?", (giro["id"],))
                bargeld_anker(k["id"])
                db().commit()
                flash(tr("Zugebucht" if art == "zu" else "Abgebucht") + f": {eur(abs(betrag))}" + (" – " + tr("die Zahlung vom Girokonto zählt jetzt als Umbuchung.") if giro else "."))
            elif aktion == "loeschen":
                k = bargeld_konto()
                b = db().execute("SELECT * FROM buchungen WHERE id=? AND konto_id=?", (int(f["id"]), k["id"] if k else -1)).fetchone()
                if not b:
                    abort(404)
                db().execute("DELETE FROM buchungen WHERE id=?", (b["id"],))
                if b["verknuepft"]:
                    db().execute(f"UPDATE buchungen SET manuell=0 WHERE id=? AND {kin('konto_id')}", (b["verknuepft"],))
                bargeld_anker(k["id"])
                db().commit()
                if b["verknuepft"]:
                    neu_zuordnen()
                flash(tr("Buchung gelöscht."))
        except ValueError as e:
            flash(str(e) or tr("Bitte Eingaben prüfen."))
        return redirect(url_for("bargeld"))
    k = bargeld_konto()
    rows = db().execute("SELECT * FROM buchungen WHERE konto_id=? ORDER BY datum DESC, id DESC LIMIT 200", (k["id"],)).fetchall() if k else []
    stand = round(sum(r["betrag"] for r in db().execute("SELECT betrag FROM buchungen WHERE konto_id=?", (k["id"],)))
                  , 2) if k else 0.0
    seit = (date.today() - timedelta(days=120)).isoformat()
    giro_buchungen = db().execute(f"""SELECT b.id, b.datum, b.gegenpartei, b.zweck, b.betrag, b.kategorie FROM buchungen b JOIN konten k ON k.id=b.konto_id
        WHERE k.typ='giro' AND k.haus=0 AND b.betrag<0 AND b.datum>=? AND {kin('b.konto_id')}
        AND b.id NOT IN (SELECT verknuepft FROM buchungen WHERE verknuepft IS NOT NULL)
        ORDER BY b.datum DESC, b.id DESC LIMIT 100""", (seit,)).fetchall()
    return render_template("bargeld.html", aktiv="bargeld", rows=rows, stand=stand, giro_buchungen=giro_buchungen,
                           kategorien=ALLE_KATEGORIEN, heute=heute, lang_datum=lang_datum)


PW_MIN = 6


def pw_hash(pw):
    return generate_password_hash(pw, method="pbkdf2:sha256:200000")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not personen_aktiv():
        return redirect(url_for("dashboard"))
    weiter = request.values.get("weiter", "")
    if not weiter.startswith("/") or weiter.startswith("//"):
        weiter = ""
    fehler = ""
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        schluessel = (request.remote_addr, name.lower())
        n, bis = _fehlversuche.get(schluessel, (0, 0))
        if n >= 5 and bis > datetime.now().timestamp():
            fehler = tr("Zu viele Versuche. Bitte eine Minute warten.")
        else:
            p = db().execute("SELECT * FROM personen WHERE name=?", (name,)).fetchone()
            if p and check_password_hash(p["pw_hash"], request.form.get("passwort", "")):
                _fehlversuche.pop(schluessel, None)
                wahl = session.get("sprache")
                session.clear()
                session["pid"] = p["id"]
                if wahl in SPRACHEN:      # auf der Anmeldeseite gewählte Sprache gilt ab jetzt für diese Person
                    db().execute("UPDATE personen SET sprache=? WHERE id=?", (wahl, p["id"]))
                    db().commit()
                session.permanent = True
                return redirect(weiter or url_for("dashboard"))
            _fehlversuche[schluessel] = (n + 1 if bis > datetime.now().timestamp() or n < 5 else 1, datetime.now().timestamp() + 60)
            fehler = tr("Name oder Passwort stimmt nicht.")
    return render_template("login.html", fehler=fehler, weiter=weiter, namen=[], aktiv="")


@app.route("/sprache", methods=["POST"])
def sprache_setzen():
    wahl = request.form.get("sprache")
    if wahl in SPRACHEN:
        session["sprache"] = wahl
        session.permanent = True
        if g.get("person"):
            db().execute("UPDATE personen SET sprache=? WHERE id=?", (wahl, g.person["id"]))
            db().commit()
    weiter = request.form.get("weiter", "")
    if not weiter.startswith("/") or weiter.startswith(("//", "/\\")):
        weiter = url_for("dashboard")
    return redirect(weiter)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/profil", methods=["GET", "POST"])
def profil():
    if not g.get("person"):
        return redirect(url_for("personen"))
    if request.method == "POST":
        f = request.form
        if not check_password_hash(g.person["pw_hash"], f.get("alt", "")):
            flash(tr("Das aktuelle Passwort stimmt nicht."))
        elif len(f.get("neu", "")) < PW_MIN or f.get("neu") != f.get("neu2"):
            flash(tr("Das neue Passwort muss mindestens {n} Zeichen haben und zweimal gleich eingegeben werden.", n=PW_MIN))
        else:
            db().execute("UPDATE personen SET pw_hash=? WHERE id=?", (pw_hash(f["neu"]), g.person["id"]))
            db().commit()
            flash(tr("Passwort geändert."))
        return redirect(url_for("profil"))
    konten = db().execute(f"SELECT name, typ FROM konten k WHERE {kin()} ORDER BY id").fetchall()
    return render_template("profil.html", aktiv="profil", konten=konten, pw_min=PW_MIN)


@app.route("/personen", methods=["GET", "POST"])
def personen():
    start = not personen_aktiv()          # Ersteinrichtung: noch niemand angelegt
    if not start and not ist_admin():
        abort(403)
    if request.method == "POST":
        f, aktion = request.form, request.form.get("aktion")
        try:
            if aktion == "anlegen":
                name, pw = f.get("name", "").strip(), f.get("passwort", "")
                if not name:
                    raise ValueError(tr("Bitte einen Namen eingeben."))
                if len(pw) < PW_MIN or pw != f.get("passwort2"):
                    raise ValueError(tr("Das Passwort muss mindestens {n} Zeichen haben und zweimal gleich eingegeben werden.", n=PW_MIN))
                cur = db().execute("INSERT INTO personen(name, pw_hash, admin) VALUES (?,?,?)",
                                   (name, pw_hash(pw), 1 if (start or f.get("admin")) else 0))
                if start:   # Erste Person: bekommt alle bisherigen Konten und ist gleich angemeldet
                    db().execute("INSERT INTO person_konten(person_id, konto_id, einrechnen) SELECT ?, id, 1 - haus FROM konten", (cur.lastrowid,))
                    session.clear()
                    session["pid"] = cur.lastrowid
                    session.permanent = True
                flash(tr("„{n}“ angelegt.", n=name) + (" " + tr("Du bist jetzt angemeldet; ab jetzt braucht jeder einen Login.") if start else ""))
            elif aktion == "speichern":
                pid = int(f["id"])
                name = f.get("name", "").strip()
                if not name:
                    raise ValueError(tr("Der Name darf nicht leer sein."))
                db().execute("UPDATE personen SET name=? WHERE id=?", (name, pid))
                if f.get("passwort"):
                    if len(f["passwort"]) < PW_MIN:
                        raise ValueError(tr("Das Passwort muss mindestens {n} Zeichen haben.", n=PW_MIN))
                    db().execute("UPDATE personen SET pw_hash=? WHERE id=?", (pw_hash(f["passwort"]), pid))
                admin = 1 if f.get("admin") else 0
                if not admin and db().execute("SELECT COUNT(*) FROM personen WHERE admin=1 AND id!=?", (pid,)).fetchone()[0] == 0:
                    raise ValueError(tr("Es muss mindestens einen Administrator geben."))
                db().execute("UPDATE personen SET admin=? WHERE id=?", (admin, pid))
                flash(tr("Gespeichert."))
            elif aktion == "loeschen":
                pid = int(f["id"])
                if pid == g.person["id"]:
                    raise ValueError(tr("Du kannst dich nicht selbst löschen."))
                db().execute("DELETE FROM person_konten WHERE person_id=?", (pid,))
                db().execute("DELETE FROM personen WHERE id=?", (pid,))
                flash(tr("Person gelöscht. Ihre Konten und Buchungen bleiben erhalten (nur die Zuordnung entfällt)."))
            elif aktion == "zuordnung":
                ids_p = [r[0] for r in db().execute("SELECT id FROM personen")]
                ids_k = [r[0] for r in db().execute("SELECT id FROM konten")]
                db().execute("DELETE FROM person_konten")
                for p in ids_p:
                    for k in ids_k:
                        if f.get(f"z_{p}_{k}"):
                            db().execute("INSERT INTO person_konten(person_id, konto_id, einrechnen) VALUES (?,?,?)",
                                         (p, k, 1 if f.get(f"e_{p}_{k}") else 0))
                flash(tr("Zuordnung gespeichert."))
            db().commit()
        except sqlite3.IntegrityError:
            db().rollback()
            flash(tr("Diesen Namen gibt es schon."))
        except ValueError as e:
            db().rollback()
            flash(str(e))
        return redirect(url_for("personen") if personen_aktiv() else url_for("personen"))
    rows = db().execute("SELECT * FROM personen ORDER BY name").fetchall()
    konten = db().execute("SELECT * FROM konten ORDER BY id").fetchall()
    zu = {(r[0], r[1]) for r in db().execute("SELECT person_id, konto_id FROM person_konten")}
    ein = {(r[0], r[1]) for r in db().execute("SELECT person_id, konto_id FROM person_konten WHERE einrechnen=1")}
    nicht_zugeordnet = [k for k in konten if not any((p["id"], k["id"]) in zu for p in rows)]
    return render_template("personen.html", aktiv="personen", start=start, rows=rows, konten=konten, zu=zu, ein=ein,
                           nicht_zugeordnet=nicht_zugeordnet, pw_min=PW_MIN)


@app.route("/konto/neu", methods=["POST"])
def konto_neu():
    name, typ = request.form["name"].strip(), request.form.get("typ", "tagesgeld")
    haus = 1 if request.form.get("haus") else 0
    if typ == "darlehen":
        haus = 1          # Darlehenskonten gehören zum Haus
    if name and typ in ("giro", "tagesgeld", "depot", "darlehen"):
        try:
            neu_k = db().execute("INSERT INTO konten(name, typ, haus) VALUES (?,?,?)", (name, typ, haus))
            if g.get("person"):
                db().execute("INSERT OR IGNORE INTO person_konten(person_id, konto_id, einrechnen) VALUES (?,?,?)",
                             (g.person["id"], neu_k.lastrowid, 0 if haus else 1))
            db().commit()
            flash(tr("Konto „{n}“ angelegt.", n=name))
        except sqlite3.IntegrityError:
            flash(tr("Ein Konto mit diesem Namen gibt es schon."))
    return redirect(request.referrer or url_for("import_seite"))


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/sicherung")
@admin_noetig
def sicherung():
    # Über eine temporäre Datei statt serialize(), das es erst ab Python 3.11 gibt
    import tempfile
    fd, pfad = tempfile.mkstemp(suffix=".tmp", dir=os.path.dirname(DB_PATH))
    os.close(fd)
    try:
        quelle = sqlite3.connect(DB_PATH)
        ziel = sqlite3.connect(pfad)
        quelle.backup(ziel)
        quelle.close()
        ziel.close()
        with open(pfad, "rb") as f:
            daten = f.read()
    finally:
        os.remove(pfad)
    return Response(daten, mimetype="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename=finanzen-{date.today().isoformat()}.db"})


@app.route("/datenbank/einspielen", methods=["POST"])
@admin_noetig
def datenbank_einspielen():
    """Eine heruntergeladene Datenbank (z. B. vom Mac) übernehmen. Die bisherige wird vorher gesichert."""
    f = request.files.get("datei")
    if not f or not f.filename:
        flash(tr("Bitte eine Datenbank-Datei (.db) auswählen."))
        return redirect(url_for("import_seite"))
    tmp = DB_PATH + ".upload"
    f.save(tmp)
    try:
        c = sqlite3.connect(tmp)
        tabellen = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        c.close()
        if not {"buchungen", "konten", "regeln"} <= tabellen:
            raise sqlite3.DatabaseError("keine Finanz-Datenbank")
    except sqlite3.Error:
        os.remove(tmp)
        flash(tr("Das ist keine gültige Datenbank dieser App."))
        return redirect(url_for("import_seite"))
    if os.path.exists(DB_PATH):
        ziel_dir = os.path.join(os.path.dirname(DB_PATH), "backup")
        os.makedirs(ziel_dir, exist_ok=True)
        vorher = sqlite3.connect(DB_PATH)
        kopie = sqlite3.connect(os.path.join(ziel_dir, f"vor-einspielen-{datetime.now():%Y%m%d-%H%M%S}.db"))
        vorher.backup(kopie)
        kopie.close()
        vorher.close()
    os.replace(tmp, DB_PATH)
    for ext in ("-wal", "-shm"):
        if os.path.exists(DB_PATH + ext):
            os.remove(DB_PATH + ext)
    init_db()
    flash(tr("Datenbank übernommen. Die bisherige Datenbank wurde vorher im Ordner backup gesichert."))
    return redirect(url_for("import_seite"))


@app.route("/update", methods=["POST"])
@admin_noetig
def update_einspielen():
    """Neue App-Version (ZIP) hochladen: Programmdateien werden ersetzt, Datenbank und Regeln bleiben unberührt."""
    import shutil, sys, threading, time, zipfile
    if not UPDATE_DIR:
        flash(tr("Updates per Upload sind nur im Server-Betrieb (Home-Assistant-Add-on) möglich."))
        return redirect(url_for("import_seite"))
    f = request.files.get("datei")
    if not f or not f.filename.lower().endswith(".zip"):
        flash(tr("Bitte die Update-ZIP auswählen."))
        return redirect(url_for("import_seite"))
    arbeit = UPDATE_DIR + ".neu"
    shutil.rmtree(arbeit, ignore_errors=True)
    os.makedirs(arbeit)
    try:
        z = zipfile.ZipFile(io.BytesIO(f.read()))
        namen = [n for n in z.namelist() if n.endswith("app.py")]
        if not namen:
            raise ValueError(tr("{d} fehlt", d="app.py"))
        wurzel = namen[0][: -len("app.py")]
        erlaubt = ("app.py", "VERSION", "templates/", "static/")
        for n in z.namelist():
            if not n.startswith(wurzel) or n.endswith("/"):
                continue
            rel = n[len(wurzel):]
            if not rel.startswith(erlaubt) or ".." in rel.split("/") or rel.startswith("/"):
                continue
            ziel = os.path.join(arbeit, rel)
            os.makedirs(os.path.dirname(ziel), exist_ok=True)
            with open(ziel, "wb") as out:
                out.write(z.read(n))
        for pflicht in ("app.py", "VERSION", "templates/base.html", "static/charts.js"):
            if not os.path.exists(os.path.join(arbeit, pflicht)):
                raise ValueError(tr("{d} fehlt", d=pflicht))
        with open(os.path.join(arbeit, "app.py"), encoding="utf-8") as q:
            compile(q.read(), "app.py", "exec")
        neu = open(os.path.join(arbeit, "VERSION"), encoding="utf-8").read().strip()
    except (zipfile.BadZipFile, ValueError, SyntaxError, OSError) as e:
        shutil.rmtree(arbeit, ignore_errors=True)
        flash(tr("Update nicht eingespielt: {e}", e=e))
        return redirect(url_for("import_seite"))
    # Die Seite vor dem Austausch erzeugen: Läuft die App aus UPDATE_DIR, lägen danach schon die neuen Templates dort,
    # die der noch laufende alte Code nicht darstellen kann (Fehler 500, obwohl das Update klappt)
    seite = render_template("neustart.html", aktiv="import", alt=VERSION, neu=neu)
    alt = UPDATE_DIR + ".alt"
    shutil.rmtree(alt, ignore_errors=True)
    if os.path.exists(UPDATE_DIR):
        os.rename(UPDATE_DIR, alt)
    os.rename(arbeit, UPDATE_DIR)

    def neustart():
        time.sleep(1.5)
        os.closerange(3, 4096)   # der Server-Socket wird sonst vererbt und blockiert den Port
        os.execv(sys.executable, [sys.executable, os.path.join(UPDATE_DIR, "app.py")])
    threading.Thread(target=neustart, daemon=True).start()
    return seite


def _abc_key(x):
    t = x.casefold()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9 ]", "", t)


@app.template_filter("abc")
def abc_filter(liste):
    """Kategorien alphabetisch (Umlaute wie Grundbuchstaben)."""
    return sorted(liste, key=lambda x: _abc_key(tr(x)))


@app.route("/regeln", methods=["GET", "POST"])
def regeln_seite():
    if request.method == "POST":
        if request.form.get("loeschen"):
            db().execute("DELETE FROM regeln WHERE id=?", (int(request.form["loeschen"]),))
        else:
            feld, st = regel_stichwort(request.form.get("feld", "alle"), request.form.get("stichwort", ""), request.form.get("stichwort2", ""), request.form.get("genau1") == "1", request.form.get("genau2") == "1")
            if st:
                topf = request.form.get("topf", "")
                kat = request.form["kategorie"]
                db().execute("INSERT OR REPLACE INTO regeln(stichwort, kategorie, feld, topf_id) VALUES (?,?,?,?)",
                             (st, kat, feld,
                              int(topf) if topf.isdigit() and kat == "Sparen" and int(topf) in [t["id"] for t in topf_optionen()] else None))
                if request.form.get("ueberschreiben"):
                    manuelle_freigeben(st, feld)
        db().commit()
        n = neu_zuordnen()
        flash(tr("Regeln gespeichert, {n} Buchung(en) neu zugeordnet.", n=n))
        return redirect(url_for("regeln_seite"))
    rows = db().execute("""SELECT r.*, t.name topf_name FROM regeln r
        LEFT JOIN (SELECT t.id, t.name FROM toepfe t JOIN konten k ON k.id=t.konto_id WHERE """ + kin() + """) t ON t.id=r.topf_id
        ORDER BY r.kategorie, r.stichwort""").fetchall()
    eigene = [r[0] for r in db().execute("SELECT name FROM kategorien_eigen ORDER BY rowid")]
    return render_template("regeln.html", rows=rows, aktiv="regeln", kategorien=ALLE_KATEGORIEN, toepfe=[], eigene=eigene,
                           dauer=dauerauftraege_erkennen(), regel_anzeige=regel_anzeige, lang_datum=lang_datum)


@app.route("/kategorie/neu", methods=["POST"])
def kategorie_neu():
    name = re.sub(r"\s+", " ", request.form.get("name", "")).strip()[:40]
    if not name:
        flash(tr("Bitte einen Namen eingeben."))
    elif name.lower() in {k.lower() for k in ALLE_KATEGORIEN}:
        flash(tr("Die Kategorie „{n}“ gibt es schon.", n=name))
    else:
        db().execute("INSERT INTO kategorien_eigen(name) VALUES (?)", (name,))
        db().commit()
        eigene_kategorien_laden(db())
        flash(tr("Kategorie „{n}“ angelegt – sie steht jetzt bei Buchungen und Regeln zur Auswahl und zählt als Ausgabe.", n=name))
    return redirect(url_for("regeln_seite"))


@app.route("/kategorie/loeschen", methods=["POST"])
def kategorie_loeschen():
    name = request.form.get("name", "")
    if not db().execute("SELECT 1 FROM kategorien_eigen WHERE name=?", (name,)).fetchone():
        abort(404)
    if db().execute("SELECT 1 FROM buchungen WHERE kategorie=? LIMIT 1", (name,)).fetchone() or \
       db().execute("SELECT 1 FROM regeln WHERE kategorie=? LIMIT 1", (name,)).fetchone():
        flash(tr("„{n}“ wird noch von Buchungen oder Regeln verwendet – bitte zuerst umkategorisieren bzw. die Regel löschen.", n=name))
    else:
        db().execute("DELETE FROM kategorien_eigen WHERE name=?", (name,))
        db().commit()
        if name in AUSGABEN:
            AUSGABEN.remove(name)
        ALLE_KATEGORIEN[:] = AUSGABEN + SPEZIAL
        flash(tr("Kategorie „{n}“ gelöscht.", n=name))
    return redirect(url_for("regeln_seite"))


def luecken(konto_ids=None):
    """Hinweise auf fehlende Buchungen: (1) Kontostände aus zwei Importen passen nicht zu den Buchungen dazwischen,
    (2) Girokonto: längere Zeit ohne jede Buchung mitten im bekannten Zeitraum."""
    out = []
    for k in db().execute(f"SELECT * FROM konten k WHERE typ IN ('giro','tagesgeld','darlehen') AND {kin()} ORDER BY id").fetchall():
        if konto_ids is not None and k["id"] not in konto_ids:
            continue
        for x in saldo_abweichungen(k["id"]):
            out.append({"konto": k["name"], "art": "saldo", "bis": x["bis"], "key": x["key"],
                        "text": tr("Zwischen den Kontoständen vom {a} und {b} fehlen Buchungen im Wert von {w} (oder es sind zu viele da). Importiere den Zeitraum erneut.",
                                   a=lang_datum(x["von"]), b=lang_datum(x["bis"]), w=eur(x["diff"]))})
        if k["typ"] == "giro":
            tage = [r[0] for r in db().execute("SELECT DISTINCT datum FROM buchungen WHERE konto_id=? ORDER BY datum", (k["id"],))]
            for d1, d2 in zip(tage, tage[1:]):
                n = (date.fromisoformat(d2) - date.fromisoformat(d1)).days
                if n > 10:
                    out.append({"konto": k["name"], "art": "zeit", "bis": d2, "key": f"{k['id']}|zeit|{d1}|{d2}",
                                "text": tr("Keine Buchung zwischen {a} und {b} ({n} Tage) – fehlt ein Zeitraum im Export?", a=lang_datum(d1), b=lang_datum(d2), n=n)})
    ok = luecken_bestaetigt()
    out = [h for h in out if h["key"] not in ok]
    out.sort(key=lambda x: x["bis"], reverse=True)
    return out[:12]


@app.route("/luecken/bestaetigen", methods=["POST"])
def luecken_bestaetigen():
    key = request.form.get("key", "")
    if request.form.get("wieder"):
        db().execute("DELETE FROM luecken_ok WHERE schluessel=?", (key,))
    else:
        h = next((x for x in luecken() if x["key"] == key), None)
        if h:
            db().execute("INSERT OR REPLACE INTO luecken_ok(schluessel, konto, text) VALUES (?,?,?)", (key, h["konto"], h["text"]))
            flash(tr("Bestätigt – dieser Hinweis wird nicht mehr angezeigt."))
    db().commit()
    return redirect(url_for("import_seite"))


@app.route("/konto/<int:kid>/einstellung", methods=["POST"])
def konto_einstellung(kid):
    if kid not in kids():
        abort(404)
    iban = iban_norm(request.form.get("iban", ""))
    modus = request.form.get("ziel_modus", "sparen")
    if modus not in MODI:
        abort(400)
    if iban and not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban):
        flash(tr("Die IBAN sieht nicht gültig aus (z. B. DE12 3456 …)."))
        return redirect(url_for("import_seite"))
    if iban and db().execute("SELECT 1 FROM konten WHERE id!=? AND replace(upper(iban),' ','')=?", (kid, iban)).fetchone():
        flash(tr("Diese IBAN ist bereits bei einem anderen Konto hinterlegt."))
        return redirect(url_for("import_seite"))
    haus = 1 if request.form.get("haus") else 0
    alt_haus = db().execute("SELECT haus FROM konten WHERE id=?", (kid,)).fetchone()["haus"]
    db().execute("UPDATE konten SET iban=?, ziel_modus=?, haus=? WHERE id=?", (iban or None, modus, haus, kid))
    if request.form.get("topf_feld"):   # nur bei Konten, die das Feld überhaupt anzeigen
        db().execute("UPDATE konten SET topf_nutzen=? WHERE id=?", (1 if request.form.get("topf_nutzen") else 0, kid))
    if haus and not alt_haus:   # neu als Haus-Konto markiert: nicht mehr in Übersicht/Auswertung/Vermögen mitrechnen
        db().execute("UPDATE person_konten SET einrechnen=0 WHERE konto_id=?", (kid,))
    db().commit()
    n = neu_zuordnen()
    flash(tr("Konto gespeichert.") + (" " + tr("{n} Buchung(en) wurden neu zugeordnet.", n=n) if n else "")
          + (" " + tr("Tipp: Importiere die Umsatzlisten der Girokonten noch einmal – dabei werden die IBANs nachgetragen und Umbuchungen erkannt.") if iban else ""))
    return redirect(url_for("import_seite"))


@app.route("/import/<int:iid>/zurueck", methods=["POST"])
def import_zurueck(iid):
    r = db().execute("SELECT * FROM importe WHERE id=? AND rueckgaengig=0 AND art='csv'", (iid,)).fetchone()
    if not r or r["konto_id"] not in kids():
        abort(404)
    n = db().execute("DELETE FROM buchungen WHERE import_id=? AND konto_id=?", (iid, r["konto_id"])).rowcount
    sonder_sync_alle()
    if r["saldo_datum"]:
        if r["saldo_alt"] is None:
            db().execute("DELETE FROM salden WHERE konto_id=? AND datum=?", (r["konto_id"], r["saldo_datum"]))
        else:
            db().execute("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)", (r["konto_id"], r["saldo_datum"], r["saldo_alt"]))
        darlehen_stand_setzen(r["konto_id"], r["saldo_datum"], None if r["saldo_alt"] is None else abs(r["saldo_alt"]))
    db().execute("UPDATE importe SET rueckgaengig=1 WHERE id=?", (iid,))
    db().commit()
    flash(tr("Import „{d}“ rückgängig gemacht: {n} Buchung(en) entfernt.", d=r["dateiname"] or r["id"], n=n))
    return redirect(url_for("import_seite"))


@app.route("/import", methods=["GET", "POST"])
def import_seite():
    konten = db().execute(f"SELECT * FROM konten k WHERE {kin()} ORDER BY id").fetchall()
    if request.method == "POST":
        konto_id = int(request.form["konto"])
        if konto_id not in kids():
            abort(404)
        dateien = request.files.getlist("dateien")
        for f in dateien:
            if not f.filename:
                continue
            roh = f.read()
            if roh[:5] == b"%PDF-":
                try:
                    flash(f"{f.filename}: {import_depot_pdf(roh, f.filename)}")
                except Exception as e:  # noqa
                    flash(f"{f.filename}: {tr('Fehler')} – {e}")
                continue
            text = csv_text(roh)
            try:
                if ist_depot_export(text):
                    flash(f"{f.filename}: {import_depot(text, f.filename)}")
                    continue
                vorher = db().execute("SELECT MAX(datum) m FROM buchungen WHERE konto_id=?", (konto_id,)).fetchone()["m"]
                res = import_csv(text, konto_id, f.filename)
                msg = f"{f.filename} ({res['format']}): " + tr("{a} neu, {b} schon vorhanden", a=res["neu"], b=res["doppelt"]) + (", " + tr("Kontostand übernommen") if res["saldo"] else "")
                if res["darlehen_neu"]:
                    msg += " · " + tr("Darlehen „{n}“ im Reiter Haus angelegt – bitte dort Sollzins und Zinsbindung eintragen und die automatisch erkannten Werte prüfen", n=res["darlehen_neu"])
                if res["iban_gesetzt"]:
                    msg += " · " + tr("IBAN des Kontos aus der Datei übernommen")
                if res["uebersprungen"]:
                    msg += " · " + tr("{n} Zeile(n) ohne Datum oder Betrag übersprungen", n=res["uebersprungen"])
                if not res["saldo"] and not db().execute("SELECT 1 FROM salden WHERE konto_id=?", (konto_id,)).fetchone():
                    msg += " · ⚠ " + tr("Diese Datei enthält keinen Kontostand – bitte unter Vermögen den aktuellen Stand des Kontos eintragen, sonst fehlt es dort.")
                if res["umbuchungen"]:
                    msg += " · " + tr("{n} Umbuchung(en) zwischen eigenen Konten erkannt", n=res["umbuchungen"])
                if vorher and res["von"] and (date.fromisoformat(res["von"]) - date.fromisoformat(vorher)).days > 10:
                    msg += " · ⚠ " + tr("Lücke: Die letzte vorhandene Buchung ist vom {a}, diese Datei beginnt erst am {b} – bitte auch den Zeitraum dazwischen importieren.",
                                        a=lang_datum(vorher), b=lang_datum(res["von"]))
                flash(msg)
            except Exception as e:  # noqa
                flash(f"{f.filename}: {tr('Fehler')} – {e}")
        hinweise = luecken({konto_id})
        if hinweise:
            flash(tr("⚠ Lücken-Prüfung: {n} Hinweis(e) – Details weiter unten.", n=len(hinweise)))
        return redirect(url_for("import_seite"))
    protokoll = db().execute(f"""SELECT i.*, k.name konto FROM importe i JOIN konten k ON k.id=i.konto_id
        WHERE {kin('i.konto_id')} ORDER BY i.id DESC LIMIT 30""").fetchall()
    return render_template("import.html", konten=konten, aktiv="import", protokoll=protokoll, hinweise=luecken(),
                           modi=MODI, lang_datum=lang_datum, topf_ok={k["id"]: topf_konto(k) for k in konten},
                           bestaetigt=db().execute("SELECT * FROM luecken_ok ORDER BY konto, schluessel").fetchall())


def csv_text(roh):
    try:
        return roh.decode("utf-8-sig")
    except UnicodeDecodeError:
        return roh.decode("latin-1")


def _bankprofile_seite(entwurf=None):
    return render_template("bankprofile.html", aktiv="import", profile=bankprofile_laden(), entwurf=entwurf, felder=PROFIL_FELDER,
                           trennzeichen=TRENNZEICHEN, datumsformate=DATUMSFORMATE, zahlenformate=ZAHLENFORMATE, lang_datum=lang_datum)


def _entwurf(profil, probe, alle_spalten=None):
    """Formular mit Vorschau; die Probezeilen bleiben nur im Formular und werden nie gespeichert."""
    e = dict(profil, probe=probe, fehler="", vorschau=[], uebersprungen=0, saldo=None)
    e["alle_spalten"] = alle_spalten if alle_spalten is not None else csv_analyse(probe)["alle_spalten"]
    try:
        p = parse_bankprofil(probe, profil_pruefen(dict(profil, name=profil.get("name") or "?")))
        e.update(vorschau=p["rows"][:5], uebersprungen=p["uebersprungen"], saldo=p["saldo"])
    except ValueError as x:
        e["fehler"] = str(x)
    return e


def _profil_speichern(profil):
    vorhanden = db().execute("SELECT id FROM bankprofile WHERE name=?", (profil["name"],)).fetchone()
    daten = json.dumps(profil, ensure_ascii=False)
    if vorhanden:
        db().execute("UPDATE bankprofile SET name=?, daten=? WHERE id=?", (profil["name"], daten, vorhanden["id"]))
    else:
        db().execute("INSERT INTO bankprofile(name, daten) VALUES (?,?)", (profil["name"], daten))
    return bool(vorhanden)


@app.route("/bankprofile")
def bankprofile():
    return _bankprofile_seite()


@app.route("/bankprofile/analyse", methods=["POST"])
def bankprofil_analyse():
    f = request.files.get("datei")
    if not f or not f.filename:
        flash(tr("Bitte eine CSV-Datei auswählen."))
        return redirect(url_for("bankprofile"))
    text = csv_text(f.read())
    try:
        fest = fest_eingebautes_format(text)
        if fest or ist_depot_export(text):
            flash(tr("Diese Datei erkennt die App schon ({f}). Dafür brauchst du kein Profil.", f=fest or "Depot"))
            return redirect(url_for("bankprofile"))
        probe = "\n".join(text.splitlines()[:40])
        a = csv_analyse(probe)
    except ValueError as x:
        flash(str(x))
        return redirect(url_for("bankprofile"))
    return _bankprofile_seite(_entwurf({"name": "", "trennzeichen": a["trennzeichen"], "datumsformat": a["datumsformat"],
                                        "zahlenformat": a["zahlenformat"], "spalten": a["spalten"], "vorgemerkt_text": ""}, probe, a["alle_spalten"]))


@app.route("/bankprofile/speichern", methods=["POST"])
def bankprofil_speichern():
    f = request.form
    roh = {"name": f.get("name", ""), "trennzeichen": f.get("trennzeichen"), "datumsformat": f.get("datumsformat"), "zahlenformat": f.get("zahlenformat"),
           "spalten": {k: f.get("s_" + k, "") for k in PROFIL_SPALTEN}, "vorgemerkt_text": f.get("vorgemerkt_text", "")}
    probe = f.get("probe", "")[:60000]
    if f.get("aktion") == "speichern":
        try:
            profil = profil_pruefen(roh)
            parse_bankprofil(probe, profil)
            ersetzt = _profil_speichern(profil)
            db().commit()
            flash(tr("Bankprofil „{n}“ aktualisiert.", n=profil["name"]) if ersetzt else tr("Bankprofil „{n}“ gespeichert. Du kannst die Datei jetzt normal importieren.", n=profil["name"]))
            return redirect(url_for("bankprofile"))
        except ValueError as x:
            flash(str(x))
    try:
        spalten = csv_analyse_spalten(probe, roh["trennzeichen"])
    except ValueError as x:
        flash(str(x))
        return redirect(url_for("bankprofile"))
    roh["spalten"] = {k: v for k, v in roh["spalten"].items() if v in spalten}
    return _bankprofile_seite(_entwurf(roh, probe, spalten))


def csv_analyse_spalten(probe, trenner):
    """Spaltennamen der Probe, wenn das Trennzeichen von Hand gewählt wurde."""
    if trenner not in TRENNZEICHEN:
        raise ValueError(tr("Das ist kein gültiges Bankprofil."))
    zeilen = csv_zeilen(probe, trenner)
    haeufig = Counter(len(z) for z in zeilen if len(z) >= 2).most_common(1)
    if not haeufig:
        raise ValueError(tr("In der Datei wurden keine Spalten erkannt."))
    kopf = next(z for z in zeilen if len(z) == haeufig[0][0])
    return list(dict.fromkeys(c.strip() for c in kopf if c.strip()))


@app.route("/bankprofile/loeschen", methods=["POST"])
def bankprofil_loeschen():
    db().execute("DELETE FROM bankprofile WHERE id=?", (request.form.get("id", type=int),))
    db().commit()
    flash(tr("Bankprofil gelöscht. Bereits importierte Buchungen bleiben erhalten."))
    return redirect(url_for("bankprofile"))


@app.route("/bankprofile/banken.json")
def bankprofile_json():
    pid = request.args.get("id", type=int)
    liste = [{k: v for k, v in p.items() if k != "id"} for p in bankprofile_laden() if pid is None or p["id"] == pid]
    inhalt = json.dumps({"format": "finanz-bankprofile", "version": 1, "profile": liste}, ensure_ascii=False, indent=2)
    return Response(inhalt, mimetype="application/json", headers={"Content-Disposition": "attachment; filename=banken.json"})


@app.route("/bankprofile/einspielen", methods=["POST"])
def bankprofile_einspielen():
    f = request.files.get("datei")
    if not f or not f.filename:
        flash(tr("Bitte eine JSON-Datei auswählen."))
        return redirect(url_for("bankprofile"))
    try:
        roh = f.read(200001)
        if len(roh) > 200000:
            raise ValueError(tr("Das ist kein gültiges Bankprofil."))
        d = json.loads(csv_text(roh))
        liste = d.get("profile") if isinstance(d, dict) and "profile" in d else d if isinstance(d, list) else [d]
        if not isinstance(liste, list) or not liste or len(liste) > 100:
            raise ValueError(tr("Das ist kein gültiges Bankprofil."))
        profile = [profil_pruefen(p) for p in liste]     # erst alles prüfen, dann speichern
        for p in profile:
            _profil_speichern(p)
        db().commit()
        flash(tr("{n} Bankprofil(e) übernommen.", n=len(profile)))
    except ValueError as x:
        flash(str(x) if not isinstance(x, json.JSONDecodeError) else tr("Das ist kein gültiges Bankprofil."))
    return redirect(url_for("bankprofile"))


@app.route("/export.csv")
def export_csv():
    rows = db().execute("""SELECT b.datum, k.name konto, b.gegenpartei, b.zweck, b.betrag, b.kategorie
        FROM buchungen b JOIN konten k ON k.id=b.konto_id WHERE """ + kin() + " ORDER BY b.datum").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([tr(x) for x in ("Datum", "Konto", "Gegenpartei", "Verwendungszweck", "Betrag", "Kategorie")])
    for r in rows:
        w.writerow([r["datum"], konto_name(r["konto"]), r["gegenpartei"], r["zweck"], str(r["betrag"]).replace(".", ","), tr(r["kategorie"])])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=buchungen_export.csv"})


def admin_notfall():
    """Notfall: Wert 'reset:NEUESPASSWORT' im Add-on-Feld Passwort (oder Umgebungsvariable FINANZ_ADMIN_RESET)
    setzt beim Start das Passwort der ersten Administrator-Person. Danach das Feld wieder leeren."""
    pw = NOTFALL or os.environ.get("FINANZ_ADMIN_RESET", "")
    if len(pw) >= PW_MIN:
        c = sqlite3.connect(DB_PATH)
        r = c.execute("SELECT id, name FROM personen WHERE admin=1 ORDER BY id LIMIT 1").fetchone()
        if r:
            c.execute("UPDATE personen SET pw_hash=? WHERE id=?", (pw_hash(pw), r[0]))
            c.commit()
            print(f"Passwort von {r[1]} wurde zurückgesetzt. Die Notfall-Eingabe danach wieder leeren!")
        c.close()


if __name__ == "__main__":
    init_db()
    admin_notfall()
    host = os.environ.get("FINANZ_HOST", "127.0.0.1")
    port = int(os.environ.get("FINANZ_PORT", "5055"))
    print(f"Finanz-App läuft auf http://{host}:{port}  (Datenbank: {DB_PATH})")
    app.run(host=host, port=port, debug=False)
