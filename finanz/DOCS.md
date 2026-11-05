# Finanzen lokal

**Deutsch** | [English](DOCS.en.md)

Weboberfläche: `http://<IP-von-Home-Assistant>:5055` (im Heimnetz oder über WireGuard).

**Passwort:** In der Add-on-Konfiguration eintragen. Der Browser fragt dann nach Benutzer (beliebig) und Passwort. Ohne Passwort und ohne angelegte Personen hat die App keine Anmeldung und ist im ganzen Heimnetz erreichbar. Port 5055 nicht ins Internet freigeben.

**Daten:** liegen im Add-on-Datenordner und sind Teil der normalen Home-Assistant-Backups (Add-on wird dafür kurz gestoppt).
Zusätzlich legt die App täglich eine Kopie an (die letzten 14 bleiben).
Umzug vom Mac: dort unter Import "Datenbank herunterladen", hier unter Import "Datenbank einspielen".

**Personen:** Unter „Personen“ (Administrator) Personen mit eigenem Passwort anlegen und Konten zuordnen. Das Feld „Passwort“ dieser App wird dann nicht mehr gebraucht.
**Passwort vergessen:** im Feld „Passwort“ `reset:NEUESPASSWORT` eintragen, App neu starten, danach das Feld leeren.

**Neu in 1.3:** Umbuchungen per IBAN (Import > Konten), Import-Protokoll mit Rückgängig, Lücken-Prüfung, Fixkosten, Steuer-Jahresliste,
Ausgleich zwischen zwei Personen und App-Symbol. Ausführlich in `LIESMICH.txt`.

**Update ohne Neubau:** Unter Import > Programm-Version eine ZIP-Datei hochladen (z. B. „Download ZIP“ von GitHub). Die App startet danach selbst neu, die Daten bleiben unverändert.
