# Self-hosted Invoices

A small self-hosted, mobile-first PWA for collecting invoices from Gmail, extracting Slovenian e-invoice data, tracking payment status, generating UPN QR payment codes, and matching bank-payment webhooks.

The application is designed for a trusted private network and runs comfortably on a local Windows PC. It can also be moved to a VPS later.

> [!WARNING]
> The web interface has no built-in user authentication. Do not expose it directly to the public internet. Use a private network such as Tailscale, or put it behind a properly configured authenticated reverse proxy.

## Screenshots

### Application

<p align="center">
  <img src="docs/screenshots/invoice-list.jpg" alt="Mobile invoice list" width="260">
  &nbsp;
  <img src="docs/screenshots/invoice-detail.jpg" alt="Mobile invoice detail and recent transactions" width="260">
  &nbsp;
  <img src="docs/screenshots/stats.jpg" alt="Mobile payment statistics" width="260">
</p>

### Notification and payment matching flow

<p align="center">
  <img src="docs/screenshots/new-invoice-notification.jpg" alt="New invoice push notification" width="310">
  &nbsp;
  <img src="docs/screenshots/matched-payment-notification.jpg" alt="N26 payment matched to an invoice" width="310">
</p>

The current user interface is in Slovenian.

## Features

- Periodically imports new messages and attachments from a dedicated Gmail inbox over IMAP.
- Stores metadata in SQLite and attachments on the local filesystem.
- Separates regular mail from invoices, with manual reclassification at any time.
- Detects invoices from e-SLOG XML or a Slovenian `UPNQR` payload embedded in a PDF.
- Extracts the partner, amount, due date, purpose, payment reference, IBAN, invoice number, and original QR payload.
- Tracks unpaid, paid, and archived invoices, including the exact payment timestamp.
- Displays or downloads a regenerated UPN QR code suitable for scanning in a banking app.
- Matches N26 transfer notifications received through a webhook to unpaid invoices by normalized partner name and amount.
- Shows recent partner transactions, monthly totals, partner statistics, and unmatched webhook payments.
- Supports installable PWA mode, offline shell caching, mobile PDF previews, and configurable Web Push notifications.
- Uses SPA navigation with browser Back support and scroll-position restoration.
- Persists application and error logs in SQLite and exposes the latest entries in the UI.

## How it works

```text
Gmail inbox
    |
    v
Background IMAP sync ---> SQLite metadata + local attachments
    |                               |
    v                               v
e-SLOG / UPNQR analysis       Mobile-first FastAPI PWA
                                    ^
                                    |
N26 notification -> Tasker -> authenticated webhook -> payment matching
```

## Requirements

- Python 3.10 or newer
- A dedicated Gmail mailbox with IMAP access and a Google App Password
- A modern browser for the PWA
- Tailscale is recommended for private phone access and HTTPS

## Quick start

### Windows PowerShell

```powershell
git clone https://github.com/JakaToman/selfhosted-invoices.git
cd selfhosted-invoices

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env`, then start the server:

```powershell
python run.py
```

Open [http://localhost:8000](http://localhost:8000).

### Environment variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `GMAIL_ADDRESS` | Dedicated Gmail inbox | none |
| `GMAIL_APP_PASSWORD` | Google App Password | none |
| `HOST` | Listening address | `0.0.0.0` |
| `PORT` | HTTP port | `8000` |
| `SYNC_INTERVAL_MINUTES` | Gmail polling interval | `15` |
| `DATA_DIR` | SQLite database, attachments, logs, and VAPID key | `./data` |
| `API_TOKEN` | Token required by the payment webhook | `change-me` |

Use a long, random value for `API_TOKEN`. The application refuses webhook requests while it is left at `change-me`.

## Gmail setup

1. Use a dedicated Gmail mailbox if possible.
2. Enable Google 2-Step Verification.
3. Create an App Password for the application.
4. Put the mailbox address and App Password in `.env`.
5. Start the app and use **Refresh** to run the first import immediately.

Imported Gmail UIDs are remembered separately, so removing an item from the local UI does not cause old messages to be imported again.

## Private phone access and PWA installation

For basic private access, open `http://TAILSCALE_IP:8000` from another device in the same tailnet.

PWA installation and Web Push require HTTPS. Enable MagicDNS and HTTPS certificates in the Tailscale admin console, then run:

```powershell
tailscale serve --bg --yes 8000
```

Open the HTTPS URL shown by `tailscale serve status` on the phone and install the app from the browser menu.

## N26 payment webhook

The endpoint accepts N26 transfer-confirmation text such as:

```text
GEN-I, d.o.o. has received your bank transfer of €69.17
```

Send it as a `POST` request to:

```text
/api/webhooks/placilo
```

Include either:

```http
X-API-Token: your-random-token
Content-Type: text/plain; charset=utf-8
```

or an `Authorization: Bearer ...` header.

For Tasker, use an **HTTP Request** action with the HTTPS Tailscale URL, the headers above, and `%evtprm3` as the request body. Every valid payment is stored. If its amount and normalized partner name match an unpaid invoice, the invoice is marked as paid and linked to that webhook record. Duplicate notification text received within five minutes is handled idempotently.

## Invoice detection

- e-SLOG XML with invoice content is treated as the primary structured source.
- Up to the first eight pages of a PDF are rendered and scanned for a QR payload beginning with `UPNQR`.
- e-SLOG data can be supplemented by values decoded from the QR code.
- When XML contains payment data but the PDF has no QR code, the app generates a valid Slovenian UPN QR payload.
- Manual classification always takes precedence over later automatic analysis.

## Data and privacy

Runtime state is stored under `data/`:

```text
data/
|-- racuni.sqlite3
|-- attachments/
`-- vapid_private.pem
```

The entire directory, `.env`, private keys, databases, logs, and original local screenshots are excluded from Git. Email HTML is rendered in a sandboxed iframe, and private message content is not placed in the PWA application cache.

Back up `data/` before upgrades or migrations. Schema changes must preserve existing rows, IDs, attachment relationships, webhook matches, settings, and push subscriptions.

## Main routes and API

| Route | Purpose |
| --- | --- |
| `/` | SPA shell and regular-mail view |
| `/?view=invoices` | All invoices with partner filtering |
| `/?view=unpaid` | Unpaid invoices and QR actions |
| `/?view=stats` | Payment and partner statistics |
| `/emails/{id}` | Email or invoice detail |
| `/api/emails` | Filtered message lists and counters |
| `/api/stats` | Payment statistics and webhook history |
| `/api/settings` | Sync interval and notification preferences |
| `POST /api/sync` | Immediate Gmail synchronization |
| `POST /api/webhooks/placilo` | Authenticated payment notification ingestion |
| `/emails/{id}/qr.png` | Generated UPN QR PNG |
| `/health` | Health check |

## Run at Windows startup

Run PowerShell as Administrator:

```powershell
.\scripts\install-autostart.ps1
```

The script creates a `MojiRacuni` scheduled task running as `SYSTEM`, starts the application, and configures Tailscale Serve when Tailscale is available.

## Tests

Tests use an isolated temporary database and do not write to the production `data/` directory.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
node --check app\static\spa.js
node --check app\static\service-worker.js
```

## Project status

This is a personal project tailored to Slovenian e-SLOG and UPN QR workflows. Contributions and issue reports are welcome, but the project currently has no published stability guarantees.
