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
        t = self.text("/?modus=monat")
        self.assertIn("Veränderung Girokonto +950,00 € Einnahmen − Ausgaben − Gespart", t)

    def test_kontostand_passt_kein_hinweis(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1950.0)
        t = self.text("/?modus=monat")
        self.assertIn("Veränderung Girokonto +950,00 € Kontostand 1.000,00 € → 1.950,00 €", t)
        self.assertNotIn("fehlen", t)

    def test_luecke_zeigt_kontostand_und_hinweis(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        for url in ("/?modus=monat", "/analyse?z=2026"):
            t = self.text(url)
            self.assertIn("Veränderung Girokonto +600,00 € Kontostand 1.000,00 € → 1.600,00 €", t, url)
            self.assertIn("Buchungen ergeben +950,00 €, -350,00 € fehlen", t, url)

    def test_englisch(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        t = self.text("/?modus=monat", "en")
        self.assertIn("Change in checking account +600,00 €", t)
        self.assertIn("Transactions add up to +950,00 €, -350,00 € missing", t)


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


SEITEN = ["/", "/analyse", "/analyse?z=gesamt", "/monate", "/buchungen", "/fixkosten", "/steuer", "/ausgleich", "/haus",
          "/vermoegen", "/toepfe", "/bargeld", "/regeln", "/import", "/bankprofile", "/personen", "/profil"]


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

    def test_mit_daten(self):
        self.oktober()
        self.saldo("2026-09-25", 1000.0)
        self.saldo("2026-10-20", 1600.0)
        self.pruefe_alle()


class Uebersetzung(unittest.TestCase):
    def test_neue_texte_der_kachel_sind_uebersetzt(self):
        with open(os.path.join(APP_DIR, "static", "i18n", "en.json"), encoding="utf-8") as f:
            en = json.load(f)
        with open(os.path.join(APP_DIR, "templates", "_veraenderung.html"), encoding="utf-8") as f:
            texte = re.findall(r'_\("([^"]+)"', f.read())
        self.assertTrue(texte)
        self.assertEqual([t for t in texte if t not in en], [])


if __name__ == "__main__":
    unittest.main()
