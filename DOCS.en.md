# Finanzen lokal

[Deutsch](DOCS.md) | **English**

Web interface: `http://<Home-Assistant-IP>:5055` (on your home network or via WireGuard).

**Password (optional):** Enter it in the add-on configuration. The browser then asks for a user name (anything works) and the password.

**Data:** Stored in the add-on data folder and included in regular Home Assistant backups (the add-on is stopped briefly for this).
The app also creates a daily copy and keeps the last 14.
Moving from a Mac: on the Mac, go to Import and choose "Datenbank herunterladen" (download database); here, go to Import and choose "Datenbank einspielen" (restore database).

**People:** Under "Personen" (administrators only), create people with their own passwords and assign accounts to them. The app's "Passwort" field is then no longer needed.
**Forgotten password:** Enter `reset:NEWPASSWORD` in the "Passwort" field, restart the app, then clear the field.

**New in 1.3:** Transfers between your own accounts detected by IBAN (Import > Konten), import log with undo, gap check, fixed costs, annual tax list,
settlement between two people, and an app icon. Details are in `LIESMICH.en.txt`.
