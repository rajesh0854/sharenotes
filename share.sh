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
  python3 -B "$SERVER_PY" --print-ips 2>/dev/null || true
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
      [[ -n "$ip" ]] && echo "  Network: http://${ip}:${port}"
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

  SHARE_DETACH=1 SHARE_HOST="$HOST" SHARE_PORT="$port" SHARE_PIN="$pin" \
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

  # Usually instant; a slow disk may need a while to save half-finished uploads
  for _ in {1..100}; do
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

# ---------------------------------------------------------------------------
# Link tools: doctor (explain), tune (adjust), turbo (skip the router)
# ---------------------------------------------------------------------------
TURBO_CON="sharenotes-turbo"

need_linux_wifi() {
  WIFI=""
  local path
  for path in /sys/class/net/*/wireless; do
    [[ -e "$path" ]] && WIFI="$(basename "$(dirname "$path")")" && break
  done
  if [[ -z "$WIFI" ]]; then
    echo "No Wi-Fi adapter found here (this command needs Linux)."
    echo "You can still use the \"Test speed\" button on the ShareNotes page."
    return 1
  fi
}

confirm() {
  local reply
  read -r -p "$1 [y/N] " reply || return 1
  [[ "$reply" == [yY]* ]]
}

run_shown() {
  echo "  \$ $*" >&2
  "$@"
}

# Real transfers reach roughly 60% of the link rate. Prints MB/s for a rate in Mbit/s.
real_speed() { awk -v r="$1" 'BEGIN { s = r * 0.6 / 8; printf (s < 10 ? "%.1f" : "%.0f"), s }'; }

do_doctor() {
  local path iface cable="" port_free=""
  for path in /sys/class/net/*/device; do
    iface="$(basename "$(dirname "$path")")"
    [[ -e "/sys/class/net/$iface/wireless" || ! -e "/sys/class/net/$iface/speed" ]] && continue
    if [[ "$(cat "/sys/class/net/$iface/carrier" 2>/dev/null || echo 0)" == 1 ]]; then
      cable="$(cat "/sys/class/net/$iface/speed" 2>/dev/null || echo 0)"
    else
      port_free="$iface"
    fi
  done

  echo "Connection check"
  if [[ -n "$cable" ]]; then
    echo "  Cable:        connected at $cable Mbit/s, about $(real_speed "$(awk "BEGIN{print $cable*1.5}")") MB/s"
  elif [[ -n "$port_free" ]]; then
    echo "  Cable:        not plugged in (this computer has a port for one)"
  else
    echo "  Cable:        no port on this computer"
  fi

  need_linux_wifi || return 0
  if ! command -v iw >/dev/null 2>&1; then
    echo "  Wi-Fi:        install \"iw\" to see details (sudo apt install iw)"
    return 0
  fi

  # A little traffic first: an idle adapter reports a lower rate than it really uses.
  local gw ping_out=""
  gw="$(ip route show default dev "$WIFI" 2>/dev/null | awk '{print $3; exit}')"
  [[ -n "$gw" ]] && ping_out="$(ping -c 100 -i 0.02 -s 1400 -q "$gw" 2>/dev/null || true)"

  local link ssid freq signal tx rx psave loss avg worst
  link="$(iw dev "$WIFI" link)"
  if [[ "$link" != Connected* ]]; then
    echo "  Wi-Fi:        not connected"
    return 0
  fi
  ssid="$(sed -n 's/^\s*SSID: //p' <<<"$link")"
  freq="$(awk '/freq:/ {print int($2)}' <<<"$link")"
  signal="$(awk '/signal:/ {print $2}' <<<"$link")"
  tx="$(awk '/tx bitrate:/ {print $3}' <<<"$link")"
  rx="$(awk '/rx bitrate:/ {print $3}' <<<"$link")"
  psave="$(iw dev "$WIFI" get power_save 2>/dev/null | awk '{print $3}')"
  loss="$(sed -n 's/.* \([0-9.]*\)% packet loss.*/\1/p' <<<"$ping_out")"
  IFS=/ read -r _ avg worst _ <<<"$(sed -n 's/^rtt [^=]*= //p' <<<"$ping_out")"

  local band="2.4 GHz" quality="strong"
  ((freq > 4900)) && band="5 GHz"
  ((freq > 5925)) && band="6 GHz"
  ((signal < -60)) && quality="fair"
  ((signal < -70)) && quality="weak"

  echo "  Wi-Fi:        $ssid, $band"
  echo "  Signal:       $signal dBm ($quality)"
  echo "  Sending:      ${tx:-?} Mbit/s, about $(real_speed "${tx:-0}") MB/s at best"
  echo "  Receiving:    ${rx:-?} Mbit/s, about $(real_speed "${rx:-0}") MB/s at best"
  [[ -n "$avg" ]] && echo "  Router delay: ${avg%.*} ms average, ${worst%.*} ms worst, ${loss:-0}% lost"
  echo "  Power saving: ${psave:-unknown}"

  echo
  echo "What to do, most useful first"
  local n=1
  tip() { echo "  $n. $1"; n=$((n + 1)); }
  if [[ -z "$cable" && -n "$port_free" ]]; then
    tip "Plug this computer into the router with a cable: up to about 110 MB/s."
  fi
  if [[ "$quality" == weak ]]; then
    tip "Move closer to the router. At $signal dBm the signal is what limits you, not ShareNotes."
  fi
  if [[ "$band" == "2.4 GHz" ]]; then
    tip "Join the router's 5 GHz network if this spot gets a good signal from it."
  elif [[ "$quality" == weak ]]; then
    tip "Try the router's 2.4 GHz network: slower up close, but it reaches further."
  fi
  if command -v nmcli >/dev/null 2>&1; then
    tip "Other device in the same room? \"$(basename "$0") turbo\" links it directly, without the router."
  fi
  if [[ "$psave" == on ]] || ! grep -qw bbr /proc/sys/net/ipv4/tcp_allowed_congestion_control; then
    tip "Run \"$(basename "$0") tune\" for steadier transfers on a weak link."
  fi
  echo "  $n. Use \"Test speed\" on the page, from the other device, to check that side too."
}

do_tune() {
  need_linux_wifi || return 1
  local con modules=/etc/modules-load.d/sharenotes.conf sysctl=/etc/sysctl.d/99-sharenotes.conf
  con="$(nmcli -g GENERAL.CONNECTION dev show "$WIFI" 2>/dev/null || true)"

  if [[ "${1:-}" == --undo ]]; then
    [[ -n "$con" ]] && run_shown nmcli connection modify "$con" 802-11-wireless.powersave 0
    run_shown sudo iw dev "$WIFI" set power_save on
    run_shown sudo rm -f "$modules" "$sysctl"
    run_shown sudo sysctl -w net.ipv4.tcp_allowed_congestion_control="reno cubic"
    echo "Undone. Restart ShareNotes to finish."
    return 0
  fi

  echo "1. Wi-Fi power saving makes the adapter nap between packets, which adds delay."
  echo "   Turning it off uses a little more battery."
  if [[ -n "$con" ]] && confirm "   Turn it off for \"$con\"?"; then
    run_shown nmcli connection modify "$con" 802-11-wireless.powersave 2
    run_shown sudo iw dev "$WIFI" set power_save off
  fi
  echo
  echo "2. BBR is a sending method that keeps its speed when a weak link loses packets."
  echo "   It is only made available; just ShareNotes will use it. Needs your password."
  if confirm "   Enable it, also after a reboot?"; then
    run_shown sudo modprobe tcp_bbr
    run_shown sudo sysctl -w net.ipv4.tcp_allowed_congestion_control="reno cubic bbr"
    echo tcp_bbr | run_shown sudo tee "$modules" >/dev/null
    echo 'net.ipv4.tcp_allowed_congestion_control = reno cubic bbr' | run_shown sudo tee "$sysctl" >/dev/null
    echo "   Done. Run \"$(basename "$0") restart\" so ShareNotes picks it up."
  fi
  echo
  echo "To reverse all of this: $(basename "$0") tune --undo"
}

turbo_off() {
  # Must finish even when the terminal window is gone and printing fails
  set +e
  trap - INT TERM EXIT
  trap '' HUP PIPE
  echo
  echo "Turbo off, restoring your Wi-Fi..."
  nmcli connection delete "$TURBO_CON" >/dev/null 2>&1 || true
  if [[ -n "${TURBO_PREV:-}" ]]; then
    nmcli --wait 30 connection up "$TURBO_PREV" >/dev/null 2>&1 && echo "Back on \"$TURBO_PREV\"." ||
      echo "Could not rejoin \"$TURBO_PREV\" yet. Pick it from the Wi-Fi menu."
  fi
}

do_turbo() {
  need_linux_wifi || return 1
  if ! command -v nmcli >/dev/null 2>&1; then
    echo "Turbo needs NetworkManager (nmcli)."
    return 1
  fi
  TURBO_PREV="$(nmcli -g GENERAL.CONNECTION dev show "$WIFI" 2>/dev/null || true)"
  [[ "$TURBO_PREV" == "$TURBO_CON" ]] && TURBO_PREV=""
  if [[ "${1:-}" == --off ]]; then
    turbo_off
    return 0
  fi

  echo "Turbo turns this computer into a Wi-Fi hotspot, so the other device connects"
  echo "straight to it and files skip the router."
  if [[ -n "$TURBO_PREV" ]]; then
    echo "While it is on, this computer is off \"$TURBO_PREV\" and has no Wi-Fi internet."
  fi
  confirm "Start turbo?" || return 0
  is_running || do_start --no-open

  local ssid pass spec up=0
  ssid="ShareNotes-$(python3 -c 'import secrets; print(secrets.token_hex(2))')"
  pass="$(python3 -c 'import secrets; print("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10)))')"
  trap turbo_off EXIT
  trap 'exit 130' INT TERM HUP

  # Best first: 5 GHz with a wide channel, then whatever this adapter is allowed to host.
  echo "Starting the hotspot (up to a minute)..."
  nmcli connection delete "$TURBO_CON" >/dev/null 2>&1 || true
  nmcli connection add save no type wifi ifname "$WIFI" con-name "$TURBO_CON" autoconnect no ssid "$ssid" \
    802-11-wireless.mode ap 802-11-wireless-security.key-mgmt wpa-psk 802-11-wireless-security.psk "$pass" \
    802-11-wireless.powersave 2 ipv4.method shared ipv6.method disabled >/dev/null
  for spec in "a 149 80mhz" "a 149" "a 36 80mhz" "a 36" "bg 6"; do
    read -r band channel width <<<"$spec"
    nmcli connection modify "$TURBO_CON" 802-11-wireless.band "$band" 802-11-wireless.channel "$channel" \
      ${width:+802-11-wireless.channel-width "$width"} >/dev/null 2>&1 || continue
    if nmcli --wait 20 connection up "$TURBO_CON" >/dev/null 2>&1; then
      up=1
      break
    fi
    nmcli connection modify "$TURBO_CON" 802-11-wireless.channel-width auto >/dev/null 2>&1 || true
  done
  if [[ "$up" -eq 0 ]]; then
    echo "This adapter could not start a hotspot."
    return 1
  fi

  local ip url
  ip="$(nmcli -g IP4.ADDRESS dev show "$WIFI" | head -n 1 | cut -d/ -f1)"
  url="http://${ip}:$(get_active_port)"
  echo
  echo "1. On the other device, join this Wi-Fi (or scan the code):"
  echo "     Name:     $ssid"
  echo "     Password: $pass"
  python3 -B "$APP_DIR/qr.py" "WIFI:T:WPA;S:${ssid};P:${pass};;"
  echo "2. Then open $url"
  python3 -B "$APP_DIR/qr.py" "$url"
  [[ "$band" == bg ]] && echo "Note: only 2.4 GHz was possible, so this may not be faster than your router."
  echo "If the other device cannot connect, a firewall on this computer may be blocking it."
  read -r -p "Press Enter to stop turbo and go back to normal Wi-Fi. " || true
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

Faster transfers:
  doctor                                        Explain what limits your speed, and what to do about it
  turbo                                         Link a nearby device directly, skipping the router (turbo --off to recover)
  tune [--undo]                                 Turn off Wi-Fi power saving, enable BBR (asks before each step)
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
  doctor)  do_doctor ;;
  turbo)   do_turbo "$@" ;;
  tune)    do_tune "$@" ;;
  *)       usage; exit 1 ;;
esac
