# Finanzen lokal

**Deutsch** | [English](README.en.md)

Lokale Finanzübersicht (Flask + SQLite), komplett ohne Cloud: Umsatzlisten (DKB, Volksbank, Sparkasse) und Depotexporte
werden von Hand als CSV (Depot auch als PDF) importiert.

Weitere Banken lassen sich ohne Änderung am Programm über Bankprofile anbinden (Import > Bankprofile). Profile enthalten nur Spaltennamen und Formate und lassen sich als `banken.json` teilen.

## Sprachen

Die App gibt es auf Deutsch und Englisch. Der Knopf oben rechts schaltet um, ohne eigene Wahl folgt sie der Browsersprache. Weitere Sprachen lassen sich als `finanz/static/i18n/<sprache>.json` ergänzen; `python3 tools/i18n_check.py <sprache>` zeigt, was noch fehlt.

## Sicherheit

**Ohne Passwort und ohne angelegte Personen hat die App keine Anmeldung.** Als Home-Assistant-Add-on ist sie im ganzen Heimnetz erreichbar, und jeder dort kann deine Finanzdaten sehen. Setze deshalb direkt nach der Installation ein Passwort oder lege unter „Personen“ Zugänge an.

Die Verbindung läuft unverschlüsselt über HTTP. Gib den Port 5055 daher nicht ins Internet frei, sondern nutze für den Zugriff von unterwegs ein VPN wie WireGuard.

## Installation

- **Als Home-Assistant-Add-on:** siehe [INSTALLATION.txt](INSTALLATION.txt).
- **Lokal am Rechner:** Im Ordner `finanz` `start.command` (Mac) bzw. `start.bat` (Windows) starten, danach <http://127.0.0.1:5055> öffnen.

## Dokumentation

- Add-on-Kurzanleitung: [finanz/DOCS.md](finanz/DOCS.md)
- Funktionen und Änderungen pro Version: [finanz/LIESMICH.txt](finanz/LIESMICH.txt)

Die Daten (Datenbank, Sicherungen, `secret.key`) liegen außerhalb des Codes und gehören nicht ins Repository.

## Lizenz

[MIT](LICENSE)
