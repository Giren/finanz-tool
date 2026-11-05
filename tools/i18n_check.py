#!/usr/bin/env python3
"""Prüft, ob jeder Text der App eine Übersetzung hat / Checks that every app text has a translation.

Aufruf / Usage: python3 tools/i18n_check.py [en]
Exit code 1 bei fehlenden Übersetzungen oder abweichenden Platzhaltern / on missing translations or placeholder mismatches.
"""
import ast
import json
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "finanz")
SPRACHE = sys.argv[1] if len(sys.argv) > 1 else "en"
# Werte, die erst zur Laufzeit in tr() landen, z. B. aus Datenbankfeldern oder Variablen
LAUFZEIT = ["giro", "tagesgeld", "depot", "darlehen", "bargeld", "monatlich", "Gehalt", "Sonstige Einnahmen", "Erstattungen",
            "Entnahme aus Sparen", "Guthaben aus Vorperiode", "Interne Umbuchung", "Sparen", "Bleibt auf dem Konto",
            "vom Darlehenskonto", "automatisch aus dem Import angelegt – Sollzins und Zinsbindung bitte ergänzen",
            "aus Buchung übernommen", "Manuelle Buchung", "Anfangsbestand", "Zubuchung", "Barzahlung", "Zugebucht", "Abgebucht",
            "Girokonten", "Sparkonten", "Depots", "Darlehenskonten", "Bargeld", "Giro", "Tagesgeld / Sparkonto", "Depot", "Darlehen",
            "Gegenpartei oder Zweck", "Gegenpartei", "Verwendungszweck", "Gegenpartei + Zweck",
            "Art", "Datum", "Konto", "Betrag", "Notiz", "Kategorie", "TT.MM.JJJJ", "JJJJ-MM-TT", "TT/MM/JJJJ", "MM/TT/JJJJ", "TT-MM-JJJJ",
            "IBAN des eigenen Kontos", "Buchungsdatum", "Ausgang / Soll (wenn getrennte Spalten)", "Eingang / Haben (wenn getrennte Spalten)",
            "Soll/Haben-Kennzeichen (S/H)", "Kontostand nach Buchung", "IBAN der Gegenseite", "Gegenpartei bei Eingängen (wenn eigene Spalte)",
            "Referenz", "Buchungstext (Ersatz für leere Felder)", "Spalte für vorgemerkte Umsätze"]
NAMEN = {"FOKUS", "WEITERE", "SPEZIAL", "STEUER_ARTEN", "MONATE", "MODI", "MODUS_KAT", "RHYTHMEN", "JS_TEXTE", "TRENNZEICHEN"}


def texte():
    gefunden = set(LAUFZEIT)
    baum = ast.parse(open(os.path.join(ROOT, "app.py"), encoding="utf-8").read())
    for k in ast.walk(baum):
        if isinstance(k, ast.Assign) and any(isinstance(z, ast.Name) and z.id in NAMEN for z in k.targets):
            if isinstance(k.value, ast.Dict):
                wurzeln = k.value.values
            else:
                wurzeln = [k.value]
            for w in wurzeln:
                for c in ast.walk(w):
                    if isinstance(c, ast.Constant) and isinstance(c.value, str):
                        gefunden.add(c.value)
        if isinstance(k, ast.Call) and isinstance(k.func, ast.Name) and k.func.id == "tr" and k.args:
            for c in (k.args[0].body, k.args[0].orelse) if isinstance(k.args[0], ast.IfExp) else (k.args[0],):
                if isinstance(c, ast.Constant) and isinstance(c.value, str):
                    gefunden.add(c.value)
    aufruf = re.compile(r"""(?<![\w.])(?:_|_js|tr)\(\s*('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""")
    ordner = os.path.join(ROOT, "templates")
    for datei in sorted(os.listdir(ordner)):
        for m in aufruf.finditer(open(os.path.join(ordner, datei), encoding="utf-8").read()):
            gefunden.add(ast.literal_eval(m.group(1)))
    return {t for t in gefunden if t and not t.startswith("-")}


def platzhalter(t):
    return sorted(set(re.findall(r"\{(\w+)\}", t)))


def main():
    pfad = os.path.join(ROOT, "static", "i18n", f"{SPRACHE}.json")
    uebersetzung = json.load(open(pfad, encoding="utf-8")) if os.path.exists(pfad) else {}
    alle = texte()
    fehlend = sorted(alle - set(uebersetzung))
    falsch = [k for k, v in uebersetzung.items() if k != "_name" and platzhalter(k) != platzhalter(v)]
    anfz = [k for k, v in uebersetzung.items() if k != "_name" and '"' in re.sub(r'href="\{url\}"', "", v)]
    unbenutzt = sorted(set(uebersetzung) - alle - {"_name"})
    for titel, liste in (("FEHLT / MISSING", fehlend), ("PLATZHALTER / PLACEHOLDERS", falsch),
                         ("ANFÜHRUNGSZEICHEN / DOUBLE QUOTES", anfz), ("UNBENUTZT / UNUSED", unbenutzt)):
        for t in liste:
            print(f"{titel}: {t}")
    print(f"{len(alle)} Texte, {len(fehlend)} fehlen / {len(alle)} texts, {len(fehlend)} missing")
    return 1 if fehlend or falsch or anfz else 0


if __name__ == "__main__":
    sys.exit(main())
