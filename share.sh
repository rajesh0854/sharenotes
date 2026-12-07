#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_DIR="$APP_DIR/run"
PID_FILE="$RUN_DIR/server.pid"
PORT_FILE="$RUN_DIR/server.port"
LOG_FILE="$RUN_DIR/server.log"
SERVER_PY="$APP_DIR/server.py"

DEFAULT_PORT="${SHARE_PORT:-8080}"
HOST="${SHARE_HOST:-0.0.0.0}"

mkdir -p "$RUN_DIR"

is_running() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

get_active_port() {
  if [[ -f "$PORT_FILE" ]]; then
    cat "$PORT_FILE" 2>/dev/null || echo "$DEFAULT_PORT"
  else
    echo "$DEFAULT_PORT"
  fi
}

get_lan_ips() {
  python3 -c '
import re, socket, subprocess
ips = []
try:
    out = subprocess.check_output(["/usr/sbin/ip", "-4", "-o", "addr", "show", "scope", "global"], text=True, stderr=subprocess.DEVNULL)
    for line in out.splitlines():
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
        if m and not m.group(1).startswith("127.") and m.group(1) not in ips:
            ips.append(m.group(1))
except Exception:
    pass
if not ips:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except Exception:
        pass
for ip in ips:
    print(ip)
' 2>/dev/null || true
}

get_primary_url() {
  local port="$1"
  local first_ip
  first_ip="$(get_lan_ips | head -n 1)"
  if [[ -n "$first_ip" ]]; then
    echo "http://${first_ip}:${port}"
  else
    echo "http://127.0.0.1:${port}"
  fi
}

open_browser() {
  local url="$1"
  if command -v xdg-open >/dev/null 2>&1; then
    nohup xdg-open "$url" >/dev/null 2>&1 &
  elif command -v open >/dev/null 2>&1; then
    nohup open "$url" >/dev/null 2>&1 &
  else
    return 0
  fi
  echo "  Browser: Opening $url"
}

print_urls() {
  local port="$1"
  echo "  Local:   http://127.0.0.1:${port}"
  local ips
  ips="$(get_lan_ips)"
  if [[ -n "$ips" ]]; then
    while IFS= read -r ip; do
      [[ -n "$ip" ]] && echo "  Wi-Fi:   http://${ip}:${port}"
    done <<< "$ips"
  fi
}

do_start() {
  local port="$DEFAULT_PORT"
  local pin="${SHARE_PIN:-}"
  local should_open=1

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -p|--port) port="$2"; shift 2 ;;
      --pin)     pin="$2"; shift 2 ;;
      --no-open) should_open=0; shift ;;
      *)         shift ;;
    esac
  done

  if is_running; then
    local pid active_port
    pid="$(cat "$PID_FILE")"
    active_port="$(get_active_port)"
    echo "ShareNotes is already running (PID $pid)."
    print_urls "$active_port"
    if [[ "$should_open" -eq 1 ]]; then
      open_browser "$(get_primary_url "$active_port")"
    fi
    return 0
  fi

  rm -f "$PID_FILE"
  echo "Starting ShareNotes on ${HOST}:${port}..."

  SHARE_HOST="$HOST" SHARE_PORT="$port" SHARE_PIN="$pin" \
    nohup python3 "$SERVER_PY" --host "$HOST" --port "$port" >> "$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$PID_FILE"
  echo "$port" > "$PORT_FILE"

  # Wait up to 3 seconds for health check
  local ok=0
  for _ in {1..15}; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${port}/api/health', timeout=1)" >/dev/null 2>&1; then
      ok=1
      break
    fi
    sleep 0.2
  done

  if [[ "$ok" -eq 1 ]]; then
    echo "ShareNotes started (PID $pid)."
    print_urls "$port"
    if [[ -n "$pin" ]]; then
      echo "  PIN:     ENABLED"
    fi
    if [[ "$should_open" -eq 1 ]]; then
      open_browser "$(get_primary_url "$port")"
    fi
  else
    echo "Failed to start ShareNotes. Recent logs:" >&2
    tail -n 20 "$LOG_FILE" >&2 || true
    rm -f "$PID_FILE" "$PORT_FILE"
    return 1
  fi
}

do_open() {
  if ! is_running; then
    do_start "$@"
    return $?
  fi
  local active_port
  active_port="$(get_active_port)"
  open_browser "$(get_primary_url "$active_port")"
}

do_stop() {
  local pid=""
  if is_running; then
    pid="$(cat "$PID_FILE")"
  else
    # Fallback: find any running instance of this server.py
    pid="$(pgrep -f "python3.*${SERVER_PY}" 2>/dev/null | head -n 1 || true)"
  fi

  if [[ -z "$pid" ]]; then
    echo "ShareNotes is not running."
    rm -f "$PID_FILE" "$PORT_FILE"
    return 0
  fi

  echo "Stopping ShareNotes (PID $pid)..."
  kill -TERM "$pid" 2>/dev/null || true

  for _ in {1..20}; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 0.15
  done

  if kill -0 "$pid" 2>/dev/null; then
    echo "Force stopping PID $pid..."
    kill -KILL "$pid" 2>/dev/null || true
  fi

  rm -f "$PID_FILE" "$PORT_FILE"
  echo "ShareNotes stopped."
}

do_status() {
  if is_running; then
    local pid port mem
    pid="$(cat "$PID_FILE")"
    port="$(get_active_port)"
    mem="$(awk '/VmRSS:/ {printf "%.1f MB", $2/1024}' "/proc/$pid/status" 2>/dev/null || echo "N/A")"
    [[ -z "$mem" ]] && mem="N/A"
    echo "ShareNotes is RUNNING (PID $pid, Memory: $mem)"
    print_urls "$port"
  else
    echo "ShareNotes is STOPPED."
    return 1
  fi
}

do_logs() {
  if [[ ! -f "$LOG_FILE" ]]; then
    echo "No log file yet at $LOG_FILE"
    return 0
  fi
  tail -n 50 -f "$LOG_FILE"
}

usage() {
  cat <<EOF
Usage: $(basename "$0") <command> [options]

Commands:
  start [--port PORT] [--pin PIN] [--no-open]   Start ShareNotes & open in browser (default port: 8080)
  open                                          Open running ShareNotes in browser (starts if stopped)
  stop                                          Stop ShareNotes gracefully
  restart [--port PORT] [--pin PIN] [--no-open] Restart ShareNotes
  status                                        Show running status, memory usage, and Wi-Fi URLs
  logs                                          Follow server logs
EOF
}

cmd="${1:-start}"
shift || true

case "$cmd" in
  start)   do_start "$@" ;;
  open)    do_open "$@" ;;
  stop)    do_stop ;;
  restart) do_stop; do_start "$@" ;;
  status)  do_status ;;
  logs)    do_logs ;;
  *)       usage; exit 1 ;;
esac
