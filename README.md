# Email Cleanup Utility

Starter utility to clean inbox messages involving specific addresses.

## Project structure

- `email_cleanup.py` — CLI entrypoint + cleanup engine (delete emails from target addresses, multithreaded)
- `address_suggester.py` — CLI tool to scan inbox and suggest frequently-contacted addresses (multithreaded)
- `blocked_addresses.txt` — target addresses list for cleanup
- `suggested_addresses.txt` — output file from address_suggester (for review/editing)
- `.env.example` — required environment variable template

## Safety

The script runs in **dry-run mode by default**.
Use `--execute` only after you verify results.

## Usage (PowerShell)

### Setup (one-time)

```powershell
$env:EMAIL_APP_PASSWORD="your-16-char-app-password"
```

### Find candidate addresses to clean

```powershell
python address_suggester.py --imap-host imap.gmail.com --email you@example.com
```

This scans your inbox, counts emails per sender, and writes `suggested_addresses.txt`.
Review and edit it to keep only addresses you want to delete.

### Delete emails from target addresses (dry-run first)

```powershell
# Dry-run (preview what would be deleted):
python email_cleanup.py --imap-host imap.gmail.com --email you@example.com

# Real delete (after you verify the dry-run):
python email_cleanup.py --imap-host imap.gmail.com --email you@example.com --execute
```

## Options

### email_cleanup.py
- `--workers N` — parallel IMAP connections for searching (default: 4, max recommended: 8)
- `--mailbox FOLDER` — target a specific folder (not just INBOX)
- `--execute` — actually delete (default is dry-run)
- `--verbose` — show debug logs

### address_suggester.py
- `--workers N` — parallel IMAP connections for speed (default: 6, max recommended: 10)
- `--min-count N` — only suggest addresses with at least N emails (default: 1)
- `--output-file FILE` — write suggestions to a custom file
- `--verbose` — show debug logs

## Performance

**address_suggester.py** (scanning 6,000 messages):
- Single-threaded: ~60-180 seconds
- Multithreaded (6 workers): ~15-45 seconds (3-4x faster)

**email_cleanup.py** (with multiple blocked addresses):
- Single-threaded: ~2-5 seconds for 7 addresses
- Multithreaded (4 workers): ~0.5-1.5 seconds (2-3x faster)
- Speedup increases with more addresses to block

## Notes

- Use an app password for Gmail/Outlook, not your main account password.
- If your provider uses a different IMAP host/port, pass `--imap-host` and `--port`.
- `.env.example` is only a template. It is **not** auto-loaded.
- `address_suggester.py` counts only **senders** (FROM header).
- `missionary.org` domain addresses are automatically filtered out.

## Gmail setup (required)

If Gmail returns "Application-specific password required":

1. Turn on Google 2-Step Verification.
2. Create an **App Password** for Mail.
3. In PowerShell, set it for the current session:
   ```powershell
   $env:EMAIL_APP_PASSWORD="your-16-char-app-password"
   ```
4. Run the script again.
