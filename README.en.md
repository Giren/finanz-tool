# Finanzen lokal

[Deutsch](README.md) | **English**

A local personal finance overview (Flask + SQLite) that runs entirely without the cloud. You import transaction lists (DKB, Volksbank, Sparkasse) and securities account exports by hand as CSV files; securities account exports also work as PDF.

The app's interface is in German. The English documents quote its labels in German so that you can find them on screen.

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
