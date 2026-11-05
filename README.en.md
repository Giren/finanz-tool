# Finanzen lokal

[Deutsch](README.md) | **English**

A local personal finance overview (Flask + SQLite) that runs entirely without the cloud. You import transaction lists (DKB, Volksbank, Sparkasse) and securities account exports by hand as CSV files; securities account exports also work as PDF.

You can connect other banks without changing the program by using bank profiles (Import > Bank profiles). Profiles only contain column names and formats and can be shared as `banken.json`.

## Languages

The app is available in German and English. The button at the top right switches the language; without a choice of your own, the app follows your browser language. You can add more languages as `finanz/static/i18n/<language>.json`; `python3 tools/i18n_check.py <language>` shows what is still missing.

The longer English documents were written for the German interface, so they quote its labels in German.

## Security

**Without a password and without any people set up, the app has no login.** As a Home Assistant add-on, it is reachable from your entire home network, and anyone there can see your financial data. Set a password right after installing, or create logins under "Personen" (people).

The connection uses unencrypted HTTP. Do not expose port 5055 to the internet; use a VPN such as WireGuard for access from outside your home.

## Installation

- **As a Home Assistant add-on:** see [INSTALLATION.en.txt](INSTALLATION.en.txt).
- **Locally on your computer:** in the `finanz` folder, run `start.command` (Mac) or `start.bat` (Windows), then open <http://127.0.0.1:5055>.

## Documentation

- Add-on quick guide: [finanz/DOCS.en.md](finanz/DOCS.en.md)
- Features and changes per version: [finanz/LIESMICH.en.txt](finanz/LIESMICH.en.txt)

Your data (database, backups, `secret.key`) is stored outside the code and does not belong in the repository.

## License

[MIT](LICENSE)
