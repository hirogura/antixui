#!/usr/bin/env python3
"""
antiX-UI - Web-based Server Management Interface for antiX Linux
(dashboard / services (runit) / packages / terminal / Wi-Fi (ConnMan) /
bundled apps (selfcode, Easy LXD, VM Manager, Disk Manager, selfEx,
Ventoy-UI) / xrdp). Designed to work with Tailscale serve.
"""

import asyncio
import base64
import fcntl
import glob
import ipaddress
import json
import logging
import mimetypes
import os
import pty
import pwd
import re
import shutil
import select
import shlex
import signal
import socket
import ssl
import struct
import subprocess
import sys
import termios
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import psutil
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.responses import (
    FileResponse, HTMLResponse, RedirectResponse, Response, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

IS_ROOT = os.getuid() == 0

app = FastAPI(title="antiX-UI", version="6.8.6")


@app.middleware("http")
async def no_cache_html(request: Request, call_next):
    """Prevent browsers from serving cached HTML (which pins stale app.js)."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# Static files and templates
BASE_DIR = Path(__file__).parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _sudo(cmd: str) -> str:
    """Prefix command with sudo when not running as root."""
    if IS_ROOT:
        return cmd
    return f"sudo {cmd}"


async def _get_json(req: Request) -> dict:
    """Parse JSON body, returning 400 instead of 500 on malformed input."""
    try:
        data = await req.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return data


# --- selfEx: 別ポートを公開せず antiX-UI と同一オリジンで右ペインに埋め込む ---
# ルート定義より前に必要なので、ここで定数を宣言する (get_primary_user はまだ定義前)
try:
    _SELFEX_HOME = pwd.getpwuid(1000).pw_dir
except KeyError:
    _SELFEX_HOME = str(Path.home())
SELFEX_PORT = int(os.environ.get("SELFEX_PORT", "3362"))
SELFEX_DIR = Path(_SELFEX_HOME) / "workspace" / "selfex" / "selfex-main"
SELFEX_LEGACY_DIR = Path("/opt/selfex")
SELFEX_UPSTREAM = f"http://127.0.0.1:{SELFEX_PORT}"
SELFEX_PREFIX = "/selfex"


@app.get("/api/selfex/status")
async def selfex_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc_enabled = await svc_is_enabled("selfex")
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (SELFEX_DIR, SELFEX_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        active = await svc_is_active("selfex")
    return {
        "installed": installed,
        "active": active,
        "url": f"{SELFEX_PREFIX}/" if installed else None,
    }


@app.get(SELFEX_PREFIX)
async def selfex_root_redirect():
    return RedirectResponse(url=f"{SELFEX_PREFIX}/")


@app.api_route(
    SELFEX_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def selfex_proxy(request: Request, asset_path: str):
    """selfEx を antiX-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{SELFEX_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_selfex_body(content_type, raw)
        excluded = {
            "content-length", "transfer-encoding", "connection",
            "content-encoding", "etag", "content-type", "location",
        }
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw,
            status_code=exc.code,
            headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"selfEx に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    raw = resp.read()
    resp.close()
    raw = _rewrite_selfex_body(content_type, raw)
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw,
        status_code=resp.status,
        headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(SELFEX_PREFIX + "/ws/{ws_path:path}")
async def selfex_websocket(websocket: WebSocket, ws_path: str):
    """selfEx のターミナル WebSocket を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{SELFEX_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("selfEx WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass



# --- Helper: run shell command ---
async def run_cmd(cmd: str, timeout: int = 30, extra_env: dict | None = None,
                stdin_data: str | None = None, input_text: str | None = None) -> dict:
    """Run a shell command and return stdout, stderr, returncode."""
    try:
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        if extra_env:
            env.update(extra_env)

        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdin=asyncio.subprocess.PIPE if (stdin_data is not None or input_text is not None) else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        _inp = (stdin_data if stdin_data is not None else input_text)
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=_inp.encode() if isinstance(_inp, str) else _inp), timeout=timeout)
        return {
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "returncode": proc.returncode,
        }
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {"stdout": "", "stderr": "Command timed out", "returncode": -1}
    except Exception as e:
        return {"stdout": "", "stderr": str(e), "returncode": -1}


def get_primary_user() -> tuple[str, str, str]:
    """
    Find the primary human user on the system, their home directory and login shell.
    Returns (username, home_dir, shell).
    """
    # 1. Try UID 1000 (standard primary user on Debian/Ubuntu)
    try:
        pw = pwd.getpwuid(1000)
        if pw and pw.pw_name != "nobody" and pw.pw_shell not in ("/bin/false", "/usr/sbin/nologin"):
            return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"
    except KeyError:
        pass

    # 2. Search for any UID >= 1000 user in /home
    for pw in pwd.getpwall():
        if 1000 <= pw.pw_uid < 65534:
            if pw.pw_shell not in ("/bin/false", "/usr/sbin/nologin", "/bin/sync") and pw.pw_dir.startswith("/home/"):
                return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"

    # 3. Fallback to process owner
    try:
        pw = pwd.getpwuid(os.getuid())
        return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"
    except Exception:
        return "root", "/root", "/bin/bash"



def get_cpu_model() -> str | None:
    """/proc/cpuinfo から CPU の種類 (model name) を取得する。取得できない場合は None。"""
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                key, sep, value = line.partition(":")
                if sep and key.strip().lower() in ("model name", "hardware"):
                    model = value.strip()
                    if model:
                        return model
    except OSError:
        pass
    return None


async def get_memory_type() -> str | None:
    """dmidecode からメモリの種類と速度を取得する (例: DDR4 3200 MT/s)。"""
    r = await run_cmd(_sudo("dmidecode -t memory 2>/dev/null"), timeout=5)
    if r["returncode"] != 0:
        return None
    for block in re.split(r"Handle 0x[0-9A-Fa-f]+", r["stdout"] or ""):
        if "Memory Device" not in block:
            continue
        fields = {}
        for line in block.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep:
                fields[key.strip()] = value.strip()
        size = fields.get("Size", "")
        if not size or size in ("No Module Installed", "Unknown"):
            continue
        mem_type = fields.get("Type", "")
        if not mem_type or mem_type == "Unknown":
            continue
        speed = fields.get("Configured Memory Speed") or fields.get("Speed") or ""
        if speed == "Unknown":
            speed = ""
        return f"{mem_type} {speed}".strip() if speed else mem_type
    return None


async def get_disk_type() -> str | None:
    """ルートディスクの種別 (NVMe SSD / SSD / HDD) とモデル名を取得する。"""
    src = await _disk_findmnt_source("/")
    if not src.startswith("/dev/"):
        return None
    r = await run_cmd(f"lsblk -n -o PKNAME {shlex.quote(src)} 2>/dev/null", timeout=5)
    parent = (r["stdout"] or "").strip().split("\n")[0].strip()
    disk_name = parent or os.path.basename(src)
    kind = "NVMe SSD" if disk_name.startswith("nvme") else "SSD"
    if disk_name:
        try:
            with open(f"/sys/block/{disk_name}/queue/rotational") as f:
                if f.read().strip() == "1":
                    kind = "HDD"
        except OSError:
            pass
        try:
            with open(f"/sys/block/{disk_name}/device/model") as f:
                model = f.read().strip()
        except OSError:
            model = ""
        if model:
            return f"{kind}: {model}"
    return kind


def get_cpu_temperature() -> float | None:
    """Get current CPU temperature in Celsius across different hardware platforms."""
    try:
        temp_data = psutil.sensors_temperatures()
        if temp_data:
            priority_keys = ["coretemp", "cpu_thermal", "k10temp", "zenpower", "soc_thermal", "cpu-thermal"]
            for key in priority_keys:
                if key in temp_data and temp_data[key]:
                    entries = temp_data[key]
                    for entry in entries:
                        if entry.label in ("Package id 0", "Tctl", "Tdie", "CPU", "SoC"):
                            return round(entry.current, 1)
                    return round(entries[0].current, 1)

            for name, entries in temp_data.items():
                if ("cpu" in name.lower() or "core" in name.lower() or "temp" in name.lower()) and entries:
                    return round(entries[0].current, 1)

            for name, entries in temp_data.items():
                if entries:
                    return round(entries[0].current, 1)
    except Exception:
        pass

    try:
        thermal_dir = Path("/sys/class/thermal")
        if thermal_dir.exists():
            for p in thermal_dir.glob("thermal_zone*"):
                type_file = p / "type"
                temp_file = p / "temp"
                if temp_file.exists():
                    ztype = type_file.read_text().strip().lower() if type_file.exists() else ""
                    if "cpu" in ztype or "x86_pkg_temp" in ztype or "pkg" in ztype:
                        val = float(temp_file.read_text().strip()) / 1000.0
                        return round(val, 1)

            tz0 = thermal_dir / "thermal_zone0" / "temp"
            if tz0.exists():
                return round(float(tz0.read_text().strip()) / 1000.0, 1)
    except Exception:
        pass

    return None


# ============================================================
# 1. Dashboard - System Information
# ============================================================
@app.get("/api/system/info")
async def system_info():
    """Get comprehensive system information."""
    cpu_percent = psutil.cpu_percent(interval=1)
    cpu_freq = psutil.cpu_freq()
    cpu_count = psutil.cpu_count()
    cpu_model = get_cpu_model()
    load_avg = os.getloadavg()
    cpu_temp = get_cpu_temperature()

    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    memory_type = await get_memory_type()
    disk_type = await get_disk_type()

    boot_time = datetime.fromtimestamp(psutil.boot_time())
    uptime = datetime.now() - boot_time

    # Network I/O
    net = psutil.net_io_counters()

    # Temperature (if available)
    temps = {}
    try:
        temp_data = psutil.sensors_temperatures()
        if temp_data:
            for name, entries in temp_data.items():
                if entries:
                    temps[name] = entries[0].current
    except (AttributeError, Exception):
        pass

    # Get hostname
    hostname_result = await run_cmd("hostname")
    hostname = hostname_result["stdout"].strip()

    # Get OS info
    os_info = await run_cmd("cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d'\"' -f2")
    os_name = os_info["stdout"].strip() or "Unknown"

    # Get kernel
    kernel_result = await run_cmd("uname -r")
    kernel = kernel_result["stdout"].strip()

    return {
        "hostname": hostname,
        "os": os_name,
        "kernel": kernel,
        "uptime_seconds": int(uptime.total_seconds()),
        "boot_time": boot_time.isoformat(),
        "cpu": {
            "percent": cpu_percent,
            "model": cpu_model,
            "count_physical": cpu_count,
            "freq_current": round(cpu_freq.current, 0) if cpu_freq else None,
            "temp": cpu_temp,
            "load_avg": {
                "1min": round(load_avg[0], 2),
                "5min": round(load_avg[1], 2),
                "15min": round(load_avg[2], 2),
            },
        },
        "memory": {
            "total": mem.total,
            "type": memory_type,
            "available": mem.available,
            "used": mem.used,
            "percent": mem.percent,
            "swap_total": swap.total,
            "swap_used": swap.used,
            "swap_percent": swap.percent,
        },
        "disk": {
            "total": disk.total,
            "type": disk_type,
            "used": disk.used,
            "free": disk.free,
            "percent": disk.percent,
        },
        "network": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
            "packets_sent": net.packets_sent,
            "packets_recv": net.packets_recv,
        },
        "temperatures": temps,
    }


@app.get("/api/system/processes")
async def system_processes():
    """Get top processes by CPU usage."""
    procs = []
    for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent", "username"]):
        try:
            info = proc.info
            procs.append({
                "pid": info["pid"],
                "name": info["name"],
                "cpu": info["cpu_percent"] or 0,
                "memory": round(info["memory_percent"] or 0, 1),
                "user": info["username"] or "-",
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # Sort by CPU desc
    procs.sort(key=lambda x: x["cpu"], reverse=True)
    return procs[:30]


def _parse_ufw_allow_rules(text: str) -> list[dict]:
    """ufw status verbose の ALLOW IN 行を LAN 判定用にパースする。"""
    rules = []
    for line in text.splitlines():
        if "ALLOW IN" not in line or line.lstrip().startswith("#"):
            continue
        to_field = line.split("ALLOW IN", 1)[0].strip()
        from_field = line.split("ALLOW IN", 1)[1].split("#", 1)[0].strip()
        # "Anywhere on lxdbr0" のようなインターフェース限定は LAN (enp*) 対象外
        if " on " in to_field:
            continue
        if to_field in ("Anywhere", "Anywhere (v6)"):
            ports, proto = [(0, 65535)], "any"
        else:
            m = re.match(r"^([\d:,-]+)(?:/([a-z]+))?(?:\s+\([^)]*\))?$", to_field)
            if not m:
                continue
            ports, proto = [], m.group(2) or "any"
            for chunk in m.group(1).split(","):
                if ":" in chunk:
                    lo, hi = chunk.split(":", 1)
                    if lo.isdigit() and hi.isdigit():
                        ports.append((int(lo), int(hi)))
                        continue
                elif chunk.isdigit():
                    ports.append((int(chunk), int(chunk)))
                    continue
                ports = []
                break
            if not ports:
                continue
        rules.append({"ports": ports, "proto": proto, "from": from_field})
    return rules


def _source_scope(from_field: str, lan_networks: list) -> str:
    """UFW の許可元が any / LAN / Tailnet / その他 のどれかを返す。"""
    if from_field in ("Anywhere", "Anywhere (v6)"):
        return "any"
    try:
        net = ipaddress.ip_network(from_field.split()[0], strict=False)
    except (ValueError, IndexError):
        return "other"
    for lan in lan_networks:
        if net.version == lan.version and net.overlaps(lan):
            return "lan"
    for tailnet in TAILNET_NETWORKS:
        if net.version == tailnet.version and net.overlaps(tailnet):
            return "tailnet"
    return "other"


async def _ts_input_accept_ports() -> set:
    """Tailscale の ts-input チェーンで Any から許可している UDP ポートを返す。"""
    r = await run_cmd(
        "nft list chain ip filter ts-input 2>/dev/null || iptables -S ts-input 2>/dev/null",
        timeout=10,
    )
    ports = set()
    for line in r["stdout"].splitlines():
        if "accept" not in line or "drop" in line or "return" in line:
            continue
        for m in re.finditer(r"dport (\d+)", line):
            ports.add(int(m.group(1)))
    return ports


TAILNET_NETWORKS = [
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
]


def _lan_access(row: dict, ufw_active: bool, rules: list[dict], lan_networks: list,
                ts_ports: set) -> str:
    """待受アドレスとファイアウォールを合わせて LAN 到達性を判定する。"""
    address, scope, port, proto = row["address"], row.get("scope", ""), row["port"], row["proto"]
    if address in ("127.0.0.1", "::1") or address.startswith("127."):
        return "local"
    if scope.startswith("tailscale") or address.startswith("100.64.") \
            or address.startswith("fd7a:115c:a1e0"):
        return "tailnet"
    if scope and not scope.startswith(("enp", "eth", "ens")):
        return "limited"
    if address not in ("0.0.0.0", "::", "*", ""):
        try:
            ip = ipaddress.ip_address(address)
            if not any(ip in net for net in lan_networks):
                return "limited"
        except ValueError:
            return "limited"
    if not ufw_active:
        return "lan"
    # mDNS / SSDP は UFW でマルチキャスト宛のみ許可されている
    if proto == "udp" and port in (5353, 1900):
        return "multicast"
    if proto == "udp" and port in ts_ports:
        return "wan"
    scopes = []
    for rule in rules:
        if rule["proto"] not in ("any", proto):
            continue
        if not any(lo <= port <= hi for lo, hi in rule["ports"]):
            continue
        scopes.append(_source_scope(rule["from"], lan_networks))
    if any(s in ("any", "lan") for s in scopes):
        return "lan"
    if "tailnet" in scopes:
        return "tailnet"
    return "blocked"


@app.get("/api/ports/listen")
async def ports_listen():
    """List listening services (ss -tulnp) and their LAN accessibility."""
    try:
        return await _collect_listening_ports()
    except Exception as e:
        logging.getLogger("uvicorn.error").exception("ports_listen failed")
        return {"ips": [], "ports": [], "error": str(e)}


async def _collect_listening_ports() -> dict:
    # -H (no header) is not supported by older iproute2; parsing skips headers anyway
    result = await run_cmd("ss -tulnp 2>/dev/null", timeout=15)
    error = None
    local_idx = 4
    using_netstat = False
    if result["returncode"] != 0 or not result["stdout"].strip():
        alt = await run_cmd("netstat -tulnp 2>/dev/null", timeout=15)
        if alt["returncode"] == 0 and alt["stdout"].strip():
            result = alt
            local_idx = 3
            using_netstat = True
        else:
            error = f"ss rc={result['returncode']}: {result['stderr'].strip()[:200]}"

    def classify(host: str) -> str:
        if host in ("0.0.0.0", "::", "*", ""):
            return "all"
        ip = host.strip("[]")
        if ip == "::1" or ip.startswith("127."):
            return "local"
        return "limited"

    rows = {}
    for line in result["stdout"].splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        proto = parts[0]
        addr_field = parts[local_idx]
        scope = ""
        if addr_field.startswith("["):
            try:
                close = addr_field.index("]")
                host = addr_field[1:close]
                tail = addr_field[close + 1:]
                port = tail.rpartition(":")[2]
                if "%" in tail:
                    scope = tail.split("%", 1)[1].rpartition(":")[0]
            except ValueError:
                continue
        else:
            host_and_scope, _, port = addr_field.rpartition(":")
            if "%" in host_and_scope:
                host, scope = host_and_scope.split("%", 1)
            else:
                host = host_and_scope
        if not port.isdigit():
            continue

        # NOTE: ss pads lines with trailing spaces, so searching only the
        # last whitespace-separated token (line.rsplit(" ", 1)[-1]) yields ""
        # and drops every process. Always search the whole line.
        proc_names = []
        pids = []
        if using_netstat:
            # netstat -tulnp format: "... LISTEN 1234/sshd" ("-" when unknown)
            m = re.search(r"\s(\d+)/([^\s]+)\s*$", line.rstrip())
            if m:
                pid, name = m.group(1), m.group(2).split(":")[0]
                if name not in ("-", ""):
                    proc_names.append(name)
                    pids.append(pid)
        else:
            procs = re.findall(r'\(\("([^"]+)",pid=(\d+)', line)
            for name, pid in procs:
                if name not in proc_names:
                    proc_names.append(name)
                if pid not in pids:
                    pids.append(pid)

        key = (proto, host, scope, port)
        if key in rows:
            for name in proc_names:
                if name not in rows[key]["processes"]:
                    rows[key]["processes"].append(name)
            for pid in pids:
                if pid not in rows[key]["pids"]:
                    rows[key]["pids"].append(pid)
        else:
            rows[key] = {
                "proto": "tcp" if proto.startswith("tcp") else "udp",
                "address": host,
                "scope": scope,
                "port": int(port),
                "processes": proc_names,
                "pids": pids,
                "access": classify(host),
            }

    # Fallback/supplement via psutil: ss/netstat may hide processes
    # (non-root, truncated output, permission errors). Fill rows that
    # still have no process info from kernel socket table.
    try:
        need_fill = any(not r["processes"] for r in rows.values())
    except Exception:
        need_fill = False
    if need_fill:
        try:
            import socket as _socket

            _pid_name_cache: dict[int, str] = {}

            def _proc_name(pid) -> str:
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    return ""
                if pid_int in _pid_name_cache:
                    return _pid_name_cache[pid_int]
                try:
                    name = psutil.Process(pid_int).name() or ""
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    name = ""
                except Exception:
                    name = ""
                _pid_name_cache[pid_int] = name
                return name

            # (proto, port) -> {"names": [...], "pids": [...]}
            listen_map: dict[tuple[str, int], dict] = {}
            try:
                conns = psutil.net_connections(kind="inet")
            except Exception:
                conns = []
            for c in conns:
                try:
                    if c.type == _socket.SOCK_DGRAM:
                        cproto = "udp"
                    elif c.type == _socket.SOCK_STREAM:
                        # TCP: only listening sockets are relevant
                        if c.status != "LISTEN":
                            continue
                        cproto = "tcp"
                    else:
                        continue
                    if not c.laddr:
                        continue
                    cport = int(c.laddr.port)
                    if not c.pid:
                        continue
                    key2 = (cproto, cport)
                    entry = listen_map.setdefault(key2, {"names": [], "pids": []})
                    pid_s = str(c.pid)
                    if pid_s not in entry["pids"]:
                        entry["pids"].append(pid_s)
                    nm = _proc_name(c.pid)
                    if nm and nm not in entry["names"]:
                        entry["names"].append(nm)
                except Exception:
                    continue
            for r in rows.values():
                if r["processes"]:
                    continue
                hit = listen_map.get((r["proto"], r["port"]))
                if hit:
                    r["processes"] = hit["names"]
                    r["pids"] = hit["pids"]
        except Exception:
            pass

    # Host IP addresses per interface (loopback excluded)
    ips = []
    try:
        for iface, addrs in psutil.net_if_addrs().items():
            if iface == "lo":
                continue
            for a in addrs:
                fam = getattr(a.family, "value", a.family)
                if fam in (2, 10) and not str(a.address).startswith("fe80"):
                    addr = str(a.address).split("%")[0]
                    entry = {"iface": iface, "address": addr}
                    if entry not in ips:
                        ips.append(entry)
    except Exception:
        pass

    # LAN (ループバック / Tailscale / コンテナ用ブリッジ以外) のサブネット
    lan_networks = []
    try:
        for iface, addrs in psutil.net_if_addrs().items():
            if iface == "lo" or iface.startswith(("tailscale", "lxdbr", "virbr", "veth", "docker", "br-")):
                continue
            for a in addrs:
                fam = getattr(a.family, "value", a.family)
                if fam in (2, 10) and a.netmask:
                    try:
                        net = ipaddress.ip_network(f"{a.address}/{a.netmask}", strict=False)
                        if net not in lan_networks:
                            lan_networks.append(net)
                    except ValueError:
                        pass
    except Exception:
        pass

    ufw_active, ufw_rules = False, []
    # 日本語ロケールでは "状態: アクティブ" と出るため LC_ALL=C で統一する
    ufw_r = await run_cmd(_sudo("ufw status verbose"), timeout=15,
                          extra_env={"LC_ALL": "C", "LANG": "C"})
    if ufw_r["returncode"] == 0:
        ufw_active = "Status: active" in ufw_r["stdout"] or "状態: アクティブ" in ufw_r["stdout"]
        ufw_rules = _parse_ufw_allow_rules(ufw_r["stdout"])
    ts_ports = await _ts_input_accept_ports()
    for row in rows.values():
        row["lan_access"] = _lan_access(row, ufw_active, ufw_rules, lan_networks, ts_ports)

    return {"ips": ips, "ports": sorted(rows.values(), key=lambda r: r["port"]), "error": error}



# ============================================================
# 1.5 Service abstraction (antiX / runit, systemd 互換)
# ------------------------------------------------------------
# antiX 26 の PID 1 は runit (sysv エミュレーション無効)。
# サービス定義は /etc/sv/<name>/, 有効化は /etc/service/<name> への
# リンク (または実ディレクトリ) で表す。systemd がある環境では
# 従来どおり systemctl を使う。旧 antixui の systemctl shim には
# 依存しない (この層が systemctl コマンドの代替になる)。
# ============================================================

def _detect_init_system() -> str:
    if os.path.isdir("/run/systemd/system"):
        return "systemd"
    try:
        with open("/proc/1/comm", encoding="utf-8", errors="replace") as f:
            if f.read().strip() == "runit":
                return "runit"
    except OSError:
        pass
    return "sysvinit"


INIT_SYSTEM = _detect_init_system()
RUNIT_SV_DIR = "/etc/sv"
RUNIT_SERVICE_DIR = "/etc/service"


def _norm_service_name(name: str) -> str:
    return name[:-8] if name.endswith(".service") else name


async def _runit_sv_status(svc_dir: str) -> dict:
    """sv status を実行する。非 root では supervise/ok が読めないため sudo で再試行する。"""
    r = await run_cmd(f"sv status {shlex.quote(svc_dir)}", timeout=10)
    if r["returncode"] != 0 and not IS_ROOT:
        r2 = await run_cmd(_sudo(f"sv status {shlex.quote(svc_dir)}"), timeout=10)
        if r2["returncode"] == 0 or r2["stdout"]:
            return r2
    return r


def svc_is_enabled_sync(name: str) -> bool:
    """同期版: 有効 (自動起動) かどうか。runit/sysvinit 向け判定に使う。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        return False  # systemd では非同期版を使う
    if INIT_SYSTEM == "runit":
        return os.path.lexists(os.path.join(RUNIT_SERVICE_DIR, n))
    # sysvinit: rc2.d の S リンクの有無で代用する
    import glob as _glob
    return any(os.path.basename(p)[1:] == n
               for p in _glob.glob("/etc/rc2.d/S*"))


async def svc_is_enabled(name: str) -> bool:
    """サービスが自動起動有効かどうか。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        r = await run_cmd(f"systemctl is-enabled {shlex.quote(n)} 2>/dev/null", timeout=10)
        return r["returncode"] == 0 and r["stdout"].strip() in ("enabled", "static", "indirect")
    return svc_is_enabled_sync(n)


async def svc_is_active(name: str) -> bool:
    """サービスが現在起動中かどうか。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        r = await run_cmd(f"systemctl is-active {shlex.quote(n)} 2>/dev/null", timeout=10)
        return r["stdout"].strip() == "active"
    if INIT_SYSTEM == "runit":
        svc_dir = os.path.join(RUNIT_SERVICE_DIR, n)
        if not os.path.lexists(svc_dir):
            return False
        r = await _runit_sv_status(svc_dir)
        return r["stdout"].startswith("run:")
    init_script = f"/etc/init.d/{n}"
    if os.path.isfile(init_script):
        r = await run_cmd(f"{shlex.quote(init_script)} status >/dev/null 2>&1", timeout=10)
        return r["returncode"] == 0
    return False


async def svc_status_output(name: str) -> str:
    """詳細表示用のステータス文字列。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        r = await run_cmd(f"systemctl status {shlex.quote(n)} --no-pager", timeout=15)
        return r["stdout"] or r["stderr"]
    if INIT_SYSTEM == "runit":
        svc_dir = os.path.join(RUNIT_SERVICE_DIR, n)
        lines: list[str] = []
        if os.path.lexists(svc_dir):
            r = await _runit_sv_status(svc_dir)
            lines.append(r["stdout"].strip() or r["stderr"].strip())
            # ログディレクトリ (/var/log/<name>/current 等) の末尾も添える
            for logp in (f"/var/log/{n}/current", f"/var/log/{n}.log"):
                if os.path.isfile(logp):
                    try:
                        txt = Path(logp).read_text(encoding="utf-8", errors="replace")
                        tail = "\n".join(txt.splitlines()[-30:])
                        if tail:
                            lines.append(f"--- {logp} (tail) ---\n{tail}")
                    except OSError:
                        pass
                    break
        else:
            lines.append(f"{n}: runit サービスとして有効化されていません "
                         f"({RUNIT_SERVICE_DIR}/{n} 無し)")
            if os.path.isdir(os.path.join(RUNIT_SV_DIR, n)):
                lines.append(f"[info] 定義は {RUNIT_SV_DIR}/{n} にあります (有効化すると起動します)")
        return "\n".join(lines)
    init_script = f"/etc/init.d/{n}"
    if os.path.isfile(init_script):
        r = await run_cmd(f"{shlex.quote(init_script)} status", timeout=15)
        return (r["stdout"] or "") + (r["stderr"] or "")
    return f"{n}: init スクリプトが見つかりません"


async def _svc_result(cmd: str, timeout: int = 120) -> dict:
    r = await run_cmd(cmd, timeout=timeout)
    return {"success": r["returncode"] == 0, **r}


async def svc_action(name: str, action: str, timeout: int = 120) -> dict:
    """start/stop/restart をinit方式に応じて実行する。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        return await _svc_result(_sudo(f"systemctl {action} {shlex.quote(n)}"), timeout)
    if INIT_SYSTEM == "runit":
        svc_dir = os.path.join(RUNIT_SERVICE_DIR, n)
        if os.path.lexists(svc_dir):
            return await _svc_result(
                f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} {action} {shlex.quote(svc_dir)}",
                timeout)
        if os.path.isdir(os.path.join(RUNIT_SV_DIR, n)):
            if action in ("start", "restart"):
                # 定義だけあるsvcはリンクして有効化してから起動する
                en = await svc_enable(n)
                if not en["success"]:
                    return en
                if action == "start":
                    return await _svc_result(
                        f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} start {shlex.quote(svc_dir)}",
                        timeout)
                return await _svc_result(
                    f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} restart {shlex.quote(svc_dir)}",
                    timeout)
            return {"success": True, "stdout": f"{n} は停止中です (未有効化)",
                    "stderr": "", "returncode": 0}
        init_script = f"/etc/init.d/{n}"
        if os.path.isfile(init_script) and os.access(init_script, os.X_OK):
            return await _svc_result(_sudo(f"{shlex.quote(init_script)} {action}"), timeout)
        return {"success": False, "stdout": "",
                "stderr": f"{n}: runit サービス定義も init スクリプトも見つかりません",
                "returncode": 1}
    # sysvinit
    init_script = f"/etc/init.d/{n}"
    if os.path.isfile(init_script):
        return await _svc_result(_sudo(f"{shlex.quote(init_script)} {action}"), timeout)
    return {"success": False, "stdout": "",
            "stderr": f"{n}: init スクリプトが見つかりません", "returncode": 1}


async def svc_enable(name: str, timeout: int = 120) -> dict:
    """自動起動を有効化する。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        return await _svc_result(_sudo(f"systemctl enable {shlex.quote(n)}"), timeout)
    if INIT_SYSTEM == "runit":
        svc_dir = os.path.join(RUNIT_SERVICE_DIR, n)
        sv_def = os.path.join(RUNIT_SV_DIR, n)
        if os.path.lexists(svc_dir):
            return {"success": True, "stdout": f"{n} は既に有効化されています",
                    "stderr": "", "returncode": 0}
        if os.path.isdir(sv_def):
            r = await run_cmd(
                _sudo(f"ln -sfn {shlex.quote(sv_def)} {shlex.quote(svc_dir)}"), timeout=30)
            if r["returncode"] != 0:
                return {"success": False, **r}
            # リンクしただけでは runsvdir が拾うまで起動しないため明示的に起動する
            # (runsvdir のスキャン前は supervise/ok が無く sv が失敗するため最大15秒待つ)
            for _ in range(15):
                if os.path.exists(os.path.join(svc_dir, "supervise", "ok")):
                    break
                await asyncio.sleep(1)
            _sr = await run_cmd(
                f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} start {shlex.quote(svc_dir)}",
                timeout=timeout)
            if _sr["returncode"] != 0:
                await asyncio.sleep(2)
                await run_cmd(
                    f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} restart {shlex.quote(svc_dir)}",
                    timeout=timeout)
            return {"success": True,
                    "stdout": f"{n} を有効化しました ({svc_dir} -> {sv_def})",
                    "stderr": "", "returncode": 0}
        return {"success": False, "stdout": "",
                "stderr": (f"{n}: runit サービス定義 ({sv_def}) が無いため自動起動を登録できません。"
                           "サービス定義を作成してから有効化してください"),
                "returncode": 1}
    if os.path.isfile(f"/etc/init.d/{n}"):
        return await _svc_result(_sudo(f"update-rc.d {shlex.quote(n)} defaults"), timeout)
    return {"success": False, "stdout": "",
            "stderr": f"{n}: init スクリプトが見つかりません", "returncode": 1}


async def svc_disable(name: str, timeout: int = 120) -> dict:
    """自動起動を無効化する (起動中なら停止もする)。"""
    n = _norm_service_name(name)
    if INIT_SYSTEM == "systemd":
        return await _svc_result(_sudo(f"systemctl disable --now {shlex.quote(n)}"), timeout)
    if INIT_SYSTEM == "runit":
        svc_dir = os.path.join(RUNIT_SERVICE_DIR, n)
        sv_def = os.path.join(RUNIT_SV_DIR, n)
        if not os.path.lexists(svc_dir):
            return {"success": True, "stdout": f"{n} は既に無効化されています",
                    "stderr": "", "returncode": 0}
        await run_cmd(
            f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} down {shlex.quote(svc_dir)}",
            timeout=timeout)
        if os.path.islink(svc_dir):
            r = await run_cmd(_sudo(f"rm -f {shlex.quote(svc_dir)}"), timeout=30)
        elif os.path.isdir(svc_dir) and not os.path.lexists(sv_def):
            # 実ディレクトリのみのサービスは定義を /etc/sv へ退避してから解除する
            await run_cmd(_sudo(f"cp -a {shlex.quote(svc_dir)} {shlex.quote(sv_def)}"), timeout=60)
            r = await run_cmd(_sudo(f"rm -rf {shlex.quote(svc_dir)}"), timeout=60)
        else:
            r = await run_cmd(_sudo(f"rm -rf {shlex.quote(svc_dir)}"), timeout=60)
        if r["returncode"] != 0:
            return {"success": False, **r}
        return {"success": True, "stdout": f"{n} を無効化しました",
                "stderr": "", "returncode": 0}
    if os.path.isfile(f"/etc/init.d/{n}"):
        return await _svc_result(_sudo(f"update-rc.d -f {shlex.quote(n)} remove"), timeout)
    return {"success": False, "stdout": "",
            "stderr": f"{n}: init スクリプトが見つかりません", "returncode": 1}


def _runit_service_names() -> list[tuple[str, bool, str]]:
    """(name, enabled, source) の一覧を runit 的に集める。"""
    seen: dict[str, tuple[str, bool, str]] = {}
    if INIT_SYSTEM != "runit":
        return []
    # /etc/service 配下 = 有効化済み
    try:
        for entry in sorted(os.listdir(RUNIT_SERVICE_DIR)):
            p = os.path.join(RUNIT_SERVICE_DIR, entry)
            if os.path.isdir(p) and not entry.startswith("."):
                seen[entry] = (entry, True, "runit")
    except OSError:
        pass
    # /etc/sv 配下のみ = 定義あり・未有効化
    try:
        for entry in sorted(os.listdir(RUNIT_SV_DIR)):
            p = os.path.join(RUNIT_SV_DIR, entry)
            if entry not in seen and os.path.isdir(p) and not entry.startswith("."):
                seen[entry] = (entry, False, "runit")
    except OSError:
        pass
    # init.d のみ (LSB ヘッダを持つ実行スクリプト) も拾う
    init_dir = "/etc/init.d"
    try:
        for entry in sorted(os.listdir(init_dir)):
            if entry in seen:
                continue
            p = os.path.join(init_dir, entry)
            if not (os.path.isfile(p) and os.access(p, os.X_OK)):
                continue
            try:
                head = Path(p).read_text(encoding="utf-8", errors="replace")[:2000]
            except OSError:
                continue
            if "BEGIN INIT INFO" in head and "Provides:" in head:
                seen[entry] = (entry, False, "sysvinit")
    except OSError:
        pass
    return list(seen.values())


# ============================================================
# 2. Service Management
# ============================================================
@app.get("/api/services")
async def list_services():
    """List installed services with their status (runit / systemd)."""
    if INIT_SYSTEM == "systemd":
        result = await run_cmd(
            "systemctl list-units --type=service --all --no-pager --plain --no-legend "
            "| awk '{print $1, $3, $4}'",
            timeout=15,
        )
        services = []
        for line in result["stdout"].strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2:
                services.append({
                    "name": parts[0],
                    "active": parts[1] if len(parts) > 1 else "unknown",
                    "sub": parts[2] if len(parts) > 2 else "-",
                    "enabled": True,
                    "source": "systemd",
                })
        return services

    services = []
    for name, enabled, source in _runit_service_names():
        # runit 有効化済みは sv status で、sysvinit のみは init スクリプトで判定する
        if source == "runit" and enabled:
            r = await _runit_sv_status(os.path.join(RUNIT_SERVICE_DIR, name))
            is_run = r["stdout"].startswith("run:")
            active = "active" if is_run else "inactive"
            sub = "run" if is_run else "down"
        elif source == "sysvinit":
            r = await run_cmd(f"/etc/init.d/{shlex.quote(name)} status >/dev/null 2>&1", timeout=10)
            active = "active" if r["returncode"] == 0 else "inactive"
            sub = active
        else:
            active, sub = "inactive", "not-enabled"
        services.append({
            "name": name,
            "active": active,
            "sub": sub,
            "enabled": enabled,
            "source": source,
        })
    services.sort(key=lambda s: (not s["enabled"], s["name"]))
    return services


@app.get("/api/services/{service_name}/status")
async def service_status(service_name: str):
    """Get detailed status of a specific service."""
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    is_active = await svc_is_active(service_name)
    enabled = await svc_is_enabled(service_name)
    output = await svc_status_output(service_name)
    return {
        "name": service_name,
        "is_active": "active" if is_active else "inactive",
        "enabled": enabled,
        "init_system": INIT_SYSTEM,
        "status_output": output,
    }


@app.post("/api/services/{service_name}/start")
async def service_start(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await svc_action(service_name, "start")


@app.post("/api/services/{service_name}/stop")
async def service_stop(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await svc_action(service_name, "stop")


@app.post("/api/services/{service_name}/restart")
async def service_restart(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await svc_action(service_name, "restart")


@app.post("/api/services/{service_name}/enable")
async def service_enable(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await svc_enable(service_name)


@app.post("/api/services/{service_name}/disable")
async def service_disable(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await svc_disable(service_name)


# ============================================================
# 3. Package Management
# ============================================================
@app.get("/api/packages/updates")
async def check_updates():
    """Check for available package updates."""
    # Update package lists
    await run_cmd(_sudo("apt-get update -qq"), timeout=60)
    result = await run_cmd("apt list --upgradable 2>/dev/null | tail -n +2")
    packages = []
    for line in result["stdout"].strip().split("\n"):
        line = line.strip()
        if line and "/" in line:
            name = line.split("/")[0]
            packages.append({"name": name, "info": line})
    return {"packages": packages, "count": len(packages)}


@app.post("/api/packages/upgrade")
async def upgrade_packages():
    """Upgrade all packages safely with dependency auto-repair."""
    # Step 1: Repair unconfigured packages
    r_dpkg = await run_cmd(_sudo("dpkg --configure -a"), timeout=120)
    # Step 2: Auto-fix broken dependencies
    r_fix = await run_cmd(
        _sudo("apt-get --fix-broken install -y "
        "-o Dpkg::Options::='--force-confdef' "
        "-o Dpkg::Options::='--force-confold'"),
        timeout=180,
    )
    # Step 3: Upgrade packages
    result = await run_cmd(
        _sudo("apt-get upgrade -y "
        "-o Dpkg::Options::='--force-confdef' "
        "-o Dpkg::Options::='--force-confold'"),
        timeout=600,
    )
    
    combined_stdout = f"{r_dpkg['stdout']}\n{r_fix['stdout']}\n{result['stdout']}".strip()
    errors = result["stderr"].strip()
    if r_fix["returncode"] != 0 and r_fix["stderr"].strip():
        errors = f"{r_fix['stderr'].strip()}\n{errors}".strip()
    if r_dpkg["returncode"] != 0 and r_dpkg["stderr"].strip():
        errors = f"{r_dpkg['stderr'].strip()}\n{errors}".strip()

    return {
        "success": result["returncode"] == 0,
        "output": combined_stdout,
        "errors": errors,
    }


@app.post("/api/packages/upgrade/{package_name}")
async def upgrade_single_package(package_name: str):
    """Upgrade a single package."""
    if not all(c.isalnum() or c in "-_." for c in package_name):
        raise HTTPException(status_code=400, detail="Invalid package name")
    # Repair dpkg and dependencies first
    await run_cmd(_sudo("dpkg --configure -a"), timeout=60)
    await run_cmd(
        _sudo("apt-get --fix-broken install -y "
        "-o Dpkg::Options::='--force-confdef' "
        "-o Dpkg::Options::='--force-confold'"),
        timeout=120,
    )
    result = await run_cmd(
        _sudo(f"apt-get install --only-upgrade -y {package_name} "
        "-o Dpkg::Options::='--force-confdef' "
        "-o Dpkg::Options::='--force-confold'"),
        timeout=300,
    )
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }


@app.post("/api/packages/fix")
async def fix_packages():
    """Repair broken packages and unmet dependencies."""
    r1 = await run_cmd(_sudo("dpkg --configure -a"), timeout=120)
    r2 = await run_cmd(
        _sudo("apt-get --fix-broken install -y "
        "-o Dpkg::Options::='--force-confdef' "
        "-o Dpkg::Options::='--force-confold'"),
        timeout=300,
    )
    success = (r2["returncode"] == 0) and (r1["returncode"] == 0)
    return {
        "success": success,
        "output": (r1["stdout"] + "\n" + r2["stdout"]).strip(),
        "errors": (r1["stderr"] + "\n" + r2["stderr"]).strip(),
    }


@app.post("/api/packages/unlock")
async def unlock_package_locks():
    """Remove stale apt/dpkg lock files and reconfigure pending packages."""
    r1 = await run_cmd(
        _sudo("rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock "
        "/var/cache/apt/archives/lock"),
        timeout=30,
    )
    r2 = await run_cmd(_sudo("dpkg --configure -a"), timeout=120)
    success = (r1["returncode"] == 0) and (r2["returncode"] == 0)
    return {
        "success": success,
        "output": (r1["stdout"] + "\n" + r2["stdout"]).strip(),
        "errors": (r1["stderr"] + "\n" + r2["stderr"]).strip(),
    }


@app.post("/api/packages/force-upgrade")
async def force_upgrade_packages():
    """Force-upgrade all packages including phased updates."""
    result = await run_cmd(
        _sudo("apt -o APT::Get::Always-Include-Phased-Updates=true upgrade -y"),
        timeout=600,
    )
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }


@app.post("/api/packages/autoremove")
async def autoremove_packages():
    """Remove packages that are no longer needed."""
    result = await run_cmd(_sudo("apt autoremove -y"), timeout=300)
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }



# ============================================================
# 4. Web Terminal (WebSocket + PTY)
# ============================================================
def _get_user_uid(username: str) -> int:
    """Get UID for a username from /etc/passwd."""
    try:
        pw = pwd.getpwnam(username)
        return pw.pw_uid
    except KeyError:
        return 1000


def _build_term_env(target_user: str, target_home: str, target_shell: str) -> dict:
    """Build environment for terminal process, including keyring/D-Bus vars like selfcode."""
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["SHELL"] = target_shell
    env["USER"] = target_user
    env["LOGNAME"] = target_user
    env["HOME"] = target_home
    env["COLUMNS"] = "120"
    env["LINES"] = "30"

    # Add keyring / D-Bus environment (same as selfcode)
    uid = _get_user_uid(target_user)
    run_user_dir = f"/run/user/{uid}"
    if os.path.isdir(run_user_dir):
        env["XDG_RUNTIME_DIR"] = run_user_dir
        bus_path = os.path.join(run_user_dir, "bus")
        if os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
        keyring_dir = os.path.join(run_user_dir, "keyring")
        if os.path.isdir(keyring_dir):
            env["GNOME_KEYRING_CONTROL"] = keyring_dir

    # Add ~/.local/bin to PATH (for CLI tools like agy)
    local_bin = os.path.join(target_home, ".local", "bin")
    if os.path.isdir(local_bin):
        env["PATH"] = f"{local_bin}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"

    return env


def _sanitize_cwd(cwd: str) -> str:
    """Validate a client-supplied terminal working directory (returns '' when invalid)."""
    cwd = (cwd or "").strip()
    if not cwd or not cwd.startswith("/"):
        return ""
    if ".." in cwd.split("/") or any(ch in cwd for ch in ("\n", "\r", "\x00")):
        return ""
    if not os.path.isdir(cwd):
        return ""
    return cwd


_TERM_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_TERM_BUFFER_LIMIT = 512 * 1024  # replay buffer kept per detached session
_TERM_DEFAULT_COLS = 120
_TERM_DEFAULT_ROWS = 30

# session_id -> _TerminalSession. Sessions live independently of WebSockets so
# the shell keeps running after the browser (or tab) disconnects.
_TERM_SESSIONS: dict[str, "_TerminalSession"] = {}


class _TerminalClient:
    """Output queue for one WebSocket viewer attached to a terminal session."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=512)

    def send(self, data: bytes | None) -> None:
        """Queue output (or None = session ended) without blocking the PTY reader."""
        if self.queue.full():
            # Slow client: drop the oldest chunk to keep the session responsive.
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            pass


class _TerminalSession:
    """A PTY-backed shell that survives WebSocket disconnects."""

    def __init__(self, session_id: str, pid: int, master_fd: int,
                 cols: int = _TERM_DEFAULT_COLS, rows: int = _TERM_DEFAULT_ROWS) -> None:
        self.id = session_id
        self.pid = pid
        self.master_fd = master_fd
        self.cols = cols
        self.rows = rows
        self.buffer = bytearray()
        self.clients: set[_TerminalClient] = set()
        self.lock = asyncio.Lock()
        self.alive = True
        self.reader_task: asyncio.Task | None = None

    async def read_loop(self) -> None:
        """Continuously drain the PTY, buffering output for reconnects."""
        loop = asyncio.get_running_loop()
        readable: asyncio.Future | None = None

        def _on_readable() -> None:
            if readable is not None and not readable.done():
                readable.set_result(None)

        try:
            loop.add_reader(self.master_fd, _on_readable)
            while True:
                readable = loop.create_future()
                await readable
                readable = None
                try:
                    data = os.read(self.master_fd, 4096)
                except (OSError, BlockingIOError):
                    break
                if not data:
                    break
                async with self.lock:
                    if not self.alive:
                        break
                    self.buffer.extend(data)
                    if len(self.buffer) > _TERM_BUFFER_LIMIT:
                        del self.buffer[:-_TERM_BUFFER_LIMIT]
                    for client in list(self.clients):
                        client.send(data)
        finally:
            try:
                loop.remove_reader(self.master_fd)
            except (OSError, ValueError):
                pass
            await self.finish()

    async def finish(self) -> None:
        """Mark the session dead and release resources (idempotent)."""
        async with self.lock:
            if not self.alive:
                return
            self.alive = False
            clients = list(self.clients)
            self.clients.clear()

        if _TERM_SESSIONS.get(self.id) is self:
            _TERM_SESSIONS.pop(self.id, None)

        try:
            os.close(self.master_fd)
        except OSError:
            pass

        for client in clients:
            client.send(None)

        try:
            os.waitpid(self.pid, os.WNOHANG)
        except (OSError, ChildProcessError):
            pass

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(1, min(cols, 1000))
        self.rows = max(1, min(rows, 1000))
        if not self.alive:
            return
        try:
            winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def _descendant_pids(self) -> list[int]:
        """Shell + all of its descendants (foreground jobs are separate groups)."""
        pids: list[int] = []
        try:
            proc = psutil.Process(self.pid)
            pids.extend(child.pid for child in proc.children(recursive=True))
        except (psutil.Error, OSError):
            pass
        pids.append(self.pid)
        return pids

    def terminate(self) -> None:
        """Kill the shell and all commands started in it, then let read_loop clean up."""
        _TERM_SESSIONS.pop(self.id, None)
        if not self.alive:
            return
        targets = self._descendant_pids()
        signalled = False
        for pid in targets:
            try:
                os.kill(pid, signal.SIGHUP)
                signalled = True
            except OSError:
                pass
        if not signalled:
            return
        asyncio.create_task(self._force_kill(targets))

    async def _force_kill(self, targets: list[int]) -> None:
        # Escalate if the shell or a job ignores SIGHUP.
        for sig, delay in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.0)):
            await asyncio.sleep(delay)
            if not self.alive:
                return
            for pid in targets:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass


def _create_terminal_session(session_id: str, cwd: str) -> _TerminalSession:
    """Fork a new PTY shell and register it in the session table."""
    target_user, target_home, target_shell = get_primary_user()
    env = _build_term_env(target_user, target_home, target_shell)
    start_dir = _sanitize_cwd(cwd)

    pid, master_fd = pty.fork()
    if pid == 0:
        # Child process: stdin, stdout, and stderr are automatically connected to slave PTY
        try:
            cur_uid = os.getuid()
            cur_user = pwd.getpwuid(cur_uid).pw_name if pwd.getpwuid(cur_uid) else ""

            cd_prefix = f"cd {shlex.quote(start_dir)} && " if start_dir else ""
            inner_cmd = f"{cd_prefix}exec {target_shell} -l"

            if cur_uid == 0 and cur_user != target_user:
                # Running as root: use setpriv for clean user switch (like selfcode)
                # setpriv replaces the process image directly, so job control works correctly
                if start_dir:
                    child_argv = [
                        "/usr/bin/setpriv",
                        f"--reuid={target_user}",
                        f"--regid={target_user}",
                        "--init-groups",
                        "--",
                        "/bin/bash",
                        "-c",
                        inner_cmd,
                    ]
                else:
                    child_argv = [
                        "/usr/bin/setpriv",
                        f"--reuid={target_user}",
                        f"--regid={target_user}",
                        "--init-groups",
                        "--",
                        target_shell,
                        "-l",
                    ]
                os.execvpe("/usr/bin/setpriv", child_argv, env)
            elif cur_user != target_user:
                # Non-root: switch via sudo + su (su is allowed in sudoers)
                if start_dir:
                    child_argv = ["/usr/bin/sudo", "/usr/bin/su", "-", target_user, "-c", inner_cmd]
                else:
                    child_argv = ["/usr/bin/sudo", "/usr/bin/su", "-", target_user]
                os.execvpe("/usr/bin/sudo", child_argv, env)
            else:
                # Already target_user: cd to home directory and launch login shell
                try:
                    os.chdir(start_dir or target_home)
                except Exception:
                    pass
                os.execvpe(target_shell, [target_shell, "-l"], env)
        except Exception:
            try:
                os.chdir(start_dir or target_home)
            except Exception:
                pass
            os.execlp(target_shell, target_shell, "-l")
        sys.exit(1)

    session = _TerminalSession(session_id, pid, master_fd)
    session.resize(_TERM_DEFAULT_COLS, _TERM_DEFAULT_ROWS)
    _TERM_SESSIONS[session_id] = session
    session.reader_task = asyncio.create_task(session.read_loop())
    return session


@app.websocket("/ws/terminal")
async def websocket_terminal(websocket: WebSocket, session: str = "", cwd: str = ""):
    """WebSocket viewer for a persistent PTY terminal session.

    The shell itself is owned by the server, keyed by `session` (normally a
    random id stored in the browser's localStorage). Closing the browser only
    detaches the viewer; output is buffered and the shell keeps running.
    Reconnecting with the same id replays the recent buffer and resumes it.
    Optional `cwd` is used only when a new session is created.
    """
    await websocket.accept()

    sid = (session or "").strip()
    if not _TERM_SESSION_RE.match(sid):
        sid = uuid.uuid4().hex

    # Attach to the existing session, or create one if it is gone/dead.
    for _ in range(2):
        sess = _TERM_SESSIONS.get(sid)
        if sess is not None and not sess.alive:
            _TERM_SESSIONS.pop(sid, None)
            sess = None
        if sess is None:
            sess = _create_terminal_session(sid, cwd)
            resumed = False
        else:
            resumed = True
        async with sess.lock:
            if not sess.alive:
                continue
            client = _TerminalClient()
            sess.clients.add(client)
            replay = bytes(sess.buffer)
            if replay:
                client.send(replay)
            break
    else:
        await websocket.close(code=1011)
        return

    try:
        await websocket.send_text(json.dumps(
            {"type": "session", "id": sid, "resumed": resumed},
            ensure_ascii=False,
        ))
    except Exception:
        async with sess.lock:
            sess.clients.discard(client)
        return

    async def writer() -> None:
        while True:
            data = await client.queue.get()
            if data is None:
                await websocket.send_text(json.dumps({"type": "exit"}))
                return
            await websocket.send_text(json.dumps(
                {"type": "output", "data": data.decode("utf-8", errors="replace")},
                ensure_ascii=False,
            ))

    async def reader() -> None:
        while True:
            msg = await websocket.receive_text()
            try:
                data = json.loads(msg)
                msg_type = data.get("type")
                if msg_type == "input":
                    inp_data = data.get("data", "")
                    if sess.alive:
                        os.write(sess.master_fd, inp_data.encode("utf-8"))
                elif msg_type == "resize":
                    cols = int(data.get("cols", _TERM_DEFAULT_COLS))
                    rows = int(data.get("rows", _TERM_DEFAULT_ROWS))
                    sess.resize(cols, rows)
            except (json.JSONDecodeError, OSError, ValueError):
                pass

    task_writer = asyncio.create_task(writer())
    task_reader = asyncio.create_task(reader())

    try:
        done, _ = await asyncio.wait(
            [task_writer, task_reader],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if not task.cancelled():
                task.exception()  # mark retrieved to avoid noisy asyncio warnings
    finally:
        for task in (task_writer, task_reader):
            task.cancel()
        async with sess.lock:
            sess.clients.discard(client)
        try:
            await websocket.close()
        except Exception:
            pass
        # Detach only: never kill the shell here. It keeps running headless.


@app.post("/api/terminal/kill")
async def terminal_kill(req: Request):
    """Terminate a persistent terminal session by id."""
    data = await _get_json(req)
    sid = str(data.get("session") or "").strip()
    if not _TERM_SESSION_RE.match(sid):
        raise HTTPException(status_code=400, detail="invalid session id")

    sess = _TERM_SESSIONS.pop(sid, None)
    if sess is None:
        return {"success": True, "message": "セッションは既に終了しています"}
    sess.terminate()
    return {"success": True, "message": "セッションを終了しました"}


# ============================================================
# 5. Wi-Fi Management (antiX: ConnMan / connmanctl + D-Bus agent)
# ------------------------------------------------------------
# antiX の標準は ConnMan (cmst) で NetworkManager は入っていない。
# 状態取得・スキャンは connmanctl、パスワード付き接続は
# D-Bus エージェント (python3-dbus + GLib) 経由で行う。
# 戻り値の形は旧 nmcli 版と互換に保つ (フロントエンド共用)。
# ============================================================

def _parse_connman_properties(output: str) -> dict:
    """connmanctl services <id> の '  Key = Value' 行を dict にする。"""
    props: dict = {}
    for line in (output or "").splitlines():
        m = re.match(r"\s*([A-Za-z0-9_.]+)\s*=\s*(.*)$", line)
        if m:
            props[m.group(1)] = m.group(2).strip()
    return props


def _parse_connman_technologies(output: str) -> dict:
    """connmanctl technologies の出力から wifi テクノロジーを抜く。"""
    tech: dict = {}
    current_name = None
    for line in (output or "").splitlines():
        m = re.match(r"^(/net/connman/technology/\S+)\s*$", line)
        if m:
            current_name = m.group(1).rsplit("/", 1)[-1]
            tech[current_name] = {}
            continue
        m = re.match(r"\s*([A-Za-z]+)\s*=\s*(.*)$", line)
        if m and current_name:
            tech[current_name][m.group(1)] = m.group(2).strip()
    return tech


def _connman_security_from_id(service_id: str, props: dict | None = None) -> str:
    if props:
        _raw = (props.get("Security") or "").strip("[] ").strip()
        if _raw:
            modes = [m.strip() for m in _raw.split() if m.strip()]
            labels = {"psk": "WPA/WPA2 PSK", "wep": "WEP", "none": "Open",
                      "ieee8021x": "802.1X", "wps": "WPS"}
            return " / ".join(labels.get(m.lower(), m) for m in modes) or "Open"
    sid = service_id or ""
    for suffix, label in (("_psk", "WPA/WPA2 PSK"), ("_wep", "WEP"),
                          ("_ieee8021x", "802.1X"), ("_none", "Open")):
        if suffix in sid:
            return label
    return "Open"


async def _connman_services() -> list[dict]:
    """connmanctl services を {flags, name, id} 一覧として返す。"""
    r = await run_cmd("connmanctl services 2>/dev/null", timeout=15)
    out: list[dict] = []
    for line in (r["stdout"] or "").splitlines():
        m = re.match(r"^(\S*)\s+(.+?)\s{2,}(\S+)\s*$", line)
        if not m:
            # 名前に空白を含むサービスは末尾の空白区切りで切るフォールバック
            m2 = re.match(r"^(\S*)\s+(.+)\s+(\S+)$", line)
            if not m2:
                continue
            m = m2
        flags, name, sid = m.group(1), m.group(2).strip(), m.group(3).strip()
        if not sid or sid == "services":
            continue
        out.append({"flags": flags, "name": name, "id": sid})
    return out


async def _connman_wifi_networks(with_details: bool = True) -> list[dict]:
    """Wi-Fi サービス一覧を旧 nmcli 形式 {in_use, ssid, bssid, signal, security} で返す。"""
    services = await _connman_services()
    networks: list[dict] = []
    for svc in services:
        sid = svc["id"]
        if not sid.startswith("wifi_"):
            continue
        props: dict = {}
        if with_details:
            r = await run_cmd(f"connmanctl services {shlex.quote(sid)} 2>/dev/null", timeout=10)
            props = _parse_connman_properties(r["stdout"])
        signal = 0
        try:
            signal = int(float(props.get("Strength") or 0))
        except (TypeError, ValueError):
            signal = 0
        iface = ""
        eth = props.get("Ethernet") or ""
        m = re.search(r"Interface=([A-Za-z0-9_.-]+)", eth)
        if m:
            iface = m.group(1)
        # service id: wifi_<devmac>_<ssidencoded>_managed_<mode>
        bssid = ""
        mm = re.match(r"wifi_([0-9A-Fa-f]{12})_", sid)
        if mm:
            mac = mm.group(1).lower()
            bssid = ":".join(mac[i:i + 2] for i in range(0, 12, 2))
        networks.append({
            "in_use": "*" in svc["flags"] and (props.get("State") in ("online", "ready") or not props),
            "ssid": svc["name"] or "(非公開ネットワーク)",
            "bssid": bssid,
            "signal": signal,
            "bars": "",
            "security": _connman_security_from_id(sid, props or None),
            "chan": "",
            "freq": "",
            "service_id": sid,
            "device": iface,
            "favorite": (props.get("Favorite") or "").lower() == "true",
        })
    networks.sort(key=lambda x: (not x["in_use"], -x["signal"]))
    return networks


def _connman_connect_with_agent(service_id: str, passphrase: str) -> dict:
    """D-Bus エージェントを立てて connmanctl の代わりにパスフレーズ接続する。

    別スレッドで GLib メインループを回し、エージェントの RequestInput に
    Passphrase を返す。python3-dbus / python3-gi が必要。
    """
    import threading

    result: dict = {"success": False, "message": "接続に失敗しました"}

    def worker() -> None:
        try:
            # venv (--system-site-packages 無効環境) でもシステムの dbus/gi を使えるようにする
            for _p in ("/usr/lib/python3/dist-packages", "/usr/local/lib/python3.13/dist-packages"):
                if _p not in sys.path and os.path.isdir(_p):
                    sys.path.append(_p)  # venv のパッケージを優先するため末尾に追加
            import dbus
            import dbus.service
            from dbus.mainloop.glib import DBusGMainLoop
            from gi.repository import GLib
        except Exception as exc:  # ImportError 等
            result["message"] = (f"D-Bus エージェント機能が使えません (python3-dbus/python3-gi が必要): {exc}")
            return
        DBusGMainLoop(set_as_default_main_loop=True)
        bus = dbus.SystemBus()
        agent_path = f"/org/antixui/ConnmanAgent{os.getpid()}"

        class _Agent(dbus.service.Object):
            @dbus.service.method("net.connman.Agent", in_signature="os", out_signature="a{sv}")
            def RequestInput(self, _service, _fields):
                return {"Passphrase": dbus.String(passphrase)}

            @dbus.service.method("net.connman.Agent", in_signature="", out_signature="")
            def Release(self):
                pass

            @dbus.service.method("net.connman.Agent", in_signature="os", out_signature="")
            def ReportError(self, _service, _error):
                pass

            @dbus.service.method("net.connman.Agent", in_signature="s", out_signature="")
            def Cancel(self, _reason):
                pass

        agent = _Agent(bus, agent_path)
        manager = bus.get_object("net.connman", "/")
        manager_iface = dbus.Interface(manager, "net.connman.Manager")
        loop = GLib.MainLoop()
        timer = {"id": None}

        def _timeout():
            result["message"] = "Wi-Fi 接続がタイムアウトしました (パスワードを確認してください)"
            loop.quit()
            return False

        try:
            manager_iface.RegisterAgent(agent_path)
            timer["id"] = GLib.timeout_add(40000, _timeout)
            svc_obj = bus.get_object("net.connman", f"/net/connman/service/{service_id}")
            svc_iface = dbus.Interface(svc_obj, "net.connman.Service")
            # Connect は GLib ループを回しながら呼ばないとエージェント応答が処理できないため、
            # idle コールバックから実行する
            def _do_connect():
                try:
                    svc_iface.Connect(timeout=35)
                    result["success"] = True
                    result["message"] = "接続しました"
                except Exception as exc:
                    result["message"] = f"接続に失敗しました: {exc}"
                finally:
                    loop.quit()
                return False
            GLib.idle_add(_do_connect)
            loop.run()
        except Exception as exc:
            result["message"] = f"接続に失敗しました: {exc}"
        finally:
            if timer.get("id"):
                try:
                    GLib.source_remove(timer["id"])
                except Exception:
                    pass
            try:
                manager_iface.UnregisterAgent(agent_path)
            except Exception:
                pass
            try:
                agent.remove_from_connection()
            except Exception:
                pass

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=50)
    if th.is_alive():
        return {"success": False, "message": "Wi-Fi 接続がタイムアウトしました"}
    return result


@app.get("/api/wifi/status")
async def wifi_status():
    """Get Wi-Fi status and current connection info (ConnMan)."""
    which = await run_cmd("which connmanctl")
    connman_available = which["returncode"] == 0

    wlan_ifaces: list[str] = []
    try:
        for p in sorted(Path("/sys/class/net").iterdir()):
            if (p / "wireless").exists() or (p / "phy80211").exists() or p.name.startswith("wl"):
                wlan_ifaces.append(p.name)
    except Exception:
        pass

    if not connman_available:
        return {
            "available": len(wlan_ifaces) > 0,
            "connman": False,
            "enabled": len(wlan_ifaces) > 0,
            "connected": False,
            "current": None,
            "devices": [{"device": i, "state": "unknown", "connected": False} for i in wlan_ifaces],
            "message": "ConnMan (connmanctl) がインストールされていません。antiX の ConnMan (cmst) を確認してください。",
        }

    tech_res = await run_cmd("connmanctl technologies 2>/dev/null", timeout=15)
    techs = _parse_connman_technologies(tech_res["stdout"])
    wifi_tech = techs.get("wifi") or {}
    has_wifi = "wifi" in techs or len(wlan_ifaces) > 0
    wifi_enabled = (wifi_tech.get("Powered") or "").lower() == "true"

    networks = await _connman_wifi_networks(with_details=False) if has_wifi else []
    current_net = next((n for n in networks if n["in_use"]), None)
    active_conn = None
    if current_net:
        device = current_net.get("device") or (wlan_ifaces[0] if wlan_ifaces else "")
        active_conn = {
            "ssid": current_net["ssid"],
            "device": device,
            "state": "connected",
            "signal": current_net.get("signal") or 0,
            "security": current_net.get("security") or "",
            "bssid": current_net.get("bssid") or "",
        }
        if device:
            ip_res = await run_cmd(
                f"ip -4 addr show {shlex.quote(device)} 2>/dev/null | grep -oP '(?<=inet\\s)\\d+(\\.\\d+){{3}}' || true")
            active_conn["ip"] = ip_res["stdout"].strip()

    devices = [{
        "device": iface,
        "state": "enabled" if wifi_enabled else "disabled",
        "connection": current_net["ssid"] if (current_net and iface == (current_net.get("device") or iface)) else "",
        "connected": bool(current_net),
    } for iface in wlan_ifaces]

    return {
        "available": has_wifi,
        "connman": True,
        "enabled": wifi_enabled if has_wifi else False,
        "connected": active_conn is not None,
        "current": active_conn,
        "devices": devices,
        "message": "" if has_wifi else "Wi-Fi インターフェース (wifi テクノロジー) が見つかりません。",
    }


@app.get("/api/wifi/scan")
async def wifi_scan():
    """Scan for available Wi-Fi networks (ConnMan)."""
    which = await run_cmd("which connmanctl")
    if which["returncode"] != 0:
        return {
            "success": False,
            "networks": [],
            "error": "ConnMan (connmanctl) が必要です。antiX の ConnMan が導入されているか確認してください。",
        }
    tech_res = await run_cmd("connmanctl technologies 2>/dev/null", timeout=15)
    techs = _parse_connman_technologies(tech_res["stdout"])
    if "wifi" not in techs:
        return {"success": False, "networks": [],
                "error": "Wi-Fi テクノロジーが見つかりません (無線 LAN アダプターを確認してください)"}
    if (techs["wifi"].get("Powered") or "").lower() != "true":
        await run_cmd(_sudo("connmanctl enable wifi"), timeout=15)
    await run_cmd(_sudo("connmanctl scan wifi"), timeout=25)
    networks = await _connman_wifi_networks(with_details=True)
    return {"success": True, "networks": networks, "count": len(networks)}


@app.post("/api/wifi/connect")
async def wifi_connect(req: Request):
    """Connect to a Wi-Fi network (ConnMan)."""
    data = await _get_json(req)
    ssid = str(data.get("ssid") or "").strip()
    password = str(data.get("password") or "")
    bssid = str(data.get("bssid") or "").strip()

    if not ssid:
        raise HTTPException(status_code=400, detail="SSID is required")

    networks = await _connman_wifi_networks(with_details=False)
    target = None
    for net in networks:
        if net["ssid"] == ssid:
            if bssid and net.get("bssid") and net["bssid"].lower() == bssid.lower().replace(":", ""):
                target = net
                break
            if target is None:
                target = net
    if target is None:
        # スキャン前に接続する場合は connmanctl のサービス名検索に委ねる
        target = {"service_id": "", "security": ""}

    service_id = target.get("service_id") or ""

    if password:
        if not service_id:
            return {"success": False,
                    "message": f"ネットワーク「{ssid}」が見つかりませんでした。先にスキャンしてください"}
        res = await asyncio.to_thread(_connman_connect_with_agent, service_id, password)
        return {"success": bool(res.get("success")), "message": res.get("message", "")}

    # パスワードなし (オープン AP または保存済みプロファイル)
    if service_id:
        cmd = _sudo(f"connmanctl connect {shlex.quote(service_id)}")
    else:
        cmd = _sudo(f"connmanctl connect {shlex.quote(ssid)}")
    res = await run_cmd(cmd, timeout=45)
    success = res["returncode"] == 0
    return {
        "success": success,
        "message": res["stdout"].strip() if success else (res["stderr"].strip() or res["stdout"].strip() or "接続に失敗しました"),
    }


@app.post("/api/wifi/disconnect")
async def wifi_disconnect(req: Request):
    """Disconnect currently connected Wi-Fi (ConnMan)."""
    data = await _get_json(req)
    ssid = str(data.get("ssid") or "").strip()
    device = str(data.get("device") or "").strip()

    networks = await _connman_wifi_networks(with_details=False)
    target = None
    for net in networks:
        if net["in_use"] and (not ssid or net["ssid"] == ssid):
            target = net
            break
    if target and target.get("service_id"):
        res = await run_cmd(_sudo(f"connmanctl disconnect {shlex.quote(target['service_id'])}"), timeout=15)
        return {"success": res["returncode"] == 0,
                "message": res["stdout"].strip() or res["stderr"].strip() or "切断しました"}
    if target:
        res = await run_cmd(_sudo(f"connmanctl disconnect {shlex.quote(target['ssid'])}"), timeout=15)
        return {"success": res["returncode"] == 0,
                "message": res["stdout"].strip() or res["stderr"].strip() or "切断しました"}
    if device and re.fullmatch(r"[A-Za-z0-9._-]+", device):
        # デバイス指定の切断は connmanctl に直接の手段が無いためサービス側から切断する
        return {"success": False, "message": f"デバイス {device} の接続中サービスが見つかりません"}
    return {"success": False, "message": "切断対象の Wi-Fi が見つかりません"}


@app.post("/api/wifi/forget")
async def wifi_forget(req: Request):
    """Forget / delete a saved Wi-Fi connection profile (ConnMan)."""
    data = await _get_json(req)
    ssid = str(data.get("ssid") or "").strip()
    if not ssid:
        raise HTTPException(status_code=400, detail="SSID is required")

    networks = await _connman_wifi_networks(with_details=False)
    target = next((n for n in networks if n["ssid"] == ssid), None)
    if target and target.get("in_use"):
        await run_cmd(_sudo(f"connmanctl disconnect {shlex.quote(target['service_id'])}"), timeout=15)
    targets = [n["service_id"] for n in networks if n["ssid"] == ssid and n.get("service_id")]
    if not targets:
        targets = [ssid]
    last = None
    for sid in targets:
        last = await run_cmd(_sudo(f"connmanctl config {shlex.quote(sid)} --remove"), timeout=15)
        if last["returncode"] == 0:
            return {"success": True, "message": f"{ssid} の保存設定を削除しました"}
    msg = ((last["stdout"] or last["stderr"]).strip() if last else "削除に失敗しました") or "削除に失敗しました"
    return {"success": False, "message": msg}


@app.post("/api/wifi/toggle")
async def wifi_toggle(req: Request):
    """Turn Wi-Fi radio on/off (ConnMan)."""
    data = await _get_json(req)
    enable = data.get("enable", True)
    if isinstance(enable, str):
        enable = enable.strip().lower() not in ("false", "0", "no", "off")
    cmd = _sudo("connmanctl enable wifi") if enable else _sudo("connmanctl disable wifi")
    res = await run_cmd(cmd, timeout=15)
    return {
        "success": res["returncode"] == 0,
        "message": res["stdout"].strip() or res["stderr"].strip(),
    }


# ============================================================
# 6. Disk Management (表示専用: パーティション操作は Disk Manager で行う)
# 表示内容は Disk Manager の「パーティション操作」と同じ構成。
# ============================================================
_DISK_WIPE_PATH_RE = re.compile(r"^/dev/(sd[a-z]+|hd[a-z]+|vd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
_DISK_PART_DEV_RE = re.compile(r"^/dev/(sd[a-z]+\d*|hd[a-z]+\d*|vd[a-z]+\d*|nvme\d+n\d+p?\d*|mmcblk\d+p?\d*)$")
_DISK_MIB = 1024 * 1024


def _disk_fmt_bytes(n):
    try:
        n = int(n)
    except Exception:
        return "-"
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.2f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _disk_is_system_mountpoint(mp: str) -> bool:
    if not mp or mp.startswith("["):
        return False
    mp = os.path.normpath(mp.strip())
    if mp == "/" or mp == "/boot" or mp == "/boot/efi" or mp.startswith("/boot/"):
        return True
    for deny in ("/boot", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64",
                 "/proc", "/sys", "/dev", "/run", "/var", "/home", "/root",
                 "/opt", "/srv", "/tmp"):
        if mp == deny or mp.startswith(deny + "/"):
            return True
    return False


async def _disk_findmnt_source(mountpoint: str) -> str:
    r = await run_cmd(f"findmnt -n -o SOURCE {shlex.quote(mountpoint)} 2>/dev/null", timeout=5)
    if r["returncode"] != 0:
        return ""
    src = (r["stdout"] or "").strip().split("\n")[0].strip()
    if "[" in src:
        src = src.split("[")[0]
    return src if src.startswith("/dev/") else ""


async def _disk_system_disk() -> str:
    src = await _disk_findmnt_source("/")
    if not src.startswith("/dev/"):
        return ""
    r = await run_cmd(f"lsblk -n -o PKNAME {shlex.quote(src)} 2>/dev/null", timeout=5)
    parent = (r["stdout"] or "").strip().split("\n")[0].strip()
    if parent:
        return f"/dev/{parent}"
    return src


async def _disk_system_partitions() -> set:
    crit = set()
    for mp in ("/", "/boot", "/boot/efi"):
        src = await _disk_findmnt_source(mp)
        if src:
            crit.add(src)
    return crit


async def _disk_parted_parse_free(disk: str):
    table = ""
    bounds: dict[int, tuple[int, int]] = {}
    frees: list[dict] = []
    r = await run_cmd(f"parted -s {shlex.quote(disk)} unit B print free 2>/dev/null", timeout=30)
    out = (r["stdout"] or "") + (r["stderr"] or "")
    if r["returncode"] != 0:
        low = out.lower()
        if ("unknown" in low or "認識できません" in out
                or "unrecognised" in low or "unrecognized" in low):
            return "unknown", bounds, frees
        return table, bounds, frees
    for line in out.split("\n"):
        s = line.strip()
        low = s.lower()
        if "パーティションテーブル" in s or "partition table" in low:
            if "gpt" in low:
                table = "gpt"
            elif "msdos" in low or "mbr" in low:
                table = "msdos"
            else:
                table = s.split(":")[-1].strip()
            continue
        m_free = re.match(r"^(\d+)B\s+(\d+)B\s+(\d+)B\s+.*(?:空き|free)", s, re.I)
        if m_free and not re.match(r"^\d+\s", s):
            try:
                frees.append({"start_bytes": int(m_free.group(1)),
                              "end_bytes": int(m_free.group(2)),
                              "size_bytes": int(m_free.group(3))})
            except Exception:
                pass
            continue
        m_part = re.match(r"^(\d+)\s+(\d+)B\s+(\d+)B\s+(\d+)B", s)
        if m_part:
            try:
                bounds[int(m_part.group(1))] = (int(m_part.group(2)), int(m_part.group(3)))
            except Exception:
                pass
    return table, bounds, frees


async def _disk_part_number(disk: str, part: str):
    disk_base = os.path.basename(disk)
    part_base = os.path.basename(part)
    try:
        with open(f"/sys/block/{disk_base}/{part_base}/partition", "r") as f:
            return int(f.read().strip())
    except Exception:
        pass
    try:
        suffix = part_base[len(disk_base):] if part_base.startswith(disk_base) else part_base
        suffix = suffix.lstrip("p")
        if suffix.isdigit():
            return int(suffix)
    except Exception:
        pass
    return None


@app.get("/api/disks/info")
async def disks_info():
    """ディスク＋パーティション＋空き領域の一覧 (Disk Manager のパーティション操作と同構成・表示専用)。"""
    lsblk_res = await run_cmd(
        "lsblk -J -b -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,LABEL,UUID,PARTLABEL,PARTTYPE,PARTUUID,"
        "FSUSED,FSAVAIL,FSUSE%,MODEL,SERIAL,TRAN,PARTTYPE 2>/dev/null",
        timeout=10,
    )
    try:
        blk_data = json.loads(lsblk_res["stdout"] or "{}")
    except (json.JSONDecodeError, KeyError):
        return {"devices": []}

    sys_disk = await _disk_system_disk()
    sys_parts = await _disk_system_partitions()

    devices = []
    for dev in blk_data.get("blockdevices", []) or []:
        if dev.get("type") != "disk":
            continue
        name = dev.get("name", "")
        disk = f"/dev/{name}"
        if not _DISK_WIPE_PATH_RE.match(disk):
            continue
        try:
            size_bytes = int(dev.get("size", 0) or 0)
        except Exception:
            size_bytes = 0
        model = (dev.get("model") or "").strip()
        serial = (dev.get("serial") or "").strip()
        tran = (dev.get("tran") or "").strip()
        table, bounds, frees = await _disk_parted_parse_free(disk)
        partitions = []
        has_mount = bool(dev.get("mountpoint"))
        for child in dev.get("children") or []:
            if (child.get("type") or "") not in ("part", "raid", "lvm"):
                continue
            cname = child.get("name", "")
            cpath = f"/dev/{cname}"
            if not _DISK_PART_DEV_RE.match(cpath):
                continue
            try:
                csize = int(child.get("size", 0) or 0)
            except Exception:
                csize = 0
            cmount = child.get("mountpoint") or ""
            if cmount:
                has_mount = True
            try:
                used = int(child.get("fsused", 0) or 0)
            except Exception:
                used = 0
            try:
                avail = int(child.get("fsavail", 0) or 0)
            except Exception:
                avail = 0
            use_pct = (child.get("fsuse%") or "").strip()
            num = await _disk_part_number(disk, cpath)
            start_b, end_b = bounds.get(num, (0, 0)) if num else (0, 0)
            partitions.append({
                "name": cname, "path": cpath, "number": num,
                "start_bytes": start_b, "end_bytes": end_b,
                "size_bytes": csize, "size": _disk_fmt_bytes(csize),
                "fstype": (child.get("fstype") or "").strip(),
                "label": (child.get("label") or "").strip(),
                "uuid": (child.get("uuid") or "").strip(),
                "partlabel": (child.get("partlabel") or "").strip(),
                "parttype": (child.get("parttype") or "").strip(),
                "mountpoint": cmount,
                "system_part": (cpath in sys_parts) or _disk_is_system_mountpoint(cmount),
                "used_bytes": used, "used": _disk_fmt_bytes(used) if used else "",
                "avail_bytes": avail, "avail": _disk_fmt_bytes(avail) if avail else "",
                "use_percent": use_pct,
            })
        free_list = []
        for f in frees:
            try:
                fsize = int(f.get("size_bytes", 0) or 0)
            except Exception:
                continue
            if fsize < _DISK_MIB:
                continue
            free_list.append({**f, "size": _disk_fmt_bytes(fsize)})
        needs_init = (table in ("", "unknown")) and not partitions and not free_list
        label = f"/dev/{name} - {_disk_fmt_bytes(size_bytes)}"
        if model:
            label += f" ({model})"
        if serial:
            label += f" [{serial}]"
        if tran:
            label += f" ({tran})"
        devices.append({"path": disk, "name": name,
                        "size": _disk_fmt_bytes(size_bytes), "size_bytes": size_bytes,
                        "model": model, "serial": serial, "tran": tran, "label": label,
                        "table": table or "不明",
                        "needs_init": needs_init,
                        "partitions": partitions, "free_spaces": free_list,
                        "has_mount": has_mount, "is_system": (disk == sys_disk)})
    return {"devices": devices}


# ============================================================
# 7. antiX-UI Management & System Control
# ============================================================
# --- selfcode: 別ポートを公開せず antiX-UI と同一オリジンで右ペインに埋め込む ---
SELFCODE_PORT = int(os.environ.get("SELFCODE_PORT", "3339"))
# インストール先は selfcode 専用の workspace (antiX-UI の git ワークスペース外)
SELFCODE_DIR = Path(get_primary_user()[1]) / "workspace" / "selfcode" / "selfcode-main"
# 旧インストール先もインストール済みとして扱う (既存環境を壊さないため)
SELFCODE_LEGACY_DIR = Path("/opt/lxd-data/selfcode")
SELFCODE_UPSTREAM = f"http://127.0.0.1:{SELFCODE_PORT}"
SELFCODE_PREFIX = "/selfcode"
# インストールはターミナルから同梱スクリプトを実行する (進捗・エラーを確認できるようにするため)

# --- Disk Manager: 別ポートを公開せず antiX-UI と同一オリジンで右ペインに埋め込む ---
DISKMANAGER_PORT = int(os.environ.get("DISKMANAGER_PORT", "3361"))
DISKMANAGER_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "diskmanager" / "diskmanager-main"
)
DISKMANAGER_LEGACY_DIR = Path("/opt/diskmanager")
DISKMANAGER_UPSTREAM = f"http://127.0.0.1:{DISKMANAGER_PORT}"
DISKMANAGER_PREFIX = "/diskmanager"

# --- VM Manager: 別ポートを公開せず antiX-UI と同一オリジンで右ペインに埋め込む ---
VMMANAGER_PORT = int(os.environ.get("VMMANAGER_PORT", "8090"))
VMMANAGER_WEBSOCKIFY_PORT = int(os.environ.get("VMMANAGER_WEBSOCKIFY_PORT", "6080"))
VMMANAGER_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "vmmanager" / "vmmanager-main"
)
VMMANAGER_LEGACY_DIR = Path("/opt/vm-manage")
VMMANAGER_UPSTREAM = f"http://127.0.0.1:{VMMANAGER_PORT}"
VMMANAGER_PREFIX = "/vmmanager"

# --- Easy LXD: 別ポートを公開せず antiX-UI と同一オリジンで右ペインに埋め込む ---
EASYLXD_PORT = int(os.environ.get("EASYLXD_PORT", "3329"))
EASYLXD_DIR = Path(get_primary_user()[1]) / "workspace" / "easylxd" / "easylxd-main"
EASYLXD_LEGACY_DIR = Path("/opt/easy-lxd")
EASYLXD_UPSTREAM = f"http://127.0.0.1:{EASYLXD_PORT}"
EASYLXD_PREFIX = "/easylxd"


class _SelfcodeNoRedirect(urllib.request.HTTPRedirectHandler):
    """アップストリームのリダイレクトはそのままクライアントへ渡す。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SELFCODE_OPENER = urllib.request.build_opener(_SelfcodeNoRedirect)


# selfcode の URL リテラルとして現れるトップレベル.path のみを書き換える。
# `"/"` や `dirPath + "/"`, `"/action"` (URL の末尾に連結する断片) は
# ファイルパス区切り・URL 断片なので書き換えてはいけない。
_SELFCODE_URL_RE = re.compile(
    r'(["\'`])/((?:api/|css/|js/|xterm|monaco|sw\.js|terminal\?)[^"\'`]*)'
)


def _response_header(headers: dict, name: str, default: str = "") -> str:
    """HTTP ヘッダ名の大文字小文字を区別せず取得する。"""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return default


def _hide_app_update_button(text: str, css: str) -> str:
    """アプリ自身の更新ボタンを隠す (antiX-UI 側のアップデートに統一するため)。

    要素そのものを削除すると JS の getElementById が壊れることがあるため CSS で隠す。
    """
    if "</head>" not in text or "data-antixui-hide-update" in text:
        return text
    style = f'<style data-antixui-hide-update>{css}</style>'
    return text.replace("</head>", style + "</head>", 1)


def _rewrite_selfcode_body(content_type: str, raw: bytes) -> bytes:
    """selfcode の URL を /selfcode/ 配下に書き換えて同一オリジンで動かす。

    JSON 応答のファイルパスなどを壊さないよう、HTML/JS/CSS のみを対象にする。
    """
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(text, "#btn-update { display:none !important; }")
    # Service Worker はスクリプトのある /selfcode/ 配下で登録する必要がある
    text = text.replace(
        '.register("/sw.js", { scope: "/" })',
        f'.register("{SELFCODE_PREFIX}/sw.js", '
        f'{{ scope: "{SELFCODE_PREFIX}/" }})',
    )
    text = _SELFCODE_URL_RE.sub(
        lambda m: f'{m.group(1)}{SELFCODE_PREFIX}/{m.group(2)}', text
    )
    return text.encode("utf-8") if text != original else raw


# Disk Manager は '/api/...' の他に '/app.js' などの絶対パスを使う。
# ファイルパスを表す文字列 ('/dev/', '/mnt/' など) は書き換えない。
_DISKMANAGER_URL_RE = re.compile(
    r'(["\'`])/((?:api/|app\.css|app\.js|pane\.css|pane\.js|favicon\.svg)[^"\'`]*)'
)


def _rewrite_diskmanager_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, '[data-page="update"] { display:none !important; }'
        )
    text = text.replace(
        "frame.src = '/' + page + '.html'",
        f"frame.src = '{DISKMANAGER_PREFIX}/' + page + '.html'",
    )
    text = text.replace(
        "location.replace('/#' + name)",
        f"location.replace('{DISKMANAGER_PREFIX}/#' + name)",
    )
    text = text.replace(
        "location.href='/'", f"location.href='{DISKMANAGER_PREFIX}/'"
    )
    text = _DISKMANAGER_URL_RE.sub(
        lambda m: f"{m.group(1)}{DISKMANAGER_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


# selfEx は '/api/...' を fetch する。ファイルパス ('/mnt/...' など) は書き換えない。
_SELFEX_URL_RE = re.compile(r'(["\'`])/(api(?:/[^"\'`]*)?)')


def _rewrite_selfex_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(text, "#btn-update { display:none !important; }")
    # ターミナルの WebSocket URL は location.host を使って組み立てられる
    text = text.replace(
        "location.host}/ws/terminal?", f"location.host}}{SELFEX_PREFIX}/ws/terminal?"
    )
    text = text.replace('"/favicon.svg"', f'"{SELFEX_PREFIX}/favicon.svg"')
    text = _SELFEX_URL_RE.sub(
        lambda m: f"{m.group(1)}{SELFEX_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


# VM Manager は Flask の url_for で /static/... を生成するほか、
# /api/, /vm/, /tools/, /novnc/ の絶対パスを使う。ファイルパスは書き換えない。
_VMMANAGER_URL_RE = re.compile(
    r'(["\'`])/(api/|static/|vm/|tools/|novnc/)[^"\'`]*'
)
_VMMANAGER_WS_URL_RE = re.compile(
    r'(wss?://[^"\'`/]+)/(websockify)'
)


def _rewrite_vmmanager_body(content_type: str, raw: bytes, host: str | None = None) -> bytes:
    if not any(
        t in content_type
        for t in ("text/html", "javascript", "text/css", "application/json")
    ):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, "#btn-server-update { display:none !important; }"
        )
    # WebSocket URL は location.host を使って組み立てられるため個別に対応する
    text = text.replace(
        "location.host}/ws/ssh/", f"location.host}}{VMMANAGER_PREFIX}/ws/ssh/"
    )
    # JSON 応答の ws_url はアップストリームの request.host (127.0.0.1:8090) が入る。
    # ブラウザが接続すべきは antiX-UI のオリジンなので、受け取った Host で差し替える。
    # ここでパスも付与しておかないと、下の共通置換で /vmmanager/ が二重に付く。
    if "application/json" in content_type and host:
        text = re.sub(
            r'("ws_url"\s*:\s*")wss?://[^"\/]+/websockify',
            lambda m: f'{m.group(1)}wss://{host}{VMMANAGER_PREFIX}/websockify',
            text,
        )
    text = _VMMANAGER_WS_URL_RE.sub(
        lambda m: f"{m.group(1)}{VMMANAGER_PREFIX}/{m.group(2)}", text
    )
    # JSON 以外は絶対パスを書き換える (ファイルパスは対象にしない)
    if "application/json" not in content_type:
        text = _VMMANAGER_URL_RE.sub(
            lambda m: f"{m.group(1)}{VMMANAGER_PREFIX}/{m.group(2)}{m.group(0).split('/', 2)[2]}",
            text,
        )
    return text.encode("utf-8") if text != original else raw


_EASYLXD_URL_RE = re.compile(r'(["\'`])/(api/[^"\'`]*|favicon\.svg)')


def _rewrite_easylxd_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, "#serverUpdateBtn { display:none !important; }"
        )
    text = text.replace(
        "location.host}/ws/terminal?", f"location.host}}{EASYLXD_PREFIX}/ws/terminal?"
    )
    text = _EASYLXD_URL_RE.sub(
        lambda m: f"{m.group(1)}{EASYLXD_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


@app.get("/api/selfcode/status")
async def selfcode_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc_enabled = await svc_is_enabled("selfcode")
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (SELFCODE_DIR, SELFCODE_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        active = await svc_is_active("selfcode")
    return {
        "installed": installed,
        "active": active,
        "url": f"{SELFCODE_PREFIX}/" if installed else None,
    }


@app.get(SELFCODE_PREFIX)
async def selfcode_root_redirect():
    return RedirectResponse(url=f"{SELFCODE_PREFIX}/")


@app.api_route(
    SELFCODE_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def selfcode_proxy(request: Request, asset_path: str):
    """selfcode の HTTP を antiX-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{SELFCODE_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
        status, raw, resp_headers = resp.status, resp.read(), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        status, raw, resp_headers = exc.code, exc.read(), dict(exc.headers.items())
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"selfcode に接続できません: {exc}")

    content_type = _response_header(resp_headers, "Content-Type")
    raw = _rewrite_selfcode_body(content_type, raw)
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    location = _response_header(resp_headers, "Location")
    if location:
        out_headers["Location"] = (
            SELFCODE_PREFIX + location if location.startswith("/") else location
        )
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw,
        status_code=status,
        headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(SELFCODE_PREFIX + "/{ws_path:path}")
async def selfcode_websocket(websocket: WebSocket, ws_path: str):
    """selfcode の WebSocket (terminal など) を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{SELFCODE_PORT}/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("selfcode WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass



@app.get("/api/easylxd/status")
async def easylxd_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc_enabled = await svc_is_enabled("easy-lxd")
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (EASYLXD_DIR, EASYLXD_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        active = await svc_is_active("easy-lxd")
    return {
        "installed": installed,
        "active": active,
        "url": f"{EASYLXD_PREFIX}/" if installed else None,
    }


@app.get(EASYLXD_PREFIX)
async def easylxd_root_redirect():
    return RedirectResponse(url=f"{EASYLXD_PREFIX}/")


@app.api_route(
    EASYLXD_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def easylxd_proxy(request: Request, asset_path: str):
    """Easy LXD を antiX-UI と同一オリジン・同一ポートで中継する。

    /api/.../stream は SSE なのでストリーミングのまま転送する。
    """
    target = f"{EASYLXD_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    # インスタンス作成の SSE は apt 更新や Tailscale 設定で数分かかるため、
    # 既定の 30 秒で切れないよう長めのタイムアウトを使う。
    upstream_timeout = 1800 if asset_path.startswith("api/") and asset_path.endswith("/stream") else 30
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=upstream_timeout)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_easylxd_body(content_type, raw)
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw, status_code=exc.code, headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Easy LXD に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-cache"

    if content_type.startswith("text/event-stream"):

        def _stream():
            try:
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    yield chunk
            finally:
                resp.close()

        return StreamingResponse(
            _stream(), status_code=resp.status, headers=out_headers,
            media_type=content_type or "text/event-stream",
        )

    raw = resp.read()
    resp.close()
    raw = _rewrite_easylxd_body(content_type, raw)
    return Response(
        content=raw, status_code=resp.status, headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(EASYLXD_PREFIX + "/ws/{ws_path:path}")
async def easylxd_websocket(websocket: WebSocket, ws_path: str):
    """Easy LXD のターミナル WebSocket を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{EASYLXD_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("Easy LXD WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.get("/api/vmmanager/status")
async def vmmanager_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc_enabled = await svc_is_enabled("vm-manage")
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (VMMANAGER_DIR, VMMANAGER_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        active = await svc_is_active("vm-manage")
    return {
        "installed": installed,
        "active": active,
        "url": f"{VMMANAGER_PREFIX}/" if installed else None,
    }


@app.get(VMMANAGER_PREFIX)
async def vmmanager_root_redirect():
    return RedirectResponse(url=f"{VMMANAGER_PREFIX}/")


@app.api_route(
    VMMANAGER_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def vmmanager_proxy(request: Request, asset_path: str):
    """VM Manager を antiX-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{VMMANAGER_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
        status, raw, resp_headers = (
            resp.status, resp.read(), dict(resp.headers.items())
        )
        resp.close()
    except urllib.error.HTTPError as exc:
        status, raw, resp_headers = (
            exc.code, exc.read(), dict(exc.headers.items())
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"VM Manager に接続できません: {exc}")

    content_type = _response_header(resp_headers, "Content-Type")
    raw = _rewrite_vmmanager_body(content_type, raw, request.headers.get("host"))
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw, status_code=status, headers=out_headers,
        media_type=content_type or None,
    )


async def _vmmanager_ws_relay(websocket: WebSocket, uri: str, subprotocol: str | None = None):
    await websocket.accept(subprotocol=subprotocol)
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("VM Manager WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.websocket(VMMANAGER_PREFIX + "/ws/{ws_path:path}")
async def vmmanager_ws(websocket: WebSocket, ws_path: str):
    """SSH ターミナルなどの WebSocket を中継する。"""
    uri = f"ws://127.0.0.1:{VMMANAGER_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    await _vmmanager_ws_relay(websocket, uri)


@app.websocket(VMMANAGER_PREFIX + "/websockify")
async def vmmanager_websockify(websocket: WebSocket):
    """noVNC の websockify (127.0.0.1:6080) を同一オリジンで中継する。"""
    uri = f"ws://127.0.0.1:{VMMANAGER_WEBSOCKIFY_PORT}/"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    # noVNC は binary サブプロトコルを要求する。ブラウザは要求した
    # サブプロトコルが応答されないとハンドシェイクを失敗させるため、
    # 中継側でも同じ値を返す (websockify の CompatibleWebSocket と同等)。
    offered = [
        p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",")
    ]
    subprotocol = "binary" if "binary" in offered else None
    await _vmmanager_ws_relay(websocket, uri, subprotocol)


@app.get("/api/diskmanager/status")
async def diskmanager_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc_enabled = await svc_is_enabled("diskmanager")
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (DISKMANAGER_DIR, DISKMANAGER_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        active = await svc_is_active("diskmanager")
    return {
        "installed": installed,
        "active": active,
        "url": f"{DISKMANAGER_PREFIX}/" if installed else None,
    }


@app.get(DISKMANAGER_PREFIX)
async def diskmanager_root_redirect():
    return RedirectResponse(url=f"{DISKMANAGER_PREFIX}/")


@app.api_route(
    DISKMANAGER_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def diskmanager_proxy(request: Request, asset_path: str):
    """Disk Manager を antiX-UI と同一オリジン・同一ポートで中継する。

    /api/log-stream は SSE なのでストリーミングのまま転送する。
    """
    target = f"{DISKMANAGER_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_diskmanager_body(content_type, raw)
        excluded = {
            "content-length", "transfer-encoding", "connection",
            "content-encoding", "etag", "content-type", "location",
        }
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw,
            status_code=exc.code,
            headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Disk Manager に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-cache"

    if content_type.startswith("text/event-stream"):

        def _stream():
            try:
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    yield chunk
            finally:
                resp.close()

        return StreamingResponse(
            _stream(), status_code=resp.status, headers=out_headers,
            media_type=content_type or "text/event-stream",
        )

    raw = resp.read()
    resp.close()
    raw = _rewrite_diskmanager_body(content_type, raw)
    return Response(
        content=raw,
        status_code=resp.status,
        headers=out_headers,
        media_type=content_type or None,
    )


# ============================================================
# 7.5 Backup / Restore (Clonezilla Live ISO loopback boot)
# ============================================================
CLONE_ISO_DIR = "/iso"
CLONE_ISO_GLOB = "clonezilla-live-*.iso"
GRUB_DEFAULT_FILE = "/etc/default/grub"
BACKUP_ENTRY_BEGIN = "# BEGIN antixui-backup-auto"
BACKUP_ENTRY_END = "# END antixui-backup-auto"
BACKUP_LABEL = "Clonezilla Auto Backup (antixui)"
RESTORE_LABEL = "Clonezilla Auto Restore (antixui)"
# バックアップイメージのフォルダ名は antix-YYYY-MM-DD 形式 (生成用プレフィックス)
IMAGE_PREFIX = "antix"
# 旧 ubuntu-UI 時代のイメージ名。生成には使わないが、復元一覧・復元対象には残す
LEGACY_IMAGE_PREFIX = "ubuntu"
IMAGE_PREFIXES = (IMAGE_PREFIX, LEGACY_IMAGE_PREFIX)


def _validate_block_device(device: str) -> str:
    """Validate a device path like /dev/sda1. Returns the path or raises."""
    if not re.fullmatch(r"/dev/[A-Za-z0-9._-]+", device or ""):
        raise HTTPException(status_code=400, detail="invalid device")
    return device


def _parse_lsblk_partitions(stdout: str) -> list[dict]:
    """Parse `lsblk -P` output into partition dicts.

    Applies the same filter as the clonezilla helpers (TYPE="part",
    excluding swap) so that menu indexes match between antiX-UI and
    clonezilla-backup / clonezilla-restore.
    """
    parts = []
    for line in stdout.splitlines():
        if 'TYPE="part"' not in line or 'FSTYPE="swap"' in line:
            continue
        fields = dict(re.findall(r'([A-Z]+)="((?:[^"\\]|\\.)*)"', line))
        parts.append({
            "device": f"/dev/{fields.get('NAME', '')}",
            "size": fields.get("SIZE", ""),
            "fstype": fields.get("FSTYPE") or None,
            "mountpoint": fields.get("MOUNTPOINT") or None,
        })
    return parts


async def _list_clonezilla_partitions() -> list[dict]:
    r = await run_cmd("lsblk -P -o NAME,SIZE,FSTYPE,MOUNTPOINT,TYPE", timeout=15)
    if r["returncode"] != 0:
        raise HTTPException(status_code=500, detail=r["stderr"] or "lsblk failed")
    return _parse_lsblk_partitions(r["stdout"])


async def _find_clonezilla_iso() -> str | None:
    """Return the newest clonezilla-live-*.iso under /iso, or None."""
    matches = sorted(Path(CLONE_ISO_DIR).glob(CLONE_ISO_GLOB))
    return str(matches[-1]) if matches else None


def _plain_block_dev(src: str) -> str:
    """Strip the btrfs subvolume suffix findmnt appends to SOURCE.

    e.g. "/dev/vda3[/@]" -> "/dev/vda3". ocs-sr only accepts plain block
    device names and skips inputs like "vda3[/@]" as non-existent devices.
    """
    return re.sub(r"\[[^]]*\]$", "", (src or "").strip())


async def _system_target_parts() -> list[str]:
    """Partitions to save/restore: EFI, /boot (if separate), root — in that order.

    Mirrors the TARGET_PARTS list of the legacy cloneauto install script.
    """
    parts: list[str] = []
    r = await run_cmd("findmnt -n -o SOURCE,FSTYPE /boot/efi", timeout=5)
    if r["returncode"] == 0:
        fields = r["stdout"].split()
        if len(fields) == 2 and fields[1] == "vfat":
            parts.append(_plain_block_dev(fields[0]))
    b = await run_cmd("findmnt -n -o SOURCE /boot", timeout=5)
    if b["returncode"] == 0 and b["stdout"].strip():
        boot = _plain_block_dev(b["stdout"].strip())
        r = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
        if boot != _plain_block_dev(r["stdout"].strip()):
            parts.append(boot)
    r = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
    if r["returncode"] == 0 and r["stdout"].strip():
        dev = _plain_block_dev(r["stdout"].strip())
        if dev not in parts:
            parts.append(dev)
    return parts


def _build_auto_entry(label: str, iso_path: str, part_uuid: str,
                      prerun_dev: str, ocs_run: str) -> str:
    """Generate an unattended Clonezilla ISO-loopback menuentry block.

    ocs_prerun mounts the image repository partition at /home/partimag and
    ocs_live_run runs ocs-sr in batch mode with all arguments fixed, so no
    interactive prompt appears. ocs_final_action=reboot (-p reboot) returns
    the machine to the normal boot entry after processing.

    toram is REQUIRED when the ISO lives on the image repository partition:
    live-boot keeps that partition mounted read-only at /run/live/findiso,
    so a plain `mount <dev> /home/partimag` would share the read-only
    superblock and every ocs-sr write fails (the run then stops at the
    "Cloning finished. You can now choose to:" menu with no image created).
    toram copies the live system into RAM and unmounts /run/live/findiso,
    freeing the partition for a normal read-write mount.
    """
    params = (
        "boot=live union=overlay username=user config components quiet noswap noeject "
        "nofastboot ip=frommedia locales=en_US.UTF-8 keyboard-layouts=NONE toram "
        'ocs_lang=en_US.UTF-8 ocs_live_batch="yes" ocs_final_action=reboot '
        f'ocs_prerun="mount {prerun_dev} /home/partimag" '
        f'ocs_live_run="{ocs_run}"'
    )
    return (
        f'\nmenuentry "{label}" {{\n'
        "    insmod part_gpt\n"
        "    insmod lvm\n"
        "    insmod ext2\n"
        "    insmod loopback\n"
        "    insmod iso9660\n"
        f"    search --no-floppy --fs-uuid --set=isodev {part_uuid}\n"
        f'    set isofile="{iso_path}"\n'
        "    loopback loop ($isodev)$isofile\n"
        f"    linux  (loop)/live/vmlinuz {params} findiso=$isofile\n"
        "    initrd (loop)/live/initrd.img\n"
        "}\n"
    )


async def _write_auto_entry_block(block: str) -> tuple[bool, str]:
    """Replace the antixui-backup-auto block in 40_custom with `block` (backup first)."""
    bak = await _backup_grub_custom()
    if not bak:
        return False, "バックアップの作成に失敗しました"

    content = await _read_text(GRUB_CUSTOM_FILE)
    if content is None:
        return False, f"{GRUB_CUSTOM_FILE} を読み取れませんでした"

    pattern = re.compile(
        re.escape(BACKUP_ENTRY_BEGIN) + r".*?" + re.escape(BACKUP_ENTRY_END) + r"\n?",
        re.S,
    )
    if pattern.search(content):
        content = pattern.sub("", content)
    content = (
        content.rstrip("\n")
        + f"\n\n{BACKUP_ENTRY_BEGIN}\n"
        + block.strip("\n")
        + f"\n{BACKUP_ENTRY_END}\n"
    )

    ok, err = await _write_root_file(GRUB_CUSTOM_FILE, content)
    if not ok:
        return False, f"{GRUB_CUSTOM_FILE}への書き込みに失敗しました: {err}"
    return True, ""


async def _ensure_grub_saved() -> str:
    """Ensure GRUB_DEFAULT=saved so grub-reboot works. Returns a note or ''."""
    g = await _read_text(GRUB_DEFAULT_FILE)
    if g is None:
        raise HTTPException(status_code=500, detail="/etc/default/grub を読み取れませんでした")
    m = re.search(r"^GRUB_DEFAULT=(.*)$", g, re.M)
    if m and m.group(1).strip().strip("\"'") == "saved":
        return ""
    if m:
        cmd = _sudo(f"sed -i 's/^GRUB_DEFAULT=.*/GRUB_DEFAULT=saved/' {GRUB_DEFAULT_FILE}")
    else:
        cmd = _sudo(f"sh -c 'echo GRUB_DEFAULT=saved >> {shlex.quote(GRUB_DEFAULT_FILE)}'")
    res = await run_cmd(cmd, timeout=15)
    if res["returncode"] != 0:
        raise HTTPException(
            status_code=500,
            detail=f"GRUB_DEFAULT=saved への変更に失敗しました: {res['stderr'].strip()}",
        )
    return ("注: GRUB_DEFAULT=saved に変更しました（次回起動から1回限りのブート選択が有効になります）")


async def _list_clonezilla_images(device: str) -> list[str]:
    """List Clonezilla image directories on the given partition.

    Mirrors the image listing of clonezilla-restore (glob `antix-*` and the
    legacy `ubuntu-*`, directories only) so indexes match.
    Temporarily mounts the partition read-only when it is not mounted.
    """
    check = await run_cmd(f"test -b {device}", timeout=5)
    if check["returncode"] != 0:
        raise HTTPException(status_code=400, detail=f"{device} is not a block device")

    # 生成用 (antix-*) に加え、旧形式 (ubuntu-*) も復元できるよう一覧に含める
    names = " -o ".join(f"-name '{p}-*'" for p in IMAGE_PREFIXES)

    mnt_r = await run_cmd(f"findmnt -n -o TARGET --source {device} | head -1", timeout=5)
    src_mnt = mnt_r["stdout"].strip()
    tmp_dir = None
    if not src_mnt:
        mk = await run_cmd("mktemp -d", timeout=5)
        tmp_dir = mk["stdout"].strip()
        m = await run_cmd(f"{_sudo('mount')} -o ro {device} {tmp_dir}", timeout=30)
        if m["returncode"] != 0:
            await run_cmd(f"rmdir {tmp_dir}", timeout=5)
            raise HTTPException(
                status_code=500,
                detail=f"{device} をマウントできませんでした: {m['stderr'].strip()}",
            )
        src_mnt = tmp_dir
    try:
        ls = await run_cmd(
            f"find {src_mnt} -maxdepth 1 -type d \\( {names} \\) -printf '%f\\n' | LC_ALL=C sort",
            timeout=15,
        )
        return [line.strip() for line in ls["stdout"].splitlines() if line.strip()]
    finally:
        if tmp_dir:
            await run_cmd(f"{_sudo('umount')} {tmp_dir}; rmdir {tmp_dir}", timeout=15)


_SF_CLONEZILLA_BASE = "https://sourceforge.net/projects/clonezilla/files/clonezilla_live_stable"


async def _fetch_sf_listing(url: str) -> dict:
    """Fetch a SourceForge file listing page and extract the embedded net.sf.files JSON."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "antixui"})
        resp = await asyncio.to_thread(
            lambda: urllib.request.urlopen(req, timeout=15, context=_SSL_UNVERIFIED)
        )
        html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SourceForgeへの接続に失敗しました: {e}")
    m = re.search(r"net\.sf\.files\s*=\s*(\{.*?\});", html, re.S)
    if not m:
        raise HTTPException(status_code=502, detail="SourceForgeのページ解析に失敗しました")
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="SourceForgeのデータ解析に失敗しました")


@app.get("/api/backup/clonezilla-versions")
async def clonezilla_versions():
    """List available Clonezilla stable versions from SourceForge."""
    data = await _fetch_sf_listing(_SF_CLONEZILLA_BASE)
    versions = []
    for name, info in data.items():
        if info.get("type") == "d" and re.match(r"^\d+\.\d+", name):
            versions.append({"name": name})
    def _ver_key(v):
        parts = re.split(r"[.\-]", v["name"])
        return [int(p) for p in parts if p.isdigit()]
    versions.sort(key=_ver_key, reverse=True)
    return {"versions": versions}


@app.get("/api/backup/clonezilla-files")
async def clonezilla_files(version: str):
    """List ISO files for a given Clonezilla version."""
    if not re.match(r"^[\d.]+-\d+$", version):
        raise HTTPException(status_code=400, detail="不正なバージョン指定です")
    url = f"{_SF_CLONEZILLA_BASE}/{version}/"
    data = await _fetch_sf_listing(url)
    files = []
    for name, info in data.items():
        if info.get("type") == "f" and name.lower().endswith(".iso"):
            dl_url = f"{_SF_CLONEZILLA_BASE}/{version}/{name}/download"
            files.append({"name": name, "download_url": dl_url})
    files.sort(key=lambda f: f["name"])
    return {"files": files}


@app.post("/api/backup/clonezilla-download")
async def clonezilla_download(req: Request):
    """Start downloading a Clonezilla ISO from SourceForge into /iso."""
    global _iso_dl_proc
    data = await _get_json(req)
    url = (data.get("url") or "").strip()
    filename = (data.get("filename") or "").strip()
    if not url or not filename:
        return {"success": False, "message": "URLとファイル名を指定してください"}
    if not re.match(r"^https?://sourceforge\.net/", url):
        return {"success": False, "message": "SourceForgeのURLを指定してください"}
    if not filename.lower().endswith(".iso"):
        return {"success": False, "message": "ISOファイルを指定してください"}
    if any(ch in filename for ch in ('"', "'", "`", "\\", "$", ";", "&", "|", "<", ">")):
        return {"success": False, "message": "ファイル名に使用できない文字が含まれています"}

    w = await run_cmd("which wget")
    if w["returncode"] != 0:
        return {"success": False, "message": "wget が見つかりません"}

    mnt = await run_cmd("findmnt -n --target /iso", timeout=5)
    if mnt["returncode"] != 0:
        return {"success": False, "message": "/iso に保存用パーティションがマウントされていません"}

    dest = f"/iso/{filename}"
    if os.path.exists(dest):
        return {"success": False, "message": f"同名のファイルが既に存在します: {filename}"}

    total = await asyncio.to_thread(_probe_content_length, url)

    async with _iso_dl_lock:
        if _iso_dl_state["running"]:
            return {"success": False, "message": "ダウンロードが既に実行中です"}
        proc = await asyncio.create_subprocess_shell(
            _sudo(f"wget -q --tries=3 --timeout=60 -O {shlex.quote(dest)} {shlex.quote(url)}"),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        _iso_dl_proc = proc
        _reset_iso_dl_state(running=True, filename=filename, path=dest, total=total)
        asyncio.create_task(_iso_download_worker(proc, dest))
    return {"success": True, "filename": filename}


@app.get("/api/backup/status")
async def backup_status():
    """Check Clonezilla ISO presence, /iso mount status and GRUB one-shot boot readiness."""
    iso_path = await _find_clonezilla_iso()

    mnt = await run_cmd("findmnt -n -o SOURCE,FSTYPE,SIZE --target /iso", timeout=5)
    fields = mnt["stdout"].split()

    g = await _read_text(GRUB_DEFAULT_FILE) or ""
    gm = re.search(r"^GRUB_DEFAULT=(.*)$", g, re.M)
    grub_saved = bool(gm) and gm.group(1).strip().strip("\"'") == "saved"

    sb = await run_cmd("mokutil --sb-state 2>/dev/null", timeout=5)
    secure_boot = "secureboot enabled" in sb["stdout"].strip().lower()

    return {
        "iso_found": bool(iso_path),
        "iso_path": iso_path,
        "iso_mounted": mnt["returncode"] == 0,
        "iso_source": fields[0] if len(fields) > 0 else None,
        "iso_fstype": fields[1] if len(fields) > 1 else None,
        "iso_size": fields[2] if len(fields) > 2 else None,
        "grub_saved": grub_saved,
        "secure_boot": secure_boot,
    }


@app.get("/api/backup/partitions")
async def backup_partitions():
    """List partitions selectable as backup destination / restore source."""
    partitions = await _list_clonezilla_partitions()
    return {"partitions": partitions}


@app.post("/api/backup/images")
async def backup_images(req: Request):
    """List Clonezilla backup images stored on the given partition."""
    data = await _get_json(req)
    device = _validate_block_device(data.get("device", "").strip())
    images = await _list_clonezilla_images(device)
    return {"images": images, "prefix": IMAGE_PREFIX}


@app.post("/api/backup/run")
async def backup_run(req: Request):
    """Prepare a one-shot unattended Clonezilla run via ISO loopback boot.

    Writes an auto entry into 40_custom (loopback-booting the Clonezilla Live
    ISO with fixed ocs-sr arguments), ensures GRUB_DEFAULT=saved, runs
    update-grub and arms grub-reboot so the next boot performs the backup or
    restore automatically. The caller reboots afterwards.
    """
    data = await _get_json(req)
    mode = data.get("mode", "").strip()
    device = _validate_block_device(data.get("device", "").strip())
    image = (data.get("image") or "").strip()

    iso_path = await _find_clonezilla_iso()
    if not iso_path:
        raise HTTPException(
            status_code=400,
            detail=f"{CLONE_ISO_DIR} に {CLONE_ISO_GLOB} が見つかりません",
        )

    mnt = await run_cmd("findmnt -n -o SOURCE --target /iso", timeout=5)
    iso_src = mnt["stdout"].strip()
    if not iso_src:
        raise HTTPException(status_code=500, detail="/iso がマウントされていません")
    u = await run_cmd(f"blkid -s UUID -o value {shlex.quote(iso_src)}", timeout=10)
    part_uuid = u["stdout"].strip()
    if not part_uuid:
        raise HTTPException(
            status_code=500,
            detail=f"/iso パーティション ({iso_src}) のUUIDを取得できませんでした",
        )

    prefix = IMAGE_PREFIX
    targets = await _system_target_parts()
    if not targets:
        raise HTTPException(
            status_code=500, detail="バックアップ対象パーティション (/ 等) を検出できませんでした"
        )
    target_str = " ".join(targets)

    if mode == "backup":
        label = BACKUP_LABEL
        images = await _list_clonezilla_images(device)
        img_name = f"{prefix}-{datetime.now().strftime('%Y-%m-%d')}"
        if img_name in images:
            img_name = f"{prefix}-{datetime.now().strftime('%Y-%m-%d-%H%M%S')}"
        ocs_run = (
            f"ocs-sr -q2 -j2 -z1p -sc -p reboot -batch saveparts {img_name} {target_str}"
        )
        summary = f"保存先: {device} / イメージ: {img_name}"
    elif mode == "restore":
        label = RESTORE_LABEL
        if not image:
            raise HTTPException(status_code=400, detail="image is required")
        image_prefixes = "|".join(re.escape(p) for p in IMAGE_PREFIXES)
        if not re.fullmatch(rf"(?:{image_prefixes})-[A-Za-z0-9._-]+", image):
            raise HTTPException(status_code=400, detail="invalid image name")
        images = await _list_clonezilla_images(device)
        if image not in images:
            raise HTTPException(
                status_code=404,
                detail=f"イメージ {image} が {device} 上に見つかりません",
            )
        ocs_run = (
            f"ocs-sr -g auto -k -scr -p reboot -batch restoreparts {image} {target_str}"
        )
        summary = f"復元元: {device} / イメージ: {image}"
    else:
        raise HTTPException(status_code=400, detail="mode must be 'backup' or 'restore'")

    # GRUB sees the ISO relative to the filesystem found by `search --fs-uuid`,
    # so the mount-point prefix (/iso) must be stripped, e.g. "/foo.iso" not
    # "/iso/foo.iso".
    mnt_t = await run_cmd(
        f"findmnt -n -o TARGET --source {shlex.quote(iso_src)}", timeout=5
    )
    iso_mnt = mnt_t["stdout"].strip() or "/"
    try:
        grub_iso = "/" + str(Path(iso_path).resolve().relative_to(Path(iso_mnt).resolve()))
    except ValueError:
        raise HTTPException(
            status_code=500,
            detail=f"{iso_path} はマウントポイント {iso_mnt} 配下にありません",
        )

    block = _build_auto_entry(label, grub_iso, part_uuid, device, ocs_run)

    ok, err = await _write_auto_entry_block(block)
    if not ok:
        raise HTTPException(status_code=500, detail=err)

    saved_note = await _ensure_grub_saved()

    upd = await run_cmd(_sudo("update-grub"), timeout=180)
    if upd["returncode"] != 0:
        raise HTTPException(
            status_code=500,
            detail=f"update-grub に失敗しました: {upd['stderr'].strip()[:300]}",
        )

    gr = await run_cmd(_sudo(f"grub-reboot {shlex.quote(label)}"), timeout=15)
    if gr["returncode"] != 0:
        raise HTTPException(
            status_code=500,
            detail=f"grub-reboot に失敗しました: {gr['stderr'].strip()}",
        )

    message = (
        f"{summary}\n"
        f"準備完了。再起動すると「{label}」で起動し、Clonezilla Live が自動処理します\n"
        f"対象: {target_str}"
    )
    if saved_note:
        message += f"\n{saved_note}"
    return {"success": True, "message": message, "label": label}


# ---------------------------------------------------------------------------
# Timeshift
# ---------------------------------------------------------------------------

@app.get("/api/timeshift/status")
async def timeshift_status():
    """Check Timeshift install state, its mode (rsync/btrfs) and btrfs usability."""
    r = await run_cmd("which timeshift 2>/dev/null", timeout=5)
    installed = r["returncode"] == 0

    btrfs_available = False
    fs_r = await run_cmd("findmnt -n -o FSTYPE /", timeout=5)
    btrfs_available = fs_r["stdout"].strip().lower() == "btrfs"

    mode = None
    if installed:
        mr = await run_cmd("timeshift --list 2>&1 | head -20", timeout=15)
        txt = mr["stdout"].lower()
        if "btrfs" in txt:
            mode = "btrfs"
        elif "rsync" in txt:
            mode = "rsync"

    configured_mode = None
    try:
        with open("/etc/timeshift/timeshift.json", encoding="utf-8") as f:
            cfg = json.load(f)
        configured_mode = "btrfs" if cfg.get("btrfs_mode") == "true" else "rsync"
    except (OSError, json.JSONDecodeError):
        pass

    return {
        "installed": installed,
        "mode": mode,
        "configured_mode": configured_mode,
        "btrfs_available": btrfs_available,
    }


@app.post("/api/timeshift/mode")
async def timeshift_set_mode(req: Request):
    """Persist the snapshot mode (rsync/btrfs) in /etc/timeshift/timeshift.json."""
    data = await _get_json(req)
    mode = (data.get("mode") or "").strip()
    if mode not in ("rsync", "btrfs"):
        return {"success": False, "message": "不正な形式が指定されました"}

    if mode == "btrfs":
        fs_r = await run_cmd("findmnt -n -o FSTYPE /", timeout=5)
        if fs_r["stdout"].strip().lower() != "btrfs":
            return {"success": False, "message": "ルートファイルシステムが btrfs ではないため btrfs モードは選択できません"}

    cfg_path = "/etc/timeshift/timeshift.json"
    cfg: dict = {}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass

    cfg["btrfs_mode"] = "true" if mode == "btrfs" else "false"
    cfg.setdefault("do_first_run", "false")
    cfg.setdefault("exclude", [])
    cfg.setdefault("exclude-apps", [])
    for k in ("schedule_monthly", "schedule_weekly", "schedule_daily", "schedule_hourly", "schedule_boot"):
        cfg.setdefault(k, "false")
    for k in ("count_monthly", "count_weekly", "count_daily", "count_hourly", "count_boot"):
        cfg.setdefault(k, "2" if k == "count_monthly" else "5")

    if not _write_file_root_safe(cfg_path, json.dumps(cfg, indent=2)):
        return {"success": False, "message": "設定ファイルの書き出しに失敗しました（権限を確認してください）"}
    return {"success": True, "mode": mode}


@app.post("/api/timeshift/install")
async def timeshift_install():
    """Install Timeshift via apt."""
    r = await run_cmd(_sudo("apt install -y timeshift"), timeout=120)
    return {
        "success": r["returncode"] == 0,
        "stdout": r["stdout"],
        "stderr": r["stderr"],
    }


def _get_timeshift_snapshot_size(name: str) -> str:
    """Return formatted size string for a Timeshift snapshot."""
    paths = [
        f"/timeshift/snapshots/{name}/rsync-log",
        f"/timeshift/snapshots-ondemand/{name}/rsync-log",
        f"/timeshift/snapshots-boot/{name}/rsync-log",
        f"/timeshift/snapshots-daily/{name}/rsync-log",
        f"/timeshift/snapshots-hourly/{name}/rsync-log",
        f"/timeshift/snapshots-weekly/{name}/rsync-log",
        f"/timeshift/snapshots-monthly/{name}/rsync-log",
    ]
    paths.extend(glob.glob(f"/run/timeshift/*/backup/timeshift/snapshots/{name}/rsync-log"))
    for p in paths:
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    f.seek(max(0, f.seek(0, 2) - 4096))
                    content = f.read().decode("utf-8", errors="replace")
                m = re.search(r"Total file size:\s*([\d,]+)\s*bytes", content)
                if not m:
                    m = re.search(r"total size is\s*([\d,]+)", content)
                if m:
                    b = float(int(m.group(1).replace(",", "")))
                    for unit in ["B", "KB", "MB", "GB", "TB"]:
                        if b < 1024:
                            return f"{b:.1f} {unit}" if unit != "B" else f"{int(b)} B"
                        b /= 1024
                    return f"{b:.1f} PB"
            except Exception:
                pass
    return "-"


def _write_file_root_safe(path: str, payload: str, mkdir_dir: str | None = None) -> bool:
    """Write a file as the current user, falling back to sudo via a temp copy."""
    try:
        if mkdir_dir:
            os.makedirs(mkdir_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(payload)
        return True
    except OSError:
        pass
    try:
        fd, tmp = tempfile.mkstemp(prefix="antixui_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        cmd = f"cp '{tmp}' '{path}'"
        if mkdir_dir:
            cmd = f"mkdir -p '{mkdir_dir}' && {cmd}"
        r = subprocess.run(_sudo(cmd), shell=True, capture_output=True, timeout=15)
        os.unlink(tmp)
        return r.returncode == 0
    except Exception:
        return False


_SERVUI_TS_EXCLUDES_PATH = "/etc/antixui/timeshift-excludes.json"


def _read_antixui_ts_excludes() -> list[str] | None:
    """Read the antiX-UI managed exclude list (source of truth for the UI)."""
    try:
        with open(_SERVUI_TS_EXCLUDES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("excludes"), list):
            return [str(x) for x in data["excludes"] if str(x).strip()]
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _write_antixui_ts_excludes(excludes: list[str]) -> bool:
    payload = json.dumps({"excludes": excludes}, indent=2)
    return _write_file_root_safe(
        _SERVUI_TS_EXCLUDES_PATH, payload, mkdir_dir=os.path.dirname(_SERVUI_TS_EXCLUDES_PATH)
    )


def _default_ts_excludes() -> list[str]:
    """Build the default exclude list (home dirs, /root, non-root mounts)."""
    default_excludes: list[str] = []
    try:
        for u in os.listdir("/home"):
            if os.path.isdir(os.path.join("/home", u)) and not u.startswith("."):
                default_excludes.append(f"/home/{u}/**")
    except OSError:
        pass
    if not default_excludes:
        default_excludes = ["/home/user/**"]
    default_excludes.append("/root/**")
    try:
        root_src = subprocess.check_output(
            "findmnt -n -o SOURCE /", shell=True, text=True, timeout=5
        ).strip()
        for line in subprocess.check_output(
            "findmnt -n -o SOURCE,TARGET", shell=True, text=True, timeout=5
        ).splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] != root_src and parts[0].startswith("/dev/"):
                mp = parts[1].rstrip("/")
                if mp and mp != "/":
                    default_excludes.append(f"{mp}/**")
    except Exception:
        pass
    return default_excludes


_TS_SCHEDULE_TYPES = ("monthly", "weekly", "daily", "hourly", "boot")
_TS_DEFAULT_COUNTS = {"monthly": 2, "weekly": 3, "daily": 5, "hourly": 6, "boot": 5}


def _cfg_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return default


def _read_ts_schedule(cfg: dict) -> dict:
    """Build the schedule view of a Timeshift config dict."""
    schedule: dict = {
        "stop_cron_emails": _cfg_bool(cfg.get("stop_cron_emails"), True),
    }
    for t in _TS_SCHEDULE_TYPES:
        raw = cfg.get(f"count_{t}", _TS_DEFAULT_COUNTS[t])
        try:
            keep = int(raw)
        except (TypeError, ValueError):
            keep = _TS_DEFAULT_COUNTS[t]
        schedule[t] = {
            "enabled": _cfg_bool(cfg.get(f"schedule_{t}"), False),
            "keep": keep,
        }
    return schedule


def _ts_cron_content(line: str, stop_emails: bool) -> str:
    sh = "SHELL=/bin/bash\nPATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin\n"
    if stop_emails:
        sh += 'MAILTO=""\n'
    return sh + "\n" + line + "\n"


def _sync_ts_cron(schedule: dict) -> None:
    """Sync /etc/cron.d/timeshift-* files with the configured schedule."""
    scheduled = any(schedule[t]["enabled"] for t in _TS_SCHEDULE_TYPES)
    stop = bool(schedule.get("stop_cron_emails", True))
    hourly_path = "/etc/cron.d/timeshift-hourly"
    boot_path = "/etc/cron.d/timeshift-boot"

    def write_cron(path: str, line: str) -> None:
        if _write_file_root_safe(path, _ts_cron_content(line, stop)):
            subprocess.run(
                f"{_sudo('chown root:root ' + shlex.quote(path))} && {_sudo('chmod 644 ' + shlex.quote(path))}",
                shell=True, capture_output=True, timeout=15,
            )

    def remove_cron(path: str) -> None:
        try:
            os.remove(path)
            return
        except OSError:
            pass
        subprocess.run(_sudo(f"rm -f '{path}'"), shell=True, capture_output=True, timeout=15)

    if scheduled:
        write_cron(hourly_path, "0 * * * * root timeshift --check --scripted")
    else:
        remove_cron(hourly_path)

    if schedule.get("boot", {}).get("enabled"):
        write_cron(boot_path, "@reboot root sleep 10m && timeshift --create --scripted --tags B")
    else:
        remove_cron(boot_path)


@app.get("/api/timeshift/snapshots")
async def timeshift_snapshots():
    """List existing Timeshift snapshots."""
    r = await run_cmd("timeshift --list 2>&1", timeout=30)
    if r["returncode"] != 0 and "no snapshots found" not in r["stdout"].lower():
        raise HTTPException(status_code=500, detail=r["stderr"] or r["stdout"])

    snapshots = []
    for line in r["stdout"].splitlines():
        m = re.match(r"^\s*(\d+)\s+>\s+(\S+)\s+(\S+)\s*(.*)", line)
        if m:
            s_name = m.group(2).strip()
            snapshots.append({
                "id": int(m.group(1)),
                "name": s_name,
                "tags": m.group(3).strip(),
                "description": m.group(4).strip(),
                "size": _get_timeshift_snapshot_size(s_name),
            })

    # Snapshot names are "YYYY-MM-DD_HH-MM-SS", so descending name order is
    # newest first.
    snapshots.sort(key=lambda s: s["name"], reverse=True)

    # Read the currently configured exclude list from the Timeshift config.
    excludes: list[str] = []
    has_config = False
    cfg = {}
    try:
        with open("/etc/timeshift/timeshift.json", encoding="utf-8") as f:
            cfg = json.load(f)
            has_config = True
            excludes = cfg.get("exclude", [])
    except (OSError, json.JSONDecodeError):
        pass

    if not has_config:
        # First run: persist the defaults into the config file so that later
        # edits made in the UI are kept instead of being overwritten on reload.
        excludes = _default_ts_excludes()
        cfg = {
            "exclude": excludes,
            "do_first_run": "false",
            "btrfs_mode": "false",
            "exclude-apps": [],
        }
        _write_file_root_safe(
            "/etc/timeshift/timeshift.json", json.dumps(cfg, indent=2)
        )
        _write_antixui_ts_excludes(excludes)
    elif not excludes and cfg.get("do_first_run") == "true":
        excludes = _default_ts_excludes()

    antixui_excludes = _read_antixui_ts_excludes()
    if antixui_excludes is not None:
        excludes = antixui_excludes

    return {"snapshots": snapshots, "excludes": excludes, "schedule": _read_ts_schedule(cfg)}


@app.post("/api/timeshift/schedule")
async def timeshift_save_schedule(req: Request):
    """Save the snapshot schedule to /etc/timeshift/timeshift.json and sync cron."""
    data = await _get_json(req)
    sched = data.get("schedule")
    stop_emails = data.get("stop_cron_emails")

    cfg_path = "/etc/timeshift/timeshift.json"
    cfg: dict = {}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass

    if isinstance(sched, dict):
        for t in _TS_SCHEDULE_TYPES:
            item = sched.get(t)
            if not isinstance(item, dict):
                continue
            cfg[f"schedule_{t}"] = "true" if bool(item.get("enabled")) else "false"
            keep = item.get("keep")
            if isinstance(keep, (int, float)) and 0 < keep <= 999:
                cfg[f"count_{t}"] = int(keep)
    if stop_emails is not None:
        cfg["stop_cron_emails"] = "true" if bool(stop_emails) else "false"

    schedule = _read_ts_schedule(cfg)
    if not _write_file_root_safe(cfg_path, json.dumps(cfg, indent=2)):
        return {"success": False, "message": "設定ファイルの書き出しに失敗しました（権限を確認してください）"}

    _sync_ts_cron(schedule)

    return {"success": True, "message": "スケジュールを保存しました", "schedule": schedule}


@app.post("/api/timeshift/excludes")
async def timeshift_save_excludes(req: Request):
    """Save the exclude list to /etc/timeshift/timeshift.json."""
    data = await _get_json(req)
    excludes_raw = data.get("excludes")

    excludes: list[str] = []
    if isinstance(excludes_raw, list):
        excludes = [str(x).strip() for x in excludes_raw if str(x).strip()]
    elif isinstance(excludes_raw, str) and excludes_raw.strip():
        excludes = [l.strip() for l in excludes_raw.splitlines() if l.strip()]

    cfg_path = "/etc/timeshift/timeshift.json"
    cfg: dict = {}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass

    cfg["exclude"] = excludes
    cfg.setdefault("do_first_run", "false")
    cfg.setdefault("btrfs_mode", "false")
    cfg.setdefault("exclude-apps", [])

    if not _write_file_root_safe(cfg_path, json.dumps(cfg, indent=2)):
        return {"success": False, "message": "設定ファイルの書き出しに失敗しました（権限を確認してください）"}
    _write_antixui_ts_excludes(excludes)

    # Verify what actually landed on disk (external processes may rewrite it).
    try:
        with open(cfg_path, encoding="utf-8") as f:
            on_disk = json.load(f).get("exclude", [])
        print(f"[timeshift-save] written={excludes} on_disk_after={on_disk}", flush=True)
        if on_disk != excludes:
            return {"success": False, "message": f"保存後に設定が他プロセスによって書き換えられました: {on_disk}"}
    except (OSError, json.JSONDecodeError):
        pass

    return {"success": True, "message": "除外設定を保存しました"}


@app.post("/api/timeshift/create")
async def timeshift_create(req: Request):
    """Build the command to create a Timeshift snapshot (sent to terminal).

    The exclude paths are written into /etc/timeshift/timeshift.json first
    because the Timeshift CLI does not accept ``--exclude`` flags.
    """
    data = await _get_json(req)
    comment = (data.get("comment") or "").strip()
    excludes_raw = data.get("excludes")

    excludes: list[str] = []
    if isinstance(excludes_raw, list):
        excludes = [str(x).strip() for x in excludes_raw if str(x).strip()]
    elif isinstance(excludes_raw, str) and excludes_raw.strip():
        excludes = [l.strip() for l in excludes_raw.splitlines() if l.strip()]

    exclude_json = json.dumps(excludes)
    print(f"[timeshift-create] excludes from client: {exclude_json}", flush=True)
    _write_antixui_ts_excludes(excludes)
    safe_comment = comment.replace("'", "'\\''") if comment else ""
    comment_arg = f" --comments '{safe_comment}'" if comment else ""

    # Detect root device for config and stdin fallback.
    r = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
    root_dev = _plain_block_dev(r["stdout"]) if r["returncode"] == 0 else ""
    r_uuid = await run_cmd("findmnt -n -o UUID /", timeout=5)
    root_uuid = r_uuid["stdout"].strip() if r_uuid["returncode"] == 0 else ""

    script_body = (
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "c = '/etc/timeshift/timeshift.json'\n"
        "d = {}\n"
        "if os.path.isfile(c):\n"
        "    with open(c) as _f: d = json.load(_f)\n"
        f"d['exclude'] = {exclude_json}\n"
        "d['do_first_run'] = 'false'\n"
        "d.setdefault('btrfs_mode', 'false')\n"
        "d.setdefault('schedule_monthly', 'false')\n"
        "d.setdefault('schedule_weekly', 'false')\n"
        "d.setdefault('schedule_daily', 'false')\n"
        "d.setdefault('schedule_hourly', 'false')\n"
        "d.setdefault('schedule_boot', 'false')\n"
        "d.setdefault('count_monthly', '2')\n"
        "d.setdefault('count_weekly', '3')\n"
        "d.setdefault('count_daily', '5')\n"
        "d.setdefault('count_hourly', '6')\n"
        "d.setdefault('count_boot', '5')\n"
        "d.setdefault('exclude-apps', [])\n"
        f"d['backup_device_uuid'] = '{root_uuid}'\n"
        "with open(c, 'w') as _f: json.dump(d, _f, indent=2)\n"
    )

    # Write the helper script directly (no shell, no subprocess).
    ts_script = f"/tmp/ts_update_{os.getpid()}.py"
    try:
        with open(ts_script, "w", encoding="utf-8") as f:
            f.write(script_body)
    except OSError as e:
        return {"success": False, "message": f"ヘルパースクリプトの書き出しに失敗しました: {e}"}

    # Pipe device name to stdin as fallback for the backup-device prompt
    # (--yes only answers y/n questions, not the numbered device selector).
    stdin_arg = f"echo '{root_dev}' |" if root_dev else ""
    cmd = f"sudo python3 {ts_script} && {stdin_arg} sudo timeshift --create --yes{comment_arg}"

    label = comment or "(コメントなし)"
    return {"success": True, "cmd": cmd, "message": f"スナップショットを作成中: {label}"}


@app.post("/api/timeshift/restore")
async def timeshift_restore(req: Request):
    """Build the command to restore a Timeshift snapshot (sent to terminal)."""
    data = await _get_json(req)
    snapshot_id = data.get("snapshot_id")
    if snapshot_id is None:
        raise HTTPException(status_code=400, detail="snapshot_id is required")

    # Validate snapshot_id is a non-negative integer
    try:
        snapshot_id = int(snapshot_id)
        if snapshot_id < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid snapshot_id")

    snapshots_resp = await timeshift_snapshots()
    snapshots = snapshots_resp["snapshots"]
    target = next((s for s in snapshots if s["id"] == snapshot_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"スナップショット {snapshot_id} が見つかりません")

    root_dev = ""
    r = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
    if r["returncode"] == 0 and r["stdout"].strip():
        # findmnt appends the btrfs subvolume (e.g. "/dev/vda3[/@]") and
        # timeshift rejects it with "E: Device not found", so strip it.
        root_dev = _plain_block_dev(r["stdout"])

    target_arg = f" --target '{root_dev}'" if root_dev else ""
    cmd = f"sudo timeshift --restore --snapshot '{target['name']}'{target_arg} --skip-grub --scripted --yes"
    return {"success": True, "cmd": cmd, "message": f"スナップショット {snapshot_id} ({target['name']}) を復元します"}


@app.post("/api/timeshift/delete")
async def timeshift_delete(req: Request):
    """Delete a Timeshift snapshot."""
    data = await _get_json(req)
    snapshot_id = data.get("snapshot_id")
    if snapshot_id is None:
        raise HTTPException(status_code=400, detail="snapshot_id is required")

    try:
        snapshot_id = int(snapshot_id)
        if snapshot_id < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid snapshot_id")

    snapshots_resp = await timeshift_snapshots()
    snapshots = snapshots_resp["snapshots"]
    target = next((s for s in snapshots if s["id"] == snapshot_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"スナップショット {snapshot_id} が見つかりません")

    r = await run_cmd(
        _sudo(f"timeshift --delete --snapshot '{target['name']}' --yes"),
        timeout=300,
    )
    return {
        "success": r["returncode"] == 0,
        "message": f"スナップショット {snapshot_id} ({target['name']}) を削除しました" if r["returncode"] == 0 else f"削除に失敗しました: {r['stderr'] or r['stdout']}",
    }


# ============================================================
# 8. アプリ/設定 (Cachy-UI の「アプリ/設定」ページを参考にした、apt 版)
# ============================================================
# cachy-UI の実装を参考に antiX-UI 用に作成。
# パッケージ操作は Ubuntu/Debian 向けの apt に置き換えている。
APP_INSTALL_KEYS = ("chrome", "edge", "thunderbird", "libreoffice", "vlc", "ssh", "spice_vdagent", "japanese", "trayfix", "trashfix", "libreoffice_ja", "conky_off", "numlockx")

APP_LABELS: dict[str, str] = {
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "thunderbird": "Thunderbird",
    "libreoffice": "LibreOffice",
    "vlc": "VLC",
    "ssh": "SSH",
    "spice_vdagent": "spice-vdagent",
    "japanese": "日本語入力 (IBus+Mozc)",
    "numlockx": "NumLock 有効化",
    "trayfix": "antiXアップデータ後の日本語入力修復",
    "trashfix": "ゴミ箱のエラー解消",
    "libreoffice_ja": "LibreOffice 日本語化",
    "conky_off": "Conkyを起動しない",
}

CHROME_DEB_URL = "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
# fwlink (linkid=2099617) は現状 Windows 用の実行ファイルを返すため、
# 公式 apt リポジトリ経由でインストールする。
EDGE_GPG_KEY = "https://packages.microsoft.com/keys/microsoft.asc"
EDGE_REPO_LIST = "deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft-edge.gpg] https://packages.microsoft.com/repos/edge/ stable main"


async def _dpkg_installed_status(package: str) -> dict:
    """dpkg での導入状態を確認する。"""
    q = await run_cmd(f"dpkg -s {shlex.quote(package)} 2>/dev/null | grep -q 'ok installed'", timeout=10)
    v = await run_cmd(f"dpkg-query -W -f='${{Version}}' {shlex.quote(package)} 2>/dev/null", timeout=10)
    installed = q["returncode"] == 0
    detail = v["stdout"].strip() if (installed and v["returncode"] == 0 and v["stdout"].strip()) else ""
    return {"installed": installed, "detail": detail}


async def _check_app_status() -> dict:
    status: dict = {}

    status["chrome"] = await _dpkg_installed_status("google-chrome-stable")
    if not status["chrome"]["installed"]:
        w_chrome = await run_cmd("which google-chrome google-chrome-stable 2>/dev/null", timeout=5)
        status["chrome"]["installed"] = w_chrome["returncode"] == 0

    status["edge"] = await _dpkg_installed_status("microsoft-edge-stable")
    if not status["edge"]["installed"]:
        w_edge = await run_cmd("which microsoft-edge-stable microsoft-edge 2>/dev/null", timeout=5)
        status["edge"]["installed"] = w_edge["returncode"] == 0

    status["thunderbird"] = await _dpkg_installed_status("thunderbird")
    status["vlc"] = await _dpkg_installed_status("vlc")

    lo = await _dpkg_installed_status("libreoffice-core")
    if not lo["installed"]:
        w_lo = await run_cmd("which libreoffice 2>/dev/null", timeout=5)
        lo["installed"] = w_lo["returncode"] == 0
    status["libreoffice"] = lo

    q_ssh = await _dpkg_installed_status("openssh-server")
    ssh_enabled = await svc_is_enabled("ssh")
    ssh_active = await svc_is_active("ssh")
    status["ssh"] = {
        "installed": q_ssh["installed"] or ssh_enabled or ssh_active,
        "detail": ("enabled" if ssh_enabled else "disabled") + " / " + ("active" if ssh_active else "inactive"),
    }

    status["spice_vdagent"] = await _dpkg_installed_status("spice-vdagent")

    # antiX 初期設定系 (記事 https://hirogura.com/post/75470 対応)
    status["japanese"] = await _dpkg_installed_status("ibus-mozc")
    status["numlockx"] = await _dpkg_installed_status("numlockx")
    _username, _home, _shell = get_primary_user()
    _startup = os.path.join(_home, ".desktop-session", "startup")
    _tray_fixed = False
    try:
        with open(_startup, encoding="utf-8", errors="replace") as f:
            _tray_fixed = "tray-icons-fix managed block" in f.read()
    except OSError:
        pass
    status["trayfix"] = {"installed": _tray_fixed,
                         "detail": "startup 修正済み" if _tray_fixed else "未修復 (実行すると startup を修正します)"}

    # ゴミ箱のエラー解消 (trash.desktop の Exec が zzzfm 起動になっているか)
    _trash_fixed = False
    try:
        _trash_txt = Path("/usr/local/lib/antiX/antix26-desktop-files/reservoir/trash.desktop").read_text(
            encoding="utf-8", errors="replace")
        _trash_fixed = 'zzzfm $HOME/.local/share/Trash/files/' in _trash_txt
    except OSError:
        pass
    status["trashfix"] = {"installed": _trash_fixed,
                          "detail": "Exec 修正済み" if _trash_fixed else "未修復 (実行すると Exec を修正します)"}

    status["libreoffice_ja"] = await _dpkg_installed_status("libreoffice-l10n-ja")

    # Conky を起動しない (LOAD_CONKY=false か)
    _conky_off = False
    try:
        _conf_txt = Path(os.path.join(_home, ".desktop-session", "desktop-session.conf")).read_text(
            encoding="utf-8", errors="replace")
        _conky_off = re.search(r'^LOAD_CONKY="false"', _conf_txt, re.M) is not None
    except OSError:
        pass
    status["conky_off"] = {"installed": _conky_off,
                           "detail": 'LOAD_CONKY=false' if _conky_off else "未設定 (実行すると false にします)"}
    return status


async def _register_chrome_toolbar() -> str:
    """Google Chrome を IceWM ツールバー (タスクバー) へ登録する (記事の手順)。

    ~/.icewm/toolbar および toolbar-* の各ファイルについて、未登録なら
    バックアップを作成し、desktop-defaults-run -b の行の直後に prog 行を挿入する。
    戻り値はログ用の短い注記文字列。
    """
    notes: list[str] = []
    chrome_bin = shutil.which("google-chrome-stable") or shutil.which("google-chrome") or "/usr/bin/google-chrome-stable"
    icon = "/usr/share/icons/papirus-antix/48x48/apps/google-chrome.png"
    if not os.path.isfile(icon):
        icon = "/usr/share/icons/hicolor/256x256/apps/google-chrome.png"
    _username, home, _shell = get_primary_user()
    icewm_dir = Path(home) / ".icewm"
    targets: list[Path] = []
    main_toolbar = icewm_dir / "toolbar"
    if main_toolbar.is_file():
        targets.append(main_toolbar)
    if icewm_dir.is_dir():
        targets.extend(sorted(p for p in icewm_dir.glob("toolbar-*") if p.is_file()))
    prog_line = f'prog "Google Chrome" {icon} {chrome_bin}'
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    registered_any = False
    already = False
    seen_files = 0
    for f in targets:
        if ".bak" in f.name:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        seen_files += 1
        if "google-chrome" in text:
            already = True
            continue
        bak = f.with_name(f.name + f".bak-{ts}-chrome")
        try:
            shutil.copy2(f, bak)
            out_lines: list[str] = []
            inserted = False
            for line in text.splitlines():
                out_lines.append(line)
                if not inserted and "desktop-defaults-run -b" in line:
                    out_lines.append(prog_line)
                    inserted = True
            if not inserted:
                out_lines.append(prog_line)
            new_text = "\n".join(out_lines) + ("\n" if text.endswith("\n") or not text else "")
            f.write_text(new_text, encoding="utf-8")
            registered_any = True
            notes.append(f"IceWMツールバーへ登録: {f.name} (バックアップ: {bak.name})")
        except OSError as exc:
            notes.append(f"{f.name} への登録に失敗しました: {exc}")
    if seen_files == 0:
        notes.append("IceWMツールバーファイルが見つかりませんでした")
    elif already and not registered_any:
        notes.append("IceWMツールバーには登録済みです")
    if registered_any and os.path.exists("/tmp/.X11-unix/X0"):
        r = await run_cmd("icewm --restart", timeout=15, extra_env={
            "DISPLAY": ":0",
            "XAUTHORITY": str(Path(home) / ".Xauthority"),
        })
        notes.append("icewm --restart を実行しました" if r["returncode"] == 0
                     else "icewm の再起動に失敗しました (次回ログイン時に反映されます)")
    return " / ".join(notes) if notes else "IceWMツールバー登録: 対象なし"


async def _install_single_app(key: str) -> dict:
    """アプリを1件インストールする。戻り値: {success, output}。"""
    logs: list[str] = []

    async def _step(cmd: str, timeout: int = 900) -> bool:
        r = await run_cmd(cmd, timeout=timeout)
        if r["stdout"].strip():
            logs.append(r["stdout"].strip()[-2000:])
        if r["returncode"] != 0:
            logs.append(f"エラー: {(r['stderr'] or r['stdout']).strip()[-2000:]}")
            return False
        return True

    if key == "chrome":
        if not await _step(f"curl -fsSL {CHROME_DEB_URL} -o /tmp/google-chrome-stable.deb", timeout=300):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        ok = await _step(_sudo("apt-get install -y /tmp/google-chrome-stable.deb"), timeout=1800)
        if ok:
            # IceWM ツールバー (タスクバー) へも登録する (記事の手順)
            note = await _register_chrome_toolbar()
            if note:
                logs.append(note)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "edge":
        if not await _step(f"curl -fsSL {EDGE_GPG_KEY} | gpg --dearmor --yes -o /tmp/microsoft-edge.gpg", timeout=300):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        if not await _step(_sudo("install -m 0644 /tmp/microsoft-edge.gpg /usr/share/keyrings/microsoft-edge.gpg")):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        if not await _step(_sudo(f"echo '{EDGE_REPO_LIST}' > /etc/apt/sources.list.d/microsoft-edge.list")):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        if not await _step(f"{_sudo('apt-get update')} && {_sudo('apt-get install -y microsoft-edge-stable')}", timeout=1800):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "thunderbird":
        ok = await _step(_sudo("apt-get install -y thunderbird thunderbird-locale-ja"), timeout=1800)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "libreoffice":
        ok = await _step(_sudo("apt-get install -y libreoffice libreoffice-l10n-ja libreoffice-help-ja"), timeout=1800)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "vlc":
        ok = await _step(_sudo("apt-get install -y vlc"), timeout=1800)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "ssh":
        if not await _step(_sudo("apt-get install -y openssh-server"), timeout=1800):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        r = await svc_enable("ssh", timeout=120)
        if r.get("stdout"):
            logs.append(r["stdout"].strip()[-1000:])
        ok = bool(r.get("success"))
        if not ok:
            logs.append("エラー: " + (r.get("stderr") or "ssh の有効化に失敗しました"))
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "spice_vdagent":
        if not await _step(_sudo("apt-get install -y spice-vdagent"), timeout=1800):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        # antiX (runit) 向けパッケージは init.d スクリプト同梱。
        # 起動時有効化とデーモン起動はベストエフォート
        # (ユーザーセッション側エージェントは /etc/xdg/autostart 経由でログイン時に自動起動する)
        await _step(_sudo("update-rc.d spice-vdagent defaults"), timeout=120)
        await _step(_sudo("mkdir -p /run/spice-vdagentd"), timeout=30)
        await _step("pgrep -x spice-vdagentd >/dev/null || " + _sudo("spice-vdagentd"), timeout=30)
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "japanese":
        # 記事の手順: ibus/mozc + 日本語フォント + desktop-session への環境変数と自動起動
        if not await _step(_sudo("apt-get install -y ibus ibus-mozc ibus-gtk ibus-gtk3 ibus-gtk4 fonts-noto-cjk"), timeout=1800):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        _username, _home, _shell = get_primary_user()
        _dconf = os.path.join(_home, ".desktop-session", "desktop-session.conf")
        _dstartup = os.path.join(_home, ".desktop-session", "startup")
        _block = (
            'im_module="ibus"\n'
            'export GTK_IM_MODULE=$im_module\n'
            'export QT_IM_MODULE=$im_module\n'
            'export XMODIFIERS=@im=$im_module\n'
            'DBUS_SESSION_LAUNCH="false"\n'
            'eval $(dbus-launch --autolaunch $(cat /var/lib/dbus/machine-id) --sh-syntax --exit-with-session)\n'
        )
        try:
            _existing = ""
            if os.path.isfile(_dconf):
                _existing = Path(_dconf).read_text(encoding="utf-8", errors="replace")
            if "GTK_IM_MODULE" not in _existing:
                os.makedirs(os.path.dirname(_dconf), exist_ok=True)
                with open(_dconf, "a", encoding="utf-8") as f:
                    f.write(_block)
                logs.append("desktop-session.conf に IBus 環境変数を追記しました")
            _s_existing = ""
            if os.path.isfile(_dstartup):
                _s_existing = Path(_dstartup).read_text(encoding="utf-8", errors="replace")
            if "ibus-daemon" not in _s_existing:
                with open(_dstartup, "a", encoding="utf-8") as f:
                    f.write("ibus-daemon -drx\n")
                logs.append("startup に ibus-daemon -drx を追記しました")
            # preload-engines を Mozc / 英語(US) に限定 (セッションバスがある場合のみ)
            _uid = _get_user_uid(_username)
            if os.path.isdir(f"/run/user/{_uid}"):
                _env = (f"sudo -u {shlex.quote(_username)} env XDG_RUNTIME_DIR=/run/user/{_uid} "
                        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{_uid}/bus")
                await run_cmd(f"{_env} gsettings set org.freedesktop.ibus.general preload-engines \"['mozc-jp', 'xkb:us::eng']\"", timeout=30)
                await run_cmd(f"{_env} gsettings set org.freedesktop.ibus.general engines-order \"['mozc-jp', 'xkb:us::eng']\"", timeout=30)
                await run_cmd(f"{_env} gsettings set org.freedesktop.ibus.general.hotkey trigger \"['Control+space', 'Zenkaku_Hankaku']\"", timeout=30)
                logs.append("IBus エンジンを Mozc / 英語(US) に限定しました")
        except OSError as exc:
            logs.append(f"エラー: 設定ファイルの更新に失敗しました: {exc}")
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        logs.append("完了。日本語入力を有効にするため再起動 (または再ログイン) してください。")
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "trashfix":
        # 記事の手順: trash.desktop の Exec を zzzfm 起動に書き換える (ゴミ箱エラー解消)
        _trash_path = "/usr/local/lib/antiX/antix26-desktop-files/reservoir/trash.desktop"
        if not os.path.isfile(_trash_path):
            return {"success": False, "output": f"対象ファイルが見つかりません: {_trash_path}"}
        _ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        if not await _step(_sudo(f"cp -a {shlex.quote(_trash_path)} {shlex.quote(_trash_path + '.bak-antixui-' + _ts)}")):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        logs.append("バックアップを作成しました (.bak-antixui-" + _ts + ")")
        _sed_expr = 's|^Exec=.*|Exec=sh -c "zzzfm $HOME/.local/share/Trash/files/"|'
        if not await _step(_sudo(f"sed -i '{_sed_expr}' {shlex.quote(_trash_path)}")):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        _chk = await run_cmd(f"grep '^Exec=' {shlex.quote(_trash_path)}", timeout=10)
        logs.append("Exec 行: " + _chk["stdout"].strip())
        if 'zzzfm $HOME/.local/share/Trash/files/' not in _chk["stdout"]:
            logs.append("エラー: Exec の書き換えを確認できませんでした")
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "libreoffice_ja":
        ok = await _step(_sudo("apt-get install -y libreoffice-l10n-ja"), timeout=1800)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "conky_off":
        # 記事の手順: LOAD_CONKY を false にし、起動中の Conky を止める
        _username, _home, _shell = get_primary_user()
        _conf = os.path.join(_home, ".desktop-session", "desktop-session.conf")
        if not os.path.isfile(_conf):
            return {"success": False, "output": f"設定ファイルが見つかりません: {_conf}"}
        _bak = _conf + ".bak-before-cleanup"
        try:
            if not os.path.isfile(_bak):
                import shutil as _shutil
                _shutil.copy2(_conf, _bak)
                logs.append(f"バックアップを作成しました: {_bak}")
            else:
                logs.append("バックアップは既存のものを使用します (上書きしません)")
            _txt = Path(_conf).read_text(encoding="utf-8", errors="replace")
            _new_txt = re.sub(r'^LOAD_CONKY="true"', 'LOAD_CONKY="false"', _txt, count=1, flags=re.M)
            if _new_txt != _txt:
                Path(_conf).write_text(_new_txt, encoding="utf-8")
                logs.append('LOAD_CONKY を "false" に変更しました')
            else:
                logs.append("LOAD_CONKY は既に false です")
        except OSError as exc:
            logs.append(f"エラー: {_conf} の更新に失敗しました: {exc}")
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        _chk = await run_cmd(f"grep '^LOAD_CONKY' {shlex.quote(_conf)}", timeout=10)
        logs.append(_chk["stdout"].strip())
        await run_cmd("pkill -x conky || true", timeout=10)
        logs.append("起動中の Conky を停止しました (あれば)。次回ログインから起動しません。")
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "numlockx":
        if not await _step(_sudo("apt-get install -y numlockx"), timeout=900):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        _username, _home, _shell = get_primary_user()
        _istartup = os.path.join(_home, ".icewm", "startup")
        try:
            os.makedirs(os.path.dirname(_istartup), exist_ok=True)
            _existing = ""
            if os.path.isfile(_istartup):
                _existing = Path(_istartup).read_text(encoding="utf-8", errors="replace")
            if "numlockx" not in _existing:
                with open(_istartup, "a", encoding="utf-8") as f:
                    f.write("numlockx on\n")
                logs.append("~/.icewm/startup に numlockx on を追記しました")
        except OSError as exc:
            logs.append(f"エラー: {_istartup} への追記に失敗しました: {exc}")
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "trayfix":
        # 同梱の修復スクリプト (記事「antiXアップデータ後の日本語入力修復」) を通常ユーザーで実行する
        _script = str(BASE_DIR / "antix-trayfix.sh")
        if not os.path.isfile(_script):
            return {"success": False, "output": "antix-trayfix.sh が同梱されていません"}
        _username, _home, _shell = get_primary_user()
        if IS_ROOT:
            _cmd = f"sudo -u {shlex.quote(_username)} bash {shlex.quote(_script)}"
        else:
            _cmd = f"bash {shlex.quote(_script)}"
        r = await run_cmd(_cmd, timeout=300)
        if r["stdout"].strip():
            logs.append(r["stdout"].strip()[-2000:])
        if r["returncode"] != 0:
            logs.append(f"エラー: {(r['stderr'] or r['stdout']).strip()[-2000:]}")
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        logs.append("完了。次回ログインでも ibus / volumeicon が出ることを確認してください。")
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    return {"success": False, "output": "不明なアプリ指定です"}


@app.get("/api/apps/status")
async def apps_status():
    """各アプリの導入状態を返す。"""
    return {"apps": await _check_app_status()}


@app.post("/api/apps/install")
async def apps_install(req: Request):
    """チェックされたアプリをインストールする。"""
    data = await _get_json(req)
    keys = data.get("apps") or []
    if not isinstance(keys, list) or not keys:
        raise HTTPException(status_code=400, detail="apps are required")
    clean = [k for k in keys if k in APP_INSTALL_KEYS]
    if not clean:
        raise HTTPException(status_code=400, detail="invalid apps")
    seen: list[str] = []
    for k in clean:
        if k not in seen:
            seen.append(k)
    results: dict = {}
    for k in seen:
        results[k] = await _install_single_app(k)
    success = all(v["success"] for v in results.values())
    summary = ", ".join(f"{APP_LABELS[k]}: {'OK' if v['success'] else 'NG'}" for k, v in results.items())
    return {"success": success, "results": results, "message": summary}


# --- デスクトップショートカット ---
# 記事スクリプト (https://hirogura.com/post/75470) と同じ表示にするため、
# 元の .desktop をそのままコピーせず、短い Name と短い日本語 Comment の
# 最小形式で生成する (Exec/Icon/Categories は元ファイルから継承する)。
# そのままコピーすると Name=Network config ("Connman") や
# Name=Web browser ("GoogleChrome") のような英語名に GenericName や
# 長い Comment が付き、デスクトップ表示がスクリプト作成時と異なる。
SHORTCUT_DEFS: dict[str, dict] = {
    "google-chrome": {"label": "Google Chrome", "name": "Google Chrome", "comment": "ウェブブラウザ", "exec_line": "/usr/bin/google-chrome-stable %U", "icon": "google-chrome", "categories": "Network;WebBrowser;", "candidates": ["google-chrome.desktop"]},
    "microsoft-edge": {"label": "Microsoft Edge", "name": "Microsoft Edge", "comment": "ウェブブラウザ", "exec_line": "microsoft-edge-stable %U", "icon": "microsoft-edge", "categories": "Network;WebBrowser;", "candidates": ["microsoft-edge.desktop", "microsoft-edge-stable.desktop", "com.microsoft.Edge.desktop"]},
    "thunderbird": {"label": "Thunderbird", "name": "Thunderbird", "comment": "メーラー", "exec_line": "thunderbird %U", "icon": "thunderbird", "categories": "Network;Email;", "candidates": ["thunderbird.desktop", "org.mozilla.Thunderbird.desktop", "thunderbird_thunderbird.desktop"]},
    "libreoffice-calc": {"label": "LibreOffice Calc", "name": "LibreOffice Calc", "comment": "スプレッドシート", "exec_line": "libreoffice --calc %U", "icon": "libreoffice-calc", "categories": "Office;Spreadsheet;", "candidates": ["libreoffice-calc.desktop", "org.libreoffice.calc.desktop"]},
    "libreoffice-writer": {"label": "LibreOffice Writer", "name": "LibreOffice Writer", "comment": "文書作成", "exec_line": "libreoffice --writer %U", "icon": "libreoffice-writer", "categories": "Office;WordProcessor;", "candidates": ["libreoffice-writer.desktop", "org.libreoffice.writer.desktop"]},
    "libreoffice-impress": {"label": "LibreOffice Impress", "name": "LibreOffice Impress", "comment": "プレゼンテーション", "exec_line": "libreoffice --impress %U", "icon": "libreoffice-impress", "categories": "Office;Presentation;", "candidates": ["libreoffice-impress.desktop", "org.libreoffice.impress.desktop"]},
    "vlc": {"label": "VLC", "name": "VLC media player", "comment": "メディアプレイヤー", "exec_line": "vlc %U", "icon": "vlc", "categories": "AudioVideo;Player;", "candidates": ["vlc.desktop"]},
    "wifi-settings": {"label": "Wi-Fi設定", "name": "Wi-Fi設定", "comment": "無線LANの設定", "exec_line": "cmst", "icon": "preferences-system-network", "categories": "Settings;", "candidates": ["cmst.desktop"]},
    "shutdown": {"label": "シャットダウン", "candidates": []},
    "reboot": {"label": "再起動", "candidates": []},
    "suspend": {"label": "サスペンド", "candidates": []},
}

# 元の .desktop が無い生成ショートカット (記事の手順: desktop-session-exit 使用)
SHORTCUT_GENERATED: dict[str, str] = {
    "shutdown": (
        "[Desktop Entry]\nType=Application\nName=シャットダウン\nComment=システムのシャットダウン\nExec=desktop-session-exit --shutdown\nIcon=system-shutdown\nTerminal=false\nCategories=System;\n"
    ),
    "reboot": (
        "[Desktop Entry]\nType=Application\nName=再起動\nComment=システムの再起動\nExec=desktop-session-exit --reboot\nIcon=system-reboot\nTerminal=false\nCategories=System;\n"
    ),
    "suspend": (
        "[Desktop Entry]\nType=Application\nName=サスペンド\nComment=システムのサスペンド\nExec=desktop-session-exit --suspend\nIcon=system-suspend\nTerminal=false\nCategories=System;\n"
    ),
}
SHORTCUT_APPDIRS = [
    "/usr/local/share/applications",
    "/usr/share/applications",
    ".local/share/applications",  # ホーム相対
    ".local/share/flatpak/exports/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "/var/lib/snapd/desktop/applications",
]


def _get_desktop_dir(username: str, home: str) -> str:
    """プライマリユーザーのデスクトップディレクトリを取得する。"""
    dest = ""
    r = subprocess.run(
        ["sudo", "-u", username, "xdg-user-dir", "DESKTOP"],
        capture_output=True, text=True, timeout=10,
    ) if IS_ROOT else subprocess.run(
        ["xdg-user-dir", "DESKTOP"],
        capture_output=True, text=True, timeout=10,
    )
    if r.returncode == 0 and r.stdout.strip():
        dest = r.stdout.strip()
    if not dest:
        cand_jp = os.path.join(home, "デスクトップ")
        dest = cand_jp if os.path.isdir(cand_jp) else os.path.join(home, "Desktop")
    os.makedirs(dest, exist_ok=True)
    try:
        pw = pwd.getpwnam(username)
        os.chown(dest, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    return dest


def _is_nodisplay_desktop(path: str) -> bool:
    """NoDisplay=true の .desktop か判定する (transitional パッケージ等)。

    NoDisplay=true の .desktop はデスクトップに置いても
    アプリメニューに表示されない実体 (Icon= が解決しない名前の
    場合がありアイコン無し表示になる) のため、ショートカットの
    コピー元としては避ける。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fp:
            head = fp.read(4096)
    except OSError:
        return False
    return re.search(r"^NoDisplay=true\s*$", head, flags=re.MULTILINE) is not None


def _find_desktop_source(candidates: list[str], home: str) -> str | None:
    """XDG 標準ディレクトリから .desktop ファイルを探す。

    候補ファイル名を優先して全ディレクトリを検索する。
    全候補が NoDisplay=true の場合は最初に見つかったものを返す。
    """
    fallback: str | None = None
    for f in candidates:
        for d in SHORTCUT_APPDIRS:
            base = os.path.join(home, d) if d.startswith(".") else d
            if not os.path.isdir(base):
                continue
            full = os.path.join(base, f)
            if not os.path.isfile(full):
                continue
            if _is_nodisplay_desktop(full):
                if fallback is None:
                    fallback = full
                continue
            return full
    return fallback


def _shortcut_dest_path(desktop_dir: str, key: str) -> str:
    """ショートカット名は記事スクリプトと同じファイル名にする。

    例: cmst.desktop ではなく wifi-settings.desktop、
    org.libreoffice.calc.desktop ではなく libreoffice-calc.desktop。
    """
    return os.path.join(desktop_dir, key + ".desktop")


def _desktop_entry_plain_fields(path: str) -> dict[str, str]:
    """[Desktop Entry] の言語なしキー (Name= 等) のみを取得する。

    Name[ja]= / GenericName / Comment[...] などは取得しない。
    次のセクション ([Desktop Action ...] 等) の Exec= 等と混ざらないよう、
    2つ目のセクションで打ち切る。
    """
    fields: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fields
    in_entry = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            if in_entry:
                break
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if "[" in key:  # 言語付きキー (Name[ja]= 等) は使わない
            continue
        fields.setdefault(key, value.strip())
    return fields


def _build_shortcut_content(key: str, spec: dict, src: str | None) -> str:
    """記事スクリプトと同じ最小形式の .desktop 内容を作る。

    Name (短い表示名) と Comment は spec の固定値とし、
    Exec/Icon/Categories だけ元の .desktop から継承する (無い項目は
    spec の既定値)。localized な Name/GenericName/Comment や
    NoDisplay=true、Actions 等は出力しない。
    """
    fields = _desktop_entry_plain_fields(src) if src else {}
    exec_line = fields.get("Exec") or str(spec.get("exec_line") or "")
    if not exec_line:
        raise ValueError(f"{key}: Exec を取得できませんでした")
    icon = fields.get("Icon") or str(spec.get("icon") or "")
    categories = fields.get("Categories") or str(spec.get("categories") or "")
    if categories and not categories.endswith(";"):
        categories += ";"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={spec.get('name') or spec.get('label') or key}",
    ]
    comment = str(spec.get("comment") or "")
    if comment:
        lines.append(f"Comment={comment}")
    lines.append(f"Exec={exec_line}")
    if icon:
        lines.append(f"Icon={icon}")
    lines.append("Terminal=false")
    if categories:
        lines.append(f"Categories={categories}")
    return "\n".join(lines) + "\n"


def _chown_user(path: str, username: str) -> None:
    try:
        pw = pwd.getpwnam(username)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


@app.get("/api/apps/shortcuts")
async def apps_shortcuts_list():
    """作成可能なショートカット一覧 (ソース有無・作成済み) を返す。"""
    username, home, _shell = get_primary_user()
    try:
        desktop_dir = await asyncio.to_thread(_get_desktop_dir, username, home)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"デスクトップディレクトリを取得できませんでした: {e}")
    items = []
    for key, spec in SHORTCUT_DEFS.items():
        src_path = await asyncio.to_thread(_find_desktop_source, spec["candidates"], home)
        if key in SHORTCUT_GENERATED:
            src_path = src_path or key + ".desktop"
        dest = _shortcut_dest_path(desktop_dir, key)
        items.append({
            "key": key,
            "label": spec["label"],
            "source_found": bool(src_path),
            "created": os.path.isfile(dest),
            "dest": dest,
        })
    return {"desktop_dir": desktop_dir, "shortcuts": items}


@app.post("/api/apps/shortcuts")
async def apps_shortcuts_create(req: Request):
    """チェックされたデスクトップショートカットを作成する。"""
    data = await _get_json(req)
    keys = data.get("shortcuts") or []
    if not isinstance(keys, list) or not keys:
        raise HTTPException(status_code=400, detail="shortcuts are required")
    clean = [k for k in keys if k in SHORTCUT_DEFS]
    if not clean:
        raise HTTPException(status_code=400, detail="invalid shortcuts")
    username, home, _shell = get_primary_user()
    try:
        desktop_dir = await asyncio.to_thread(_get_desktop_dir, username, home)
    except Exception as e:
        return {"success": False, "message": f"デスクトップディレクトリを取得できませんでした: {e}"}
    results: dict = {}
    for key in dict.fromkeys(clean):
        spec = SHORTCUT_DEFS[key]
        try:
            src = await asyncio.to_thread(_find_desktop_source, spec["candidates"], home)
            if not src and key not in SHORTCUT_GENERATED:
                results[key] = {"success": False, "message": ".desktop ファイルが見つかりません (アプリ未インストールの可能性)"}
                continue
            dest = _shortcut_dest_path(desktop_dir, key)
            # 旧方式で作成した (元ファイル名のままの) ショートカット。
            # 例: wifi-settings.desktop ではなく cmst.desktop。
            legacy_dest = os.path.join(desktop_dir, os.path.basename(src)) if src else dest

            def _copy() -> None:
                if key in SHORTCUT_GENERATED and not src:
                    with open(dest, "w", encoding="utf-8") as fh:
                        fh.write(SHORTCUT_GENERATED[key])
                else:
                    # 元ファイルをそのままコピーせず、記事スクリプトと
                    # 同じ最小形式で書き出す (英語名・長い説明を持ち込まない)。
                    with open(dest, "w", encoding="utf-8") as fh:
                        fh.write(_build_shortcut_content(key, spec, src))
                os.chmod(dest, 0o755)
                _chown_user(dest, username)
                # 旧方式のショートカットが残っていると英語名のアイコンが
                # 並んで表示されるため、作り直しのついでに取り除く。
                if legacy_dest != dest and os.path.isfile(legacy_dest):
                    try:
                        os.remove(legacy_dest)
                    except OSError:
                        pass

            def _mark_trusted() -> None:
                # GNOME (desktop-icons-ng) は metadata::trusted が無いと
                # 「不許可」オーバーレイ付きアイコンで表示するため、
                # ユーザー権限で trusted を設定する。
                # dbus-run-session では独立バスの gvfsd-metadata が呼ばれて
                # デスクトップに反映されないため、ユーザーの既存セッションバスに直結する。
                try:
                    pw = pwd.getpwnam(username)
                    runtime = f"/run/user/{pw.pw_uid}"
                    if not os.path.isdir(runtime):
                        return
                    env_vars = (
                        f"XDG_RUNTIME_DIR={runtime}",
                        f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
                    )
                    if IS_ROOT:
                        subprocess.run(
                            ["sudo", "-u", username, "env", *env_vars,
                             "gio", "set", dest, "metadata::trusted", "true"],
                            capture_output=True, text=True, timeout=60,
                        )
                    else:
                        subprocess.run(
                            ["env", *env_vars, "gio", "set", dest,
                             "metadata::trusted", "true"],
                            capture_output=True, text=True, timeout=60,
                        )
                except Exception:
                    pass

            await asyncio.to_thread(_copy)
            await asyncio.to_thread(_mark_trusted)
            results[key] = {"success": True, "message": dest}
        except Exception as e:
            results[key] = {"success": False, "message": str(e)}
    success = all(v["success"] for v in results.values())
    summary = ", ".join(f"{SHORTCUT_DEFS[k]['label']}: {'OK' if v['success'] else 'NG'}" for k, v in results.items())
    return {"success": success, "results": results, "message": summary}


# ============================================================
# 8.5 Webアプリ: Ventoy-UI (同梱ソースから導入)
# ============================================================
# 同梱ソースを workspace 配下に配置し、runit サービス (ventoy-ui) として
# 常駐させ、Tailscale Serve 経由で使う Webアプリ。外部リポジトリは参照しない。
VENTOY_UI_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "ventoyui" / "ventoyui-main"
)
VENTOY_UI_LEGACY_DIR = Path("/opt/ventoy-ui")
VENTOY_UI_LEGACY_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "ventoyui" / "ventoyui-main"
)
VENTOY_UI_SRC = Path(__file__).parent / "ventoyui"
VENTOY_UI_PORT = 3363
VENTOY_UI_SERVICE = "ventoy-ui"


async def _tailscale_https_url(port: int) -> str | None:
    """Tailscale の DNS名から https URL を組み立てる (取得できなければ None)。"""
    ts = await run_cmd("tailscale status --json 2>/dev/null", timeout=5)
    try:
        data = json.loads(ts["stdout"])
        dns = data.get("Self", {}).get("DNSName", "")
        if dns:
            hostname = dns.rstrip(".")
            return f"https://{hostname}:{port}/"
    except (json.JSONDecodeError, KeyError, AttributeError):
        pass
    return None


@app.get("/api/ventoyui/status")
async def ventoyui_status():
    """Ventoy-UI の導入状態と起動用 URL を返す。"""
    svc_enabled = await svc_is_enabled(VENTOY_UI_SERVICE)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (VENTOY_UI_DIR, VENTOY_UI_LEGACY_DIR)
    ])
    installed = svc_enabled or any(r["returncode"] == 0 for r in checks)

    active = ""
    if installed:
        active = "active" if await svc_is_active(VENTOY_UI_SERVICE) else "inactive"

    url = await _tailscale_https_url(VENTOY_UI_PORT) if installed else None
    return {"installed": installed, "active": active, "url": url, "port": VENTOY_UI_PORT}


@app.post("/api/ventoyui/install")
async def ventoyui_install():
    """同梱ソースから Ventoy-UI をインストール/更新する (外部リポジトリ不使用)。"""
    logs: list[str] = []
    if not (VENTOY_UI_SRC / "app.py").is_file():
        return {"success": False, "message": "同梱の Ventoy-UI ソースが見つかりません"}
    # _sudo() は先頭のコマンドにしか sudo を付けないため、複合コマンド全体を
    # 包むと mkdir だけが root 所有ディレクトリを作成し、sudo なしの cp が
    # 書き込めずに失敗する (初回インストール時)。そのため各コマンドを個別に
    # sudo し、配置後にプライマリユーザーへ所有権を戻す。これにより、過去の
    # 失敗で root 所有のまま残った配置先でも再試行で配置できる。
    _username, _home, _shell = get_primary_user()
    try:
        _pw = pwd.getpwnam(_username)
        _owner = f"{_pw.pw_uid}:{_pw.pw_gid}"
    except KeyError:
        _owner = _username
    r = await run_cmd(
        f"{_sudo(f'mkdir -p {shlex.quote(str(VENTOY_UI_DIR))}')}"
        f" && {_sudo(f'cp -a {shlex.quote(str(VENTOY_UI_SRC))}/. {shlex.quote(str(VENTOY_UI_DIR))}/')}"
        f" && {_sudo(f'chown -R {shlex.quote(_owner)} {shlex.quote(str(VENTOY_UI_DIR))}')}"
        f" && {_sudo(f'chown {shlex.quote(_owner)} {shlex.quote(str(VENTOY_UI_DIR.parent))}')}",
        timeout=300,
    )
    logs.append((r["stdout"] or r["stderr"]).strip())
    if r["returncode"] != 0:
        return {"success": False,
                "message": f"ソースの配置に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}

    # runit サービス定義 (/etc/sv/ventoy-ui/run) を生成して有効化する。
    # 同梱 ventoy-ui.service と同様に USB 書き込みのため root で起動する。
    run_content = (
        "#!/bin/sh\n"
        "exec 2>&1\n"
        f"cd {shlex.quote(str(VENTOY_UI_DIR))}\n"
        f"exec /usr/bin/python3 {shlex.quote(str(VENTOY_UI_DIR / 'app.py'))} >>/var/log/ventoy-ui.log 2>&1\n"
    )
    sv_def = os.path.join(RUNIT_SV_DIR, VENTOY_UI_SERVICE)
    run_path = os.path.join(sv_def, "run")
    r = await run_cmd(
        f"{_sudo('mkdir -p ' + shlex.quote(sv_def))}"
        f" && printf %s {shlex.quote(run_content)} | {_sudo('tee ' + shlex.quote(run_path))} >/dev/null"
        f" && {_sudo('chmod 755 ' + shlex.quote(run_path))}",
        timeout=60,
    )
    if r["returncode"] != 0:
        return {"success": False,
                "message": f"runit サービス定義の作成に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}
    r = await svc_enable(VENTOY_UI_SERVICE, timeout=120)
    if r["stdout"].strip():
        logs.append(r["stdout"].strip()[-1000:])
    if not r.get("success") and r.get("returncode", 1) != 0:
        return {"success": False,
                "message": f"サービス登録に失敗しました: {(r.get('stderr') or r.get('stdout') or '').strip()[:500]}"}

    # Tailscale Serve で https 公開する (既存の Serve 設定は残したまま追加。失敗しても導入自体は成功扱い)
    ts = await run_cmd(
        f"tailscale serve --bg --https={VENTOY_UI_PORT} http://127.0.0.1:{VENTOY_UI_PORT} 2>&1",
        timeout=30,
    )
    tail = (ts["stdout"] or ts["stderr"] or "").strip()[-500:]
    if tail:
        logs.append(tail)

    url = await _tailscale_https_url(VENTOY_UI_PORT)
    msg = "Ventoy-UI をインストールしました。"
    if url:
        msg += f" 「起動」ボタンで開けます ({url})"
    detail = "\n".join(l for l in logs if l).strip()[-2000:]
    return {"success": True, "message": msg, "url": url, "output": detail}


# ============================================================
# 8.5b Webアプリ: OpenCode Desktop のペアリングリンク / パスワード
# ============================================================
# antiX での導入は記事 (https://hirogura.com/post/75470) の手順に沿い、
# runit サービス (/etc/service/opencode) + Tailscale Serve (HTTPS:3379)
# で公開する。インストール自体はターミナルから同梱手順で実行する。
# ここでは状態参照 (ユーザー解決 / URL / パスワード / ペアリンク発行 /
# サービス再起動) と健全化 (応答しないサービスの自動再起動、旧 run
# スクリプトの自動移行) を扱う。秘密情報はログに出さず UI にだけ返す。
OPENCODE_DESKTOP_SERVE_PORT = 3379
OPENCODE_DESKTOP_LOCAL_PORT = 49374
# runit サービス (/etc/sv/opencode/run) の版マーカー。旧形式のスクリプトを
# 検出してウォッチドッグ版へ自動移行するために使う (static/app.js と共通)。
OPENCODE_DESKTOP_RUN_MARKER = "# antixui-managed v2"
_OPENCODE_DESKTOP_LOCK = asyncio.Lock()


def _opencode_desktop_run_script(username: str, home: str, uid: int) -> str:
    """OpenCode Desktop の runit 用 run スクリプトを返す (要バリデーション済み入力)。

    記事の手順のスクリプトとの違い:
    - XDG_RUNTIME_DIR を未ログイン時でも用意する (自動起動時に環境が揃わず
      固まる問題を避ける) ほか、D-Bus ソケットがあればセッションを指定する。
    - ポートを握る既存インスタンスが健全なら引き継ぎ待ち、応答しない場合は
      プロセスを確認のうえ終了させて引き継ぐ。
    - 自分の子プロセス (serve --service) を背景起動して HTTP 応答を監視し、
      起動後も応答しなければ再起動する (手動「再起動」なしで回復する)。
    static/app.js の installOpenCodeDesktop() が生成するスクリプトと同内容。
    """
    lines = [
        "#!/bin/sh",
        OPENCODE_DESKTOP_RUN_MARKER + ": OpenCode Desktop の runit サービス (起動監視 + 自動復旧)",
        "# 従来の「ポートが空くまで待って exec」は、応答しない既存プロセスや",
        "# 待ち受けないまま固まった子プロセスを回復できず、再起動のたびに",
        "# UI の「再起動」ボタンが必要になっていた。子プロセスを背景起動して",
        "# HTTP 応答を監視し、異常時は終了させて再起動することで自己回復させる。",
        "exec 2>&1",
        f"export HOME={home}",
        'export PATH="$HOME/.opencode/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"',
        f"U_UID={uid}",
        f"U_NAME={username}",
        'RT="/run/user/$U_UID"',
        'if [ ! -d "$RT" ]; then',
        'mkdir -p "$RT" 2>/dev/null && chown "$U_NAME:$U_NAME" "$RT" 2>/dev/null || true',
        "fi",
        'export XDG_RUNTIME_DIR="$RT"',
        '[ -S "$RT/bus" ] && export DBUS_SESSION_BUS_ADDRESS="unix:path=$RT/bus"',
        f"BIN={home}/.opencode/bin/opencode",
        'if [ ! -x "$BIN" ]; then',
        'for c in "$HOME/.local/bin/opencode" /usr/local/bin/opencode /usr/bin/opencode; do',
        'if [ -x "$c" ]; then BIN="$c"; break; fi',
        "done",
        "fi",
        f"PORT={OPENCODE_DESKTOP_LOCAL_PORT}",
        'RPID=""',
        "on_term() {",
        'if [ -n "$RPID" ]; then',
        'kill -TERM "$RPID" 2>/dev/null',
        "_i=0",
        'while kill -0 "$RPID" 2>/dev/null && [ "$_i" -lt 5 ]; do sleep 1; _i=$((_i + 1)); done',
        "fi",
        "exit 0",
        "}",
        "trap on_term TERM INT",
        'port_listening() { ss -ltn 2>/dev/null | grep -q ":$PORT"; }',
        "http_alive() {",
        "if command -v curl >/dev/null 2>&1; then",
        'code=$(curl -s -o /dev/null -w "%{http_code}" -m 3 "http://127.0.0.1:$PORT/api/info" 2>/dev/null)',
        '[ -n "$code" ] && [ "$code" != "000" ]',
        "else",
        "port_listening",
        "fi",
        "}",
        "stop_holders() {",
        'for p in $(ss -ltnp 2>/dev/null | grep ":$PORT" | grep -o "pid=[0-9]*" | cut -d= -f2 | sort -u); do',
        'cmd=$(xargs -0 -a "/proc/$p/cmdline" echo 2>/dev/null)',
        'case "$cmd" in',
        '*opencode*serve*)',
        'echo "opencode: 応答しない既存プロセス (pid $p) を終了して引き継ぎます"',
        'kill -TERM "$p" 2>/dev/null; sleep 3; kill -0 "$p" 2>/dev/null && kill -KILL "$p" 2>/dev/null',
        ";;",
        '*) echo "opencode: ポート $PORT を使用中のプロセス (pid $p) は opencode ではないため終了しません: $cmd" ;;',
        "esac",
        "done",
        "}",
        "# 既存インスタンスがポートを握っている間は健全性を見て待つ (引き継ぎ)。",
        "# 応答しない状態が続けば終了させてから自分のインスタンスを起動する。",
        "bad=0",
        "while port_listening; do",
        "if http_alive; then bad=0; else",
        "bad=$((bad + 1))",
        'echo "opencode: ポート $PORT の既存インスタンスが応答しません ($bad/4)"',
        "fi",
        'if [ "$bad" -ge 4 ]; then stop_holders; bad=0; fi',
        "sleep 3",
        "done",
        "START=$(date +%s)",
        'setpriv --reuid="$U_NAME" --regid="$U_NAME" --clear-groups "$BIN" serve --service &',
        "RPID=$!",
        'echo "opencode: serve --service を起動しました (pid $RPID)"',
        "# 健全な時も wait でブロックせず、定期的に HTTP 応答を確認し続ける",
        "# (子プロセスが固まっても検知して再起動できるようにする)。",
        "bad_since=0",
        "while :; do",
        'if ! kill -0 "$RPID" 2>/dev/null; then',
        'wait "$RPID"; rc=$?',
        'echo "opencode: serve --service が終了しました (rc=$rc)"',
        "now=$(date +%s)",
        "if [ $((now - START)) -lt 5 ]; then sleep 5; fi",
        'exit "$rc"',
        "fi",
        "if http_alive; then",
        "bad_since=0",
        "else",
        "now=$(date +%s)",
        'if [ "$bad_since" = "0" ]; then bad_since=$now; fi',
        'if [ $((now - bad_since)) -ge 45 ]; then',
        'echo "opencode: 45秒以上応答がないため再起動します (pid $RPID)"',
        'kill -TERM "$RPID" 2>/dev/null; sleep 5',
        'kill -0 "$RPID" 2>/dev/null && kill -KILL "$RPID" 2>/dev/null',
        'wait "$RPID" 2>/dev/null',
        "exit 1",
        "fi",
        "fi",
        "sleep 3",
        "done",
    ]
    return "\n".join(lines) + "\n"


def _opencode_desktop_healthy_sync(timeout: float = 2.0) -> bool:
    """127.0.0.1:49374 が HTTP 応答を返すか (401 等のエラー応答も生存扱い)。"""
    req = urllib.request.Request(
        f"http://127.0.0.1:{OPENCODE_DESKTOP_LOCAL_PORT}/api/info", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1)
        return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


async def _opencode_desktop_healthy() -> bool:
    return await asyncio.to_thread(_opencode_desktop_healthy_sync)


async def _opencode_desktop_wait_healthy(seconds: int = 25) -> bool:
    for _ in range(seconds):
        if await _opencode_desktop_healthy():
            return True
        await asyncio.sleep(1)
    return await _opencode_desktop_healthy()


async def _opencode_desktop_restart_service() -> dict:
    """OpenCode サービスを再起動する (runit があればそちら、無ければ CLI)。"""
    username, home, _shell = get_primary_user()
    if os.path.lexists("/etc/service/opencode"):
        r = await run_cmd(
            f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} restart opencode", timeout=60)
        output = (r["stdout"] or r["stderr"] or "").strip()[-500:]
        if r["returncode"] != 0:
            return {"success": False, "message": output or "OpenCodeサービスの再起動に失敗しました。", "output": output}
        return {"success": True, "message": "OpenCodeサービスを再起動しました。", "output": output}
    opencode = _opencode_bin()
    r = await run_cmd(_as_user_cmd(username, f"{opencode} service restart"),
                      timeout=60, extra_env={"HOME": home})
    output = (r["stdout"] or r["stderr"] or "").strip()[-500:]
    if r["returncode"] != 0:
        return {"success": False, "message": output or "OpenCodeサービスの再起動に失敗しました。", "output": output}
    return {"success": True, "message": "OpenCodeサービスを再起動しました。", "output": output}


async def _opencode_desktop_kill_wedged_holder() -> bool:
    """49374 を握っていて HTTP 応答しない opencode プロセスを終了する (あったか)。"""
    r = await run_cmd(
        f"ss -ltnp 'sport = :{OPENCODE_DESKTOP_LOCAL_PORT}' 2>/dev/null", timeout=10)
    killed = False
    for pid in sorted(set(re.findall(r"pid=(\d+)", r["stdout"] or ""))):
        cmd_r = await run_cmd(f"xargs -0 -a /proc/{pid}/cmdline echo 2>/dev/null", timeout=5)
        cmd = cmd_r["stdout"] or ""
        if "opencode" in cmd and "serve" in cmd:
            await run_cmd(
                f"kill -TERM {pid} 2>/dev/null; sleep 3; "
                f"kill -0 {pid} 2>/dev/null && kill -KILL {pid} 2>/dev/null; true",
                timeout=15)
            killed = True
    return killed


async def _ensure_opencode_desktop_healthy_locked() -> bool:
    """runit 導入済みなら健全性を確認し、固まっていれば再起動して回復させる。"""
    if not os.path.lexists("/etc/service/opencode"):
        return await _opencode_desktop_healthy()
    if await _opencode_desktop_healthy():
        return True
    res = await _opencode_desktop_restart_service()
    if res.get("success") and await _opencode_desktop_wait_healthy(25):
        return True
    if await _opencode_desktop_kill_wedged_holder():
        res = await _opencode_desktop_restart_service()
        if res.get("success") and await _opencode_desktop_wait_healthy(25):
            return True
    return await _opencode_desktop_healthy()


async def _write_opencode_desktop_run_script(username: str, home: str, uid: int) -> bool:
    """ウォッチドッグ版 run スクリプトを /etc/sv/opencode/run へ原子的に配置する。"""
    run_path = "/etc/sv/opencode/run"
    tmp_path = run_path + ".antixui-tmp"
    content = _opencode_desktop_run_script(username, home, uid)
    # 実行中の sh は旧 inode を保持するため、tmp へ書いて mv で原子的に置き換える
    r = await run_cmd(
        f"{_sudo('mkdir -p /etc/sv/opencode/log/main')}"
        f" && printf %s {shlex.quote(content)} | {_sudo('tee ' + shlex.quote(tmp_path))} >/dev/null"
        f" && {_sudo('chmod 755 ' + shlex.quote(tmp_path))}"
        f" && {_sudo('mv ' + shlex.quote(tmp_path) + ' ' + shlex.quote(run_path))}",
        timeout=30,
    )
    if r["returncode"] != 0:
        await run_cmd(_sudo(f"rm -f {shlex.quote(tmp_path)}"), timeout=10)
        return False
    return True


async def _migrate_opencode_desktop_run_script() -> bool:
    """旧形式の run スクリプトをウォッチドッグ版へ置き換える (1回だけ・再起動付き)。"""
    run_path = "/etc/sv/opencode/run"
    try:
        current = Path(run_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if OPENCODE_DESKTOP_RUN_MARKER in current:
        return False
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return False
    if username == "root" or uid < 1000:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._-]+", username) \
            or not re.fullmatch(r"/[A-Za-z0-9._/-]+", home):
        return False
    if not await _write_opencode_desktop_run_script(username, home, uid):
        return False
    await _opencode_desktop_restart_service()
    await _opencode_desktop_wait_healthy(25)
    return True


async def _ensure_opencode_desktop_ready() -> bool:
    """run スクリプトの移行と健全化を直列に行う (「開く」/ペア発行前など)。"""
    async with _OPENCODE_DESKTOP_LOCK:
        await _migrate_opencode_desktop_run_script()
        return await _ensure_opencode_desktop_healthy_locked()


async def _opencode_desktop_serve_configured() -> bool:
    """Tailscale Serve の 3379 番が設定されているか (設定先は問わない)。"""
    ts = await run_cmd("tailscale serve status --json 2>/dev/null", timeout=5)
    try:
        cfg = json.loads(ts["stdout"])
        tcp = (cfg.get("TCP") or {}).get(str(OPENCODE_DESKTOP_SERVE_PORT))
        web = any(f":{OPENCODE_DESKTOP_SERVE_PORT}" in name
                  for name in (cfg.get("Web") or {}))
        return bool(tcp or web)
    except (json.JSONDecodeError, AttributeError, TypeError):
        return False


async def _ensure_opencode_desktop_serve() -> tuple[bool, str]:
    """3379 番の Serve を 49374 へ向けて設定する (冪等)。戻り値は (成功, 失敗時の詳細)。

    インストールはターミナルで実行するため、処理の途中で閉じられたり失敗したり
    すると Serve だけ未設定のまま残ることがある (「開く」で初めて分かる)。
    そのため URL 取得やペア発行の前にここで設定し直す。
    """
    if await _opencode_desktop_serve_configured():
        return True, ""
    cmd = (f"{_sudo('tailscale serve --bg')} --https={OPENCODE_DESKTOP_SERVE_PORT} "
           f"http://127.0.0.1:{OPENCODE_DESKTOP_LOCAL_PORT}")
    r = await run_cmd(cmd, timeout=30)
    if r["returncode"] == 0 and await _opencode_desktop_serve_configured():
        return True, ""
    detail = ((r["stderr"] or r["stdout"] or "").strip().splitlines() or [""])[-1]
    return False, detail


def _as_user_cmd(username: str, cmd: str) -> str:
    """プライマリユーザーとしてコマンドを実行する文字列を作る。

    antiX-UI 自体はプライマリユーザーで起動するため通常はそのまま実行し、
    root で起動している環境でのみ sudo -u へ切り替える。
    """
    if IS_ROOT:
        return f"sudo -u {shlex.quote(username)} {cmd}"
    return cmd


@app.get("/api/opencode-desktop/user")
async def opencode_desktop_user():
    """OpenCode サービスを起動すべきプライマリユーザーを返す。

    root で起動すると 49374 を root が占有し、ユーザーの OpenCode Desktop が
    接続できなくなる (「このサーバーにアクセスできません」) ため、
    インストール側では必ずここで解決したユーザーを使う。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。root で起動しないためインストールを中止します。"}
    runtime = f"/run/user/{uid}"
    return {"success": True, "username": username, "home": home, "uid": uid,
            "runtime_dir": runtime if os.path.isdir(runtime) else ""}


def _opencode_bin() -> str:
    """service / pair に対応する opencode を解決して返す。

    antiX では公式インストーラ導入先 (~/.opencode/bin/opencode) を優先し、
    次に /usr/bin/opencode、最後に PATH 上の opencode を使う。
    service サブコマンドが使えるものだけを採用する。
    """
    _username, _home, _shell = get_primary_user()
    candidates = [os.path.join(_home, ".opencode", "bin", "opencode"), "/usr/bin/opencode"]
    found = shutil.which("opencode")
    if found and found not in candidates:
        candidates.append(found)
    for candidate in candidates:
        if not os.access(candidate, os.X_OK):
            continue
        try:
            probe = subprocess.run(
                [candidate, "service", "--help"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return shlex.quote(candidate)
    return "opencode"


@app.post("/api/opencode-desktop/install")
async def opencode_desktop_install():
    """OpenCode Desktop を導入する (CLI導入・runit登録・Serve公開・起動確認)。

    以前はターミナルへスクリプトを貼り付けて実行していたが、途中で中断すると
    サービスが登録されないまま残るため、バックエンドで完結させる。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。root で起動しないためインストールを中止します。"}
    if not re.fullmatch(r"[A-Za-z0-9._-]+", username) \
            or not re.fullmatch(r"/[A-Za-z0-9._/-]+", home):
        return {"success": False, "message": "プライマリユーザーの情報が想定外です。インストールを中止します。"}
    async with _OPENCODE_DESKTOP_LOCK:
        bin_path = os.path.join(home, ".opencode", "bin", "opencode")
        if not os.access(bin_path, os.X_OK) and not shutil.which("opencode"):
            r = await run_cmd(
                "curl -fsSL https://opencode.ai/v2/install | bash", timeout=300,
                extra_env={"HOME": home,
                           "PATH": f"{home}/.opencode/bin:{home}/.local/bin:/usr/local/bin:/usr/bin:/bin"})
            if r["returncode"] != 0:
                detail = ((r["stderr"] or r["stdout"] or "").strip()[-500:])
                return {"success": False, "message": f"OpenCode CLI の導入に失敗しました。{detail}"}
        await run_cmd(_sudo(f"tailscale set --operator={shlex.quote(username)}"), timeout=30)
        if not await _write_opencode_desktop_run_script(username, home, uid):
            return {"success": False,
                    "message": "runit サービス定義 (/etc/sv/opencode/run) の作成に失敗しました。"}
        log_content = "#!/bin/sh\nexec svlogd -tt ./main\n"
        log_r = await run_cmd(
            f"printf %s {shlex.quote(log_content)} | {_sudo('tee /etc/sv/opencode/log/run')} >/dev/null"
            f" && {_sudo('chmod 755 /etc/sv/opencode/log/run')}", timeout=30)
        if log_r["returncode"] != 0:
            return {"success": False,
                    "message": "runit ログサービス定義 (/etc/sv/opencode/log/run) の作成に失敗しました。"}
        # 実ディレクトリが残っていると ln -sfn が内側へリンクを作ってしまうため先に取り除く
        r = await run_cmd(
            _sudo("sh -c " + shlex.quote(
                "if [ -e /etc/service/opencode ] && [ ! -L /etc/service/opencode ]; "
                "then rm -rf /etc/service/opencode; fi"))
            + " && " + _sudo("ln -sfn /etc/sv/opencode /etc/service/opencode"), timeout=30)
        if r["returncode"] != 0:
            return {"success": False, "message": "runit サービスの有効化に失敗しました。"}
        # runsvdir が supervise/ok を作るまで待ってから再起動する (supervise は root 700 のため sudo で確認)
        for _ in range(15):
            t = await run_cmd(_sudo("test -e /etc/service/opencode/supervise/ok"), timeout=10)
            if t["returncode"] == 0:
                break
            await asyncio.sleep(1)
        res = await _opencode_desktop_restart_service()
        if not res.get("success"):
            await asyncio.sleep(2)
            res = await _opencode_desktop_restart_service()
        healthy = await _opencode_desktop_wait_healthy(30) if res.get("success") else False
        ok, detail = await _ensure_opencode_desktop_serve()
        url = await _tailscale_https_url(OPENCODE_DESKTOP_SERVE_PORT)
        msg = "OpenCode Desktopをインストールしました。"
        if healthy:
            msg += "起動を確認しました。"
        else:
            msg += "まだ応答が確認できません。数十秒待ってから「開く」を試してください (自動で復旧します)。"
        if not ok:
            msg += f" ただし Tailscale Serve の設定に失敗しました: {detail}"
        return {"success": True, "message": msg, "url": url, "healthy": healthy}


@app.post("/api/opencode-desktop/pair")
async def opencode_desktop_pair():
    """Web UI サインイン用のペアリングリンクを発行する (1回限り・5分で失効)。"""
    username, home, _shell = get_primary_user()
    ok, detail = await _ensure_opencode_desktop_serve()
    if not ok:
        message = (f"Tailscale Serve の {OPENCODE_DESKTOP_SERVE_PORT} 番を設定できませんでした。"
                   f"手動で `sudo tailscale serve --bg --https={OPENCODE_DESKTOP_SERVE_PORT} "
                   f"http://127.0.0.1:{OPENCODE_DESKTOP_LOCAL_PORT}` を実行するか、"
                   "「OpenCode Desktopをインストール」を再実行してください。")
        if detail:
            message += f" ({detail})"
        return {"success": False, "message": message}
    base = await _tailscale_https_url(OPENCODE_DESKTOP_SERVE_PORT)
    if not base:
        return {"success": False,
                "message": "Tailscale のホスト名を取得できませんでした。Tailscale の接続を確認してください。"}
    base = base.rstrip("/")
    # サービスが導入済みなら健全性を確認し、固まっていれば自動で再起動してから発行する
    if os.path.lexists("/etc/service/opencode") and not await _ensure_opencode_desktop_ready():
        return {"success": False,
                "message": "OpenCodeサービスが応答しませんでした (自動再起動を試みましたが回復しませんでした)。"
                           "「再起動」ボタンを押すか、しばらく待ってから再試行してください。"}
    opencode = _opencode_bin()
    r = await run_cmd(
        _as_user_cmd(username, f"{opencode} pair --url {shlex.quote(base)}"),
        timeout=30, extra_env={"HOME": home},
    )
    combined = ((r["stdout"] or "") + "\n" + (r["stderr"] or "")).strip()
    urls = re.findall(r"https?://[^\s'\"<>]+", combined)
    if r["returncode"] == 0 and urls:
        # トークン付きリンクはベース URL より長いため、最長のものを採用する。
        link = max(urls, key=len).rstrip(".,;)")
        return {"success": True, "link": link}
    return {"success": False, "message": combined[-500:] or "ペアリングリンクを取得できませんでした"}


@app.get("/api/opencode-desktop/password")
async def opencode_desktop_password():
    """service.json に保存された自動生成パスワードを返す。"""
    username, home, _shell = get_primary_user()
    path = os.path.join(home, ".config", "opencode", "service.json")
    r = await run_cmd(_as_user_cmd(username, f"cat {shlex.quote(path)}"),
                      timeout=10, extra_env={"HOME": home})
    if r["returncode"] != 0:
        return {"success": False,
                "message": "service.json が見つかりません。OpenCode Desktop をインストールしてサービスを起動してください。"}
    try:
        password = json.loads(r["stdout"])["password"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return {"success": False, "message": "service.json からパスワードを取得できませんでした。"}
    if not isinstance(password, str) or not password:
        return {"success": False, "message": "パスワードが設定されていません。"}
    return {"success": True, "password": password}


@app.get("/api/opencode-desktop/url")
async def opencode_desktop_url():
    """Tailscale Serve 経由の OpenCode Web UI URL を返す。

    Serve が未設定のときに URL だけ返すと、ブラウザで
    「このサーバーにアクセスできません」になって原因が分からないため、
    未設定なら設定し直してから URL を返す。
    """
    ok, detail = await _ensure_opencode_desktop_serve()
    if not ok:
        message = (f"Tailscale Serve の {OPENCODE_DESKTOP_SERVE_PORT} 番を設定できませんでした。"
                   f"手動で `sudo tailscale serve --bg --https={OPENCODE_DESKTOP_SERVE_PORT} "
                   f"http://127.0.0.1:{OPENCODE_DESKTOP_LOCAL_PORT}` を実行するか、"
                   "「OpenCode Desktopをインストール」を再実行してください。")
        if detail:
            message += f" ({detail})"
        return {"success": False, "message": message}

    # サービスが固まっている場合はここで自動再起動してから URL を返す
    # (「開く」を押すだけで接続できるようにする。健全なら即座に戻る)
    await _ensure_opencode_desktop_ready()

    url = await _tailscale_https_url(OPENCODE_DESKTOP_SERVE_PORT)
    if not url:
        return {"success": False,
                "message": "Tailscale のホスト名を取得できませんでした。Tailscale の接続を確認してください。"}
    return {"success": True, "url": url}


@app.post("/api/opencode-desktop/restart")
async def opencode_desktop_restart():
    """OpenCode のバックグラウンドサービスを再起動し、HTTP 応答するまで確認する。"""
    async with _OPENCODE_DESKTOP_LOCK:
        await _migrate_opencode_desktop_run_script()
        res = await _opencode_desktop_restart_service()
        if not res.get("success"):
            return {"success": False,
                    "message": res.get("message") or "OpenCodeサービスの再起動に失敗しました。",
                    "output": res.get("output", "")}
        healthy = await _opencode_desktop_wait_healthy(25)
        if not healthy and await _opencode_desktop_kill_wedged_holder():
            # 応答しない既存プロセスがポートを握っていた場合は終了させて再起動し直す
            res2 = await _opencode_desktop_restart_service()
            if res2.get("success"):
                healthy = await _opencode_desktop_wait_healthy(25)
        message = "OpenCodeサービスを再起動しました。"
        if not healthy:
            message += " (まだ応答がありません。しばらく待ってから「開く」を試してください)"
        return {"success": True, "message": message, "output": res.get("output", "")}


@app.post("/api/opencode-desktop/headless-script")
async def opencode_headless_script():
    """ヘッドレスブラウザの設定スクリプトを /tmp/opencode へ配置する。

    バックエンドがリポジトリのファイルを読み、実行ユーザーの所有物として置く。
    """
    username, _home, _shell = get_primary_user()
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "headless_browser.py")
    dest_dir = "/tmp/opencode"
    dest = os.path.join(dest_dir, "headless_browser.py")
    try:
        with open(src, "r", encoding="utf-8") as f:
            content = f.read()
        os.makedirs(dest_dir, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)
        pw = pwd.getpwnam(username)
        os.chown(dest, pw.pw_uid, pw.pw_gid)
        os.chmod(dest, 0o644)
    except (OSError, KeyError) as e:
        return {"success": False, "message": f"設定スクリプトを配置できませんでした: {e}"}
    return {"success": True, "path": dest}


# ============================================================
# 8.5c デスクトップアプリ: DeepAI Code (公式 .deb: deepai-code-desktop)
# ============================================================
# OpenCode Desktop とは異なり Web UI / serve モードを持たない Electron
# デスクトップアプリのため、Tailscale Serve では公開せず、このPCの
# デスクトップセッションで起動する。導入は公式 .deb
# (deepai-code-desktop。バイナリは /opt/DeepAI Code/deepai-code で、
# postinst が /usr/bin/deepai-code へ alternatives 登録する) を
# ターミナルでダウンロードして行う (static/app.js の installDeepAICode。
# latest-linux.yml の SHA512 で検証してから apt で導入する)。
DEEPAI_CODE_PACKAGES = ("deepai-code-desktop", "deepai-code")
DEEPAI_CODE_LOG = "/tmp/antixui-deepai-code.log"
_DESKTOP_ENV_KEYS = (
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "XDG_DATA_DIRS",
)


def _deepai_code_binary() -> str | None:
    """DeepAI Code の実行ファイルを解決する (公式 .deb の配置先を優先)。"""
    for candidate in ("/usr/bin/deepai-code", "/opt/DeepAI Code/deepai-code",
                      "/opt/deepai-code/deepai-code"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("deepai-code")


def _detect_desktop_session(uid: int) -> dict[str, str] | None:
    """指定 UID のデスクトップセッション環境を /proc から検出する。

    antiX-UI のプロセスには DISPLAY 等が引き継がれないため、ログイン中の
    ユーザープロセスの environ から引く (selfcode と同じ方式)。
    複数の候補があれば、環境変数の揃ったものを優先する。
    値は返却用ではなく起動コマンド組み立て専用とし、API では返さない。
    """
    best: dict[str, str] | None = None
    best_score = -1
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                entries = f.read().split(b"\0")
        except OSError:
            continue
        env: dict[str, str] = {}
        for entry in entries:
            key, sep, value = entry.partition(b"=")
            if sep:
                env[key.decode("utf-8", errors="replace")] = \
                    value.decode("utf-8", errors="replace")
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            continue
        if not env.get("XDG_RUNTIME_DIR"):
            continue
        picked = {k: env[k] for k in _DESKTOP_ENV_KEYS
                  if env.get(k) and "\n" not in env[k] and "\r" not in env[k]}
        score = len(picked)
        if score > best_score:
            best, best_score = picked, score
    return best


async def _deepai_code_running() -> bool:
    """DeepAI Code のメインプロセスが動いているか (pgrep -x で自己一致を避ける)。"""
    r = await run_cmd("pgrep -x deepai-code >/dev/null 2>&1", timeout=5)
    return r["returncode"] == 0


@app.get("/api/deepai-code/status")
async def deepai_code_status():
    """DeepAI Code の導入状態・バージョン・起動可否を返す。"""
    binary = _deepai_code_binary()
    installed = binary is not None
    version = ""
    for package in DEEPAI_CODE_PACKAGES:
        r = await run_cmd(
            f"dpkg-query -W -f='${{Version}}' {shlex.quote(package)} 2>/dev/null",
            timeout=10)
        if r["returncode"] == 0 and r["stdout"].strip():
            installed = True
            version = r["stdout"].strip()
            break
    running = await _deepai_code_running() if installed else False

    username, _home, _shell = get_primary_user()
    desktop_available = False
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        uid = -1
    if uid >= 1000:
        desktop_available = _detect_desktop_session(uid) is not None
    return {
        "installed": installed,
        "version": version,
        "path": binary or "",
        "running": running,
        "desktop_available": desktop_available,
    }


@app.post("/api/deepai-code/open")
async def deepai_code_open():
    """DeepAI Code をプライマリユーザーのデスクトップセッションで起動する。"""
    binary = _deepai_code_binary()
    if not binary:
        return {"success": False,
                "message": "DeepAI Code はまだインストールされていません。"
                           "「DeepAI Codeをインストール」を押してください。"}
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。"
                           "root ではデスクトップアプリを起動しないため中止します。"}
    session_env = _detect_desktop_session(uid)
    if not session_env:
        return {"success": False,
                "message": "デスクトップセッションが見つかりませんでした。"
                           "このPCにログイン中のデスクトップがないと起動できません。"
                           "デスクトップにログインしてから再度お試しください。"}

    env_assign = " ".join(
        f"{key}={shlex.quote(value)}" for key, value in sorted(session_env.items())
    )
    inner = (
        f"env HOME={shlex.quote(home)} {env_assign} "
        f"nohup {shlex.quote(binary)} >>{shlex.quote(DEEPAI_CODE_LOG)} 2>&1 </dev/null &"
    )
    r = await run_cmd(_as_user_cmd(username, inner), timeout=10,
                      extra_env={"HOME": home})
    if r["returncode"] != 0:
        detail = (r["stderr"] or r["stdout"] or "").strip()[-300:]
        return {"success": False,
                "message": f"DeepAI Code の起動に失敗しました: {detail}"}

    # Electron のメインプロセスができるまで少し待つ (既に動いていれば即成功)。
    for _ in range(10):
        if await _deepai_code_running():
            return {"success": True,
                    "message": "DeepAI Code をこのPCのデスクトップで起動しました。"
                               "画面は実機、または「リモート操作」タブの noVNC で確認できます。"}
        await asyncio.sleep(0.5)

    tail = ""
    log_r = await run_cmd(f"tail -c 500 {shlex.quote(DEEPAI_CODE_LOG)} 2>/dev/null",
                          timeout=5)
    if log_r["returncode"] == 0:
        tail = log_r["stdout"].strip()[-300:]
    msg = "DeepAI Code の起動を確認できませんでした。ログを確認してください。"
    if tail:
        msg += f"\n{tail}"
    return {"success": False, "message": msg}


# ============================================================
# 8.5d Webアプリ: VNC同時表示 (このPCの画面を右側に同時表示)
# ============================================================
# OpenCode Web (ブラウザ版) では GUI プラグインが実行されないため、
# 「OpenCode (左) + このPCの画面 (右)」の分割ページを noVNC の
# Web ルート (/usr/share/novnc/screen.html) に置いて表示する。
# バックエンドは実画面 :0 を配信する x11vnc (127.0.0.1:5900) と
# websockify/noVNC (127.0.0.1:6081) の2本の runit サービスで、
# Tailscale Serve (HTTPS:6081) でテールネット内のみ公開する。
# ポートは VM Manager の websockify (127.0.0.1:6080、token 必須) と分ける。
# 6080 で共用すると、先に bind した方が HTTP 配信を奪い、後から起動した側が
# "Address already in use" で再起動ループになる。VM Manager 側の websockify は
# token 無しの接続を即切断するため、noVNC では「サーバへの接続に失敗しました」
# になる (分割ページ自体は同じ /usr/share/novnc から返るため一見開ける)。
# 分割ページ本体は同梱の static/vnc-screen.html を配置する。
# いずれも冪等で、初回はパッケージ導入から行う。
VNC_SERVE_PORT = 6081
# 旧設定 (6080) の Tailscale Serve 公開をセットアップ時に片付けるための番号
VNC_LEGACY_SERVE_PORT = 6080
VNC_RFB_PORT = 5900
VNC_SCREEN_NAME = "screen.html"
_OPENCODE_VNC_LOCK = asyncio.Lock()


def _vnc_x11vnc_run_script(username: str, home: str) -> str:
    """実画面 (:0) を localhost:5900 で配信する x11vnc の run スクリプト (要バリデーション済み入力)。"""
    lines = [
        "#!/bin/sh",
        "# antixui-managed: VNC同時表示用 x11vnc (実画面 :0 を localhost のみで配信)",
        "exec 2>&1",
        f"export HOME={home}",
        "# X (:0) が上がるまで待つ",
        "while [ ! -S /tmp/.X11-unix/X0 ]; do sleep 2; done",
        "sleep 2",
        # ログは x11vnc の -o ではなく exec 2>&1 経由で runit の svlogd へ出す。
        # -o /var/log/x11vnc.log だと setpriv で権限を落とした後に x11vnc が
        # そのファイルを開こうとして Permission denied で即終了し、runit の
        # 再起動ループになった (5900 が開かず noVNC が接続失敗になる)。
        f"exec setpriv --reuid={username} --regid={username} --init-groups --inh-caps=-all "
        f"env DISPLAY=:0 XAUTHORITY={home}/.Xauthority "
        f"/usr/bin/x11vnc -display :0 -localhost -forever -shared -nopw "
        f"-rfbport {VNC_RFB_PORT} -quiet",
    ]
    return "\n".join(lines) + "\n"


def _vnc_novnc_run_script(username: str, home: str) -> str:
    """websockify/noVNC (127.0.0.1:6081 -> 5900) の run スクリプト (要バリデーション済み入力)。"""
    lines = [
        "#!/bin/sh",
        "# antixui-managed: VNC同時表示用 websockify/noVNC (127.0.0.1:6081 から 5900 へ中継)",
        "exec 2>&1",
        f"export HOME={home}",
        # こちらも標準出力/標準エラーを runit の svlogd へ出す (ファイルへ直書きしない)
        f"exec setpriv --reuid={username} --regid={username} --init-groups --inh-caps=-all "
        f"/usr/bin/websockify --web=/usr/share/novnc "
        f"127.0.0.1:{VNC_SERVE_PORT} 127.0.0.1:{VNC_RFB_PORT}",
    ]
    return "\n".join(lines) + "\n"


async def _write_vnc_runit_service(name: str, content: str) -> bool:
    """runit サービス定義 (/etc/sv/<name>/run + log/run) を配置し有効化する (冪等)。"""
    if not re.fullmatch(r"[a-z0-9-]+", name):
        return False
    run_path = f"/etc/sv/{name}/run"
    tmp_path = run_path + ".antixui-tmp"
    log_content = "#!/bin/sh\nexec svlogd -tt ./main\n"
    # 実行中の sh は旧 inode を保持するため、tmp へ書いて mv で原子的に置き換える
    r = await run_cmd(
        f"{_sudo(f'mkdir -p /etc/sv/{name}/log/main')}"
        f" && printf %s {shlex.quote(content)} | {_sudo('tee ' + shlex.quote(tmp_path))} >/dev/null"
        f" && {_sudo('chmod 755 ' + shlex.quote(tmp_path))}"
        f" && {_sudo('mv ' + shlex.quote(tmp_path) + ' ' + shlex.quote(run_path))}"
        f" && printf %s {shlex.quote(log_content)} | {_sudo(f'tee /etc/sv/{name}/log/run')} >/dev/null"
        f" && {_sudo(f'chmod 755 /etc/sv/{name}/log/run')}"
        # 既存パスがシンボルリンクでない実ディレクトリだと ln -sfn が
        # その内側へリンクを作ってしまい旧定義が動き続けるため、先に取り除く
        f" && {_sudo('sh -c ' + shlex.quote(f'if [ -e /etc/service/{name} ] && [ ! -L /etc/service/{name} ]; then rm -rf /etc/service/{name}; fi'))}"
        f" && {_sudo(f'ln -sfn /etc/sv/{name} /etc/service/{name}')}",
        timeout=30,
    )
    if r["returncode"] != 0:
        await run_cmd(_sudo(f"rm -f {shlex.quote(tmp_path)}"), timeout=10)
        return False
    # runsvdir が supervise/ok を作るまで待つ (supervise は root 700 のため sudo で確認)
    for _ in range(15):
        t = await run_cmd(_sudo(f"test -e /etc/service/{name}/supervise/ok"), timeout=10)
        if t["returncode"] == 0:
            break
        await asyncio.sleep(1)
    return True


async def _tailscale_serve_configured(port: int) -> bool:
    """Tailscale Serve の指定ポートが設定されているか (設定先は問わない)。"""
    ts = await run_cmd("tailscale serve status --json 2>/dev/null", timeout=5)
    try:
        cfg = json.loads(ts["stdout"])
        tcp = (cfg.get("TCP") or {}).get(str(port))
        web = any(f":{port}" in name for name in (cfg.get("Web") or {}))
        return bool(tcp or web)
    except (json.JSONDecodeError, AttributeError, TypeError):
        return False


async def _ensure_tailscale_serve(port: int, target_port: int) -> tuple[bool, str]:
    """指定ポートの Serve を localhost の target_port へ向けて設定する (冪等)。"""
    if await _tailscale_serve_configured(port):
        return True, ""
    cmd = (f"{_sudo('tailscale serve --bg')} --https={port} "
           f"http://127.0.0.1:{target_port}")
    r = await run_cmd(cmd, timeout=30)
    if r["returncode"] == 0 and await _tailscale_serve_configured(port):
        return True, ""
    detail = ((r["stderr"] or r["stdout"] or "").strip().splitlines() or [""])[-1]
    return False, detail


async def _ensure_novnc_sendkey_receiver() -> bool:
    """noVNC (/usr/share/novnc/app/ui.js) へキー送信の受け側を組み込む (冪等)。

    分割ページと「リモート操作」ページの「半角/全角」ボタンは postMessage で
    keysym を渡すため、受け側が無いと効かない。novnc パッケージ更新で消えるので
    セットアップのたびに確認して、無ければアンカー行の直後に挿入する。

    受け付ける送信元は「同一オリジン」か「同一ホストの親フレーム」に限る。
    分割ページは :6081 同一オリジンで開かれるが、「リモート操作」ページの
    iframe は :6081 の別オリジン (親は antiX-UI 自身のポート) で読み込まれる
    ため、同一オリジンだけでは親画面からの送信を弾いてしまう。旧受け側
    (同一オリジンのみの判定) が既に入っている場合は、新しい判定に置換する。
    """
    ui_js = Path("/usr/share/novnc/app/ui.js")
    try:
        content = ui_js.read_text(encoding="utf-8")
    except OSError:
        return False
    old_check = "            if (e.origin !== window.location.origin) return;\n"
    new_check = """            let sameHostParent = false;
            try {
                sameHostParent = e.source === window.parent
                    && new URL(e.origin).hostname === window.location.hostname;
            } catch (err) {}
            if (e.origin !== window.location.origin && !sameHostParent) return;
"""
    if "ubuntu-novnc-send-key" in content:
        if old_check not in content:
            return True
        content = content.replace(old_check, new_check, 1)
    else:
        anchor = "        window.addEventListener('resize', UI.updateControlbarHandle);\n"
        if anchor not in content:
            return False
        receiver = anchor + """
        // 埋め込みページ (親画面) からのキー送信要求を受ける (antiX-UI 追加)。
        // 親画面の「半角/全角」ボタン等から postMessage で keysym を渡してもらい、
        // UI.sendKey でそのまま送信する。受け付けるのは同一オリジンか、同一
        // ホストの親フレーム (別ポートで埋め込む「リモート操作」ページ) からのみ。
        window.addEventListener('message', (e) => {
""" + new_check + """            if (!e.data || e.data.type !== 'ubuntu-novnc-send-key') return;
            if (typeof UI.rfb === 'undefined' || !UI.rfb) return;
            if (typeof e.data.keysym !== 'number') return;
            UI.sendKey(e.data.keysym, e.data.code || '', e.data.down);
        });
"""
        content = content.replace(anchor, receiver, 1)
    dest = str(ui_js)
    tmp_path = dest + ".antixui-tmp"
    r = await run_cmd(
        f"printf %s {shlex.quote(content)} | {_sudo('tee ' + shlex.quote(tmp_path))} >/dev/null"
        f" && {_sudo('chmod 644 ' + shlex.quote(tmp_path))}"
        f" && {_sudo('mv ' + shlex.quote(tmp_path) + ' ' + shlex.quote(dest))}",
        timeout=30,
    )
    if r["returncode"] != 0:
        await run_cmd(_sudo(f"rm -f {shlex.quote(tmp_path)}"), timeout=10)
        return False
    return True


async def _install_vnc_screen_html() -> bool:
    """同梱の分割ページ (static/vnc-screen.html) を noVNC の Web ルートへ配置する。"""
    src = BASE_DIR / "static" / "vnc-screen.html"
    try:
        content = src.read_text(encoding="utf-8")
    except OSError:
        return False
    dest = f"/usr/share/novnc/{VNC_SCREEN_NAME}"
    tmp_path = dest + ".antixui-tmp"
    r = await run_cmd(
        f"printf %s {shlex.quote(content)} | {_sudo('tee ' + shlex.quote(tmp_path))} >/dev/null"
        f" && {_sudo('chmod 644 ' + shlex.quote(tmp_path))}"
        f" && {_sudo('mv ' + shlex.quote(tmp_path) + ' ' + shlex.quote(dest))}",
        timeout=30,
    )
    if r["returncode"] != 0:
        await run_cmd(_sudo(f"rm -f {shlex.quote(tmp_path)}"), timeout=10)
        return False
    return True


def _vnc_rfb_reachable_sync(timeout: float = 2.0) -> bool:
    """127.0.0.1:5900 の x11vnc が RFB バナーを返すか。"""
    try:
        with socket.create_connection(("127.0.0.1", VNC_RFB_PORT), timeout=timeout) as sock:
            sock.settimeout(timeout)
            return sock.recv(12).startswith(b"RFB ")
    except (OSError, TimeoutError):
        return False


def _vnc_websocket_rfb_reachable_sync(timeout: float = 3.0) -> bool:
    """websockify (6081) へ token 無しで WebSocket 接続し、RFB バナーが返るか。

    HTTP 200 だけでは、同じ Web ルート (/usr/share/novnc) を配信する別プロセス
    (VM Manager の token 必須 websockify 等) が 6081 を奪った場合も「正常」に
    見えてしまう。その場合 token 無しの接続は即切断されるため、WebSocket の
    101 応答と RFB バナーまで確認することで、本サービスの websockify が
    実画面 (5900) まで中継できていることを保証する。
    """
    try:
        with socket.create_connection(("127.0.0.1", VNC_SERVE_PORT), timeout=timeout) as sock:
            sock.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode()
            req = (
                "GET / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{VNC_SERVE_PORT}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Protocol: binary\r\n"
                "\r\n"
            )
            sock.sendall(req.encode())
            buf = b""
            while b"RFB " not in buf and len(buf) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            return b"101" in buf.split(b"\r\n", 1)[0] and b"RFB " in buf
    except (OSError, TimeoutError):
        return False


async def _remove_legacy_vnc_serve() -> None:
    """旧ポート (6080) の Tailscale Serve 公開を取り除く (移行用・冪等)。

    HTTPS:6080 の "/" が 127.0.0.1:6080 (旧 VNC同時表示) を指す場合だけ外す。
    VM Manager の公開 (HTTPS:8090 の "/websockify" -> 127.0.0.1:6080) は
    ポートもパスも違うため影響しない。
    """
    ts = await run_cmd("tailscale serve status --json 2>/dev/null", timeout=5)
    try:
        cfg = json.loads(ts["stdout"])
    except (json.JSONDecodeError, TypeError):
        return
    legacy = f"http://127.0.0.1:{VNC_LEGACY_SERVE_PORT}"
    for name, web in (cfg.get("Web") or {}).items():
        if not name.endswith(f":{VNC_LEGACY_SERVE_PORT}"):
            continue
        handlers = (web or {}).get("Handlers") or {}
        root = handlers.get("/") or {}
        if root.get("Proxy") == legacy:
            await run_cmd(
                f"{_sudo('tailscale serve')} --https={VNC_LEGACY_SERVE_PORT} "
                f"--set-path=/ off",
                timeout=30,
            )
            return


def _vnc_screen_healthy_sync(timeout: float = 2.0) -> bool:
    """分割ページ (6081) が HTTP 200 を返し、WebSocket 経由で実画面に応答するか。

    以前は HTTP 200 だけを見ていたため、websockify は生きていても
    x11vnc が落ちている (5900 が閉じている) 状態を「起動を確認しました」
    と誤判定し、noVNC 側では「サーバへの接続に失敗しました」になった。
    さらに両機能が 6080 を共用していた際には、他プロセスの HTTP 200 でも
    正常と誤判定したため、WebSocket で RFB バナーまで確認する。
    """
    req = urllib.request.Request(
        f"http://127.0.0.1:{VNC_SERVE_PORT}/{VNC_SCREEN_NAME}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1)
            if resp.status != 200:
                return False
    except (urllib.error.URLError, TimeoutError, OSError):
        return False
    return _vnc_websocket_rfb_reachable_sync(timeout=max(timeout, 3.0))


@app.get("/api/opencode-desktop/vnc/status")
async def opencode_vnc_screen_status():
    """VNC同時表示の導入状態と表示 URL を返す。"""
    installed = os.path.lexists("/etc/service/x11vnc") and os.path.lexists("/etc/service/novnc")
    active = False
    if installed:
        # runit の "run:" だけでは、x11vnc の起動直後クラッシュと再起動を
        # 繰り返している状態も起動中になるため、5900 の応答も確認する。
        active = (await svc_is_active("x11vnc") and await svc_is_active("novnc")
                  and await asyncio.to_thread(_vnc_rfb_reachable_sync))
    url = None
    if installed:
        # v.6.8.3 以前の受け側 (同一オリジンのみ許可) では、別ポートで埋め込む
        # 「リモート操作」ページの親画面からの「半角/全角」送信が弾かれる。
        # セットアップを再実行しなくても直るよう、状態確認のたびに移行も
        # 確認する (移行済みならファイルを読んで即返るだけ)。
        await _ensure_novnc_sendkey_receiver()
        base = await _tailscale_https_url(VNC_SERVE_PORT)
        url = f"{base}{VNC_SCREEN_NAME}" if base else f"http://127.0.0.1:{VNC_SERVE_PORT}/{VNC_SCREEN_NAME}"
    return {"success": True, "installed": installed, "active": active, "url": url}


@app.get("/api/opencode-desktop/vnc/url")
async def opencode_vnc_screen_url():
    """VNC同時表示ページの URL を返す。

    Serve が未設定のときに URL だけ返すとブラウザで接続エラーになるため、
    未設定なら設定し直してから URL を返す (旧6080番の公開はあわせて取り除く)。
    未導入の場合は success=False で返し、ボタン側でセットアップへ誘導する。
    """
    installed = os.path.lexists("/etc/service/x11vnc") and os.path.lexists("/etc/service/novnc")
    if not installed:
        return {"success": False,
                "message": "VNC同時表示がまだセットアップされていません。"
                           "「VNC同時表示」ボタンでセットアップしてください。"}
    ok, detail = await _ensure_tailscale_serve(VNC_SERVE_PORT, VNC_SERVE_PORT)
    if not ok:
        message = (f"Tailscale Serve の {VNC_SERVE_PORT} 番を設定できませんでした。"
                   f"手動で `sudo tailscale serve --bg --https={VNC_SERVE_PORT} "
                   f"http://127.0.0.1:{VNC_SERVE_PORT}` を実行するか、"
                   "「VNC同時表示」を再実行してください。")
        if detail:
            message += f" ({detail})"
        return {"success": False, "message": message}
    await _remove_legacy_vnc_serve()
    base = await _tailscale_https_url(VNC_SERVE_PORT)
    url = f"{base}{VNC_SCREEN_NAME}" if base else f"http://127.0.0.1:{VNC_SERVE_PORT}/{VNC_SCREEN_NAME}"
    return {"success": True, "url": url}


@app.post("/api/opencode-desktop/vnc/setup")
async def opencode_vnc_screen_setup():
    """VNC同時表示を導入する (パッケージ導入・runit登録・分割ページ配置・Serve公開・起動確認)。

    画面 (実デスクトップ :0) は x11vnc が localhost:5900 で配信し、
    websockify/noVNC が 127.0.0.1:6081 で受けて Tailscale Serve (HTTPS:6081)
    でテールネット内のみ公開する。分割ページを開くと OpenCode (左) と
    このPCの画面 (右) を同時表示できる。すべて冪等。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。root で起動しないためセットアップを中止します。"}
    if not re.fullmatch(r"[A-Za-z0-9._-]+", username) \
            or not re.fullmatch(r"/[A-Za-z0-9._/-]+", home):
        return {"success": False, "message": "プライマリユーザーの情報が想定外です。セットアップを中止します。"}
    async with _OPENCODE_VNC_LOCK:
        # 1. パッケージ (x11vnc 本体と noVNC/websockify)
        if not (shutil.which("x11vnc") and shutil.which("websockify")):
            r = await run_cmd(_sudo("apt-get install -y x11vnc novnc"), timeout=900)
            if r["returncode"] != 0:
                detail = ((r["stderr"] or r["stdout"] or "").strip()[-500:])
                return {"success": False,
                        "message": f"VNC用パッケージ (x11vnc / novnc) の導入に失敗しました。{detail}"}
        await run_cmd(_sudo(f"tailscale set --operator={shlex.quote(username)}"), timeout=30)
        # 2. runit サービス2本 (定義の配置から sv 再起動まで)
        if not await _write_vnc_runit_service("x11vnc", _vnc_x11vnc_run_script(username, home)):
            return {"success": False,
                    "message": "x11vnc サービス定義 (/etc/sv/x11vnc/run) の作成に失敗しました。"}
        if not await _write_vnc_runit_service("novnc", _vnc_novnc_run_script(username, home)):
            return {"success": False,
                    "message": "novnc サービス定義 (/etc/sv/novnc/run) の作成に失敗しました。"}
        for svc in ("x11vnc", "novnc"):
            await run_cmd(f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} restart {svc}",
                          timeout=60)
        # 3. 分割ページを noVNC の Web ルートへ配置する
        #    (「半角/全角」ボタン用のキー送信受け側も ui.js へ組み込む)
        await _ensure_novnc_sendkey_receiver()
        if not await _install_vnc_screen_html():
            return {"success": False,
                    "message": f"分割ページ ({VNC_SCREEN_NAME}) を /usr/share/novnc へ配置できませんでした。"}
        # 4. Tailscale Serve で公開する (テールネットのみ)
        ok, detail = await _ensure_tailscale_serve(VNC_SERVE_PORT, VNC_SERVE_PORT)
        await _remove_legacy_vnc_serve()
        # 5. 起動確認 (分割ページと x11vnc の RFB が返るまで最大25秒待つ)
        healthy = False
        for _ in range(25):
            if await asyncio.to_thread(_vnc_screen_healthy_sync):
                healthy = True
                break
            await asyncio.sleep(1)
        base = await _tailscale_https_url(VNC_SERVE_PORT)
        url = f"{base}{VNC_SCREEN_NAME}" if base else f"http://127.0.0.1:{VNC_SERVE_PORT}/{VNC_SCREEN_NAME}"
        msg = "VNC同時表示の準備ができました。"
        if healthy:
            msg += "起動を確認しました。"
        else:
            msg += (f"まだ応答が確認できません (x11vnc:5900 / novnc:{VNC_SERVE_PORT} のいずれか)。"
                    "数十秒待ってから再度ボタンを押してください。")
        if not ok:
            msg += f" ただし Tailscale Serve の設定に失敗しました: {detail}"
        elif not base:
            msg += " (Tailscale のホスト名が取得できないため localhost の URL を返しています)"
        return {"success": True, "message": msg, "url": url, "healthy": healthy}


# --- 8.6 ノートPCで画面を閉じたときの動作設定 (antiX: acpid) ---
# antiX では systemd-logind が無いため、acpid の蓋閉じイベント
# (button/lid) で /etc/acpi/lid.sh が以下の既定動作を行う:
#   閉じる: screenblank (LOCK_SCREEN=true ならロック+消灯) の後、
#           LID_SLEEP=true ならサスペンド (失敗時のみ LID_SHUTDOWN で終了)
#   開く:   消灯解除・画面ロック解除 (xscreensaver)
# 動作 (何もしない/ロックする/シャットダウンする/サスペンドする) を
# 選べるようにするため、イベントファイルの action を antiX-UI 管理の
# スクリプト (/etc/acpi/lid-action.sh) に切り替え、動作を
# /etc/default/acpi-support の LID_ACTION で切り替える
# (イベント毎にスクリプトが読み直すため設定変更自体は再起動不要だが、
# イベントファイルの切り替え時は acpid への SIGHUP で再読込する)。
# systemd 環境では logind の HandleLidSwitch を drop-in で切り替える。
LID_DEFAULT_FILE = "/etc/default/acpi-support"
LID_EVENT_FILE = "/etc/acpi/events/lidbtn"
LID_SCRIPT_FILE = "/etc/acpi/lid-action.sh"
LID_SCRIPT_MARKER = "antixui:lid-action"
LID_STOCK_ACTION = "/etc/acpi/lid.sh"
LOGIND_LID_FILE = "/etc/systemd/logind.conf.d/10-antixui-lid-switch.conf"
_LID_KEYS = ("LID_SLEEP",)
_LID_ACTIONS = ("nothing", "lock", "shutdown", "suspend")
_LID_LABELS = {
    "nothing": "何もしない",
    "lock": "ロックする",
    "shutdown": "シャットダウンする",
    "suspend": "サスペンドする",
}

# ログイン中の X セッションにセッション終了メニューを表示するスニペット
# (電源ボタンの「メニューを表示する」で使う)。
_SHOW_EXIT_MENU_LOOP = """        shown=0
        if [ -f /usr/share/acpi-support/power-funcs ]; then
            . /usr/share/acpi-support/power-funcs
            for x in /tmp/.X11-unix/X*; do
                [ -S "$x" ] || continue
                displaynum=${x##*/X}
                DISPLAY=":$displaynum"
                export DISPLAY
                getXuser
                if [ -z "$XUSER" ] || [ -z "$XAUTHORITY" ]; then
                    continue
                fi
                if su "$XUSER" -s /bin/sh -c "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; /usr/bin/wmctrl -a 'Exit Session' 2>/dev/null || /usr/local/bin/desktop-session-exit >/dev/null 2>&1 || /usr/local/lib/desktop-session/desktop-session-exit.py >/dev/null 2>&1"; then
                    shown=1
                    break
                fi
            done
        fi
"""

_LID_SCRIPT_CONTENT = """#!/bin/sh
# antixui:lid-action (managed by antiX-UI)
# ノートPCの蓋を閉じた/開いたときの動作。/etc/default/acpi-support の
# LID_ACTION (nothing|lock|shutdown|suspend) に従う。
# 閉じる: nothing=何もしない / lock=画面ロック+消灯 /
#         shutdown=シャットダウン /
#         suspend=サスペンド (LOCK_SCREEN=true のときだけロック)
# 開く:   消灯解除・画面ロック解除 (従来の lid.sh の開く側処理を再現)
test -f /usr/share/acpi-support/power-funcs || exit 0
. /usr/share/acpi-support/power-funcs
if [ -f /usr/share/acpi-support/policy-funcs ]; then
    . /usr/share/acpi-support/policy-funcs
else
    CheckPolicy() { return 1; }
    HasDBusLogin1() { return 1; }
fi
if [ -f /etc/default/acpi-support ]; then
    . /etc/default/acpi-support
fi
[ -x /etc/acpi/local/lid.sh.pre ] && /etc/acpi/local/lid.sh.pre
if { CheckPolicy || HasDBusLogin1; }; then
    exit 0
fi
if grep -q closed /proc/acpi/button/lid/*/state 2>/dev/null; then
    case "$LID_ACTION" in
        lock)
            logger -t antixui-lid-action "Lid closed: lock screen"
            LOCK_SCREEN=true
            if [ -f /usr/share/acpi-support/screenblank ]; then
                . /usr/share/acpi-support/screenblank
            fi
            ;;
        shutdown)
            logger -t antixui-lid-action "Lid closed: shutdown"
            /sbin/shutdown -h -P now "Lid closed"
            ;;
        suspend)
            logger -t antixui-lid-action "Lid closed: suspend"
            if [ -f /usr/share/acpi-support/screenblank ]; then
                . /usr/share/acpi-support/screenblank
            fi
            if grep -qw mem /sys/power/state 2>/dev/null; then
                echo mem > /sys/power/state
            elif [ "x$LID_SHUTDOWN" = xtrue ]; then
                shutdown -P now
            fi
            ;;
        *)
            logger -t antixui-lid-action "Lid closed: nothing"
            ;;
    esac
else
    d=/tmp/.X11-unix
    for x in $d/X*; do
        [ -S "$x" ] || continue
        displaynum=${x##*/X}
        getXuser
        if [ x$XAUTHORITY != x ]; then
            export DISPLAY=":$displaynum"
            if [ x$RADEON_LIGHT = xtrue ]; then
                [ -x /usr/sbin/radeontool ] && radeontool light on
            fi
            case "$DISPLAY_DPMS" in
                xset)
                    su "$XUSER" -s /bin/sh -c "xset dpms force on"
                    ;;
                xrandr)
                    su "$XUSER" -s /bin/sh -c "xrandr --output $XRANDR_OUTPUT --auto"
                    ;;
                vbetool)
                    /usr/sbin/vbetool dpms on
                    ;;
            esac
            if pidof xscreensaver > /dev/null; then
                if on_ac_power; then
                    su "$XUSER" -s /bin/sh -c "xscreensaver-command -unthrottle"
                fi
                su "$XUSER" -s /bin/sh -c "xscreensaver-command -deactivate"
            fi
        elif [ x$DISPLAY_DPMS_NO_USER = xtrue ]; then
            if [ x$DISPLAY_DPMS = xvbetool ]; then
                [ -x /usr/sbin/vbetool ] && /usr/sbin/vbetool dpms on
            fi
        fi
    done
fi
[ -x /etc/acpi/local/lid.sh.post ] && /etc/acpi/local/lid.sh.post
exit 0
"""


def _parse_lid_value(text: str, key: str) -> str | None:
    """設定ファイル本文から指定キーの有効値(最後の非コメント行)を返す。"""
    val: str | None = None
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";") or s.startswith("["):
            continue
        m = re.match(rf"^{re.escape(key)}\s*=\s*(\S+)", s)
        if m:
            # 行末コメント除去
            val = m.group(1).split("#")[0].split(";")[0].strip() or None
    return val


def _acpi_default_content(text: str, key: str, value: str) -> str:
    """指定キーの行を置換/追加した /etc/default/acpi-support 本文を返す。"""
    lines = text.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if re.match(rf"^#?\s*{re.escape(key)}\s*=", stripped):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            elif not stripped.startswith("#"):
                # 重複する有効行は残すと最後の行が勝つため取り除く
                continue
            else:
                out.append(line)
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    content = "\n".join(out)
    if not content.endswith("\n"):
        content += "\n"
    return content


def _lid_config_content(text: str, action: str) -> str:
    """LID_ACTION と LID_SLEEP を更新した /etc/default/acpi-support 本文を返す。"""
    content = _acpi_default_content(text, "LID_ACTION", action)
    # イベントを元に戻した際も新しい動作に矛盾しないよう LID_SLEEP も合わせる
    # (suspend のときだけ true。それ以外は本体側でサスペンドさせない)。
    content = _acpi_default_content(
        content, "LID_SLEEP", "true" if action == "suspend" else "false")
    return content


def _lid_event_target(text: str) -> str | None:
    """lidbtn イベントファイル本文から action= の値 (1つ目の単語) を返す。"""
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^action\s*=\s*(\S+)", s)
        if m:
            return m.group(1)
    return None


def _lid_event_content(text: str) -> str:
    """action= 行を antiX-UI 管理スクリプトへ切り替えたイベントファイル本文を返す。"""
    lines = text.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if not replaced and re.match(r"^\s*action\s*=", line):
            out.append(f"action={LID_SCRIPT_FILE}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append("event=button[ /]lid")
        out.append(f"action={LID_SCRIPT_FILE}")
    content = "\n".join(out)
    if LID_SCRIPT_MARKER not in content:
        content = f"# lidbtn ({LID_SCRIPT_MARKER}) -- antiX-UI が蓋を閉じたときの動作を管理しています\n{content}"
    if not content.endswith("\n"):
        content += "\n"
    return content


def _lid_acpid_state() -> dict:
    """現在の蓋閉じ動作を返す (antiX/acpid 版)。"""
    default_text = _read_text_safe(LID_DEFAULT_FILE)
    lid_sleep = _parse_lid_value(default_text, "LID_SLEEP")
    lid_action = _parse_lid_value(default_text, "LID_ACTION")
    lock_screen = _parse_lid_value(default_text, "LOCK_SCREEN")
    values = {
        "LID_SLEEP": lid_sleep or "未設定 (既定: スリープしない)",
        "LOCK_SCREEN": lock_screen or "未設定",
        "LID_ACTION": lid_action or "未設定 (既定の動作)",
    }
    legacy_action = "suspend" if (lid_sleep or "").lower() == "true" else "nothing"
    if not os.path.isfile(LID_EVENT_FILE):
        return {
            "action": None, "configured": False, "custom": True, "values": values,
            "detail": (f"カスタム設定あり ({LID_EVENT_FILE} が無いため蓋閉じイベントが"
                       "処理されません。このカードからは変更しません)"),
        }
    target = _lid_event_target(_read_text_safe(LID_EVENT_FILE))
    script_exists = os.path.isfile(LID_SCRIPT_FILE)
    script_managed = script_exists and LID_SCRIPT_MARKER in _read_text_safe(LID_SCRIPT_FILE)
    if target == LID_SCRIPT_FILE and not script_managed:
        return {
            "action": None, "configured": False, "custom": True, "values": values,
            "detail": (f"カスタム設定あり (イベント先の {LID_SCRIPT_FILE} が"
                       "antiX-UI 管理外、または存在しないため変更しません)"),
        }
    if target not in (LID_STOCK_ACTION, LID_SCRIPT_FILE):
        return {
            "action": None, "configured": False, "custom": True, "values": values,
            "detail": (f"カスタム設定あり ({LID_EVENT_FILE} の action={target or '未設定'} のため、"
                       "上書きしません。手動で確認してください)"),
        }
    if script_exists and not script_managed:
        return {
            "action": None, "configured": False, "custom": True, "values": values,
            "detail": (f"カスタム設定あり ({LID_SCRIPT_FILE} が antiX-UI 管理外の"
                       "スクリプトのため、上書きしません)"),
        }
    if target != LID_SCRIPT_FILE:
        if legacy_action == "suspend":
            detail = "未設定 (蓋を閉じるとスリープします。動作を選ぶとこのカードの設定に置き換えます)"
        else:
            detail = "未設定 (antiX 既定: 蓋を閉じてもスリープしません。動作を選んで明示的に設定できます)"
        return {"action": legacy_action, "configured": False, "custom": False,
                "values": values, "detail": detail}
    action = (lid_action or "").lower()
    if action not in _LID_ACTIONS:
        action = legacy_action
    detail = (
        f"現在: {_LID_LABELS[action]} (antiX/acpid: {LID_SCRIPT_FILE} が "
        f"/etc/default/acpi-support の LID_ACTION={action} に従って動作します)"
    )
    return {"action": action, "configured": True, "custom": False,
            "values": values, "detail": detail}


def _logind_key_value(text: str, key: str) -> str | None:
    """logind.conf 本文から指定キーの有効値 (最後の非コメント行) を返す。"""
    val: str | None = None
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";", "[")):
            continue
        m = re.match(rf"^{re.escape(key)}\s*=\s*(\S+)", s)
        if m:
            val = m.group(1).split("#")[0].split(";")[0].strip() or None
    return val.lower() if val else None


def _logind_effective_value(key: str) -> str | None:
    """logind.conf 本体 + drop-in 群からキーの有効値を返す (後勝ち)。"""
    raw = _logind_key_value(_read_text_safe(LOGIND_CONF_FILE), key)
    for path in sorted(glob.glob(os.path.join(LOGIND_DROPIN_DIR, "*.conf"))):
        v = _logind_key_value(_read_text_safe(path), key)
        if v:
            raw = v
    return raw


def _lid_logind_state() -> dict:
    """現在の蓋閉じ動作を返す (systemd-logind 版)。"""
    configured = os.path.isfile(LOGIND_LID_FILE)
    effective_raw = _logind_effective_value("HandleLidSwitch") or "suspend"
    action = {"ignore": "nothing", "lock": "lock",
              "poweroff": "shutdown", "suspend": "suspend"}.get(effective_raw)
    if action is None:
        return {
            "action": None, "configured": configured, "custom": False,
            "values": {"HandleLidSwitch": effective_raw},
            "detail": (
                f"現在: その他 (HandleLidSwitch={effective_raw})。"
                "動作を設定すると上書きします"
            ),
        }
    if configured:
        detail = (
            f"現在: {_LID_LABELS[action]} "
            f"(systemd-logind: HandleLidSwitch={effective_raw} / {LOGIND_LID_FILE})"
        )
    else:
        detail = "未設定 (systemd-logind 既定: HandleLidSwitch=suspend でスリープします)"
    return {"action": action, "configured": configured, "custom": False,
            "values": {"HandleLidSwitch": effective_raw}, "detail": detail}


def _lid_switch_state() -> dict:
    """現在の蓋閉じ動作を返す。

    action は nothing / lock / shutdown / suspend / None (その他・カスタム)。
    enabled は旧UI互換で action == "nothing" の場合のみ True。
    """
    if INIT_SYSTEM == "systemd":
        state = _lid_logind_state()
    else:
        state = _lid_acpid_state()
    return {**state, "enabled": state.get("action") == "nothing",
            "init_system": INIT_SYSTEM}


@app.get("/api/system/lid-switch")
async def lid_switch_status():
    """蓋を閉じたときの動作の状態を返す (antiX/acpid 版)。"""
    return _lid_switch_state()


@app.post("/api/system/lid-switch")
async def lid_switch_set(req: Request):
    """蓋を閉じたときの動作を nothing / lock / shutdown / suspend に切り替える。

    旧形式 {enable: bool} も受け付ける (true=nothing、false=suspend)。
    """
    data = await _get_json(req)
    action = str(data.get("action") or "").strip().lower()
    if action == "poweroff":
        action = "shutdown"
    elif action == "ignore":
        action = "nothing"
    if not action and "enable" in data:
        enable = data.get("enable", True)
        if isinstance(enable, str):
            enable = enable.strip().lower() not in ("false", "0", "no", "off", "disable")
        action = "nothing" if enable else "suspend"
    if action not in _LID_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail="action は nothing / lock / shutdown / suspend のいずれかを指定してください",
        )
    label = _LID_LABELS[action]
    if INIT_SYSTEM == "systemd":
        handle = {"nothing": "ignore", "lock": "lock",
                  "shutdown": "poweroff", "suspend": "suspend"}[action]
        content = (
            "# Managed by antiX-UI: 蓋を閉じたときの動作\n"
            "[Login]\n"
            f"HandleLidSwitch={handle}\n"
        )
        r = await _ensure_parent_dir(LOGIND_LID_FILE)
        if r["returncode"] != 0:
            err = (r["stderr"] or r["stdout"]).strip()[:500]
            return {"success": False,
                    "message": f"設定ディレクトリの作成に失敗しました: {err}",
                    **_lid_switch_state()}
        ok, err = await _write_root_file(LOGIND_LID_FILE, content)
        if not ok:
            return {"success": False, "message": f"設定に失敗しました: {err}",
                    **_lid_switch_state()}
        r = await run_cmd(_sudo("systemctl restart systemd-logind"), timeout=30)
        msg = f"蓋を閉じたときの動作を「{label}」に設定しました。" + (
            "systemd-logind へ即時適用しました。"
            if r["returncode"] == 0
            else "ただし systemd-logind の再起動に失敗しました。"
                 "次回起動時 (または logind 再起動時) に適用されます。"
        )
        state = _lid_switch_state()
        if state["action"] is not None and state["action"] != action:
            msg += (f"なお、優先される別の logind 設定により現在の有効値は"
                    f"「{_LID_LABELS[state['action']]}」です。")
        return {"success": True, "message": msg, **state}
    state = _lid_acpid_state()
    if state["custom"]:
        return {"success": False,
                "message": "既存のカスタム設定があるため変更しません。状態を確認してください。",
                **_lid_switch_state()}
    event_text = _read_text_safe(LID_EVENT_FILE)
    takeover = _lid_event_target(event_text) != LID_SCRIPT_FILE
    # スクリプト (本体) -> 設定値 -> イベント切り替え の順に置く。
    r = await _ensure_parent_dir(LID_SCRIPT_FILE)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False,
                "message": f"設定ディレクトリの作成に失敗しました: {err}",
                **_lid_switch_state()}
    ok, err = await _write_root_file(LID_SCRIPT_FILE, _LID_SCRIPT_CONTENT)
    if not ok:
        return {"success": False, "message": f"設定に失敗しました: {err}",
                **_lid_switch_state()}
    config_content = _lid_config_content(_read_text_safe(LID_DEFAULT_FILE), action)
    ok, err = await _write_root_file(LID_DEFAULT_FILE, config_content)
    if not ok:
        return {"success": False,
                "message": (f"スクリプトは配置しましたが設定値の保存に失敗しました: {err}。"
                            "次回このカードから再設定してください"),
                **_lid_switch_state()}
    r = await run_cmd(_sudo(f"chmod 755 {shlex.quote(LID_SCRIPT_FILE)}"), timeout=10)
    if r["returncode"] != 0:
        err = (r["stderr"] or "").strip()[:500] or r["stdout"].strip()[:500]
        return {"success": False,
                "message": (f"スクリプトは配置しましたが実行権限の設定に失敗しました: {err}。"
                            "次回このカードから再設定してください"),
                **_lid_switch_state()}
    reloaded = True
    if takeover:
        ok, err = await _write_root_file(LID_EVENT_FILE, _lid_event_content(event_text))
        if not ok:
            return {"success": False,
                    "message": (f"スクリプトと設定値は保存しましたが、イベントファイルの"
                                f"切り替えに失敗しました: {err}。次回このカードから再設定してください"),
                    **_lid_switch_state()}
        # イベント定義の差し替えを acpid に再読込させる (SIGHUP)
        r = await run_cmd(_sudo("pkill -HUP -x acpid"), timeout=10)
        reloaded = r["returncode"] == 0
    msg = f"蓋を閉じたときの動作を「{label}」に設定しました。"
    if takeover:
        msg += ("antiX/acpid: 次回の蓋閉じイベントから反映されます" if reloaded else
                "ただし acpid への再読込シグナル (SIGHUP) に失敗しました。"
                "acpid の再起動後 (または次回起動時) に適用されます")
        msg += " (再起動は不要です)。" if reloaded else "。"
    else:
        msg += "(antiX/acpid: 次回の蓋閉じイベントから反映されます。再起動は不要です)"
    return {"success": True, "message": msg, **_lid_switch_state()}


# --- 8.6.1 画面の自動消灯を無効にする (antiX desktop-session: SCREEN_BLANK_TIME) ---
# desktop-session はログイン時に最後に SCREEN_BLANK_TIME を xset へ反映するため、
# 永続化はユーザー設定ファイルの SCREEN_BLANK_TIME="0" で行う。
SCREEN_BLANK_GLOBAL_FILE = "/etc/desktop-session/desktop-session.conf"


def _read_text_safe(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _screen_blank_value(text: str) -> str | None:
    """設定ファイル本文から SCREEN_BLANK_TIME の有効値(最後の非コメント行)を返す。"""
    val: str | None = None
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r'^SCREEN_BLANK_TIME\s*=\s*"?([^"\s#;]+)"?', s)
        if m:
            val = m.group(1).strip() or None
    return val


def _screen_blank_content(text: str, new_value: str = "0") -> str:
    """SCREEN_BLANK_TIME 行を置換/追加した desktop-session.conf 本文を返す。"""
    lines = text.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if not replaced and re.match(r"^\s*#?\s*SCREEN_BLANK_TIME\s*=", line):
            out.append(f'SCREEN_BLANK_TIME="{new_value}"')
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f'SCREEN_BLANK_TIME="{new_value}"')
    content = "\n".join(out)
    if not content.endswith("\n"):
        content += "\n"
    return content


def _screen_blank_state() -> dict:
    """現在の画面自動消灯設定を返す。enabled は SCREEN_BLANK_TIME!=0 の場合 True。"""
    _username, home, _shell = get_primary_user()
    user_text = _read_text_safe(Path(home) / ".desktop-session" / "desktop-session.conf")
    user_value = _screen_blank_value(user_text)
    effective = user_value
    if effective is None:
        effective = _screen_blank_value(_read_text_safe(SCREEN_BLANK_GLOBAL_FILE))
    enabled = effective is None or effective != "0"
    if effective == "0":
        detail = "無効 (SCREEN_BLANK_TIME=0。次回ログインから画面が自動で消えなくなります)"
    elif effective is not None:
        detail = f"有効 (SCREEN_BLANK_TIME={effective}秒で画面が消灯します)"
    else:
        detail = "未設定 (desktop-session の既定設定で画面が消灯します)"
    return {
        "enabled": enabled,
        "blank_time": effective,
        "detail": detail,
    }


async def _write_user_text_file(path: Path, content: str, username: str) -> tuple[bool, str]:
    """プライマリユーザー所有のファイルを書き込む。root 起動時は所有者も合わせる。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, str(exc)
    ok, err = await _write_root_file(str(path), content)
    if not ok:
        return False, err
    if IS_ROOT:
        try:
            pw = pwd.getpwnam(username)
            os.chown(path.parent, pw.pw_uid, pw.pw_gid)
            os.chown(path, pw.pw_uid, pw.pw_gid)
        except (KeyError, OSError):
            pass
    return True, ""


@app.get("/api/system/screen-blank")
async def screen_blank_status():
    """画面の自動消灯設定の状態を返す。"""
    return _screen_blank_state()


@app.post("/api/system/screen-blank/disable")
async def screen_blank_disable():
    """画面の自動消灯を無効にする (SCREEN_BLANK_TIME=0 + 現在の画面へ即時適用を試行)。"""
    username, home, _shell = get_primary_user()
    conf_path = Path(home) / ".desktop-session" / "desktop-session.conf"
    user_text = _read_text_safe(conf_path)
    base_text = user_text if user_text.strip() else _read_text_safe(SCREEN_BLANK_GLOBAL_FILE)
    content = _screen_blank_content(base_text, "0")
    ok, err = await _write_user_text_file(conf_path, content, username)
    if not ok:
        return {"success": False, "message": f"設定ファイルの更新に失敗しました: {err}"}
    notes: list[str] = []
    if os.path.exists("/tmp/.X11-unix/X0"):
        script = (
            f"export DISPLAY=:0 XAUTHORITY={shlex.quote(str(Path(home) / '.Xauthority'))}; "
            "xset s off && xset s noblank && xset dpms 0 0 0"
        )
        r = await run_cmd(_as_user_cmd(username, f"bash -c {shlex.quote(script)}"), timeout=10)
        notes.append(
            "現在の画面にも即時適用しました。"
            if r["returncode"] == 0
            else "現在の画面への即時適用は失敗しました (次回ログイン時に反映されます)。"
        )
    else:
        notes.append("次回ログイン時に反映されます。")
    msg = "画面の自動消灯を無効にしました。" + "".join(notes)
    return {"success": True, "message": msg, **_screen_blank_state()}


# --- 8.6.2 自動サスペンドを無効にする (antiX: suspend_if_idle) ---
# antiX コントロールセンターの「自動サスペンドを有効にする」は
# ~/.desktop-session/startup へ suspend_if_idle <分> & を登録し常駐させる。
# 無効化は startup 行のコメントアウトと、起動中プロセスの停止の両方が必要。
def _auto_suspend_startup_entries(text: str) -> list[tuple[str, str | None]]:
    """startup 本文から有効な suspend_if_idle 行と指定分(あれば)を返す。"""
    entries: list[tuple[str, str | None]] = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*suspend_if_idle(?:\s+(\d+))?\b", line)
        if m:
            entries.append((line.strip(), m.group(1)))
    return entries


def _auto_suspend_disabled_content(text: str) -> str:
    """有効な suspend_if_idle 行だけをコメントアウトした startup 本文を返す。"""
    out: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^\s*(suspend_if_idle\b.*)$", line)
        if m:
            out.append(f"# {m.group(1).strip()}")
        else:
            out.append(line)
    content = "\n".join(out)
    if text.endswith("\n") and not content.endswith("\n"):
        content += "\n"
    return content


async def _auto_suspend_state() -> dict:
    """現在の自動サスペンド設定を返す (startup 登録と起動中プロセスの両方を確認)。"""
    _username, home, _shell = get_primary_user()
    startup_path = Path(home) / ".desktop-session" / "startup"
    entries = _auto_suspend_startup_entries(_read_text_safe(startup_path))
    startup_active = bool(entries)
    minutes = entries[0][1] if entries else None
    r = await run_cmd("pgrep -af '^/bin/bash /usr/local/bin/suspend_if_idle'", timeout=5)
    running = r["returncode"] == 0 and bool(r["stdout"].strip())
    enabled = startup_active or running
    if startup_active and running:
        detail = f"有効 (startup 登録: suspend_if_idle {minutes or '?'} / 現在起動中)"
    elif startup_active:
        detail = f"有効 (startup 登録: suspend_if_idle {minutes or '?'} / 次回ログインから有効)"
    elif running:
        detail = "有効 (現在のセッションで suspend_if_idle が起動中。次回ログインでは起動しません)"
    else:
        detail = "無効 (suspend_if_idle の登録・起動はありません)"
    return {
        "enabled": enabled,
        "running": running,
        "startup_active": startup_active,
        "minutes": minutes,
        "detail": detail,
    }


@app.get("/api/system/auto-suspend")
async def auto_suspend_status():
    """自動サスペンドの状態を返す。"""
    return await _auto_suspend_state()


@app.post("/api/system/auto-suspend/disable")
async def auto_suspend_disable():
    """自動サスペンドを無効にする (起動中プロセス停止 + startup 行コメントアウト)。"""
    username, home, _shell = get_primary_user()
    before = await _auto_suspend_state()
    startup_path = Path(home) / ".desktop-session" / "startup"
    if startup_path.exists():
        text = _read_text_safe(startup_path)
        new_text = _auto_suspend_disabled_content(text)
        if new_text != text:
            ok, err = await _write_user_text_file(startup_path, new_text, username)
            if not ok:
                return {"success": False, "message": f"startup ファイルの更新に失敗しました: {err}"}
    # 現在のセッションで起動中の suspend_if_idle を止める (プロセスが無ければ無視)。
    await run_cmd(_as_user_cmd(username, "killall -q suspend_if_idle"), timeout=10)
    await run_cmd(
        _as_user_cmd(username, "pkill -f '^/bin/bash /usr/local/bin/suspend_if_idle'"),
        timeout=10,
    )
    await asyncio.sleep(0.5)
    state = await _auto_suspend_state()
    if state["enabled"]:
        return {
            "success": False,
            "message": "自動サスペンドを停止できませんでした。状態を確認してください。",
            **state,
        }
    if before["enabled"]:
        msg = "自動サスペンドを無効にしました。現在のセッションの suspend_if_idle を停止し、次回ログイン以降も起動しません。"
    else:
        msg = "自動サスペンドは既に無効でした。"
    return {"success": True, "message": msg, **state}


# --- 8.6.3 起動時の udev-settle 待ちを短縮する (VM RTC対策: 85-hwclock ルール) ---
# QEMU/KVM では rtc_cmos の tick 割り込みが届かず、udev ルール
# 85-hwclock.rules の hwclock-set (hwclock --hctosys) が select() の
# 10秒タイムアウトになる。udev-settle は全件完了まで待つため起動時に
# 約10秒止まる。対策は /etc/udev/rules.d/85-hwclock.rules を空ファイルで
# 置き、元のルールを上書きして無効化する (削除すれば元に戻る)。
# 時刻そのものはカーネルの hctosys と起動時 S15-hwclock の --systz で
# 設定されるため欠落しない。
# なお /etc/udev/rules.d は 700 のため、状態確認は sudo 経由で行う。
UDEV_HWCLOCK_OVERRIDE_FILE = "/etc/udev/rules.d/85-hwclock.rules"
UDEV_HWCLOCK_BASE_FILE = "/usr/lib/udev/rules.d/85-hwclock.rules"


async def _udev_hwclock_override_size() -> int | None:
    """上書きファイルのサイズを返す (無ければ None)。symlink 先を辿るため /dev/null マスクは 0。"""
    r = await run_cmd(
        _sudo(f"stat -c %s -- {shlex.quote(UDEV_HWCLOCK_OVERRIDE_FILE)} 2>/dev/null"),
        timeout=10,
    )
    if r["returncode"] != 0:
        return None
    try:
        return int(r["stdout"].strip())
    except ValueError:
        return None


async def _udev_hwclock_state() -> dict:
    """現在の udev-settle 対策の状態を返す (enabled は空ファイルで上書き中の場合)。"""
    size = await _udev_hwclock_override_size()
    enabled = size == 0
    custom = size is not None and size != 0
    if enabled:
        detail = (
            "有効 (空の 85-hwclock ルールで上書き中。hwclock --hctosys を呼ばないため "
            "udev-settle の10秒待ちが消えます。時刻はカーネルの hctosys と起動時の --systz で設定されます)"
        )
    elif custom:
        detail = (
            "カスタム設定あり (/etc/udev/rules.d/85-hwclock.rules が空ではないため、"
            "このカードからは上書き・削除しません)"
        )
    else:
        detail = (
            "無効 (元の 85-hwclock ルールが有効。VMのRTCでは hwclock --hctosys が "
            "tick待ちで10秒タイムアウトし、udev-settle が止まる場合があります)"
        )
    return {
        "enabled": enabled,
        "custom": custom,
        "base_exists": Path(UDEV_HWCLOCK_BASE_FILE).exists(),
        "detail": detail,
    }


async def _reload_udev_rules() -> bool:
    """udev ルールを再読込する (失敗してもファイル変更自体は次回起動時に効く)。"""
    r = await run_cmd(_sudo("udevadm control --reload-rules"), timeout=10)
    return r["returncode"] == 0


@app.get("/api/system/udev-settle")
async def udev_settle_status():
    """起動時の udev-settle 対策の状態を返す。"""
    return await _udev_hwclock_state()


@app.post("/api/system/udev-settle")
async def udev_settle_set(req: Request):
    """起動時の udev-settle 対策の有効/無効を切り替える。"""
    data = await _get_json(req)
    enable = data.get("enable", True)
    if isinstance(enable, str):
        enable = enable.strip().lower() not in ("false", "0", "no", "off", "disable")
    enable = bool(enable)
    state = await _udev_hwclock_state()
    if state["custom"]:
        return {
            "success": False,
            "message": "カスタムルール (/etc/udev/rules.d/85-hwclock.rules) があるため変更しません。手動で確認してください。",
            **state,
        }
    if enable:
        ok, err = await _write_root_file(UDEV_HWCLOCK_OVERRIDE_FILE, "")
        if not ok:
            return {"success": False, "message": f"設定に失敗しました: {err}", **state}
        reloaded = await _reload_udev_rules()
        msg = "有効にしました。次回起動から udev-settle の10秒待ちがなくなります" + (
            " (ルール再読込済み)。" if reloaded else " (ルール再読込は失敗しましたが、次回起動時に適用されます)。"
        )
    else:
        if state["enabled"] is False and await _udev_hwclock_override_size() is None:
            return {"success": True, "message": "既に無効でした (上書きファイルはありません)。", **state}
        r = await run_cmd(
            _sudo(f"rm -f -- {shlex.quote(UDEV_HWCLOCK_OVERRIDE_FILE)}"),
            timeout=10,
        )
        if r["returncode"] != 0:
            err = (r["stderr"] or r["stdout"]).strip()[:500]
            return {"success": False, "message": f"上書きファイルの削除に失敗しました: {err}", **state}
        reloaded = await _reload_udev_rules()
        msg = "無効にしました。元の 85-hwclock ルールに戻しました。次回起動から10秒待ちが戻ります" + (
            " (ルール再読込済み)。" if reloaded else " (ルール再読込は失敗しましたが、次回起動時に適用されます)。"
        )
    return {"success": True, "message": msg, **await _udev_hwclock_state()}


# --- 8.6.4 電源ボタンを押したときの動作 (シャットダウン / サスペンド / メニュー表示) ---
# antiX (runit) では systemd-logind が無いため、acpid の電源ボタンイベント
# (button/power) -> /etc/acpi/powerbtn-acpi-support.sh が
# /etc/acpi/powerbtn.sh (あれば) を呼び、無ければ shutdown する。
# ここでは antiX-UI 管理の /etc/acpi/powerbtn.sh を置き、動作を
# /etc/default/acpi-support の POWERBTN_ACTION (shutdown|suspend|menu) で切り替える
# (イベント毎にスクリプトが読み直すため再起動不要)。
# menu はセッション終了メニュー (desktop-session-exit の GUI) を
# ログイン中の X セッションに表示するもので、antiX/acpid 環境専用。
# systemd 環境では logind の HandlePowerKey を drop-in で切り替える
# (menu に対応する値は無いため systemd では選択できない)。
POWERBTN_SCRIPT_FILE = "/etc/acpi/powerbtn.sh"
POWERBTN_SCRIPT_MARKER = "antixui:power-button-action"
POWERBTN_LEGACY_EVENT_FILES = (
    "/etc/acpi/events/powerbtn",
    "/etc/acpi/events/powerbtn.dpkg-bak",
)
LOGIND_CONF_FILE = "/etc/systemd/logind.conf"
LOGIND_DROPIN_DIR = "/etc/systemd/logind.conf.d"
LOGIND_POWER_BUTTON_FILE = "/etc/systemd/logind.conf.d/10-antixui-power-button.conf"
_POWER_BUTTON_ACTIONS = ("shutdown", "suspend", "menu")
_POWER_BUTTON_LABELS = {
    "shutdown": "シャットダウン",
    "suspend": "サスペンド",
    "menu": "メニューを表示する",
}

_POWERBTN_SCRIPT_CONTENT = """#!/bin/sh
# antixui:power-button-action (managed by antiX-UI)
# 電源ボタンを押したときの動作。/etc/default/acpi-support の
# POWERBTN_ACTION (shutdown|suspend|menu) に従う (未設定時は shutdown)。
# menu の場合はログイン中の X セッションにセッション終了メニュー
# (desktop-session-exit の GUI: 画面ロック/ログアウト/再起動/サスペンド/
# シャットダウン等を選択可能) を表示する。GUI が既に開いていれば前面化する。
if [ -f /etc/default/acpi-support ]; then
    . /etc/default/acpi-support
fi
case "$POWERBTN_ACTION" in
    suspend)
        logger -t antixui-powerbtn "Power button pressed: suspend"
        if grep -qw mem /sys/power/state 2>/dev/null; then
            echo mem > /sys/power/state
        else
            logger -t antixui-powerbtn "mem suspend not available in /sys/power/state"
        fi
        ;;
    menu)
        logger -t antixui-powerbtn "Power button pressed: show exit menu"
__SHOW_EXIT_MENU_LOOP__
        if [ "$shown" != 1 ]; then
            logger -t antixui-powerbtn "No X session found; cannot show the exit menu"
        fi
        ;;
    *)
        logger -t antixui-powerbtn "Power button pressed: shutdown"
        /sbin/shutdown -h -P now "Power button pressed"
        ;;
esac
""".replace("__SHOW_EXIT_MENU_LOOP__\n", _SHOW_EXIT_MENU_LOOP)


def _power_button_acpid_state() -> dict:
    """現在の電源ボタン動作を返す (antiX/acpid 版)。"""
    legacy_event = next(
        (p for p in POWERBTN_LEGACY_EVENT_FILES if os.path.exists(p)), None)
    if legacy_event:
        return {
            "action": None,
            "configured": False,
            "custom": True,
            "detail": (
                f"カスタム設定あり ({legacy_event} があるため acpid の専用ハンドラが"
                "優先され、/etc/acpi/powerbtn.sh は呼ばれません。このカードからは変更しません)"
            ),
        }
    script_exists = os.path.isfile(POWERBTN_SCRIPT_FILE)
    managed = script_exists and POWERBTN_SCRIPT_MARKER in _read_text_safe(POWERBTN_SCRIPT_FILE)
    if script_exists and not managed:
        return {
            "action": None,
            "configured": False,
            "custom": True,
            "detail": (
                f"カスタム設定あり ({POWERBTN_SCRIPT_FILE} が antiX-UI 管理外の"
                "スクリプトのため、上書きしません。手動で確認してください)"
            ),
        }
    if not managed:
        return {
            "action": "shutdown",
            "configured": False,
            "custom": False,
            "detail": "未設定 (antiX 既定: 電源ボタンを押すとシャットダウンします)",
        }
    configured = _parse_lid_value(_read_text_safe(LID_DEFAULT_FILE), "POWERBTN_ACTION")
    action = (configured or "").lower()
    if action not in _POWER_BUTTON_ACTIONS:
        action = "shutdown"
    if not os.access(POWERBTN_SCRIPT_FILE, os.X_OK):
        # 実行権限が無いと上流スクリプトが powerbtn.sh を呼ばず shutdown する
        return {
            "action": "shutdown",
            "configured": True,
            "custom": False,
            "detail": (
                f"現在: シャットダウン ({POWERBTN_SCRIPT_FILE} に実行権限が無く、"
                "既定のシャットダウンが使われています)"
            ),
        }
    detail = (
        f"現在: {_POWER_BUTTON_LABELS[action]} (antiX/acpid: {POWERBTN_SCRIPT_FILE} が "
        f"/etc/default/acpi-support の POWERBTN_ACTION={action} に従って動作します)"
    )
    if action == "menu":
        detail += " (ログイン中のデスクトップセッションがある場合にセッション終了メニューを表示します)"
    return {
        "action": action,
        "configured": True,
        "custom": False,
        "detail": detail,
    }


def _power_button_logind_state() -> dict:
    """現在の電源ボタン動作を返す (systemd-logind 版)。"""
    raw = _logind_effective_value("HandlePowerKey")
    configured = os.path.isfile(LOGIND_POWER_BUTTON_FILE)
    effective_raw = raw or "poweroff"
    action = {"poweroff": "shutdown", "suspend": "suspend"}.get(effective_raw)
    if action is None:
        return {
            "action": None,
            "configured": configured,
            "custom": False,
            "detail": (
                f"現在: その他 (HandlePowerKey={effective_raw})。"
                "「シャットダウン」「サスペンド」のいずれかを設定すると上書きします"
            ),
        }
    if configured:
        detail = (
            f"現在: {_POWER_BUTTON_LABELS[action]} "
            f"(systemd-logind: HandlePowerKey={effective_raw} / {LOGIND_POWER_BUTTON_FILE})"
        )
    else:
        detail = "未設定 (systemd-logind 既定: HandlePowerKey=poweroff でシャットダウンします)"
    return {"action": action, "configured": configured, "custom": False, "detail": detail}


def _power_button_state() -> dict:
    """現在の電源ボタン動作を返す。

    action は shutdown / suspend / menu / None (その他・カスタム)。
    「メニューを表示する」は antiX/acpid 環境専用のため、systemd では
    menu_supported=False を返し、UI 側で選べないようにする。
    """
    if INIT_SYSTEM == "systemd":
        state = _power_button_logind_state()
    else:
        state = _power_button_acpid_state()
    return {**state, "init_system": INIT_SYSTEM,
            "menu_supported": INIT_SYSTEM != "systemd"}


def _power_button_config_content(text: str, action: str) -> str:
    """POWERBTN_ACTION 行を置換/追加した /etc/default/acpi-support 本文を返す。"""
    return _acpi_default_content(text, "POWERBTN_ACTION", action)


async def _ensure_parent_dir(path: str) -> dict:
    """設定ファイルの親ディレクトリを作成する (無ければ sudo で)。"""
    parent = os.path.dirname(path)
    if parent:
        return await run_cmd(_sudo(f"mkdir -p {shlex.quote(parent)}"), timeout=10)
    return {"returncode": 0, "stdout": "", "stderr": ""}


@app.get("/api/system/power-button")
async def power_button_status():
    """電源ボタンを押したときの動作の状態を返す。"""
    return _power_button_state()


@app.post("/api/system/power-button")
async def power_button_set(req: Request):
    """電源ボタンを押したときの動作を shutdown / suspend / menu に切り替える。"""
    data = await _get_json(req)
    action = str(data.get("action") or "").strip().lower()
    if action == "poweroff":
        action = "shutdown"
    if action not in _POWER_BUTTON_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail="action は shutdown / suspend / menu のいずれかを指定してください",
        )
    label = _POWER_BUTTON_LABELS[action]
    if INIT_SYSTEM == "systemd" and action == "menu":
        return {"success": False,
                "message": ("「メニューを表示する」は antiX/acpid 環境専用です。"
                            "systemd-logind には対応する HandlePowerKey の値がありません"),
                **_power_button_state()}
    if INIT_SYSTEM == "systemd":
        handle = "poweroff" if action == "shutdown" else "suspend"
        content = (
            "# Managed by antiX-UI: 電源ボタンを押したときの動作\n"
            "[Login]\n"
            f"HandlePowerKey={handle}\n"
        )
        r = await _ensure_parent_dir(LOGIND_POWER_BUTTON_FILE)
        if r["returncode"] != 0:
            err = (r["stderr"] or r["stdout"]).strip()[:500]
            return {"success": False,
                    "message": f"設定ディレクトリの作成に失敗しました: {err}",
                    **_power_button_state()}
        ok, err = await _write_root_file(LOGIND_POWER_BUTTON_FILE, content)
        if not ok:
            return {"success": False, "message": f"設定に失敗しました: {err}",
                    **_power_button_state()}
        r = await run_cmd(_sudo("systemctl restart systemd-logind"), timeout=30)
        msg = f"電源ボタンを押したときの動作を「{label}」に設定しました。" + (
            "systemd-logind へ即時適用しました。"
            if r["returncode"] == 0
            else "ただし systemd-logind の再起動に失敗しました。"
                 "次回起動時 (または logind 再起動時) に適用されます。"
        )
        state = _power_button_state()
        if state["action"] is not None and state["action"] != action:
            msg += (f"なお、優先される別の logind 設定により現在の有効値は"
                    f"「{_POWER_BUTTON_LABELS[state['action']]}」です。")
        return {"success": True, "message": msg, **state}
    state = _power_button_acpid_state()
    if state["custom"]:
        return {"success": False,
                "message": "既存のカスタム設定があるため変更しません。状態を確認してください。",
                **_power_button_state()}
    # スクリプト (本体) -> 設定値 -> 実行権限 の順に置く。途中失敗時は既定の
    # シャットダウンのままなので、サスペンド設定で電源ボタンを押しても止まらない。
    r = await _ensure_parent_dir(POWERBTN_SCRIPT_FILE)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False,
                "message": f"設定ディレクトリの作成に失敗しました: {err}",
                **_power_button_state()}
    ok, err = await _write_root_file(POWERBTN_SCRIPT_FILE, _POWERBTN_SCRIPT_CONTENT)
    if not ok:
        return {"success": False, "message": f"設定に失敗しました: {err}",
                **_power_button_state()}
    config_content = _power_button_config_content(_read_text_safe(LID_DEFAULT_FILE), action)
    ok, err = await _write_root_file(LID_DEFAULT_FILE, config_content)
    if not ok:
        return {"success": False,
                "message": (f"スクリプトは配置しましたが設定値の保存に失敗しました: {err}。"
                            "次回このカードから再設定してください"),
                **_power_button_state()}
    r = await run_cmd(_sudo(f"chmod 755 {shlex.quote(POWERBTN_SCRIPT_FILE)}"), timeout=10)
    if r["returncode"] != 0:
        err = (r["stderr"] or "").strip()[:500] or r["stdout"].strip()[:500]
        return {"success": False,
                "message": (f"スクリプトは配置しましたが実行権限の設定に失敗しました: {err}。"
                            "次回このカードから再設定してください"),
                **_power_button_state()}
    msg = (f"電源ボタンを押したときの動作を「{label}」に設定しました。"
           "(antiX/acpid: 次回の電源ボタン押下から反映されます。再起動は不要です)")
    if action == "menu":
        msg += " ログイン中のデスクトップセッションがある場合にセッション終了メニューを表示します。"
    return {"success": True, "message": msg, **_power_button_state()}


# --- 8.6.5 サスペンドからの復帰時にロックしない (antiX/acpid: LOCK_SCREEN) ---
# 蓋を閉じてサスペンドするとき、antiX-UI 管理の lid-action.sh の suspend
# 動作は /usr/share/acpi-support/screenblank を呼ぶ。screenblank は
# /etc/default/acpi-support の LOCK_SCREEN=true のときだけ xscreensaver等を
# ロックしてから消灯するため、LOCK_SCREEN=false にすれば復帰時にロック
# されない。蓋を閉じたときにサスペンドするかどうか (LID_SLEEP / LID_ACTION)
# は上記の蓋閉じ動作カードが管理しているので、ここでは LOCK_SCREEN のみを
# 切り替え、LID_SLEEP には触れない (別環境で LID_SLEEP=true と併せて設定
# していたのは、蓋閉じ動作を設定するUIが無い環境での手順に相当する)。
# なお「ロックする」動作では管理スクリプトが LOCK_SCREEN=true を強制する
# ため、この設定はサスペンド動作にのみ効く。systemd 環境では acpi-support
# の LOCK_SCREEN が使われないため非対応とする。
def _suspend_no_lock_state() -> dict:
    """サスペンド復帰時のロック設定の状態を返す (enabled はロックしない場合)。"""
    supported = INIT_SYSTEM != "systemd"
    if not supported:
        return {
            "enabled": False,
            "supported": False,
            "lock_screen": _parse_lid_value(
                _read_text_safe(LID_DEFAULT_FILE), "LOCK_SCREEN"),
            "detail": (
                "systemd 環境ではこの設定は使えません (antiX/acpid 専用)。"
                "/etc/default/acpi-support の LOCK_SCREEN は systemd-logind の"
                "サスペンドには使われません"
            ),
            "init_system": INIT_SYSTEM,
        }
    lock_screen = _parse_lid_value(_read_text_safe(LID_DEFAULT_FILE), "LOCK_SCREEN")
    raw = (lock_screen or "").lower()
    # screenblank は LOCK_SCREEN=true のときだけロックするため、それ以外
    # (false / 未設定) は「ロックしない」として扱う。
    enabled = raw != "true"
    if raw == "false":
        detail = (
            "有効 (LOCK_SCREEN=false。サスペンド前に画面をロックしません)。"
        )
    elif raw == "true":
        detail = (
            "無効 (LOCK_SCREEN=true。サスペンド前に画面をロックします)。"
        )
    else:
        detail = (
            f"未設定 (LOCK_SCREEN={lock_screen or '未設定'} のため画面をロックしません)。"
        )
    lid_action = _lid_switch_state().get("action")
    if lid_action == "suspend":
        detail += " 現在の蓋閉じ動作は「サスペンドする」です。"
    elif lid_action == "lock":
        detail += " ただし現在の蓋閉じ動作は「ロックする」ため、蓋を閉じたときのロックはこの設定では無効にできません。"
    elif lid_action in ("nothing", "shutdown"):
        detail += (
            f" ただし現在の蓋閉じ動作は「{_LID_LABELS[lid_action]}」のため、"
            "蓋を閉じてもサスペンドしません (この設定はサスペンドボタン等のサスペンドに効きます)。"
        )
    return {
        "enabled": enabled,
        "supported": True,
        "lock_screen": lock_screen,
        "detail": detail,
        "init_system": INIT_SYSTEM,
    }


@app.get("/api/system/suspend-no-lock")
async def suspend_no_lock_status():
    """サスペンドからの復帰時にロックしない設定の状態を返す。"""
    return _suspend_no_lock_state()


@app.post("/api/system/suspend-no-lock")
async def suspend_no_lock_set(req: Request):
    """サスペンド復帰時のロックを切り替える (enable=true でロックしない)。

    /etc/default/acpi-support の LOCK_SCREEN を false/true にする。
    蓋を閉じたときのサスペンド自体 (LID_SLEEP / LID_ACTION) は変更しない。
    """
    data = await _get_json(req)
    enable = data.get("enable", True)
    if isinstance(enable, str):
        enable = enable.strip().lower() not in ("false", "0", "no", "off", "disable")
    enable = bool(enable)
    state = _suspend_no_lock_state()
    if not state["supported"]:
        return {
            "success": False,
            "message": (
                "この設定は antiX/acpid 環境専用です。systemd 環境では "
                "/etc/default/acpi-support の LOCK_SCREEN は使われません。"
            ),
            **state,
        }
    content = _acpi_default_content(
        _read_text_safe(LID_DEFAULT_FILE), "LOCK_SCREEN",
        "false" if enable else "true")
    ok, err = await _write_root_file(LID_DEFAULT_FILE, content)
    if not ok:
        return {"success": False,
                "message": f"設定に失敗しました: {err}", **state}
    msg = (
        "サスペンドからの復帰時にロックしないように設定しました"
        "(LOCK_SCREEN=false。次回のサスペンドから反映されます)。"
        if enable else
        "サスペンド前に画面をロックするように戻しました"
        "(LOCK_SCREEN=true。次回のサスペンドから反映されます)。"
    )
    return {"success": True, "message": msg, **_suspend_no_lock_state()}


# --- 8.7 セキュリティ設定 (SSH) ---
# SSH の 22 番ポートは Tailscale のアドレス範囲からのみ許可するか、
# サービスごと無効化する。
SSH_TAILNET_V4 = "100.64.0.0/10"
SSH_TAILNET_V6 = "fd7a:115c:a1e0::/48"


async def _security_status() -> dict:
    """SSH のサービス状態 (runit/systemd) と UFW 許可状態を返す。"""
    # antiX (runit) には ssh.socket (socket activation) が無いため常時 False。
    ssh_active = await svc_is_active("ssh")
    ssh_enabled = await svc_is_enabled("ssh")
    ssh_socket_active = False
    ssh_socket_enabled = False

    # 日本語ロケールでは "状態: アクティブ" と出るため LC_ALL=C で統一する
    ufw_r = await run_cmd(_sudo("ufw status verbose"), timeout=15,
                          extra_env={"LC_ALL": "C", "LANG": "C"})
    ufw_ok = ufw_r["returncode"] == 0
    ufw_active = ("Status: active" in ufw_r["stdout"] or "状態: アクティブ" in ufw_r["stdout"]) if ufw_ok else False
    lines = ufw_r["stdout"].splitlines() if ufw_ok else []
    ssh_anywhere = any(re.match(r"^\s*22(?:\s+\(v6\))?\s+ALLOW IN\s+Anywhere", line) for line in lines)
    ssh_tailnet = any(
        "ALLOW IN" in line and "22" in line
        and (SSH_TAILNET_V4 in line or SSH_TAILNET_V6 in line)
        for line in lines
    )
    return {
        "ufw_ok": ufw_ok,
        "ufw_active": ufw_active,
        "ssh": {
            "active": ssh_active,
            "enabled": ssh_enabled,
            "socket_active": ssh_socket_active,
            "socket_enabled": ssh_socket_enabled,
            "firewall_anywhere": ssh_anywhere,
            "firewall_tailnet": ssh_tailnet,
            "firewall": "anywhere" if ssh_anywhere else ("tailnet" if ssh_tailnet else "none"),
        },
    }


@app.get("/api/system/security")
async def security_status():
    """セキュリティ関連設定の現在状態を返す。"""
    return await _security_status()


@app.post("/api/system/security/ssh-tailnet")
async def security_ssh_tailnet():
    """SSH (22) の UFW 許可を Tailnet 内限定に変更する。"""
    before = await _security_status()
    if before["ssh"]["firewall"] == "tailnet":
        return {"success": True,
                "message": "SSH は既に Tailnet 内限定です。", **before}

    # ufw delete allow 22 は IPv4 / IPv6 の両方のルールを削除する。
    await run_cmd(_sudo("ufw delete allow 22"), timeout=30)
    added = []
    for network in (SSH_TAILNET_V4, SSH_TAILNET_V6):
        added.append(await run_cmd(
            _sudo(f"ufw allow from {network} to any port 22 proto tcp comment 'ubuntu-ui SSH tailnet only'"),
            timeout=30,
        ))
    failed = [r for r in added if r["returncode"] != 0]
    if failed:
        err = (failed[0]["stderr"] or failed[0]["stdout"]).strip()[:500]
        return {"success": False, "message": f"UFW ルールの変更に失敗しました: {err}",
                **await _security_status()}

    # ルールを追加しても UFW が無効では意味がないため有効化する。
    # --force で確認プロンプトを回避する。
    ufw_note = ""
    if not (await _security_status())["ufw_active"]:
        enabled = await run_cmd(_sudo("ufw --force enable"), timeout=30)
        if enabled["returncode"] != 0:
            err = (enabled["stderr"] or enabled["stdout"]).strip()[:500]
            return {"success": False, "message": f"UFW の有効化に失敗しました: {err}",
                    **await _security_status()}
        ufw_note = " UFW も有効化しました。"

    return {"success": True,
            "message": f"SSH を Tailnet 内 ({SSH_TAILNET_V4} / {SSH_TAILNET_V6}) 限定に変更しました。{ufw_note}",
            **await _security_status()}


@app.post("/api/system/security/ssh-disable")
async def security_ssh_disable():
    """ssh サービスを停止・無効化し、UFW の SSH 許可も削除する。"""
    r = await svc_disable("ssh", timeout=60)
    if not r.get("success") and r.get("returncode", 1) != 0:
        err = (r.get("stderr") or r.get("stdout") or "").strip()[:500]
        return {"success": False, "message": f"SSH の無効化に失敗しました: {err}",
                **await _security_status()}

    await run_cmd(_sudo("ufw delete allow 22"), timeout=30)
    for network in (SSH_TAILNET_V4, SSH_TAILNET_V6):
        await run_cmd(
            _sudo(f"ufw delete allow from {network} to any port 22 proto tcp"),
            timeout=30,
        )
    return {"success": True,
            "message": "SSH を無効化しました (ssh サービス停止・自動起動無効・UFW 許可削除)。",
            **await _security_status()}


# --- 8.8 Bing壁紙 (1日1回 Bing の今日の画像で GNOME 壁紙を更新) ---
# Snap 版 BingWall は動作が重いため、cron + シェルスクリプトで軽量に実現する。
# リポジトリ同梱の bing-wallpaper.sh を /usr/local/bin へ置き、
# /etc/cron.d/bing-wallpaper で毎日 07:30 と PC 起動時 (@reboot) に root として実行する。
# スクリプト側で本日分の取得済みを判定するため、1日1回取得は維持される。
BING_WP_REPO_SCRIPT = str(BASE_DIR / "bing-wallpaper.sh")
BING_WP_SCRIPT = "/usr/local/bin/bing-wallpaper"
BING_WP_CRON = "/etc/cron.d/bing-wallpaper"
BING_WP_CRON_CONTENT = (
    "# /etc/cron.d/bing-wallpaper -- antiX-UI が管理しています (v.3.3.0)\n"
    "# 毎日 07:30 と PC 起動時に Bing の今日の画像を取得し GNOME のデスクトップ壁紙に設定します\n"
    "# (その日の画像を取得済みの場合はスクリプト側でダウンロードをスキップします)\n"
    "SHELL=/bin/bash\n"
    "PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin\n"
    "30 7 * * * root /usr/local/bin/bing-wallpaper\n"
    "@reboot root /usr/local/bin/bing-wallpaper\n"
)


async def _bing_wp_status() -> dict:
    """Bing壁紙の現在状態を返す。enabled は cron 登録の有無。"""
    username, home, _shell = get_primary_user()
    cron_text = ""
    try:
        with open(BING_WP_CRON, encoding="utf-8", errors="replace") as f:
            cron_text = f.read()
    except OSError:
        pass
    enabled = BING_WP_SCRIPT in cron_text
    script_installed = os.path.isfile(BING_WP_SCRIPT) and os.access(BING_WP_SCRIPT, os.X_OK)

    # 同梱スクリプトが未導入、または更新されている場合は最新版を導入する
    needs_script_install = not script_installed
    if not needs_script_install and os.path.isfile(BING_WP_REPO_SCRIPT):
        try:
            with open(BING_WP_REPO_SCRIPT, "rb") as f_repo, open(BING_WP_SCRIPT, "rb") as f_inst:
                needs_script_install = f_repo.read() != f_inst.read()
        except OSError:
            needs_script_install = True
    if needs_script_install and os.path.isfile(BING_WP_REPO_SCRIPT):
        r = await run_cmd(_sudo(f"install -m 0755 '{BING_WP_REPO_SCRIPT}' '{BING_WP_SCRIPT}'"), timeout=30)
        script_installed = r["returncode"] == 0 and os.path.isfile(BING_WP_SCRIPT)

    # 旧バージョンで登録された cron 定義 (起動時取得なし) を最新へ更新する
    if enabled and cron_text != BING_WP_CRON_CONTENT:
        r = await run_cmd(
            f"{_sudo('mkdir -p /etc/cron.d')}"
            f" && printf %s {shlex.quote(BING_WP_CRON_CONTENT)} | {_sudo('tee ' + shlex.quote(BING_WP_CRON))} >/dev/null",
            timeout=30,
        )
        if r["returncode"] == 0:
            cron_text = BING_WP_CRON_CONTENT

    img_file = os.path.join(home, ".cache/bing-wallpaper/bing.jpg")
    info_file = os.path.join(home, ".cache/bing-wallpaper/info.txt")
    img_exists = os.path.isfile(img_file)
    img_mtime = ""
    if img_exists:
        try:
            img_mtime = datetime.fromtimestamp(os.path.getmtime(img_file)).strftime("%Y-%m-%d %H:%M")
        except OSError:
            pass
    img_title = ""
    img_copyright = ""
    if os.path.isfile(info_file):
        try:
            with open(info_file, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("title: "):
                        img_title = line[7:].strip()
                    elif line.startswith("copyright: "):
                        img_copyright = line[11:].strip()
        except OSError:
            pass

    # antiX (IceWM/zzzfm) では壁紙は feh/zzzfm で適用するため、
    # 現在の壁紙 URI は保存済み画像の有無で代用する。
    current_uri = f"file://{img_file}" if img_exists else ""

    detail = "有効 (毎日 07:30 と PC 起動時に、その日の画像を未取得なら取得して壁紙に設定)" if enabled else "無効 (cron 未登録)"
    return {
        "enabled": enabled,
        "script_installed": script_installed,
        "user": username,
        "target": img_file,
        "img_exists": img_exists,
        "img_mtime": img_mtime,
        "img_title": img_title,
        "img_copyright": img_copyright,
        "current_uri": current_uri,
        "detail": detail,
        "cron_file": BING_WP_CRON,
        "script": BING_WP_SCRIPT,
    }


@app.get("/api/apps/bing-wallpaper")
async def bing_wallpaper_status():
    """Bing壁紙の状態 (cron 登録・画像ファイル・現行壁紙) を返す。"""
    return await _bing_wp_status()


@app.post("/api/apps/bing-wallpaper")
async def bing_wallpaper_set(req: Request):
    """Bing壁紙 cron の有効/無効を切り替える。"""
    data = await _get_json(req)
    enable = data.get("enable", True)
    if not os.path.isfile(BING_WP_REPO_SCRIPT):
        return {"success": False, "message": "bing-wallpaper.sh がリポジトリに見つかりません", **await _bing_wp_status()}
    r = await run_cmd(_sudo(f"install -m 0755 '{BING_WP_REPO_SCRIPT}' '{BING_WP_SCRIPT}'"), timeout=30)
    if r["returncode"] != 0:
        return {"success": False, "message": "スクリプトの導入に失敗しました: " + (r["stderr"] or r["stdout"]).strip()[:300],
                **await _bing_wp_status()}
    if enable:
        cmd = (f"{_sudo('mkdir -p /etc/cron.d')}"
               f" && printf %s {shlex.quote(BING_WP_CRON_CONTENT)} | {_sudo('tee ' + shlex.quote(BING_WP_CRON))} >/dev/null")
        r = await run_cmd(cmd, timeout=30)
        if r["returncode"] != 0:
            return {"success": False,
                    "message": "cron 登録に失敗しました: " + (r["stderr"] or r["stdout"]).strip()[:300],
                    **await _bing_wp_status()}
        msg = "有効にしました。毎日 07:30 と PC 起動時に、その日の画像を未取得なら取得して壁紙に設定します。"
    else:
        r = await run_cmd(_sudo(f"rm -f {shlex.quote(BING_WP_CRON)}"), timeout=30)
        if r["returncode"] != 0:
            return {"success": False,
                    "message": "cron 削除に失敗しました: " + (r["stderr"] or r["stdout"]).strip()[:300],
                    **await _bing_wp_status()}
        msg = "無効にしました。cron を削除しました (追加された壁紙画像はそのまま残ります)。"
    return {"success": True, "message": msg, **await _bing_wp_status()}


@app.post("/api/apps/bing-wallpaper/run")
async def bing_wallpaper_run():
    """Bing壁紙スクリプトを今すぐ 1 回実行する。"""
    username, _home, _shell = get_primary_user()
    if not username:
        return {"success": False, "message": "対象ユーザーを特定できませんでした"}
    # 手動実行では本日分を取得済みでも強制的に再取得する
    r = await run_cmd(f"{BING_WP_SCRIPT} --force", timeout=420)
    out = (r["stdout"] or "").strip()
    ok = r["returncode"] == 0 and (out.startswith("ok:") or out.startswith("warn:"))
    if r["returncode"] != 0 and not out:
        out = r["stderr"] or "スクリプトの実行に失敗しました"
    return {"success": ok, "message": out.splitlines()[0] if out else "実行完了",
            "output": out[-2000:], **await _bing_wp_status()}


async def _restart_self_service() -> None:
    """antiX-UI 自身のサービスを再起動する (runit / ユーザーサービス / systemd)。"""
    if INIT_SYSTEM == "runit":
        _username, _home, _shell = get_primary_user()
        if os.path.lexists(os.path.join(RUNIT_SERVICE_DIR, "antixui")):
            await run_cmd(
                f"{_sudo('env SVDIR=' + RUNIT_SERVICE_DIR + ' sv')} restart antixui", timeout=15)
            return
        for _base in ("~/.runit/service", "~/.config/service"):
            _p = os.path.expanduser(os.path.join(_base, "antixui"))
            # ユーザーサービスはプライマリユーザーとして sv を実行する
            if os.path.isdir(_p):
                if IS_ROOT:
                    await run_cmd(
                        f"sudo -u {shlex.quote(_username)} env SVDIR={shlex.quote(os.path.dirname(_p))}"
                        f" HOME={shlex.quote(_home)} sv restart antixui", timeout=15)
                else:
                    await run_cmd(f"env SVDIR={shlex.quote(os.path.dirname(_p))} sv restart antixui",
                                  timeout=15)
                return
    if INIT_SYSTEM == "systemd":
        await run_cmd(_sudo("systemctl restart antixui"), timeout=15)
        return
    await run_cmd(_sudo("/etc/init.d/antixui restart"), timeout=15)


@app.post("/api/antixui/restart")
async def restart_antixui():
    """Restart antiX-UI service."""
    async def do_restart():
        await asyncio.sleep(0.5)
        await _restart_self_service()
    asyncio.create_task(do_restart())
    return {"success": True, "stdout": "Restarting...", "errors": ""}


# --- antiX-UI self-update ---
if os.getuid() == 0:
    SERVUI_UPDATE_LOG = "/var/log/antixui-update.log"
    SERVUI_UPDATE_PID = "/run/antixui-update.pid"
else:
    SERVUI_UPDATE_LOG = f"/tmp/antixui-update-{os.getuid()}.log"
    SERVUI_UPDATE_PID = f"/tmp/antixui-update-{os.getuid()}.pid"


@app.post("/api/system/selfupdate")
async def system_selfupdate():
    """Start antiX-UI self-update as a detached process.

    The updater runs independently of this server, so it always finishes
    even though the files being replaced belong to the running service.
    完了後はフロントエンドが自動で再起動→リフレッシュを実行する。
    """
    try:
        with open(SERVUI_UPDATE_PID, encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return {"success": False, "message": "アップデートが既に実行中です"}
    except FileNotFoundError:
        pass
    except (ValueError, ProcessLookupError):
        pass
    except PermissionError:
        return {"success": False, "message": "アップデートが既に実行中です"}

    script = "\n".join([
        "set -e",
        f"echo $$ > {SERVUI_UPDATE_PID}",
        f"trap 'rm -f {SERVUI_UPDATE_PID}' EXIT",
        f"exec > {SERVUI_UPDATE_LOG} 2>&1",
        'echo "[antiX-UI update] start $(date)"',
        "rm -rf /tmp/antixui-update",
        "git clone --depth 1 https://github.com/hirogura/antixui.git /tmp/antixui-update",
        "sudo bash /tmp/antixui-update/setup.sh --no-restart",
        'echo "[antiX-UI update] done $(date)"',
        "echo __SERVUI_UPDATE_DONE__",
    ]) + "\n"

    await asyncio.create_subprocess_exec(
        "/bin/bash", "-c", script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"success": True, "message": "アップデートを開始しました"}


@app.get("/api/system/selfupdate/status")
async def system_selfupdate_status():
    """Return current self-update progress (running flag + log tail)."""
    running = False
    try:
        with open(SERVUI_UPDATE_PID, encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        running = True
    except Exception:
        running = False

    log_tail = ""
    done = False
    try:
        with open(SERVUI_UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            content = f.read()
        done = "__SERVUI_UPDATE_DONE__" in content
        log_tail = content[-3000:]
    except OSError:
        pass

    return {"running": running, "done": done, "log": log_tail}


@app.post("/api/system/reboot")
async def reboot_system():
    """Reboot the host system."""
    async def do_reboot():
        await asyncio.sleep(1.0)
        await run_cmd(f"{_sudo('/usr/sbin/reboot')} || {_sudo('/sbin/reboot')} || {_sudo('reboot')}", timeout=15)
    asyncio.create_task(do_reboot())
    return {"success": True, "message": "システムを再起動しています..."}


@app.post("/api/system/shutdown")
async def shutdown_system():
    """Shut down the host system."""
    async def do_shutdown():
        await asyncio.sleep(1.0)
        await run_cmd(f"{_sudo('/usr/sbin/poweroff')} || {_sudo('/sbin/poweroff')} || {_sudo('poweroff')}", timeout=15)
    asyncio.create_task(do_shutdown())
    return {"success": True, "message": "システムをシャットダウンしています..."}


# ============================================================
# 8. GRUB Management (based on /iso/grub-manage.sh)
# ============================================================
GRUB_CUSTOM_FILE = "/etc/grub.d/40_custom"
GRUB_BACKUP_DIR = "/root/grub-backups"
GRUB_ONCE_BAK = "/var/tmp/grub-once-default-grub.bak"
GRUB_ONCE_RESTORE = "/usr/local/sbin/grub-menu-once-restore.sh"
GRUB_ONCE_HOOK = "/etc/runit/rc-local/99-antixui-grub-restore.start"
_GRUB_ENTRY_RE = re.compile(r"""^\s*(?:menuentry|submenu)\s+['"]([^'"]*)['"]""")
_ISO_BOOT_CANDIDATES = [
    ("casper/vmlinuz", "casper/initrd", "casper"),
    ("casper/vmlinuz.efi", "casper/initrd.lz", "casper"),
    ("live/vmlinuz", "live/initrd.img", "live"),
    ("live/vmlinuz.efi", "live/initrd.img", "live"),
]


def _find_grub_cfg() -> str:
    for f in ("/boot/grub/grub.cfg", "/boot/grub2/grub.cfg", "/boot/efi/EFI/ubuntu/grub.cfg"):
        if os.path.isfile(f):
            return f
    return ""


async def _read_text(path: str) -> str | None:
    """Read a file, falling back to sudo cat when permission denied."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except PermissionError:
        res = await run_cmd(_sudo(f"cat {shlex.quote(path)}"))
        return res["stdout"] if res["returncode"] == 0 else None
    except OSError:
        return None


def _parse_grub_cfg(content: str) -> list[dict]:
    """Parse grub.cfg into entry list (mirrors grub-manage.sh parse_grub_cfg)."""
    lines = content.split("\n")

    custom_names: set[str] = set()
    in_cs = False
    begin_re = re.compile(r"^###\ BEGIN\ (.+)\ ###$")
    end_re = re.compile(r"^###\ END\ (.+)\ ###$")
    for line in lines:
        m = begin_re.match(line.strip())
        if m:
            in_cs = m.group(1).strip() == GRUB_CUSTOM_FILE
            continue
        m = end_re.match(line.strip())
        if m:
            in_cs = False
            continue
        if in_cs:
            em = _GRUB_ENTRY_RE.match(line)
            if em:
                custom_names.add(em.group(1))

    def src_of(name: str) -> str:
        return "custom" if name in custom_names else "auto"

    entries: list[dict] = []
    top_index = -1
    in_submenu = False
    sub_index = -1
    sub_top_index = -1

    for line in lines:
        if not in_submenu and re.match(r"^submenu\s", line):
            top_index += 1
            sub_top_index = top_index
            in_submenu = True
            sub_index = -1
            m = _GRUB_ENTRY_RE.match(line)
            name = m.group(1) if m else ""
            entries.append({"name": name, "class": "submenu_header",
                            "grub_id": str(top_index), "source": src_of(name)})
            continue
        if in_submenu and re.match(r"^}\s*$", line):
            in_submenu = False
            sub_top_index = -1
            continue
        if in_submenu and re.match(r"^\s+menuentry\s", line):
            sub_index += 1
            m = _GRUB_ENTRY_RE.match(line)
            name = m.group(1) if m else ""
            entries.append({"name": name, "class": "sub_entry",
                            "grub_id": f"{sub_top_index}>{sub_index}", "source": src_of(name)})
            continue
        if not in_submenu and re.match(r"^menuentry\s", line):
            top_index += 1
            m = _GRUB_ENTRY_RE.match(line)
            name = m.group(1) if m else ""
            entries.append({"name": name, "class": "toplevel",
                            "grub_id": str(top_index), "source": src_of(name)})
            continue

    return entries


async def _grub_settings() -> dict:
    result = {"default": None, "timeout": None,
              "saved_entry": None, "next_entry": None, "recordfail": None}
    txt = await _read_text("/etc/default/grub")
    if txt:
        for line in txt.splitlines():
            line = line.strip()
            if line.startswith("GRUB_DEFAULT="):
                result["default"] = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("GRUB_TIMEOUT="):
                result["timeout"] = line.split("=", 1)[1].strip().strip('"')

    # /etc/default/grub は末尾で grub.mx-defaults を取り込むため、
    # 実効値 (シェルで読んだ値) を最終結果にする
    _eff = await run_cmd(
        'bash -c \'. /etc/default/grub >/dev/null 2>&1; printf %s "${GRUB_DEFAULT:-}"\'', timeout=5)
    if _eff["stdout"].strip():
        result["default"] = _eff["stdout"].strip()

    for env_file in ("/boot/grub/grubenv", "/boot/grub2/grubenv"):
        if not os.path.isfile(env_file):
            continue
        res = await run_cmd(f"grub-editenv {shlex.quote(env_file)} list 2>/dev/null")
        for line in res["stdout"].splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "saved_entry":
                result["saved_entry"] = v
            elif k == "next_entry":
                result["next_entry"] = v
            elif k == "recordfail":
                result["recordfail"] = v
        break
    return result


async def _efi_entries() -> list[dict]:
    which = await run_cmd("which efibootmgr")
    if which["returncode"] != 0:
        return []
    res = await run_cmd(_sudo("efibootmgr"), timeout=10)
    out = []
    for line in res["stdout"].splitlines():
        line = line.rstrip()
        if not line:
            continue
        out.append({"text": line, "active": line.startswith("*")})
    return out


async def _stale_grub_backups() -> list[str]:
    res = await run_cmd("find /etc/grub.d -maxdepth 1 -name '40_custom.bak.*' 2>/dev/null")
    return [l.strip() for l in res["stdout"].splitlines() if l.strip()]


@app.get("/api/grub/info")
async def grub_info():
    """Get GRUB config path, parsed entries, current settings, EFI entries."""
    cfg = _find_grub_cfg()
    content = await _read_text(cfg) if cfg else None
    if content is None and cfg:
        # grub.cfg は 0600 root のことが多いため sudo 経由で読む
        r = await run_cmd(_sudo(f"cat {shlex.quote(cfg)}"), timeout=15)
        if r["returncode"] == 0:
            content = r["stdout"]
    entries = _parse_grub_cfg(content) if content else []
    return {
        "cfg_path": cfg,
        "custom_file": GRUB_CUSTOM_FILE,
        "entries": entries,
        "settings": await _grub_settings(),
        "efi": await _efi_entries(),
        "stale_backups": await _stale_grub_backups(),
        "next_menu_armed": os.path.isfile(GRUB_ONCE_BAK),
    }



# --- /iso 状態 (antix-resize / antix-clonezilla 連携カード用) ---
# cachy-ui の Limine 編集「/iso 状態」カードに相当する。
# 状態表示のみを行い、実際の作成/セットアップは同梱スクリプト
# (iso-tools/antix-resize, iso-tools/antix-clonezilla) を
# ターミナルから実行する (破壊的操作を API 直行にしないため)。
def _iso_file_kind(name: str) -> str:
    low = name.lower()
    if low.startswith("clonezilla-live-"):
        return "clonezilla"
    if "antix" in low:
        return "antix"
    return "iso"


async def _root_is_last_partition() -> tuple[bool | None, str, str]:
    """(ルートがディスク最後尾か, ルートのfstype, ディスクのPTTYPE)。判定不能時は None。"""
    try:
        src_res = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
        root_src = _plain_block_dev(src_res["stdout"].splitlines()[0] if src_res["stdout"].splitlines() else "")
        fst_res = await run_cmd("findmnt -n -o FSTYPE /", timeout=5)
        root_fstype = fst_res["stdout"].strip()
        if not root_src.startswith("/dev/"):
            return None, root_fstype, ""
        pk_res = await run_cmd(f"lsblk -ndo PKNAME {shlex.quote(root_src)}", timeout=5)
        disk_name = pk_res["stdout"].strip().splitlines()[0].strip() if pk_res["stdout"].strip() else ""
        if not disk_name:
            return None, root_fstype, ""
        pt_res = await run_cmd(f"lsblk -ndo PTTYPE /dev/{shlex.quote(disk_name)}", timeout=5)
        pttype = pt_res["stdout"].strip()
        part_name = os.path.basename(root_src)
        disk_dir = Path(f"/sys/block/{disk_name}")
        root_start = int((disk_dir / part_name / "start").read_text().strip())
        root_sectors = int((disk_dir / part_name / "size").read_text().strip())
        root_end = root_start + root_sectors - 1
        is_last = True
        for pdir in disk_dir.iterdir():
            if not (pdir / "size").is_file() or not (pdir / "start").is_file():
                continue
            pname = pdir.name
            if not (pname.startswith(f"{disk_name}p") or re.fullmatch(re.escape(disk_name) + r"[0-9]+", pname)):
                continue
            pend = int((pdir / "start").read_text().strip()) + int((pdir / "size").read_text().strip()) - 1
            if pend > root_end:
                is_last = False
                break
        return is_last, root_fstype, pttype
    except Exception:
        return None, "", ""


@app.get("/api/iso/status")
async def iso_status():
    """/iso パーティション状態・ISO ファイル・Clonezilla セットアップ状態を返す。"""
    mnt = await run_cmd("findmnt -n -o SOURCE,FSTYPE,SIZE,TARGET --target /iso", timeout=5)
    iso_mounted = mnt["returncode"] == 0
    iso_info = mnt["stdout"].strip()
    parts = iso_info.split() if iso_info else []
    iso_device = _plain_block_dev(parts[0]) if parts else ""
    iso_fstype = parts[1] if len(parts) > 1 else ""
    iso_size = parts[2] if len(parts) > 2 else ""

    # 未マウント時は fstab から /iso の定義を探す
    iso_in_fstab = False
    fstab_spec = ""
    try:
        for line in Path("/etc/fstab").read_text(encoding="utf-8", errors="replace").splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[1] == "/iso" and not line.lstrip().startswith("#"):
                iso_in_fstab = True
                fstab_spec = fields[0]
                break
    except OSError:
        pass
    if not iso_device and fstab_spec.startswith("/dev/"):
        iso_device = fstab_spec

    iso_uuid = ""
    if iso_device:
        r = await run_cmd(f"blkid -s UUID -o value {shlex.quote(iso_device)} 2>/dev/null", timeout=5)
        iso_uuid = r["stdout"].strip()

    iso_df: dict = {}
    if iso_mounted:
        r = await run_cmd("df -P /iso", timeout=5)
        lines = r["stdout"].strip().splitlines()
        if len(lines) >= 2:
            f = lines[1].split()
            if len(f) >= 6:
                def _kb(v):
                    try:
                        return _disk_fmt_bytes(int(v) * 1024)
                    except (TypeError, ValueError):
                        return v
                iso_df = {"size": _kb(f[1]), "used": _kb(f[2]), "avail": _kb(f[3]), "use_percent": f[4]}

    iso_files: list[dict] = []
    if iso_mounted:
        try:
            entries = []
            for entry in Path("/iso").iterdir():
                if entry.is_file() and entry.name.lower().endswith(".iso"):
                    st = entry.stat()
                    entries.append({
                        "name": entry.name,
                        "path": str(entry),
                        "size_bytes": st.st_size,
                        "size": _disk_fmt_bytes(st.st_size),
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "kind": _iso_file_kind(entry.name),
                    })
            entries.sort(key=lambda e: e["mtime"], reverse=True)
            iso_files = entries
        except OSError:
            iso_files = []
    clonezilla_isos = [f for f in iso_files if f["kind"] == "clonezilla"]

    # GRUB 登録状態 (40_custom のマーカーで判定)
    custom_text = await _read_text(GRUB_CUSTOM_FILE) or ""
    if not custom_text and os.path.isfile(GRUB_CUSTOM_FILE):
        r = await run_cmd(_sudo(f"cat {shlex.quote(GRUB_CUSTOM_FILE)}"), timeout=10)
        custom_text = r["stdout"] if r["returncode"] == 0 else ""
    manual_entry = "# BEGIN antix-clonezilla-manual" in custom_text
    backup_entry = BACKUP_ENTRY_BEGIN in custom_text

    helpers = {
        "backup": os.path.isfile("/usr/local/sbin/clonezilla-backup"),
        "restore": os.path.isfile("/usr/local/sbin/clonezilla-restore"),
    }

    username, home, _shell = get_primary_user()
    shortcuts = {"backup": False, "restore": False}
    try:
        desktop_dir = await asyncio.to_thread(_get_desktop_dir, username, home)
        shortcuts = {
            "backup": os.path.isfile(os.path.join(desktop_dir, "バックアップ.desktop")),
            "restore": os.path.isfile(os.path.join(desktop_dir, "復元.desktop")),
        }
    except Exception:
        pass

    grub_settings = await _grub_settings()  # default は実効値 (mx-defaults 含む)
    root_is_last, root_fstype, disk_pttype = await _root_is_last_partition()

    return {
        "iso_mounted": iso_mounted,
        "iso_info": iso_info,
        "iso_device": iso_device,
        "iso_fstype": iso_fstype,
        "iso_size": iso_size,
        "iso_uuid": iso_uuid,
        "iso_in_fstab": iso_in_fstab,
        "iso_df": iso_df,
        "iso_files": iso_files,
        "clonezilla_isos": clonezilla_isos,
        "clonezilla_present": len(clonezilla_isos) > 0,
        "manual_entry_registered": manual_entry,
        "backup_entry_registered": backup_entry,
        "helpers": helpers,
        "desktop_shortcuts": shortcuts,
        "grub_default": grub_settings.get("default"),
        "reserve_job_pending": os.path.isfile("/etc/antix-isopart/job"),
        "root_fstype": root_fstype,
        "root_is_last_partition": root_is_last,
        "disk_pttype": disk_pttype,
        "bundled": {
            "reserve": (BASE_DIR / "iso-tools" / "antix-resize" / "reserve.sh").is_file(),
            "clonezilla_setup": (BASE_DIR / "iso-tools" / "antix-clonezilla" / "setup-clonezilla-iso.sh").is_file(),
        },
    }


@app.get("/api/grub/partitions")
async def grub_partitions():
    """List partitions / LVM logical volumes usable as ISO storage."""
    res = await run_cmd(
        "lsblk -J -o NAME,SIZE,FSTYPE,TYPE,LABEL,MOUNTPOINTS 2>/dev/null", timeout=10
    )
    parts: list[dict] = []
    try:
        data = json.loads(res["stdout"])

        def walk(dev):
            name = dev.get("name", "")
            dtype = dev.get("type", "")
            fstype = dev.get("fstype") or ""
            if not name.startswith("loop") and dtype in ("part", "lvm") and fstype != "LVM2_member":
                mps = dev.get("mountpoints")
                if isinstance(mps, list):
                    mp = next((m for m in mps if m), "")
                elif isinstance(mps, str):
                    mp = mps
                else:
                    mp = ""
                parts.append({
                    "name": name,
                    "size": dev.get("size", ""),
                    "fstype": fstype,
                    "label": (dev.get("label") or "").strip(),
                    "mountpoint": mp,
                    "is_lvm": dtype == "lvm",
                    "supported": fstype in ("ext2", "ext3", "ext4", "xfs"),
                })
            for c in dev.get("children") or []:
                walk(c)

        for d in data.get("blockdevices", []):
            walk(d)
    except (json.JSONDecodeError, KeyError, TypeError):
        pass
    return {"partitions": parts}


async def _resolve_part_device(name: str) -> tuple[str, bool] | None:
    """Resolve partition/LV name to device path. Returns (path, is_lvm) or None."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return None
    mapper = f"/dev/mapper/{name}"
    r1 = await run_cmd(f"test -b {shlex.quote(mapper)}")
    if r1["returncode"] == 0:
        return mapper, True
    dev = f"/dev/{name}"
    r2 = await run_cmd(f"test -b {shlex.quote(dev)}")
    if r2["returncode"] == 0:
        return dev, False
    return None


async def _detect_boot_paths(iso_path: str) -> tuple[str, str, str]:
    """Loop-mount an ISO read-only and detect vmlinuz/initrd paths (like _detect_boot_paths in the script).

    Returns (vmlinuz, initrd, boot_type) where boot_type is one of:
    'casper', 'live', 'clonezilla', or 'custom'.
    """
    tmp = f"/mnt/_antixui_isoinspect_{os.getpid()}"
    await run_cmd(_sudo(f"mkdir -p {shlex.quote(tmp)}"))
    vmlinuz, initrd, boot_type = "UNKNOWN", "UNKNOWN", "custom"
    mounted = False
    try:
        mres = await run_cmd(
            _sudo(f"mount -o loop,ro {shlex.quote(iso_path)} {shlex.quote(tmp)}"), timeout=30
        )
        if mres["returncode"] == 0:
            mounted = True
            tests = " ; ".join(
                f"test -f {shlex.quote(tmp + '/' + c[0])} && echo {shlex.quote(c[0])}"
                for c in _ISO_BOOT_CANDIDATES
            )
            tres = await run_cmd(_sudo(tests), timeout=10)
            found = [l.strip() for l in tres["stdout"].splitlines() if l.strip()]
            if found:
                for c in _ISO_BOOT_CANDIDATES:
                    if c[0] == found[0]:
                        vmlinuz, initrd, boot_type = f"/{c[0]}", f"/{c[1]}", c[2]
                        break
                # Detect Clonezilla: live/vmlinuz + live/filesystem.squashfs
                if boot_type == "live":
                    cz_check = await run_cmd(
                        _sudo(f"test -f {shlex.quote(tmp + '/live/filesystem.squashfs')}"),
                        timeout=5,
                    )
                    if cz_check["returncode"] == 0:
                        boot_type = "clonezilla"
            else:
                fres = await run_cmd(
                    _sudo(f"find {shlex.quote(tmp)} -name 'vmlinuz*' 2>/dev/null | head -1"),
                    timeout=15,
                )
                vfound = fres["stdout"].strip()
                if vfound:
                    vmlinuz = vfound[len(tmp):] if vfound.startswith(tmp) else f"/{os.path.basename(vfound)}"
                    vdir = os.path.dirname(vfound)
                    ires = await run_cmd(
                        _sudo(f"find {shlex.quote(vdir)} -name 'initrd*' 2>/dev/null | head -1"),
                        timeout=15,
                    )
                    ifound = ires["stdout"].strip()
                    initrd = (ifound[len(tmp):] if ifound.startswith(tmp) else "") or "UNKNOWN"
                    boot_type = "custom"
    finally:
        if mounted:
            await run_cmd(_sudo(f"umount {shlex.quote(tmp)}"), timeout=15)
        await run_cmd(_sudo(f"rmdir {shlex.quote(tmp)} 2>/dev/null"))
    return vmlinuz, initrd, boot_type


@app.post("/api/grub/isos")
async def grub_scan_isos(req: Request):
    """Mount a partition temporarily, list ISO files with auto-detected boot paths."""
    data = await _get_json(req)
    name = (data.get("device") or "").strip()

    resolved = await _resolve_part_device(name)
    if not resolved:
        return {"success": False, "error": f"デバイス {name} が見つかりません"}
    part_dev, is_lvm = resolved

    cur_mp_res = await run_cmd(f"lsblk -no MOUNTPOINTS {shlex.quote(part_dev)} 2>/dev/null | head -1")
    cur_mp = cur_mp_res["stdout"].strip()
    tmp_mp = f"/mnt/_antixui_isoboot_{os.getpid()}"
    mount_point = cur_mp
    mounted_here = False
    if not mount_point:
        mk = await run_cmd(_sudo(f"mkdir -p {shlex.quote(tmp_mp)}"))
        if mk["returncode"] != 0:
            return {"success": False, "error": "一時マウントポイントを作成できませんでした"}
        mres = await run_cmd(
            _sudo(f"mount {shlex.quote(part_dev)} {shlex.quote(tmp_mp)}"), timeout=30
        )
        if mres["returncode"] != 0:
            await run_cmd(_sudo(f"rmdir {shlex.quote(tmp_mp)} 2>/dev/null"))
            return {"success": False, "error": f"マウントに失敗しました: {mres['stderr'].strip()}"}
        mount_point = tmp_mp
        mounted_here = True

    try:
        fres = await run_cmd(
            f"find {shlex.quote(mount_point)} -maxdepth 2 -name '*.iso' 2>/dev/null", timeout=20
        )
        iso_full_paths = [l.strip() for l in fres["stdout"].splitlines() if l.strip()]
        isos = []
        for full in iso_full_paths:
            sz_res = await run_cmd(f"du -sh {shlex.quote(full)} 2>/dev/null | cut -f1")
            vmin, ird, btype = await _detect_boot_paths(full)
            isos.append({
                "path": full[len(mount_point):] or f"/{os.path.basename(full)}",
                "size": sz_res["stdout"].strip(),
                "vmlinuz": vmin,
                "initrd": ird,
                "boot_type": btype,
            })
        uuid_res = await run_cmd(f"blkid -s UUID -o value {shlex.quote(part_dev)} 2>/dev/null")
        return {
            "success": True,
            "device": part_dev,
            "is_lvm": is_lvm,
            "uuid": uuid_res["stdout"].strip(),
            "isos": isos,
        }
    finally:
        if mounted_here:
            await run_cmd(_sudo(f"umount {shlex.quote(mount_point)}"), timeout=20)
            await run_cmd(_sudo(f"rmdir {shlex.quote(mount_point)} 2>/dev/null"))


def _validate_grub_path(p: str) -> bool:
    if not p.startswith("/"):
        return False
    if ".." in p.split("/"):
        return False
    return not any(ch in p for ch in ('"', "'", "`", "\\", "\n", "\r", "$", ";", "&", "|", "<", ">"))


def _build_iso_grub_entry(menu_label: str, iso_rel: str, vmlinuz: str, initrd: str,
                          boot_type: str, *, is_lvm: bool, lvm_name: str, part_uuid: str) -> str:
    """Generate a menuentry block (same format as grub-manage.sh).

    For Clonezilla ISOs (boot_type='clonezilla'), adds toram and ocs_* parameters
    so the live system loads into RAM and the ISO partition is freed for read-write
    access by Clonezilla.
    """
    if boot_type == "clonezilla":
        params = (
            "boot=live union=overlay username=user config components quiet noswap noeject "
            "nofastboot ip=frommedia locales=en_US.UTF-8 keyboard-layouts=NONE toram "
            "ocs_lang=en_US.UTF-8 ocs_live_batch=\"yes\" ocs_final_action=reboot "
            "findiso=$isofile"
        )
    elif boot_type == "casper":
        params = "boot=casper iso-scan/filename=$isofile quiet splash ---"
    elif boot_type == "live":
        params = "boot=live iso-scan/filename=$isofile quiet splash"
    else:
        params = "iso-scan/filename=$isofile quiet splash"

    if is_lvm:
        return (
            f'\nmenuentry "{menu_label} (ISO Loop Boot)" {{\n'
            "    insmod part_gpt\n"
            "    insmod lvm\n"
            "    insmod ext2\n"
            "    insmod loopback\n"
            "    insmod iso9660\n"
            f"    set root='(lvm/{lvm_name})'\n"
            f'    set isofile="{iso_rel}"\n'
            "    loopback loop $isofile\n"
            f"    linux  (loop){vmlinuz} {params}\n"
            f"    initrd (loop){initrd}\n"
            "}\n"
        )
    return (
        f'\nmenuentry "{menu_label} (ISO Loop Boot)" {{\n'
        "    insmod part_gpt\n"
        "    insmod ext2\n"
        "    insmod loopback\n"
        "    insmod iso9660\n"
        f"    search --no-floppy --fs-uuid --set=isodev {part_uuid}\n"
        f'    set isofile="{iso_rel}"\n'
        "    loopback loop ($isodev)$isofile\n"
        f"    linux  (loop){vmlinuz} {params}\n"
        f"    initrd (loop){initrd}\n"
        "}\n"
    )


async def _backup_grub_custom() -> str | None:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = f"{GRUB_BACKUP_DIR}/40_custom.bak.{ts}"
    await run_cmd(_sudo(f"mkdir -p {shlex.quote(GRUB_BACKUP_DIR)}"))
    res = await run_cmd(_sudo(f"cp {shlex.quote(GRUB_CUSTOM_FILE)} {shlex.quote(dst)}"))
    return dst if res["returncode"] == 0 else None


async def _append_to_custom(block: str) -> tuple[bool, str]:
    try:
        with open(GRUB_CUSTOM_FILE, "a", encoding="utf-8") as f:
            f.write(block)
        return True, ""
    except PermissionError:
        fd, tmp = tempfile.mkstemp(prefix="antixui_grub_", dir="/tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(block)
        try:
            res = await run_cmd(
                _sudo(f"sh -c 'cat {shlex.quote(tmp)} >> {shlex.quote(GRUB_CUSTOM_FILE)}'")
            )
            return res["returncode"] == 0, res["stderr"]
        finally:
            os.unlink(tmp)


async def _write_root_file(path: str, content: str) -> tuple[bool, str]:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True, ""
    except PermissionError:
        fd, tmp = tempfile.mkstemp(prefix="antixui_grub_", dir="/tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            res = await run_cmd(_sudo(f"cp {shlex.quote(tmp)} {shlex.quote(path)}"))
            return res["returncode"] == 0, res["stderr"]
        finally:
            os.unlink(tmp)


@app.post("/api/grub/entries/add")
async def grub_entries_add(req: Request):
    """Append ISO loop boot entries to 40_custom, backup first, then update-grub."""
    data = await _get_json(req)
    name = (data.get("device") or "").strip()
    isos = data.get("isos") or []
    if not isinstance(isos, list) or not isos:
        raise HTTPException(status_code=400, detail="isos are required")

    resolved = await _resolve_part_device(name)
    if not resolved:
        return {"success": False, "message": f"デバイス {name} が見つかりません"}
    part_dev, is_lvm = resolved
    lvm_name = os.path.basename(part_dev) if is_lvm else ""

    part_uuid = ""
    if not is_lvm:
        ures = await run_cmd(f"blkid -s UUID -o value {shlex.quote(part_dev)} 2>/dev/null")
        part_uuid = ures["stdout"].strip()
        if not part_uuid:
            return {"success": False, "message": "パーティションのUUIDを取得できませんでした"}

    cleaned: list[tuple[str, str, str, str]] = []
    for iso in isos:
        iso_rel = str(iso.get("path", "")).strip()
        vmin = str(iso.get("vmlinuz", "")).strip()
        ird = str(iso.get("initrd", "")).strip()
        btype = str(iso.get("boot_type", "custom")).strip() or "custom"
        if not _validate_grub_path(iso_rel) or not _validate_grub_path(vmin) or not _validate_grub_path(ird):
            return {"success": False, "message": f"無効なパスが含まれています: {iso_rel}"}
        cleaned.append((iso_rel, vmin, ird, btype))

    t = await run_cmd(f"test -f {shlex.quote(GRUB_CUSTOM_FILE)}")
    if t["returncode"] != 0:
        return {"success": False, "message": f"{GRUB_CUSTOM_FILE} が見つかりません"}

    bak = await _backup_grub_custom()
    if not bak:
        return {"success": False, "message": "バックアップの作成に失敗しました"}

    blocks = []
    added_labels = []
    for iso_rel, vmin, ird, btype in cleaned:
        menu_label = re.sub(r"[\"'`\\$;&|<>\n\r]", "", os.path.basename(iso_rel))
        if menu_label.endswith(".iso"):
            menu_label = menu_label[:-4]
        blocks.append(_build_iso_grub_entry(
            menu_label, iso_rel, vmin, ird, btype,
            is_lvm=is_lvm, lvm_name=lvm_name, part_uuid=part_uuid,
        ))
        added_labels.append(menu_label)

    ok, err = await _append_to_custom("\n".join(blocks))
    if not ok:
        return {"success": False, "message": f"{GRUB_CUSTOM_FILE}への追記に失敗しました: {err}"}

    upd = await run_cmd(_sudo("update-grub"), timeout=180)
    tail_lines = [l for l in upd["stdout"].splitlines() if l.strip()][-8:]
    msg = f"{len(added_labels)}件のISOループブートエントリーを追加しました ({', '.join(added_labels)})\nバックアップ: {bak}"
    if upd["returncode"] == 0:
        msg += "\nupdate-grub 完了"
    else:
        msg += "\n警告: update-grubでエラーが発生しました。ターミナルで sudo update-grub を確認してください。"
    return {"success": True, "message": msg, "output": "\n".join(tail_lines)}


def _remove_menuentry_block(content: str, name: str, occurrence: int) -> str:
    """Remove the Nth occurrence of a menuentry block by brace depth tracking."""
    out = []
    skip = False
    depth = 0
    match_count = 0
    for line in content.split("\n"):
        if not skip and "menuentry" in line and name in line:
            match_count += 1
            if match_count == occurrence:
                skip = True
                depth = 0
                continue
        if skip:
            for ch in line:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth <= 0:
                        skip = False
                        break
            continue
        out.append(line)
    return "\n".join(out)


@app.post("/api/grub/entries/delete")
async def grub_entries_delete(req: Request):
    """Delete custom (40_custom-derived) entries by index, backup first, then update-grub."""
    data = await _get_json(req)
    indices = data.get("indices")
    if not isinstance(indices, list) or not indices:
        raise HTTPException(status_code=400, detail="indices are required")

    cfg = _find_grub_cfg()
    if not cfg:
        return {"success": False, "message": "grub.cfgが見つかりません"}
    content_cfg = await _read_text(cfg)
    if content_cfg is None:
        return {"success": False, "message": "grub.cfgを読み取れませんでした"}
    entries = _parse_grub_cfg(content_cfg)

    deletable = {i for i, e in enumerate(entries)
                 if e["source"] == "custom" and e["class"] != "submenu_header"}
    try:
        req_idx = [int(i) for i in indices]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid indices")
    if any(i < 0 or i >= len(entries) or i not in deletable for i in req_idx):
        return {"success": False, "message": "削除できないエントリーが含まれています（40_custom由来のみ削除可能）"}

    occ_map: dict[str, list[int]] = {}
    for num in req_idx:
        tname = entries[num]["name"]
        occ = 0
        for i, e in enumerate(entries):
            if e["source"] != "custom" or e["class"] == "submenu_header":
                continue
            if e["name"] == tname:
                occ += 1
            if i == num:
                break
        occ_map.setdefault(tname, []).append(occ)

    content = await _read_text(GRUB_CUSTOM_FILE)
    if content is None:
        return {"success": False, "message": f"{GRUB_CUSTOM_FILE} を読み取れませんでした"}

    bak = await _backup_grub_custom()
    if not bak:
        return {"success": False, "message": "バックアップの作成に失敗しました"}

    removed = []
    for tname, occs in occ_map.items():
        for occ in sorted(set(occs), reverse=True):
            content = _remove_menuentry_block(content, tname, occ)
            removed.append(f"{tname}（{occ}番目）")

    ok, err = await _write_root_file(GRUB_CUSTOM_FILE, content)
    if not ok:
        return {"success": False, "message": f"{GRUB_CUSTOM_FILE}の更新に失敗しました: {err}"}

    upd = await run_cmd(_sudo("update-grub"), timeout=180)
    tail_lines = [l for l in upd["stdout"].splitlines() if l.strip()][-8:]
    msg = "削除しました: " + ", ".join(removed) + f"\nバックアップ: {bak}"
    msg += "\nupdate-grub 完了" if upd["returncode"] == 0 else "\n警告: update-grubでエラーが発生しました"
    return {"success": True, "message": msg, "output": "\n".join(tail_lines)}


@app.post("/api/grub/cleanup-backups")
async def grub_cleanup_backups():
    """Remove stale 40_custom.bak.* files from /etc/grub.d (they resurrect deleted entries)."""
    stales = await _stale_grub_backups()
    if not stales:
        return {"success": True, "message": "削除すべき古いバックアップはありません"}
    files = " ".join(shlex.quote(f) for f in stales)
    res = await run_cmd(_sudo(f"rm -f {files}"))
    if res["returncode"] != 0:
        return {"success": False, "message": f"削除に失敗しました: {res['stderr']}"}
    return {"success": True, "message": f"{len(stales)}件の古いバックアップを削除しました"}


_GRUB_ONCE_RESTORE_SCRIPT = """#!/bin/bash
set -euo pipefail
BAK="/var/tmp/grub-once-default-grub.bak"
if [ -f "$BAK" ]; then
  cp "$BAK" /etc/default/grub
  if update-grub >/dev/null 2>&1; then
    rm -f "$BAK"
  fi
fi
if [ ! -f "$BAK" ]; then
  rm -f /etc/runit/rc-local/99-antixui-grub-restore.start
fi
"""

_GRUB_ONCE_HOOK_CONTENT = """#!/bin/sh
# antiX-UI: 次回起動時の GRUB メニュー表示を1回で戻す (runit rc-local フック)
/usr/local/sbin/grub-menu-once-restore.sh || true
"""


def _grub_once_hook_content() -> str:
    return _GRUB_ONCE_HOOK_CONTENT



@app.post("/api/grub/timeout")
async def grub_timeout_set(req: Request):
    """GRUBメニューの表示時間 (GRUB_TIMEOUT) を設定する。

    cachy-ui の Limine表示時間カードに相当する。/etc/default/grub を
    バックアップしてから書き換え、update-grub を実行する。
    """
    data = await _get_json(req)
    value = str(data.get("value", "")).strip()
    if value not in ("-1", "0", "1", "2", "3", "5", "10", "30"):
        raise HTTPException(status_code=400, detail="timeout は -1 / 0 / 1 / 2 / 3 / 5 / 10 / 30 のいずれかを指定してください")

    txt = await _read_text(GRUB_DEFAULT_FILE)
    if txt is None:
        r = await run_cmd(_sudo(f"cat {shlex.quote(GRUB_DEFAULT_FILE)}"), timeout=15)
        txt = r["stdout"] if r["returncode"] == 0 else ""
    if not txt:
        return {"success": False, "message": f"{GRUB_DEFAULT_FILE} を読み取れませんでした"}

    # 変更前にバックアップを取る (既存の grub 編集系と同じ置き場)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = f"{GRUB_BACKUP_DIR}/default-grub.bak.{ts}"
    bk = await run_cmd(
        _sudo(f"mkdir -p {shlex.quote(GRUB_BACKUP_DIR)}")
        + f" && {_sudo(f'cp {shlex.quote(GRUB_DEFAULT_FILE)} {shlex.quote(backup_path)}')}",
        timeout=60,
    )
    if bk["returncode"] != 0:
        return {"success": False, "message": f"バックアップの作成に失敗しました: {(bk['stderr'] or bk['stdout']).strip()[:300]}"}

    # GRUB_TIMEOUT 行を置換する (重複行は落とす)。
    # mx-defaults の取り込みブロックより前に置くことで、そちらに同名設定が
    # 追加されても上書きされないようにする。
    out_lines: list[str] = []
    replaced = False
    for line in txt.splitlines():
        if re.match(r"^GRUB_TIMEOUT=", line):
            if not replaced:
                out_lines.append(f"GRUB_TIMEOUT={value}")
                replaced = True
            continue
        out_lines.append(line)
    if not replaced:
        insert_at = len(out_lines)
        for idx, line in enumerate(out_lines):
            if "grub.mx-defaults" in line:
                insert_at = idx
                break
        out_lines.insert(insert_at, f"GRUB_TIMEOUT={value}")
    content = "\n".join(out_lines)
    if not content.endswith("\n"):
        content += "\n"

    ok, err = await _write_root_file(GRUB_DEFAULT_FILE, content)
    if not ok:
        return {"success": False, "message": f"{GRUB_DEFAULT_FILE} の書き込みに失敗しました: {err}"}

    upd = await run_cmd(_sudo("update-grub"), timeout=180)
    if upd["returncode"] != 0:
        # 失敗時はバックアップに戻す
        await run_cmd(_sudo(f"cp {shlex.quote(backup_path)} {shlex.quote(GRUB_DEFAULT_FILE)}"), timeout=60)
        await run_cmd(_sudo("update-grub"), timeout=180)
        return {"success": False,
                "message": "update-grub に失敗したため、設定を元に戻しました: "
                           + (upd["stderr"] or upd["stdout"]).strip()[-500:]}

    label = "無制限に待つ" if value == "-1" else f"{value}秒"
    return {"success": True,
            "message": f"GRUBメニューの表示時間を {label} に設定しました (update-grub 完了、次回起動から適用)\nバックアップ: {backup_path}"}


@app.post("/api/grub/next-boot-menu")
async def grub_next_boot_menu():
    """Show the GRUB menu only at next boot (ports next-grubmenu.sh).

    Backs up /etc/default/grub, sets GRUB_TIMEOUT_STYLE=menu / GRUB_TIMEOUT=5,
    runs update-grub, and installs an rc-local.d hook (runit) that restores the
    original settings after the next boot.
    """
    w = await run_cmd("which update-grub")
    if w["returncode"] != 0:
        return {"success": False, "message": "update-grub が見つかりません。この環境では利用できません。"}

    # Backup current settings (keep the first backup so original settings are preserved)
    if not os.path.isfile(GRUB_ONCE_BAK):
        bres = await run_cmd(
            _sudo(f"cp {shlex.quote('/etc/default/grub')} {shlex.quote(GRUB_ONCE_BAK)}")
        )
        if bres["returncode"] != 0:
            return {"success": False, "message": f"/etc/default/grubのバックアップに失敗しました: {bres['stderr']}"}

    # Rewrite GRUB_TIMEOUT_STYLE / GRUB_TIMEOUT
    txt = await _read_text("/etc/default/grub")
    if txt is None:
        return {"success": False, "message": "/etc/default/grub を読み取れませんでした"}
    new_lines = []
    has_style = False
    has_timeout = False
    for line in txt.split("\n"):
        if line.startswith("GRUB_TIMEOUT_STYLE="):
            new_lines.append("GRUB_TIMEOUT_STYLE=menu")
            has_style = True
        elif line.startswith("GRUB_TIMEOUT="):
            new_lines.append("GRUB_TIMEOUT=5")
            has_timeout = True
        else:
            new_lines.append(line)
    if not has_style:
        new_lines.append("GRUB_TIMEOUT_STYLE=menu")
    if not has_timeout:
        new_lines.append("GRUB_TIMEOUT=5")
    content = "\n".join(new_lines)
    if not content.endswith("\n"):
        content += "\n"
    ok, err = await _write_root_file("/etc/default/grub", content)
    if not ok:
        return {"success": False, "message": f"/etc/default/grub の変更に失敗しました: {err}"}

    upd = await run_cmd(_sudo("update-grub"), timeout=180)
    if upd["returncode"] != 0:
        await run_cmd(_sudo(f"cp {shlex.quote(GRUB_ONCE_BAK)} {shlex.quote('/etc/default/grub')}"))
        await run_cmd(_sudo(f"rm -f {shlex.quote(GRUB_ONCE_BAK)}"))
        return {
            "success": False,
            "message": "update-grubに失敗したため、/etc/default/grub を元に戻しました",
        }

    # Install restore script and rc-local.d hook (runit: 起動時に自動実行される)
    ok1, err1 = await _write_root_file(GRUB_ONCE_RESTORE, _GRUB_ONCE_RESTORE_SCRIPT)
    ok2, err2 = await _write_root_file(GRUB_ONCE_HOOK, _grub_once_hook_content())
    if not (ok1 and ok2):
        return {"success": False, "message": f"復元スクリプト/フックの作成に失敗しました: {err1} {err2}"}
    await run_cmd(_sudo(f"chmod 700 {shlex.quote(GRUB_ONCE_RESTORE)}"))
    await run_cmd(_sudo(f"chmod 755 {shlex.quote(GRUB_ONCE_HOOK)}"))

    msg = (
        "設定完了。次回の起動時のみ GRUB メニューが 5 秒間表示されます。\n"
        "その次の起動からは元の設定（メニュー非表示）に自動で戻ります。"
    )
    return {"success": True, "message": msg}


_iso_dl_state: dict = {
    "running": False, "success": None, "cancelled": False,
    "log": "", "filename": "", "path": "", "total": None,
}
_iso_dl_lock = asyncio.Lock()
_iso_dl_proc: asyncio.subprocess.Process | None = None


def _reset_iso_dl_state(**kw) -> None:
    _iso_dl_state.clear()
    _iso_dl_state.update({
        "running": False, "success": None, "cancelled": False,
        "log": "", "filename": "", "path": "", "total": None,
    }, **kw)


def _probe_content_length(url: str) -> int | None:
    """Best-effort Content-Length lookup for progress display (None if unknown)."""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "antixui"})
        with urllib.request.urlopen(req, timeout=5, context=_SSL_UNVERIFIED) as resp:
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl else None
    except Exception:
        return None


async def _iso_download_worker(proc: asyncio.subprocess.Process, dest: str) -> None:
    global _iso_dl_proc
    try:
        _, stderr = await proc.communicate()
        rc = proc.returncode
        async with _iso_dl_lock:
            if rc == 0:
                _iso_dl_state["success"] = True
                _iso_dl_state["log"] = ""
            else:
                _iso_dl_state["success"] = False
                if _iso_dl_state["cancelled"]:
                    _iso_dl_state["log"] = "キャンセルしました"
                else:
                    err_lines = [l for l in stderr.decode("utf-8", errors="replace").splitlines() if l.strip()]
                    _iso_dl_state["log"] = err_lines[-1] if err_lines else f"wget exit code {rc}"
                await run_cmd(_sudo(f"rm -f {shlex.quote(dest)}"))
            _iso_dl_state["running"] = False
    except Exception as e:
        async with _iso_dl_lock:
            _iso_dl_state["success"] = False
            _iso_dl_state["log"] = str(e)
            _iso_dl_state["running"] = False
    finally:
        _iso_dl_proc = None


_ANTIX_RELEASES_BASE = "https://sourceforge.net/projects/antix-linux/files/Final"


async def _sf_list_entries(url: str) -> list[tuple[str, str]]:
    """SourceForge のファイル一覧ページから (名前, 種類d/f) の一覧を取得する。

    ページ埋め込みの net.sf.files JSON を解析する
    (antix-clonezilla の setup-clonezilla-iso.sh と同じ方式)。
    """
    req = urllib.request.Request(url, headers={"User-Agent": "antixui"})
    resp = await asyncio.to_thread(
        lambda: urllib.request.urlopen(req, timeout=30, context=_SSL_UNVERIFIED)
    )
    html = resp.read().decode("utf-8", errors="replace")
    m = re.search(r"net\.sf\.files\s*=\s*(\{.*?\});", html, re.S)
    if not m:
        raise ValueError("SourceForge のファイル一覧を解析できませんでした")
    data = json.loads(m.group(1))
    out: list[tuple[str, str]] = []
    for name, info in data.items():
        typ = (info or {}).get("type") or ""
        if typ in ("d", "f"):
            out.append((name, typ))
    return out


@app.get("/api/grub/antix-versions")
async def antix_versions():
    """List available antiX release versions from SourceForge."""
    try:
        entries = await _sf_list_entries(f"{_ANTIX_RELEASES_BASE}/")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SourceForge への接続に失敗しました: {e}")
    versions = []
    for name, typ in entries:
        if typ != "d" or not name.startswith("antiX-"):
            continue
        folder = name
        display = "antiX " + folder[len("antiX-"):]
        versions.append({"name": folder, "display": display})

    def _ver_key(v):
        # antiX-26.1 -> [26, 1] / antiX-sid -> [-1] (数値版の後に並べる)
        rest = v["name"][len("antiX-"):]
        parts = [int(p) for p in re.split(r"[^0-9]+", rest) if p.isdigit()]
        return parts if parts else [-1]

    versions.sort(key=_ver_key, reverse=True)
    return {"versions": versions}


@app.get("/api/grub/antix-files")
async def antix_files(version: str):
    """List ISO files for a given antiX release folder on SourceForge."""
    if not re.fullmatch(r"antiX-[A-Za-z0-9._-]+", version or ""):
        raise HTTPException(status_code=400, detail="不正なバージョン指定です")
    try:
        entries = await _sf_list_entries(f"{_ANTIX_RELEASES_BASE}/{version}/")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SourceForge への接続に失敗しました: {e}")
    files = []
    for name, typ in entries:
        if typ != "f" or not name.lower().endswith(".iso"):
            continue
        download_url = f"{_ANTIX_RELEASES_BASE}/{version}/{name}/download"
        files.append({"name": name, "download_url": download_url})
    files.sort(key=lambda f: f["name"])
    return {"files": files}


@app.post("/api/grub/iso-download")
async def grub_iso_download(req: Request):
    """Start downloading an ISO image from a direct URL into /iso using wget (background)."""
    global _iso_dl_proc
    data = await _get_json(req)
    url = (data.get("url") or "").strip()
    if not url:
        return {"success": False, "message": "ISOイメージのURLを入力してください"}
    if not re.match(r"^https?://", url):
        return {"success": False, "message": "http:// または https:// で始まるURLを入力してください"}
    if any(ch in url for ch in ('"', "'", "`", "\\", "\n", "\r", "$", ";", "&", "|", "<", ">")):
        return {"success": False, "message": "URLに使用できない文字が含まれています"}

    w = await run_cmd("which wget")
    if w["returncode"] != 0:
        return {"success": False, "message": "wget が見つかりません"}

    # SourceForge の .../file.iso/download 形式にも対応する (保存名は file.iso)
    _url_path = urllib.parse.urlparse(url).path.rstrip("/")
    if _url_path.endswith("/download"):
        _url_path = _url_path[: -len("/download")]
    fname = os.path.basename(_url_path)
    if not fname.lower().endswith(".iso"):
        return {"success": False, "message": "URLの末尾が.isoとなっている直接リンクを指定してください"}
    if any(ch in fname for ch in ('"', "'", "`", "\\", "$", ";", "&", "|", "<", ">")):
        return {"success": False, "message": "ファイル名に使用できない文字が含まれています"}

    mnt = await run_cmd("findmnt -n --target /iso", timeout=5)
    if mnt["returncode"] != 0:
        return {"success": False, "message": "/iso に保存用パーティションがマウントされていません"}

    dest = f"/iso/{fname}"
    if os.path.exists(dest):
        return {"success": False, "message": f"同名のファイルが既に存在します: {fname}"}

    total = await asyncio.to_thread(_probe_content_length, url)

    async with _iso_dl_lock:
        if _iso_dl_state["running"]:
            return {"success": False, "message": "ダウンロードが既に実行中です"}
        proc = await asyncio.create_subprocess_shell(
            _sudo(f"wget -q --tries=3 --timeout=60 -O {shlex.quote(dest)} {shlex.quote(url)}"),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        _iso_dl_proc = proc
        _reset_iso_dl_state(running=True, filename=fname, path=dest, total=total)
        asyncio.create_task(_iso_download_worker(proc, dest))
    return {"success": True, "filename": fname}


@app.get("/api/grub/iso-download/status")
async def grub_iso_download_status():
    """Current state of the background ISO download."""
    st = dict(_iso_dl_state)
    size = 0
    try:
        if st["path"] and os.path.isfile(st["path"]):
            size = os.path.getsize(st["path"])
    except OSError:
        size = 0
    st["size"] = size
    st.pop("path", None)
    return st


@app.post("/api/grub/iso-download/cancel")
async def grub_iso_download_cancel():
    """Abort the running ISO download (kills the wget process group)."""
    async with _iso_dl_lock:
        if not _iso_dl_state["running"]:
            return {"success": False, "message": "実行中のダウンロードはありません"}
        _iso_dl_state["cancelled"] = True
        proc = _iso_dl_proc
    if proc is not None and proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    return {"success": True, "message": "ダウンロードをキャンセルしています..."}


# ============================================================
# 9. antiX-UI Fleet Management (Tailnet-wide bulk management)
# ============================================================
FLEET_PINS_FILE = Path(__file__).parent / "fleet_pins.json"
SERVUI_SERVE_PORT = 3355
_SSL_UNVERIFIED = ssl._create_unverified_context()
_FQDN_RE = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
_TS_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def _load_fleet_pins() -> list[dict]:
    """Load pinned antiX-UI hosts from fleet_pins.json."""
    try:
        with open(FLEET_PINS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict) and p.get("key")]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _save_fleet_pins(pins: list[dict]) -> None:
    tmp = FLEET_PINS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pins, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FLEET_PINS_FILE)


def _fleet_pin_key(fqdn: str, ips: list[str]) -> str | None:
    """Stable key for a node: FQDN when available, otherwise Tailscale IP."""
    fqdn = (fqdn or "").strip().rstrip(".").lower()
    if fqdn:
        return fqdn
    for ip in ips or []:
        if _TS_IP_RE.match(str(ip)):
            return str(ip)
    return None


def _fetch_remote_system_info_sync(candidates: list[tuple[str, ssl.SSLContext | None]],
                                   timeout: float = 3.0) -> dict | None:
    """Try candidate URLs in order; return parsed /api/system/info JSON of first success."""
    for url, ctx in candidates:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "antixui-fleet"})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                if resp.status != 200:
                    continue
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            continue
    return None


async def _fetch_remote_system_info(fqdn: str, ips: list[str] | None = None,
                                    port: int = SERVUI_SERVE_PORT) -> dict | None:
    candidates = []
    if fqdn:
        # LE cert issued for <host>.<tailnet>.ts.net is publicly trusted
        candidates.append((f"https://{fqdn}:{port}/api/system/info", None))
    for ip in (ips or []):
        if not _TS_IP_RE.match(str(ip)):
            continue
        # Fallback: direct Tailscale IP (cert is issued for the FQDN -> skip verify)
        candidates.append((f"https://{ip}:{port}/api/system/info", _SSL_UNVERIFIED))
    if not candidates:
        return None
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _fetch_remote_system_info_sync, candidates)


def _extract_fleet_info(info: dict | None) -> dict | None:
    """Pick the fields shown on the bulk-management page from /api/system/info."""
    if not isinstance(info, dict):
        return None
    cpu = info.get("cpu") or {}
    mem = info.get("memory") or {}
    disk = info.get("disk") or {}
    return {
        "cpu_percent": cpu.get("percent"),
        "cpu_temp": cpu.get("temp"),
        "mem_percent": mem.get("percent"),
        "mem_used": mem.get("used"),
        "mem_total": mem.get("total"),
        "disk_percent": disk.get("percent"),
        "disk_used": disk.get("used"),
        "disk_total": disk.get("total"),
        "os": info.get("os"),
        "uptime_seconds": info.get("uptime_seconds"),
        "reported_hostname": info.get("hostname"),
    }


def _fleet_node_from_ts_entry(entry: dict) -> dict | None:
    """Convert a tailscale status Self/Peer entry into a fleet node dict."""
    if not isinstance(entry, dict):
        return None
    dns = (entry.get("DNSName") or "").strip().rstrip(".")
    ips = [str(i) for i in (entry.get("TailscaleIPs") or [])]
    short = (entry.get("HostName") or "").strip() or (dns.split(".")[0] if dns else "")
    key = _fleet_pin_key(dns, ips)
    if not key:
        return None
    online = entry.get("Online")
    if entry.get("Self") is True:
        online = True
    return {
        "key": key,
        "hostname": short or key,
        "fqdn": dns,
        "ips": ips,
        "online": bool(online),
    }


async def _probe_fleet_node(node: dict, semaphore: asyncio.Semaphore) -> dict:
    """Probe one node's antiX-UI and collect its system info."""
    display_host = node["fqdn"] or (node["ips"][0] if node["ips"] else node["key"])
    out = {
        **node,
        "port": SERVUI_SERVE_PORT,
        "url": f"https://{display_host}:{SERVUI_SERVE_PORT}/",
        "reachable": False,
        "info": None,
    }
    raw = None
    async with semaphore:
        try:
            raw = await _fetch_remote_system_info(node.get("fqdn", ""), node.get("ips"))
        except Exception:
            raw = None
    if raw is not None:
        out["reachable"] = True
        out["info"] = _extract_fleet_info(raw)
    return out


async def _probe_pinned_nodes(pins: list[dict]) -> list[dict]:
    sem = asyncio.Semaphore(8)

    async def probe(pin: dict) -> dict:
        node = {
            "key": pin["key"],
            "hostname": pin.get("hostname") or pin["key"].split(".")[0],
            "fqdn": pin.get("fqdn", ""),
            "ips": pin.get("ips") or [],
            "online": True,
            "is_self": False,
        }
        return await _probe_fleet_node(node, sem)

    return list(await asyncio.gather(*[probe(p) for p in pins]))


@app.get("/api/fleet/detect")
async def fleet_detect():
    """Detect antiX-UI instances running in the Tailnet.

    Lists all online peers (plus this host), probes their antiX-UI
    (https://<node>:3355) and collects live stats from reachable ones.
    """
    ts = await run_cmd("tailscale status --json", timeout=10)
    if ts["returncode"] != 0:
        return {"success": False,
                "error": f"tailscale status の取得に失敗しました: {ts['stderr'].strip() or 'Tailscaleが利用できません'}"}
    try:
        data = json.loads(ts["stdout"])
    except json.JSONDecodeError:
        return {"success": False, "error": "tailscale status の解析に失敗しました"}

    nodes = []
    self_node = _fleet_node_from_ts_entry(data.get("Self") or {})
    if self_node:
        self_node["is_self"] = True
        nodes.append(self_node)
    for peer in (data.get("Peer") or {}).values():
        n = _fleet_node_from_ts_entry(peer)
        if n and n["online"]:
            nodes.append(n)

    pinned_keys = {p["key"] for p in _load_fleet_pins()}
    for n in nodes:
        n["pinned"] = n["key"] in pinned_keys

    sem = asyncio.Semaphore(8)
    results = list(await asyncio.gather(*[_probe_fleet_node(n, sem) for n in nodes]))
    results.sort(key=lambda r: (not r["reachable"], r["hostname"].lower()))
    running = sum(1 for r in results if r["reachable"])
    return {"success": True, "nodes": results, "count": running}


@app.get("/api/fleet/pins")
async def fleet_pins_list():
    """Return pinned antiX-UI hosts with live stats."""
    pins = _load_fleet_pins()
    results = await _probe_pinned_nodes(pins)
    order = {p["key"]: i for i, p in enumerate(pins)}
    results.sort(key=lambda r: order.get(r["key"], len(order)))
    return {"pins": results}


@app.post("/api/fleet/pin")
async def fleet_pins_add(req: Request):
    """Pin a detected antiX-UI host (persisted in fleet_pins.json)."""
    data = await _get_json(req)
    fqdn = (data.get("fqdn") or "").strip().rstrip(".").lower()
    ips = [str(i) for i in (data.get("ips") or [])]
    key = _fleet_pin_key(fqdn, ips)
    if not key or (not fqdn and not any(_TS_IP_RE.match(i) for i in ips)):
        raise HTTPException(status_code=400, detail="fqdn or tailscale IP is required")

    hostname = (data.get("hostname") or "").strip() or key.split(".")[0]
    pins = _load_fleet_pins()
    if any(p["key"] == key for p in pins):
        return {"success": True, "message": "既にピン留めされています"}
    pins.append({"key": key, "fqdn": fqdn, "hostname": hostname,
                 "ips": [i for i in ips if _TS_IP_RE.match(i)]})
    _save_fleet_pins(pins)
    return {"success": True, "message": f"{hostname} をピン留めしました"}


@app.post("/api/fleet/unpin")
async def fleet_pins_remove(req: Request):
    """Unpin a antiX-UI host."""
    data = await _get_json(req)
    key = (data.get("key") or "").strip().rstrip(".").lower()
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    pins = _load_fleet_pins()
    remaining = [p for p in pins if p["key"] != key]
    if len(remaining) == len(pins):
        return {"success": True, "message": "ピン留めされていません"}
    _save_fleet_pins(remaining)
    return {"success": True, "message": "ピン留めを解除しました"}


# ============================================================
# Main HTML page
# ============================================================
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=3355,
        log_level="info",
    )
