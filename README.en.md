# Finanzen lokal

[Deutsch](README.md) | **English**

A local personal finance overview (Flask + SQLite) that runs entirely without the cloud. You import transaction lists (DKB, Volksbank, Sparkasse) and securities account exports by hand as CSV files; securities account exports also work as PDF.

- As a Home Assistant add-on: see `INSTALLATION.en.txt` and `DOCS.en.md`.
- Locally on your computer: run `start.command` (Mac) or `start.bat` (Windows), then open http://127.0.0.1:5055.
- Changes per version: `LIESMICH.en.txt`.

The app's interface is in German. The English documents quote its labels in German so that you can find them on screen.

Your data (database, backups, `secret.key`) is stored outside the code and does not belong in the repository.
