#!/usr/bin/env python3
"""
Cross-platform ShareNotes LAN auto-discovery & browser launcher.
Works on Ubuntu/Linux and macOS with Python 3 stdlib (zero dependencies).

Usage:
  python3 find_notes.py [--port 8080] [--no-open]
"""

import argparse
import concurrent.futures
import json
import os
import platform
import socket
import subprocess
import sys
import urllib.request
import webbrowser

DISCOVERY_PORT = int(os.environ.get("SHARE_DISCOVERY_PORT", "41234"))
DISCOVERY_MAGIC = b"SHARENOTES_DISCOVER"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def discover_via_udp(timeout: float = 0.8) -> str | None:
    """Fastest method (~5ms): UDP broadcast to find ShareNotes on the current Wi-Fi."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(timeout)
    try:
        sock.sendto(DISCOVERY_MAGIC, ("255.255.255.255", DISCOVERY_PORT))
        data, addr = sock.recvfrom(2048)
        info = json.loads(data.decode("utf-8"))
        if info.get("service") == "sharenotes":
            port = info.get("port", 8080)
            host_ip = addr[0]
            if host_ip.startswith("127.") and info.get("ips"):
                host_ip = info["ips"][0]
            return f"http://{host_ip}:{port}"
    except Exception:
        return None
    finally:
        sock.close()
    return None


def _probe_host(ip: str, port: int) -> str | None:
    url = f"http://{ip}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=0.35) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("status") == "ok":
                    return f"http://{ip}:{port}"
    except Exception:
        pass
    return None


def discover_via_subnet_scan(port: int) -> str | None:
    """Fallback if router blocks UDP broadcast: parallel /24 scan (~0.5s)."""
    local_ip = get_local_ip()
    if local_ip.startswith("127."):
        return _probe_host("127.0.0.1", port)

    prefix = ".".join(local_ip.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        futures = {pool.submit(_probe_host, ip, port): ip for ip in candidates}
        for fut in concurrent.futures.as_completed(futures):
            found = fut.result()
            if found:
                pool.shutdown(wait=False, cancel_futures=True)
                return found
    return None


def open_url(url: str):
    system = platform.system()
    try:
        if system == "Darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif system == "Linux":
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
    except Exception:
        webbrowser.open(url)


def main():
    parser = argparse.ArgumentParser(description="Find ShareNotes on Wi-Fi and open in browser")
    parser.add_argument("-p", "--port", type=int, default=int(os.environ.get("SHARE_PORT", "8080")))
    parser.add_argument("--no-open", action="store_true", help="Print URL without opening browser")
    args = parser.parse_args()

    url = discover_via_udp()
    if not url:
        url = discover_via_subnet_scan(args.port)

    if not url:
        print("ShareNotes not found on this Wi-Fi network. Is it running on the host?", file=sys.stderr)
        sys.exit(1)

    print(f"Found ShareNotes: {url}")
    if not args.no_open:
        open_url(url)


if __name__ == "__main__":
    main()
