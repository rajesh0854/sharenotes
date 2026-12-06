# ShareNotes — LAN Live Notepad & File Hub

A fast, ultra-lightweight, **zero-dependency** web app for sharing notes, clipboard snippets, screenshots, and large files across multiple devices on the same Wi-Fi network.

Built with **Python 3 (`asyncio` + `sqlite3` WAL)** and **Vanilla HTML/CSS/JS** — no `pip`, no `node_modules`, no external CDNs, ~25 MB RAM footprint, and works 100% offline on your local network.

---

## Features

- **Live Multi-Tab Notepad**: Type or paste on one device and see changes appear instantly on every other connected device via Server-Sent Events (SSE). Double-click any tab to rename it.
- **Quick Clips Feed**: Send links, terminal commands, or snippets as one-click copy cards (`Ctrl+Enter` to send).
- **High-Speed Streaming File Transfer**: Drag & drop files anywhere on the page or press `Ctrl+V` to paste screenshots directly from your clipboard. Streams in 64 KB chunks directly to/from disk (supports HTTP `Range` requests) for full Wi-Fi speed with flat memory usage.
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

Open the printed `http://<your-wifi-ip>:8080` URL in any browser on the same Wi-Fi network.

### Optional: Run from Anywhere

```bash
echo 'alias sharenotes="/path/to/SHARE_NOTES/share.sh"' >> ~/.bashrc && source ~/.bashrc
sharenotes start
```

---

## Project Structure

```text
.
├── server.py          # Asyncio HTTP + SSE server, SQLite WAL store, streaming file I/O
├── share.sh           # Service manager (start | stop | restart | status | logs)
└── static/
    ├── index.html     # Responsive app shell
    ├── style.css      # Dark/light theme styles
    └── app.js         # Live SSE sync, clipboard paste, XHR upload progress
```

Runtime data (`data/share.db`, `data/files/`) and logs (`run/server.pid`, `run/server.log`) are created automatically and ignored by git.
