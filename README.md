# ExamRoom

A Telegram bot that tells KTU students their exam seat as soon as the seating-arrangement PDF comes out.

- Students send **`/register MDL23ME048`** once.
- Anyone who gets the seating PDF **forwards it to the bot**. A **Google Drive link** or a **photo of a QR code** for one works too.
- The bot parses it and messages each registered student their **course code, date, FN/AN, room and seat**.
- If a **revised PDF** moves someone, they get a "Seat changed" message showing the old seat.

Example notification:

```
🪑 Exam seat allotted

🆔 KTU ID: MDL23ME048
📘 Course: MCN401
📅 Date: 02-12-2026 (Wednesday)
🕘 Session: FN (Forenoon)
🚪 Room: 201
💺 Seat: A01
```

## Setup

1. Create a bot: message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token.
2. Install dependencies:
   ```bash
   uv venv && uv pip install -r requirements.txt
   ```
   (or `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`)
3. Configure the bot:
   ```bash
   cp .env.example .env
   ```
   Then put your token in `BOT_TOKEN`.
4. Run it:
   ```bash
   .venv/bin/python bot.py
   ```

It uses long polling, so there's no web server, domain or HTTPS to set up. Any always-on machine works: a cheap VPS, Railway/Fly.io, an Oracle free-tier VM or a Raspberry Pi. Data lives in a single SQLite file (`examroom.db`).

### Suggested BotFather commands
Send `/setcommands` to BotFather and paste:
```
register - Get notified for a KTU ID
seat - Show your upcoming seats
myids - List registered IDs
unregister - Stop notifications
help - How it works
```

## Commands

| Command | What it does |
|---|---|
| `/register <KTU ID>` | Register (up to 10 IDs per chat, e.g. for friends) |
| `/unregister [KTU ID]` | Remove one ID, or all of them |
| `/myids` | List registered IDs |
| `/seat [KTU ID]` | Look up upcoming seats |
| *(send a bare KTU ID)* | Look it up, with a 🔔 button to register |
| `/whoami` | Show your Telegram user ID (for `ADMIN_IDS` / `TRUSTED_UPLOADERS`) |
| `/stats` | Admins only: registration counts |
| *(send a PDF)* | Parse it and notify everyone listed |
| *(send a Google Drive link)* | Download the PDF, then the same |
| *(send a photo of a QR code)* | Read the Drive link in it, then the same |

Share link: `https://t.me/<your_bot>?start=MDL23ME048` registers that ID in one tap.

### Using it in a class Telegram group
Add the bot to the group. To let it see PDFs posted there, either make it a group admin or turn off privacy mode (BotFather → `/setprivacy` → Disable). In groups it stays quiet except to confirm a successful parse.

## Drive links and QR codes

- The Drive file must be shared as **"Anyone with the link"**. The bot has no Google account, so it can't open files restricted to college accounts. It needs no API key.
- The link must point to the PDF itself, not a folder or a Google Doc.
- Common short links (bit.ly, tinyurl.com and others in `SHORTENERS` in `links.py`) are followed if they lead to Drive. Other sites are never opened, because anyone can send the bot a link.
- A Drive file is downloaded at most once every 30 minutes, however many people send its link or QR code. After that it's checked again, because a revised PDF can keep the same link. To share a revision sooner, send the PDF itself.
- `MAX_PDF_MB` and `TRUSTED_UPLOADERS` apply here too.

## Trust and privacy

- **Who can upload:** By default anyone can forward a PDF, which is what makes this fast. If someone abuses it with fake PDFs, set `TRUSTED_UPLOADERS` to a list of class reps. Every notification ends with a reminder to double-check the notice board.
- **No names stored:** Only KTU ID → course, date, session, room and seat. The PDF itself is discarded after parsing; only its SHA-256 hash is kept, to skip duplicate forwards.
- **Past exams are ignored:** A PDF for an exam before today is neither stored nor notified (the uploader is told why). A background job deletes seats 24 hours after the start of their exam date, i.e. at midnight (`TIMEZONE`) when the exam day ends. It also runs at startup, to catch up after downtime.
- **Blocked users:** If someone blocks the bot, their registrations are removed automatically.

## How parsing works

`parser.py` uses pdfplumber's table extraction. For each page it reads the date (`DD-MM-YYYY`), the session (`FN`/`AN`) and `ROOM nnn` from the header. It then picks the KTU ID, seat and course code out of each row **by pattern, not by column position**. That copes with lateral-entry IDs (`LMDL…`), other colleges' IDs (`CEC…`, `SCT…`), long branch codes (`EVLSI`), wrapped headers and blank seats. Pages without a room, such as the summary page, are skipped.

If your college's PDF format changes, add a sample to `samples/` and a case to `tests/test_examroom.py`.

## Tests

```bash
.venv/bin/python -m pytest -q tests
```

The tests run against the real sample PDF (742 students in 21 rooms, matched against the PDF's own summary page) and simulate the full bot flow with a fake Telegram client.
