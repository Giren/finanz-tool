"""Automatische Tests für das Finanz-Tool.

Ausführen (im Ordner finanz/):   python3 -m unittest discover -s tests -v
Jeder Test bekommt eine frische, leere Datenbank in einem Temp-Ordner – die echten Daten bleiben unberührt.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta

HIER = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(HIER)
sys.path.insert(0, APP_DIR)
_TMP = tempfile.mkdtemp(prefix="finanz-test-")
os.environ["FINANZ_DB"] = os.path.join(_TMP, "start.db")   # vor dem Import setzen

import app as A  # noqa: E402

GIRO, TAGESGELD = 1, 2          # von init_db vorangelegt
TG_IBAN = "DE02120300000000202051"


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


class Basis(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP)
        A.DB_PATH = os.path.join(self.tmp, "finanzen.db")
        A.init_db()
        self.client = A.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sql(self, query, args=()):
        with A.app.test_request_context("/"):
            cur = A.db().execute(query, args)
            A.db().commit()
            return cur.fetchall()

    def buchung(self, datum, betrag, kategorie, konto=GIRO, gp="Test"):
        n = self.sql("SELECT COUNT(*) FROM buchungen")[0][0]
        self.sql("INSERT INTO buchungen(konto_id, datum, gegenpartei, zweck, betrag, hash, kategorie) VALUES (?,?,?,?,?,?,?)",
                 (konto, datum, gp, "", betrag, f"test{n}", kategorie))

    def saldo(self, datum, wert, konto=GIRO):
        self.sql("INSERT OR REPLACE INTO salden(konto_id, datum, saldo) VALUES (?,?,?)", (konto, datum, wert))

    def oktober(self):
        """Oktober 2026: +2000 Gehalt, −1400,00 Ausgaben, +350 Sparen (Rückbuchung) = +950,00."""
        self.buchung("2026-10-01", 2000.0, "Gehalt")
        self.buchung("2026-10-05", -500.0, "Lebensmittel")
        self.buchung("2026-10-10", 350.0, "Sparen")
        self.buchung("2026-10-20", -900.0, "Lebensmittel")

    def text(self, url, sprache="de"):
        r = self.client.get(url, headers={"Accept-Language": sprache}, follow_redirects=True)
        self.assertEqual(r.status_code, 200, f"{url}: HTTP {r.status_code}")
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.get_data(as_text=True)))


class Rechnung(Basis):
    def test_perioden_summe_gleich_summe_der_buchungen(self):
        self.oktober()
        self.buchung("2026-10-15", -100.0, "Umbuchung")
        with A.app.test_request_context("/"):
            rows = A.giro_buchungen()
            _, pers = A.perioden("monat", rows)
            d = A.perioden_stats(rows, pers)[pers[0]["start"]]
        rest = d["einnahmen"] - d["ausgaben"] - d["sparen"] - d["umb"]
        self.assertAlmostEqual(rest, 850.0, places=2)
        self.assertAlmostEqual(d["sparen"], -350.0, places=2)
        self.assertAlmostEqual(d["umb"], 100.0, places=2)

    def test_saldo_am_rechnet_vor_und_zurueck(self):
        self.oktober()
        self.saldo("2026-10-20", 1950.0)
        with A.app.test_request_context("/"):
            self.assertAlmostEqual(A.saldo_am(GIRO, "2026-09-30"), 1000.0, places=2)
            self.assertAlmostEqual(A.saldo_am(GIRO, "2026-10-05"), 2500.0, places=2)
            self.assertAlmostEqual(A.saldo_am(GIRO, "2026-10-31"), 1950.0, places=2)
            self.assertEqual(A.giro_stand("2026-10-01", "2026-10-31"), (1000.0, 1950.0))

    def test_giro_stand_ohne_kontostand_ist_none(self):
        self.oktober()
        with A.app.test_request_context("/"):
            self.assertIsNone(A.giro_stand("2026-10-01", "2026-10-31"))

    def test_luecken_pruefung_findet_fehlende_buchung(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)       # Bank: 350 € weniger als die Buchungen ergeben
        with A.app.test_request_context("/"):
            hinweise = [h for h in A.luecken() if h["art"] == "saldo"]
        self.assertEqual(len(hinweise), 1)
        self.assertIn("-350,00", hinweise[0]["text"])

    def test_luecken_pruefung_still_wenn_alles_passt(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1950.0)
        with A.app.test_request_context("/"):
            self.assertEqual([h for h in A.luecken() if h["art"] == "saldo"], [])


class KachelVeraenderung(Basis):
    def test_ohne_kontostand_summe_der_buchungen(self):
        self.oktober()
        t = self.text("/analyse?ansicht=periode&modus=monat")
        self.assertIn("Veränderung Girokonto +950,00 € Einnahmen − Ausgaben − Gespart", t)

    def test_kontostand_passt_kein_hinweis(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1950.0)
        t = self.text("/analyse?ansicht=periode&modus=monat")
        self.assertIn("Veränderung Girokonto +950,00 € Kontostand 1.000,00 € → 1.950,00 €", t)
        self.assertNotIn("fehlen", t)

    def test_luecke_zeigt_kontostand_und_hinweis(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        for url in ("/analyse?ansicht=periode&modus=monat", "/analyse?z=2026"):
            t = self.text(url)
            self.assertIn("Veränderung Girokonto +600,00 € Kontostand 1.000,00 € → 1.600,00 €", t, url)
            self.assertIn("Buchungen ergeben +950,00 €, -350,00 € fehlen", t, url)

    def test_englisch(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        t = self.text("/analyse?ansicht=periode&modus=monat", "en")
        self.assertIn("Change in checking account +600,00 €", t)
        self.assertIn("Transactions add up to +950,00 €, -350,00 € missing", t)

    def bestaetigen(self, **extra):
        with A.app.test_request_context("/"):
            key = A.luecken()[0]["key"] if not extra else A.db().execute("SELECT schluessel FROM luecken_ok").fetchone()[0]
        self.client.post("/luecken/bestaetigen", data={"key": key, **extra})

    def test_bestaetigte_luecke_verschwindet_ueberall(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        seiten = ("/", "/?modus=monat", "/analyse?ansicht=periode&modus=monat", "/analyse?z=2026")
        for url in seiten:
            self.assertIn("-350,00 € fehlen", self.text(url), url)
        self.bestaetigen()
        for url in seiten:
            self.assertNotIn("€ fehlen", self.text(url), url)
        self.assertIn("Kontostand 1.000,00 € → 1.600,00 €", self.text(seiten[2]))
        self.bestaetigen(wieder="1")
        for url in seiten:
            self.assertIn("-350,00 € fehlen", self.text(url), url)

    def test_nur_offene_luecke_wird_angezeigt(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-12", 2750.0)       # Buchungen: 2850 → -100
        self.saldo("2026-10-20", 1800.0)       # Buchungen: 1850 → -50
        self.assertIn("-150,00 € fehlen", self.text("/?modus=monat"))
        self.bestaetigen()                     # neueste zuerst: -50
        self.assertIn("-100,00 € fehlen", self.text("/?modus=monat"))

    def test_neue_abweichung_nach_bestaetigung_erscheint_wieder(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        self.bestaetigen()
        self.buchung("2026-10-12", -20.0, "Lebensmittel")
        self.assertIn("-330,00 € fehlen", self.text("/?modus=monat"))

    def test_bestaetigung_aus_anderem_zeitraum_zaehlt_nicht(self):
        self.oktober()
        self.buchung("2026-08-10", -10.0, "Lebensmittel")
        self.saldo("2026-08-01", 500.0)
        self.saldo("2026-08-31", 1000.0)       # August: +510
        self.saldo("2026-09-30", 1000.0)
        self.saldo("2026-10-31", 1600.0)       # Oktober: -350
        with A.app.test_request_context("/"):
            key = next(h["key"] for h in A.luecken() if h["art"] == "saldo" and h["bis"] == "2026-08-31")
        self.client.post("/luecken/bestaetigen", data={"key": key})
        self.assertIn("-350,00 € fehlen", self.text("/?modus=monat"))


class Vorschau(Basis):
    def haushalt(self, saldo_ende=2000.0, miete=1200.0):
        """Juli–Oktober 2026: Gehalt am 1., Sparrate am 2., Miete am 3., Abo am 15., alle 3 Tage Einkauf 40 €, einmal Urlaub."""
        for m in ("07", "08", "09", "10"):
            self.buchung(f"2026-{m}-01", 3000.0, "Gehalt", gp="Arbeitgeber GmbH")
            self.buchung(f"2026-{m}-02", -300.0, "Sparen", gp="Ich Tagesgeld")
            self.buchung(f"2026-{m}-03", -miete, "Wohnen & Kredit", gp="Vermieter")
            self.buchung(f"2026-{m}-15", -12.99, "Freizeit / Shopping", gp="Streamingdienst")
        tag = date(2026, 7, 1)
        while tag <= date(2026, 10, 28):
            self.buchung(tag.isoformat(), -40.0, "Lebensmittel", gp="Supermarkt")
            tag += timedelta(days=3)
        self.buchung("2026-08-20", -2000.0, "Urlaub", gp="Reisebüro")
        self.buchung("2026-10-28", -5.0, "Sonstiges", gp="Kiosk")   # letzter Buchungstag
        self.saldo("2026-10-28", saldo_ende)

    def vorschau(self, heute=date(2026, 10, 28)):
        with A.app.test_request_context("/"):
            return A.prognose(heute=heute)

    def test_termine_und_tagesausgaben(self):
        self.haushalt()
        v = self.vorschau()
        self.assertEqual(v["ref"], "2026-10-28")
        self.assertAlmostEqual(v["start"], 2000.0, places=2)
        termine = {(t["datum"], t["name"]): round(t["betrag"], 2) for t in v["termine"]}
        self.assertEqual(termine[("2026-11-01", "Arbeitgeber GmbH")], 3000.0)
        self.assertEqual(termine[("2026-11-02", "Ich Tagesgeld")], -300.0)   # Sparrate aufs Tagesgeld zählt mit
        self.assertEqual(termine[("2026-11-03", "Vermieter")], -1200.0)
        self.assertEqual(termine[("2026-11-15", "Streamingdienst")], -12.99)
        self.assertNotIn("Reisebüro", {t["name"] for t in v["termine"]})
        # ca. 10 Einkäufe à 40 € in 30 Tagen; der Urlaub verzerrt den Median nicht
        self.assertTrue(12 < v["pro_tag"] < 16, v["pro_tag"])
        self.assertEqual(v["gehalt"]["datum"], "2026-11-01")
        self.assertAlmostEqual(v["vor_gehalt"], 2000.0 - 3 * v["pro_tag"], places=1)
        self.assertIsNone(v["minus_ab"])

    def test_rechnet_ohne_import_bis_heute_weiter(self):
        self.haushalt()
        v = self.vorschau(heute=date(2026, 11, 11))
        self.assertEqual((v["ref"], v["heute"], v["versatz"]), ("2026-10-28", "2026-11-11", 14))
        seit = {t["name"] for t in v["termine_seit"]}
        self.assertEqual(seit, {"Arbeitgeber GmbH", "Ich Tagesgeld", "Vermieter"})   # 1.–3.11. gelten als gebucht
        self.assertAlmostEqual(v["heute_stand"], 2000 + 3000 - 300 - 1200 - 14 * v["pro_tag"], places=1)
        self.assertEqual(v["termine"][0]["name"], "Streamingdienst")                 # nächster Termin nach heute
        self.assertEqual(v["gehalt"]["datum"], "2026-12-01")
        self.assertEqual(v["punkte"][0]["datum"], "2026-11-11")
        self.assertEqual(v["ende"]["datum"], "2027-01-10")

    def test_bisheriger_verlauf_taeglich_mit_buchungen(self):
        self.haushalt()
        v = self.vorschau()
        self.assertEqual(len(v["ist"]), 31)
        self.assertEqual(v["ist"][-1]["datum"], "2026-10-28")
        with A.app.test_request_context("/"):
            for p in v["ist"]:
                self.assertAlmostEqual(p["saldo"], A.saldo_am(GIRO, p["datum"]), places=2, msg=p["datum"])
        tag = {p["datum"]: p for p in v["ist"]}
        self.assertIn("Arbeitgeber GmbH +3.000,00 €", tag["2026-10-01"]["info"])
        self.assertEqual(tag["2026-10-05"]["info"], [])                      # nur Einkauf unter 50 €
        vor = {p["datum"]: p for p in v["punkte"]}
        self.assertIn("Arbeitgeber GmbH +3.000,00 €", vor["2026-11-01"]["info"])
        self.assertIn("Vermieter -1.200,00 €", vor["2026-11-03"]["info"])

    def test_zu_alter_import_wird_nicht_hochgerechnet(self):
        self.haushalt()
        v = self.vorschau(heute=date(2027, 3, 1))
        self.assertTrue(v["zu_alt"])
        self.assertEqual((v["heute"], v["versatz"], v["seit_import"]), ("2026-10-28", 0, []))

    def test_hin_und_her_zum_tagesgeld_veraendert_nichts(self):
        self.haushalt()
        ohne = self.vorschau()["pro_tag"]
        for raus, rein, betrag in (("2026-08-10", "2026-08-25", 500.0), ("2026-09-05", "2026-09-18", 700.0), ("2026-10-07", "2026-10-20", 350.0)):
            self.buchung(raus, -betrag, "Sparen", gp="Ich Tagesgeld")
            self.buchung(rein, betrag, "Sparen", gp="Ich Tagesgeld")
        v = self.vorschau()
        self.assertAlmostEqual(v["pro_tag"], ohne, places=2)
        self.assertEqual(len(v["bloecke"]), 3)        # Gehaltszyklen Juli, August, September (Oktober läuft noch)
        self.assertEqual(v["bilanz"]["rechenart"], "zyklen")
        self.assertEqual(sum(b["ein"] for b in v["bloecke"]), 500.0 + 700.0)   # Rückholungen Aug. und Sep. zählen mit
        self.assertIn("So rechnet die Vorschau", self.text("/?modus=monat"))

    def test_autokauf_verzerrt_die_vorschau_nicht(self):
        self.haushalt()
        ohne = self.vorschau()["pro_tag"]
        self.buchung("2026-08-10", 20000.0, "Sparen", gp="Ich Tagesgeld")        # Geld für das Auto vom Tagesgeld
        self.buchung("2026-09-12", -20000.0, "Mobilität", gp="Autohaus Schmidt")  # Zahlung im nächsten Zeitraum
        self.buchung("2026-09-20", -1500.0, "Mobilität", gp="Zulassung und Zubehör")
        v = self.vorschau()
        self.assertAlmostEqual(v["pro_tag"], ohne, places=2)
        einmalig = [e["name"] for b in v["bloecke"] for e in b["einmalig"]]
        self.assertEqual(sorted(einmalig), ["Autohaus Schmidt", "Ich Tagesgeld", "Reisebüro", "Zulassung und Zubehör"])   # Urlaub 2.000 € auch
        t = self.text("/?modus=monat")
        self.assertIn("ausgeklammert:", t)
        self.assertIn("Autohaus Schmidt", t)

    def test_monatsbilanz_passt_zum_echten_verlauf(self):
        self.haushalt()
        b = self.vorschau()["bilanz"]
        self.assertAlmostEqual(b["summe_ein"], 3000.0, places=2)
        self.assertAlmostEqual(b["summe_aus"], 300 + 1200 + 12.99, places=2)
        self.assertEqual([p["name"] for p in b["aus"]], ["Vermieter", "Ich Tagesgeld", "Streamingdienst"])
        self.assertFalse(b["abweichung"], b)
        self.assertIn("Monatsbilanz der Vorschau", self.text("/?modus=monat"))

    def test_urlaubsgeld_hebt_das_gehalt_nicht_an(self):
        self.haushalt()
        self.sql("UPDATE buchungen SET betrag=4600 WHERE gegenpartei='Arbeitgeber GmbH' AND datum='2026-08-01'")   # mit Urlaubsgeld
        self.sql("UPDATE buchungen SET betrag=3010 WHERE gegenpartei='Arbeitgeber GmbH' AND datum='2026-09-01'")   # leicht schwankend
        v = self.vorschau()
        gehalt = [t for t in v["termine"] if t["name"] == "Arbeitgeber GmbH"][0]
        self.assertTrue(3000 <= gehalt["betrag"] <= 3010, gehalt)
        self.assertTrue(3000 <= v["bilanz"]["summe_ein"] <= 3010)

    def test_partner_ueberweisung_ohne_festen_termin_zaehlt_mit(self):
        self.haushalt()
        ohne = self.vorschau()["bilanz"]["ergebnis"]
        for d, b in (("2026-07-09", 1150.0), ("2026-08-14", 1250.0), ("2026-09-06", 1180.0), ("2026-10-19", 1220.0)):
            self.buchung(d, b, "Einnahmen", gp="Partnerin")
        v = self.vorschau()
        self.assertNotIn("Partnerin", [e["name"] for bl in v["bloecke"] for e in bl["einmalig"]])
        self.assertGreater(v["bilanz"]["ergebnis"], ohne + 1000)     # etwa +1.200 € pro Monat mehr

    def test_abweichung_wird_gemeldet(self):
        self.haushalt()
        # Ein regelmäßiger Abgang, der im letzten Monat eingeplant, aber nie wieder gekommen ist, verfälscht nichts;
        # eine zu hoch eingeplante Zahlung schon: Miete zuletzt einmalig 3.500 € statt 1.200 €
        self.sql("UPDATE buchungen SET betrag=-3500 WHERE gegenpartei='Vermieter' AND datum='2026-10-03'")
        b = self.vorschau()["bilanz"]
        self.assertTrue(b["abweichung"], b)

    def test_gehalt_am_monatsende_alltag_und_urlaubsgeld(self):
        """Typischer Haushalt: Gehalt am Monatsende, Urlaubsgeld einmal, Alltag mit wechselnden Beträgen.
        Die Vorschau muss pro Monat zum echten Verlauf ohne das Urlaubsgeld passen."""
        import random
        zufall = random.Random(7)
        for m, ende in (("05", 29), ("06", 30), ("07", 31), ("08", 29), ("09", 30), ("10", 30)):
            self.buchung(f"2026-{m}-{ende}", 3000.0 + (600.0 if m == "06" else 0.0), "Gehalt", gp="Muster GmbH")
            self.buchung(f"2026-{int(m) % 12 + 1:02d}-01", -1000.0, "Wohnen & Kredit", gp="Wohnung")
            self.buchung(f"2026-{int(m) % 12 + 1:02d}-02", -500.0, "Sparen", gp="Tagesgeld")
            self.buchung(f"2026-{int(m) % 12 + 1:02d}-15", -45.0, "Versicherung & Gebühren", gp="Versicherung")
        tag = date(2026, 5, 1)
        while tag <= date(2026, 11, 9):
            self.buchung(tag.isoformat(), -round(zufall.uniform(15, 140), 2), "Lebensmittel", gp=f"Laden {zufall.randint(1, 30)}")
            tag += timedelta(days=2)
        self.saldo("2026-11-09", 1000.0)
        v = self.vorschau(heute=date(2026, 11, 9))
        b = v["bilanz"]
        self.assertEqual(b["rechenart"], "zyklen")
        self.assertAlmostEqual(b["summe_ein"], 3000.0, places=2)                 # ohne Urlaubsgeld
        # Vorschau pro Monat = echter Verlauf ohne Urlaubsgeld (600 € auf die Zyklen verteilt)
        self.assertAlmostEqual(b["ergebnis"], b["tats"]["ohne"] - 600.0 / b["tats"]["monate"], delta=1.0)
        self.assertAlmostEqual(b["tats"]["ein"], 3000.0 + 600.0 / b["tats"]["monate"], delta=0.01)

    def test_warnung_wenn_es_ins_minus_geht(self):
        self.haushalt(saldo_ende=-1500.0, miete=2900.0)
        v = self.vorschau()
        self.assertIsNotNone(v["minus_ab"])
        t = self.text("/?modus=monat")
        self.assertIn("geht das Girokonto voraussichtlich ins Minus", t)
        self.assertIn('aria-label="Vorschau Girokonto"', self.client.get("/?modus=monat").get_data(as_text=True))

    def test_ohne_kontostand_keine_vorschau(self):
        self.oktober()
        self.assertIsNone(self.vorschau())
        self.assertNotIn("Vorschau Girokonto", self.text("/?modus=monat"))

    def test_fixkosten_zeigen_preiserhoehung_ueber_10_prozent(self):
        self.haushalt()
        self.sql("UPDATE buchungen SET betrag=-14.99 WHERE gegenpartei='Streamingdienst' AND datum='2026-10-15'")
        with A.app.test_request_context("/"):
            f = {x["name"]: x for x in A.fixkosten_erkennen()[0]}["Streamingdienst"]
        self.assertFalse(f["schwankend"])
        self.assertEqual((f["betrag"], f["vorher"]), (14.99, 12.99))

    def test_fixkosten_unveraendert(self):
        self.haushalt()
        with A.app.test_request_context("/"):
            fix, _ = A.fixkosten_erkennen()
        self.assertEqual(sorted(f["name"] for f in fix), ["Streamingdienst", "Vermieter"])   # ohne Sparrate, ohne Gehalt
        self.assertIn("Vermieter", self.text("/fixkosten"))


class Auffaelligkeiten(Vorschau):
    def hinweise(self):
        with A.app.test_request_context("/"):
            return {h["art"]: h for h in A.auffaelligkeiten()}

    def test_normaler_haushalt_ohne_hinweise(self):
        self.haushalt()
        self.assertEqual(self.hinweise(), {})

    def test_doppelte_abbuchung(self):
        self.haushalt()
        self.buchung("2026-10-20", -49.99, "Wohnen & Kredit", gp="Stadtwerke")
        self.buchung("2026-10-21", -49.99, "Wohnen & Kredit", gp="Stadtwerke")
        self.buchung("2026-10-22", -3.5, "Lebensmittel", gp="Bäcker")
        self.buchung("2026-10-22", -3.5, "Lebensmittel", gp="Bäcker")
        h = self.hinweise()
        self.assertEqual(list(h), ["doppelt"])
        self.assertIn("Stadtwerke: zweimal 49,99 €", h["doppelt"]["text"])

    def test_neues_abo_und_preiserhoehung(self):
        self.haushalt()
        for d in ("2026-08-30", "2026-09-29", "2026-10-28"):
            self.buchung(d, -29.9, "Freizeit / Shopping", gp="Fitnessstudio")
        self.sql("UPDATE buchungen SET betrag=-14.99 WHERE gegenpartei='Streamingdienst' AND datum='2026-10-15'")
        h = self.hinweise()
        self.assertEqual(sorted(h), ["neu", "preis"])
        self.assertIn("Fitnessstudio, 29,90 € im Monat", h["neu"]["text"])
        self.assertIn("Streamingdienst kostet jetzt 14,99 € statt 12,99 € (+15 %)", h["preis"]["text"])

    def test_gehalt_bleibt_aus(self):
        self.haushalt()
        self.buchung("2026-11-08", -5.0, "Sonstiges", gp="Kiosk")
        h = self.hinweise()
        self.assertIn("fehlt", h)
        self.assertIn("Arbeitgeber GmbH", h["fehlt"]["text"])

    def test_ungewoehnlich_hohe_ausgabe_und_ok(self):
        self.haushalt()
        self.buchung("2026-10-26", -400.0, "Lebensmittel", gp="Feinkost Müller")
        h = self.hinweise()
        self.assertEqual(list(h), ["hoch"])
        self.assertIn("Ungewöhnlich hoch: 400,00 € bei Feinkost Müller", h["hoch"]["text"])
        self.assertIn("Bitte kurz prüfen", self.text("/?modus=monat"))
        r = self.client.post("/auffaellig/ok", data={"key": h["hoch"]["key"]}, headers={"X-Requested-With": "fetch"})
        self.assertEqual(r.get_json(), {"ok": True})
        self.assertEqual(self.hinweise(), {})
        self.assertNotIn("Bitte kurz prüfen", self.text("/?modus=monat"))

    def test_erster_import_meldet_nicht_alles_als_neu(self):
        for d in ("2026-08-30", "2026-09-29", "2026-10-28"):
            self.buchung(d, -29.9, "Freizeit / Shopping", gp="Fitnessstudio")
        self.assertEqual(self.hinweise(), {})


DKB_CSV = """"Girokonto";"DE89370400440532013000"
"Kontostand vom 20.10.2026:";"1.600,00 €"
""
"Buchungsdatum";"Wertstellung";"Status";"Zahlungspflichtige*r";"Zahlungsempfänger*in";"Verwendungszweck";"Umsatztyp";"IBAN";"Betrag (€)";"Gläubiger-ID";"Mandatsreferenz";"Kundenreferenz"
"20.10.26";"20.10.26";"Gebucht";"Ich";"Supermarkt";"Einkauf";"Ausgang";"DE11111111111111111111";"-900,00";"";"";""
"10.10.26";"10.10.26";"Gebucht";"Ich";"Ich Tagesgeld";"Sparrate";"Ausgang";"%s";"-350,00";"";"";""
"01.10.26";"01.10.26";"Gebucht";"Arbeitgeber GmbH";"Ich";"Gehalt Oktober";"Eingang";"DE22222222222222222222";"2.000,00";"";"";""
""" % TG_IBAN


class Import(Basis):
    def importiere(self):
        with A.app.test_request_context("/"):
            return A.import_csv(DKB_CSV, GIRO, "dkb.csv")

    def test_dkb_import_und_umbuchung_auf_tagesgeld(self):
        self.sql("UPDATE konten SET iban=?, ziel_modus='sparen' WHERE id=?", (TG_IBAN, TAGESGELD))
        res = self.importiere()
        self.assertEqual((res["format"], res["neu"], res["doppelt"]), ("DKB", 3, 0))
        self.assertTrue(res["saldo"])
        spar = self.sql("SELECT betrag, kategorie FROM buchungen WHERE iban=?", (TG_IBAN,))
        self.assertEqual([tuple(r) for r in spar], [(-350.0, "Sparen")])   # Geld geht vom Giro weg: negativ
        self.assertEqual(self.sql("SELECT kategorie FROM buchungen WHERE betrag=2000")[0][0], "Gehalt")
        self.assertEqual([tuple(r) for r in self.sql("SELECT datum, saldo FROM salden WHERE konto_id=?", (GIRO,))],
                         [("2026-10-20", 1600.0)])

    def test_erneuter_import_legt_nichts_doppelt_an(self):
        self.importiere()
        res = self.importiere()
        self.assertEqual((res["neu"], res["doppelt"]), (0, 3))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM buchungen")[0][0], 3)

    def test_falsches_format_gibt_verstaendlichen_fehler(self):
        with A.app.test_request_context("/"):
            with self.assertRaises(ValueError):
                A.import_csv("a;b\n1;2\n", GIRO, "x.csv")


SEITEN = ["/", "/?modus=monat", "/analyse", "/analyse?ansicht=periode", "/analyse?z=gesamt", "/monate", "/buchungen", "/fixkosten", "/steuer", "/ausgleich", "/haus",
          "/vermoegen", "/toepfe", "/bargeld", "/regeln", "/import", "/bankprofile", "/personen", "/profil"]


class Vermoegen(Basis):
    """Vermögensseite: Tagesstände, Gesamtverlauf, Abschnitte je Konto und Ausblick."""

    def test_tagesstaende_aus_ankern_und_buchungen(self):
        anker = [{"datum": "2026-10-01", "saldo": 1000.0}, {"datum": "2026-10-10", "saldo": 900.0}]
        txs = [("2026-10-03", -50.0), ("2026-10-07", -50.0)]
        r = {p["datum"]: p["saldo"] for p in A.rekonstruiere(anker, txs, "2026-10-01")}
        self.assertEqual((r["2026-10-02"], r["2026-10-03"], r["2026-10-06"], r["2026-10-07"], r["2026-10-10"]),
                         (1000.0, 950.0, 950.0, 900.0, 900.0))
        self.assertNotIn("2026-10-02", {p["datum"] for p in A.rekonstruiere(anker, txs)})   # ohne Parameter wie bisher

    def test_gesamtverlauf_mit_tagespunkten(self):
        a = [{"datum": "2026-09-30", "saldo": 100.0}, {"datum": "2026-10-05", "saldo": 150.0}]
        b = [{"datum": "2026-09-30", "saldo": 10.0}, {"datum": "2026-10-07", "saldo": 20.0}]
        self.assertEqual([p["datum"] for p in A.gesamt_verlauf([a, b])], ["2026-09-30", "2026-10-07"])
        self.assertEqual(A.gesamt_verlauf([a, b], "2026-10-01"),
                         [{"datum": "2026-09-30", "saldo": 110.0}, {"datum": "2026-10-05", "saldo": 160.0},
                          {"datum": "2026-10-07", "saldo": 170.0}])

    def depot(self, datum, wert, einstand):
        depot = self.sql("SELECT id FROM konten WHERE typ='depot'")[0][0]
        self.sql("""INSERT INTO depot_positionen(datum, name, isin, kurs, stueck, assetklasse, wert, einstand, konto_id)
                    VALUES (?,?,?,?,?,?,?,?,?)""", (datum, "ETF", "IE00B4L5Y983", wert / 10, 10, "Aktien", wert, einstand, depot))
        self.saldo(datum, wert, depot)
        return depot

    def test_ausblick_anteil_aus_depot_einstand(self):
        self.depot("2026-05-01", 1000.0, 1000.0)
        depot = self.depot("2026-11-01", 2400.0, 2200.0)   # 1.200 € in gut 6 Monaten investiert ≈ 199 € pro Monat
        with A.app.test_request_context("/"):
            aktuell = [{"typ": "depot", "saldo": 2400.0, "einstand": [{"datum": "2026-05-01", "saldo": 1000.0},
                                                                    {"datum": "2026-11-01", "saldo": 2200.0}]},
                       {"typ": "tagesgeld", "saldo": 500.0}, {"typ": "giro", "saldo": 300.0}]
            a = A.ausblick_werte(aktuell, [400.0, 400.0, 400.0])
        self.assertEqual((a["sparrate"], a["anteil"], a["rendite"], a["eigen"]), (400.0, 50, 5.0, False))
        self.assertEqual(a["start"], {"depot": 2400.0, "spar": 500.0, "rest": 300.0})
        html = self.client.get("/vermoegen").get_data(as_text=True)
        self.assertIn(f'id="konto-{depot}"', html)
        self.assertIn('id="ausblick"', html)
        self.assertIn("v_assets", html)

    def test_ausblick_speichern_nur_geaenderte_werte(self):
        form = {"sparrate": "250,00", "auto_sparrate": "250.0", "anteil": "40", "auto_anteil": "40",
                "rendite": "6,5", "auto_rendite": "5.0", "zins": "2,0", "auto_zins": "2.0"}
        self.client.post("/vermoegen/ausblick", data=form)
        with A.app.test_request_context("/"):
            self.assertEqual(json.loads(A.einst("ausblick")), {"rendite": 6.5})
            self.assertEqual(A.ausblick_werte([], [])["rendite"], 6.5)
        self.client.post("/vermoegen/ausblick", data=dict(form, anteil="150"))   # ungültig: bleibt beim alten Wert
        with A.app.test_request_context("/"):
            self.assertEqual(json.loads(A.einst("ausblick")), {"rendite": 6.5})
        self.client.post("/vermoegen/ausblick", data={"zurueck": "1"})
        with A.app.test_request_context("/"):
            self.assertEqual(A.einst("ausblick"), "")
            self.assertEqual(A.ausblick_werte([], [])["rendite"], A.AUSBLICK_RENDITE)

    def test_ausblick_rentenbeginn(self):
        j = date.today().year + 30
        form = {"sparrate": "250,00", "auto_sparrate": "250.0", "anteil": "40", "auto_anteil": "40",
                "rendite": "6,5", "auto_rendite": "5.0", "zins": "2,0", "auto_zins": "2.0", "rente": f"{j}-04"}
        self.client.post("/vermoegen/ausblick", data=form)
        with A.app.test_request_context("/"):
            self.assertEqual(json.loads(A.einst("ausblick")), {"rendite": 6.5, "rente": f"{j}-04"})
            a = A.ausblick_werte([], [])
            self.assertEqual((a["rente"], a["rendite"], a["eigen"]), (f"{j}-04", 6.5, True))
        self.assertIn(f'value="{j}-04"', self.client.get("/vermoegen").get_data(as_text=True))
        self.client.post("/vermoegen/ausblick", data=dict(form, rente=f"05.{j}"))     # Schreibweise MM.JJJJ
        with A.app.test_request_context("/"):
            self.assertEqual(A.ausblick_werte([], [])["rente"], f"{j}-05")
        for falsch in ["1999-01", f"{j}-13", f"{date.today().year + 61}-01", "bald"]:   # ungültig: alter Wert bleibt
            self.client.post("/vermoegen/ausblick", data=dict(form, rente=falsch))
            with A.app.test_request_context("/"):
                self.assertEqual(A.ausblick_werte([], [])["rente"], f"{j}-05", falsch)
        self.client.post("/vermoegen/ausblick", data={"zurueck": "1"})                # Annahmen zurück, Rente bleibt
        with A.app.test_request_context("/"):
            a = A.ausblick_werte([], [])
            self.assertEqual((a["rente"], a["rendite"], a["eigen"]), (f"{j}-05", A.AUSBLICK_RENDITE, False))
        self.client.post("/vermoegen/ausblick", data=dict(form, rente=""))           # leer = kein Rentenbeginn
        with A.app.test_request_context("/"):
            self.assertIsNone(A.ausblick_werte([], [])["rente"])

    def test_bargeld_zaehlt_nicht_zum_vermoegen(self):
        self.saldo("2026-12-01", 1000.0)
        self.sql("INSERT INTO konten(name, typ, haus) VALUES ('Bargeld', 'bargeld', 0)")
        bar = self.sql("SELECT id FROM konten WHERE typ='bargeld'")[0][0]
        self.saldo("2026-12-01", 250.0, bar)
        html = self.client.get("/vermoegen").get_data(as_text=True)
        self.assertNotIn(f'id="konto-{bar}"', html)
        self.assertNotIn("250,00", html)
        self.assertIn('id="konto-1"', html)

    def test_ausblick_inflation(self):
        with A.app.test_request_context("/"):
            self.assertEqual(A.ausblick_werte([], [])["inflation"], A.AUSBLICK_INFLATION)
        form = {"inflation": "2,5", "auto_inflation": "2.0"}
        self.client.post("/vermoegen/ausblick", data=form)
        with A.app.test_request_context("/"):
            self.assertEqual(A.ausblick_werte([], [])["inflation"], 2.5)
        self.client.post("/vermoegen/ausblick", data=dict(form, inflation="25"))    # ungültig: alter Wert bleibt
        with A.app.test_request_context("/"):
            self.assertEqual(A.ausblick_werte([], [])["inflation"], 2.5)
        self.assertIn('id="ab_kaufkraft"', self.client.get("/vermoegen").get_data(as_text=True))


class Seiten(Basis):
    """Jede Seite muss ohne Serverfehler laden – leer und mit Daten, auf Deutsch und Englisch."""

    def pruefe_alle(self):
        for sprache in ("de", "en"):
            for url in SEITEN:
                with self.subTest(url=url, sprache=sprache):
                    r = self.client.get(url, headers={"Accept-Language": sprache}, follow_redirects=True)
                    self.assertLess(r.status_code, 500, f"{url} ({sprache}): HTTP {r.status_code}")

    def test_leere_datenbank(self):
        self.pruefe_alle()

    def test_ausgaben_nach_kategorie_mit_einnahmen(self):
        """Der Kreis bekommt die Einnahmen des Zeitraums mit, damit er den Anteil daran zeigen kann."""
        self.oktober()
        for url in ("/analyse?ansicht=periode&modus=monat", "/analyse?z=gesamt", "/monate?m=2026-10"):   # /monate leitet zur Monatsauswertung
            with self.subTest(url=url):
                html = self.client.get(url, follow_redirects=True).get_data(as_text=True)
                self.assertIn("{einnahmen: D.donut_einnahmen}", html)
                self.assertRegex(html, r'"donut_einnahmen":\s*2000\.0')

    def test_mit_daten(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        self.pruefe_alle()

    def test_uebersicht_zeigt_hinweise_nur_bei_bedarf(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1950.0)
        t = self.text("/?modus=monat")
        self.assertNotIn("ohne Kategorie", t)
        self.assertNotIn("Lücken-Prüfung", t)
        self.assertIn("Letzte Buchungen", t)
        self.buchung("2026-10-21", -10.0, "Unkategorisiert")
        self.saldo("2026-10-22", 1500.0)
        t = self.text("/?modus=monat")
        self.assertIn("1 Buchung(en) ohne Kategorie", t)
        self.assertIn("Lücken-Prüfung", t)

    def test_buchungsliste_liefert_details_je_zeile(self):
        self.buchung("2026-10-03", -42.18, "Lebensmittel", gp='REWE "Markt" & Co')
        html = self.client.get("/buchungen").get_data(as_text=True)
        self.assertIn('data-gp="REWE &#34;Markt&#34; &amp; Co"', html)
        self.assertIn('data-betrag="-42.18"', html)
        self.assertIn('data-kat="Lebensmittel"', html)

    def test_periode_aus_der_uebersicht_ist_verlinkt(self):
        self.oktober()
        html = self.client.get("/").get_data(as_text=True)
        ziel = re.search(r'href="(/analyse\?ansicht=periode[^"]*periode=2026-10-01[^"]*)"', html)
        self.assertTrue(ziel)
        self.assertIn("Geldfluss", self.text(ziel.group(1).replace("&amp;", "&")))

    def test_schnellsuche(self):
        self.buchung("2026-10-03", -42.18, "Lebensmittel", gp="REWE Markt")
        self.buchung("2026-10-09", -12.5, "Lebensmittel", gp="Bäcker")
        self.assertEqual(self.client.get("/suche?q=r").get_json(), {"kategorien": [], "buchungen": []})   # zu kurz
        d = self.client.get("/suche?q=rewe").get_json()
        self.assertEqual([b["name"] for b in d["buchungen"]], ["REWE Markt"])
        self.assertEqual(d["buchungen"][0]["betrag"], "-42,18 €")
        self.assertIn("q=rewe", d["alle"])
        d = self.client.get("/suche?q=lebensm").get_json()
        self.assertEqual([k["name"] for k in d["kategorien"]], ["Lebensmittel"])
        self.assertEqual(d["kategorien"][0]["farbe"], "var(--c1)")


class SteuerCheck(Basis):
    def auswertung(self, jahr="2025"):
        with A.app.test_request_context("/"):
            return A.steuer_auswertung(jahr)

    def setzen(self, bid, aktion, art=""):
        r = self.client.post("/steuer/setzen", data={"id": str(bid), "aktion": aktion, "art": art})
        self.assertEqual(r.status_code, 302)

    def id_von(self, gp):
        return self.sql("SELECT id FROM buchungen WHERE gegenpartei=? ORDER BY datum", (gp,))[0][0]

    def test_vorschlaege_nach_stichworten(self):
        self.buchung("2025-03-01", -50.0, "Sonstiges", gp="UNICEF Deutschland")
        self.buchung("2025-03-02", -80.0, "Gesundheit", gp="Zahnarztpraxis Dr. Müller")
        self.buchung("2025-03-03", -12.0, "Gesundheit", gp="Löwen-Apotheke")
        self.buchung("2025-03-04", -95.0, "Wohnen & Kredit", gp="Bezirksschornsteinfeger Huber")
        self.buchung("2025-03-05", -60.0, "Versicherung & Gebühren", gp="HUK Privathaftpflicht")
        self.buchung("2025-03-06", -16.0, "Sonstiges", gp="ver.di Mitgliedsbeitrag")
        self.buchung("2025-03-07", 12.34, "Einnahmen", gp="Bank", konto=TAGESGELD)
        self.sql("UPDATE buchungen SET zweck='Zinsgutschrift' WHERE betrag=12.34")
        v = {r["gegenpartei"]: (r["art"], r["sicherheit"]) for r in self.auswertung()["vorschlaege"]}
        self.assertEqual(v["UNICEF Deutschland"], ("Spenden", "sicher"))
        self.assertEqual(v["Zahnarztpraxis Dr. Müller"], ("Krankheitskosten", "sicher"))
        self.assertEqual(v["Löwen-Apotheke"], ("Krankheitskosten", "prüfen"))
        self.assertEqual(v["Bezirksschornsteinfeger Huber"], ("Handwerkerleistungen", "sicher"))
        self.assertEqual(v["HUK Privathaftpflicht"], ("Versicherungsbeiträge", "sicher"))
        self.assertEqual(v["ver.di Mitgliedsbeitrag"], ("Werbungskosten / Arbeitsmittel", "sicher"))
        self.assertEqual(v["Bank"], ("Kapitalerträge", "sicher"))

    def test_nicht_absetzbares_wird_nicht_vorgeschlagen(self):
        self.buchung("2025-03-01", -9.0, "Versicherung & Gebühren", gp="Allianz Hausratversicherung")
        self.buchung("2025-03-02", -40.0, "Lebensmittel", gp="REWE Markt")
        self.buchung("2025-03-03", -120.0, "Mobilität", gp="Elektronik Shop")
        self.buchung("2025-03-04", -300.0, "Umbuchung", gp="Spende an mich selbst")
        self.assertEqual(self.auswertung()["vorschlaege"], [])

    def test_uebernehmen_und_gedaechtnis_im_folgejahr(self):
        self.buchung("2025-03-01", -50.0, "Sonstiges", gp="Kinderhilfe Musterstadt e.V.")
        self.buchung("2026-03-01", -50.0, "Sonstiges", gp="Kinderhilfe Musterstadt e.V.")
        self.setzen(self.id_von("Kinderhilfe Musterstadt e.V."), "ja", "Spenden")
        a25, a26 = self.auswertung("2025"), self.auswertung("2026")
        self.assertEqual([(r["art"], r["auto"]) for r in a25["bestaetigt"]], [("Spenden", False)])
        self.assertEqual([(r["art"], r["auto"]) for r in a26["bestaetigt"]], [("Spenden", True)])
        self.assertEqual(a26["vorschlaege"], [])

    def test_ablehnen_und_gedaechtnis(self):
        self.buchung("2025-03-01", -30.0, "Freizeit / Shopping", gp="TSV Musterstadt e.V.")
        self.buchung("2025-09-01", -30.0, "Freizeit / Shopping", gp="TSV Musterstadt e.V.")
        self.setzen(self.id_von("TSV Musterstadt e.V."), "nein")
        a = self.auswertung()
        self.assertEqual(a["vorschlaege"], [])
        self.assertEqual(sorted(r["auto"] for r in a["abgelehnt"]), [False, True])
        self.setzen(self.id_von("TSV Musterstadt e.V."), "offen")     # zurücknehmen
        self.assertEqual(len(self.auswertung()["vorschlaege"]), 2)

    def test_haendler_werden_nicht_gemerkt(self):
        self.buchung("2025-03-01", -40.0, "Sonstiges", gp="AMAZON EU S.A R.L.")
        self.buchung("2025-04-01", -25.0, "Sonstiges", gp="AMAZON EU S.A R.L.")
        self.setzen(self.id_von("AMAZON EU S.A R.L."), "ja", "Werbungskosten / Arbeitsmittel")
        a = self.auswertung()
        self.assertEqual(len(a["bestaetigt"]), 1)      # nur die eine bestätigte, der zweite Kauf nicht automatisch
        self.assertFalse(a["bestaetigt"][0]["auto"])

    @unittest.skipIf(__import__("sqlite3").sqlite_version_info < (3, 35), "SQLite ohne DROP COLUMN")
    def test_alte_markierungen_gelten_als_bestaetigt(self):
        self.buchung("2025-03-01", -200.0, "Wohnen & Kredit", gp="Malerbetrieb Klecks")
        self.sql("UPDATE buchungen SET steuer='Handwerkerleistungen', steuer_status=NULL")
        with sqlite3_verbindung() as c:
            c.execute("ALTER TABLE buchungen DROP COLUMN steuer_status")
        A.init_db()
        self.assertEqual([r["art"] for r in self.auswertung()["bestaetigt"]], ["Handwerkerleistungen"])

    def test_seite_csv_und_hinweise(self):
        self.buchung("2025-03-01", -350.0, "Sonstiges", gp="Ärzte ohne Grenzen")
        self.buchung("2025-03-02", -2000.0, "Gesundheit", gp="Zahnarztpraxis Dr. Müller")
        self.setzen(self.id_von("Ärzte ohne Grenzen"), "ja", "Spenden")
        self.setzen(self.id_von("Zahnarztpraxis Dr. Müller"), "ja", "Krankheitskosten")
        self.client.post("/steuer/einkuenfte", data={"jahr": "2025", "gde": "80.000"})
        t = self.text("/steuer?jahr=2025")
        self.assertIn("Zuwendungsbestätigung nötig", t)
        self.assertIn("Zumutbare Belastung bei 80.000,00 € Einkünften: 4.135,30 €", t)
        csv_text = self.client.get("/steuer.csv?jahr=2025").get_data(as_text=True)
        self.assertIn("Spenden;Anlage Sonderausgaben;2025-03-01", csv_text)
        self.assertIn(";350,00;", csv_text)
        self.assertNotIn("Vorschläge prüfen", t)
        self.text("/steuer?jahr=2025&q=zahnarzt")
        self.text("/steuer?jahr=2025", "en")

    def test_mehrfachauswahl_mit_eigener_art_je_buchung(self):
        self.buchung("2025-03-01", -50.0, "Sonstiges", gp="UNICEF")
        self.buchung("2025-03-02", -80.0, "Gesundheit", gp="Zahnarzt Weiß")
        self.buchung("2025-03-03", -10.0, "Sonstiges", gp="Kiosk")
        u, z, k = self.id_von("UNICEF"), self.id_von("Zahnarzt Weiß"), self.id_von("Kiosk")
        r = self.client.post("/steuer/setzen", headers={"X-Requested-With": "fetch"},
                             data={"aktion": "ja", "id": [str(u), str(z)], f"art_{u}": "Spenden", f"art_{z}": "Krankheitskosten"})
        self.assertEqual(r.get_json(), {"ok": True})
        self.assertEqual(sorted((x["gegenpartei"], x["art"]) for x in self.auswertung()["bestaetigt"]),
                         [("UNICEF", "Spenden"), ("Zahnarzt Weiß", "Krankheitskosten")])
        r = self.client.post("/steuer/setzen", data={"aktion": "ja", "id": [str(k)], f"art_{k}": "Quatsch"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/steuer/setzen", data={"aktion": "nein", "id": [str(u), str(z)]})
        self.assertEqual(self.auswertung()["bestaetigt"], [])

    def test_bestaetigte_ohne_speichern_knopf(self):
        self.buchung("2025-03-01", -50.0, "Sonstiges", gp="UNICEF")
        self.setzen(self.id_von("UNICEF"), "ja", "Spenden")
        html = self.client.get("/steuer?jahr=2025").get_data(as_text=True)
        self.assertNotIn(">Speichern<", html)
        self.assertIn("data-sofort", html)
        self.assertIn('class="zsel"', html)

    def test_behinderung_pauschbetraege(self):
        self.assertEqual(A.behinderung_steuer(50, [])["pausch"], 1140)
        self.assertEqual(A.behinderung_steuer(50, [])["fahrt"], 0)
        self.assertEqual(A.behinderung_steuer(70, ["G"])["fahrt"], 900)
        self.assertEqual(A.behinderung_steuer(80, [])["fahrt"], 900)
        self.assertEqual(A.behinderung_steuer(100, ["aG"])["fahrt"], 4500)
        self.assertEqual(A.behinderung_steuer(100, ["H"])["pausch"], 7400)
        self.assertIsNone(A.behinderung_steuer(0, []))
        with A.app.test_request_context("/"):
            self.assertEqual(len(A.behinderung_steuer(50, ["G"])["hinweise"]), 2)   # Arbeitsweg + Krankheitskosten
            self.assertEqual(len(A.behinderung_steuer(40, [])["hinweise"]), 0)

    def test_behinderung_speichern_anzeigen_und_vorjahr(self):
        self.buchung("2025-03-01", -80.0, "Gesundheit", gp="Zahnarzt Weiß")
        self.buchung("2026-03-01", -80.0, "Gesundheit", gp="Zahnarzt Weiß")
        r = self.client.post("/steuer/behinderung", data={"jahr": "2025", "name_1": "Alex", "gdb_1": "50", "gdb_2": "0"})
        self.assertEqual(r.status_code, 302)
        t = self.text("/steuer?jahr=2025")
        self.assertIn("GdB 50", t)
        self.assertIn("Pauschbetrag 1.140,00 €", t)
        self.assertIn("Feststellungsbescheid", t)
        t26 = self.text("/steuer?jahr=2026")
        self.assertIn("Pauschbetrag 1.140,00 €", t26)
        self.assertIn("Angaben aus 2025 übernommen", t26)
        csv_text = self.client.get("/steuer.csv?jahr=2025").get_data(as_text=True)
        self.assertIn("Behinderten-Pauschbetrag;Anlage Außergewöhnliche Belastungen;;;Alex;GdB 50;1140,00", csv_text)
        self.client.post("/steuer/behinderung", data={"jahr": "2026", "gdb_1": "0", "gdb_2": "0"})   # ab 2026 keiner mehr
        self.assertNotIn("Pauschbetrag 1.140,00 €", self.text("/steuer?jahr=2026"))
        self.assertIn("Pauschbetrag 1.140,00 €", self.text("/steuer?jahr=2025"))
        self.text("/steuer?jahr=2025", "en")

    def test_zumutbare_belastung(self):
        self.assertEqual(A.zumutbare_belastung(10000), 400.0)
        self.assertEqual(A.zumutbare_belastung(80000), 4135.3)

    def test_steuerfeld_ist_aus_buchungen_und_regeln_verschwunden(self):
        self.buchung("2025-03-01", -50.0, "Sonstiges", gp="UNICEF")
        for url in ("/buchungen", "/regeln"):
            html = self.client.get(url).get_data(as_text=True)
            self.assertNotIn("Haushaltsnahe Dienstleistungen", html, url)   # keine Steuer-Art-Auswahl mehr


def sqlite3_verbindung():
    import contextlib
    import sqlite3

    @contextlib.contextmanager
    def v():
        c = sqlite3.connect(A.DB_PATH)
        try:
            yield c
            c.commit()
        finally:
            c.close()
    return v()


class Uebersetzung(unittest.TestCase):
    def pruefe(self, template):
        with open(os.path.join(APP_DIR, "static", "i18n", "en.json"), encoding="utf-8") as f:
            en = json.load(f)
        with open(os.path.join(APP_DIR, "templates", template), encoding="utf-8") as f:
            texte = re.findall(r'''_\((["'])(.+?)\1''', f.read())
        texte = [t for _, t in texte]
        self.assertTrue(texte)
        self.assertEqual([t for t in texte if t not in en], [])

    def test_kachel(self):
        self.pruefe("_veraenderung.html")

    def test_steuer_seite(self):
        self.pruefe("steuer.html")

    def test_uebersicht(self):
        self.pruefe("dashboard.html")

    def test_umgebaute_seiten(self):
        for seite in ("base.html", "periode.html", "buchungen.html", "vermoegen.html"):
            with self.subTest(seite=seite):
                self.pruefe(seite)

    def test_steuerwissen(self):
        with open(os.path.join(APP_DIR, "static", "i18n", "en.json"), encoding="utf-8") as f:
            en = json.load(f)
        texte = [e for _, _, s, e in A.STEUER_WISSEN if s] + [i["text"] for i in A.STEUER_INFO.values()] \
            + [i["formular"] for i in A.STEUER_INFO.values() if i["formular"]] + A.STEUER_CHECKLISTE + A.STEUER_ARTEN \
            + ["Zinsen oder Dividenden", "Kategorie Gesundheit: zählt nur mit Rezept bzw. Verordnung",
               "Sie zählen zusätzlich zum Behinderten-Pauschbetrag.", "Behinderten-Pauschbetrag", "Behinderungsbedingte Fahrtkostenpauschale",
               "Feststellungsbescheid bzw. Schwerbehindertenausweis (GdB und Merkzeichen)", "Person",
               "Arbeitsweg: statt Entfernungspauschale die tatsächlichen Kosten oder pauschal 0,30 € je gefahrenem Kilometer (Hin- und Rückweg).",
               "Schwerbehindert: Krankheitskosten zählen zusätzlich zum Pauschbetrag.",
               "Doppelt abgebucht? {n}: zweimal {b} ({a} und {c})", "Neue regelmäßige Zahlung seit {d}: {n}, {b} im Monat",
               "Teurer geworden: {n} kostet jetzt {b} statt {a} (+{p} %)", "Noch nicht eingegangen: {n} ({b}) war um den {d} erwartet",
               "Ungewöhnlich hoch: {b} bei {n} am {d} (sonst in „{k}“ meist um {t})"]
        self.assertEqual([t for t in texte if t not in en], [])


if __name__ == "__main__":
    unittest.main()
