# ShareNotes — LAN Live Notepad & File Hub

A fast, ultra-lightweight, **zero-dependency** web app for sharing notes, clipboard snippets, screenshots, and large files across multiple devices on the same Wi-Fi network.

Built with **Python 3 (`asyncio` + `sqlite3` WAL)** and **Vanilla HTML/CSS/JS** — no `pip`, no `node_modules`, no external CDNs, ~25 MB RAM footprint, and works 100% offline on your local network.

---

## Features

- **Live Multi-Tab Notepad**: Type or paste on one device and see changes appear instantly on every other connected device via Server-Sent Events (SSE). Edits made at the same time are merged. Double-click a tab or use the pencil to rename it.
- **Quick Clips Feed**: Send links, terminal commands, or snippets as one-click copy cards (`Ctrl+Enter` to send).
- **Fast, Resumable File Transfer**: Drag & drop files or whole folders anywhere on the page, or press `Ctrl+V` to paste a screenshot. Files travel in small checked parts over four parallel connections, so weak Wi-Fi hurts less and a dropout, page reload or server restart continues where it stopped.
- **Download While It Uploads**: Another device can start saving a file before the sender has finished.
- **Terminal Client**: `notes send` and `notes get` for files and folders, with resume.
- **Link Tools**: `doctor` explains what limits your speed, `turbo` links two devices directly, and the page has a speed test.
- **Inline Previews**: Preview shared images and text files right in the browser before downloading.
- **Optional PIN Protection**: Open on your home Wi-Fi by default, or lock with `--pin <passcode>` when on shared networks.
- **Dark / Light Theme & Mobile Friendly**: Responsive layout for laptops, desktops, and phones.

---

## Requirements

- Linux / macOS with **Python 3.10+** (tested on Python 3.14)
- No external packages required.

---

## Quick Start

```bash
chmod +x share.sh server.py

# Start on default port 8080 (prints your Wi-Fi URL)
./share.sh start

# Optional: custom port or PIN protection
./share.sh start --port 9000 --pin 1234

# Check status, memory usage, and Wi-Fi URLs
./share.sh status

# Restart, stop, or follow logs
./share.sh restart
./share.sh stop
./share.sh logs
```

Open the printed `http://<your-ip>:8080` URL in any browser on the same Wi-Fi network.

### Optional: Run from Anywhere

```bash
echo 'alias sharenotes="/path/to/SHARE_NOTES/share.sh"' >> ~/.bashrc && source ~/.bashrc
sharenotes start
```

---

## Getting the Best Speed

The server itself moves several hundred MB/s, so the network decides. Start here:

```bash
./share.sh doctor
```

| Link | Roughly |
|---|---|
| Ethernet cable on both ends | 110 MB/s |
| `turbo`, same room | 40-80 MB/s |
| Both on 5 GHz Wi-Fi near the router | 25-45 MB/s |
| Weak signal | 1-5 MB/s |

These are estimates; use **Test speed** on the page, from the other device, to see yours.

- `./share.sh turbo` turns this computer into a 5 GHz hotspot so a nearby device connects straight to it, without the router in between. It has no Wi-Fi internet meanwhile. Press Enter to go back to your normal Wi-Fi, or run `./share.sh turbo --off` if the terminal was closed.
- `./share.sh tune` turns off Wi-Fi power saving and enables BBR for ShareNotes. It asks before each step; `tune --undo` reverses it.

---

## Project Structure

```text
.
├── server.py          # Asyncio HTTP + SSE server, SQLite WAL store, downloads
├── transfer.py        # Resumable uploads
├── share.sh           # start | stop | restart | status | logs | doctor | turbo | tune
├── find_notes.py      # Terminal client: find, send, list, get
├── qr.py              # Offline QR codes
├── static/
│   ├── index.html     # Responsive app shell
│   ├── style.css      # Dark/light theme styles
│   ├── app.js         # Live sync, notes, clips, file list
│   ├── upload.js      # Transfer queue: parallel, resumable
│   └── merge.js       # Merges edits made at the same time
└── tests/             # python3 -m unittest discover tests  |  tests/bench.sh
```

Runtime data (`data/share.db`, `data/files/`) and logs (`run/server.pid`, `run/server.log`) are created automatically and ignored by git.


# One-Time Setup on Other Ubuntu / Linux Systems
```bash
curl -fsSL https://raw.githubusercontent.com/rajesh0854/sharenotes/main/find_notes.py -o ~/.find_notes.py && chmod +x ~/.find_notes.py
echo 'alias notes="python3 ~/.find_notes.py"' >> ~/.bashrc && source ~/.bashrc
```

```bash
curl -fsSL https://raw.githubusercontent.com/rajesh0854/sharenotes/main/find_notes.py -o ~/.find_notes.py && chmod +x ~/.find_notes.py
echo 'alias notes="python3 ~/.find_notes.py"' >> ~/.zshrc && source ~/.zshrc
```

Then, from any of those systems:

```bash
notes                        # find ShareNotes and open it in the browser
notes send movie.mkv photos/ # send files and folders
notes list                   # see what is shared
notes get photos             # fetch a file or folder into the current directory
```

If a transfer is interrupted, run the same command again and it continues.
