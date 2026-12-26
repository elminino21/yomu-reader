"""Device auth and network listening for the reader.

The Mac itself (loopback) is always trusted. Any request arriving from another address (a phone on the
home Wi-Fi or over Tailscale) must carry a device token: `Authorization: Bearer <token>`, or the cookie
`yomu_dev=<token>` for a browser. Devices get a token by pairing:

  phone  POST /api/pair/start {name, kind}        -> {pair_id, code, expires_in}
  Mac    ⚙ Settings → Devices shows the code       -> Approve / Deny (loopback only)
  phone  GET  /api/pair/status?pair_id=…          -> {state, device_id?, token?}   (token handed out once)

Only sha256(token) is stored. Tokens are never logged.

Listening: loopback always; optionally the Tailscale address (100.64.0.0/10) and the home LAN address,
switched on in ⚙ Settings → Devices. Each address gets its own ThreadingHTTPServer on the same port and the
set is re-checked every 30 s (addresses come and go), so the toggles work without a restart.

If the reader is ever put behind a public domain, it must be served over HTTPS (a token over plain HTTP is
only acceptable on the home LAN / inside Tailscale's encrypted tunnel). Not built here.
"""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer

SERVER_VERSION = "1.0"          # bumped when the API the app depends on changes
API_VERSION = 1
PAIR_TTL = 600                  # seconds a pairing code stays valid
MAX_PENDING = 5                 # pending pairing requests at once (stops a flood from the LAN)
SEEN_EVERY = 60                 # write last_seen at most once a minute per device
KINDS = ("android", "mac", "browser")
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
EXEMPT = {"/api/pair/start", "/api/pair/status", "/api/ping"}
TAILNET = ipaddress.ip_network("100.64.0.0/10")
COOKIE = "yomu_dev"
# Tests only: lets a loopback request say which remote address to pretend it came from, so the device checks
# can be exercised on a Mac whose firewall blocks incoming LAN connections to the test interpreter. Never set
# this on the real service.
_TEST_REMOTE = os.environ.get("YOMU_TEST_REMOTE_HEADER") == "1"

_db_path = None
_cfg = {}
_save = None            # callable(dict) that persists config keys (server.save_settings)
_seen = {}              # device_id -> last time last_seen was written
_lock = threading.Lock()


# ---------------------------------------------------------------- storage

def _con():
    c = sqlite3.connect(str(_db_path), timeout=10)
    c.row_factory = sqlite3.Row
    return c


def setup(db_path, cfg, save=None):
    """Create the tables. cfg is the server's live config dict; save(dict) persists settings."""
    global _db_path, _cfg, _save
    _db_path, _cfg, _save = db_path, cfg, save
    with _con() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, name TEXT, kind TEXT, token_hash TEXT UNIQUE,
            created REAL, last_seen REAL, last_ip TEXT, revoked REAL);
        CREATE TABLE IF NOT EXISTS pairings(id TEXT PRIMARY KEY, name TEXT, kind TEXT, code TEXT, created REAL,
            expires REAL, approved_device TEXT, token_once TEXT, denied REAL, ip TEXT);
        """)
        # a token nobody collected within the pairing window is useless; never keep it lying around
        c.execute("UPDATE pairings SET token_once=NULL WHERE expires<?", (time.time(),))


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _clean_name(s, default="Device"):
    s = re.sub(r"[\x00-\x1f<>]", "", str(s or "")).strip()[:60]
    return s or default


# ---------------------------------------------------------------- the check

def client_ip(handler):
    ip = handler.client_address[0]
    if _TEST_REMOTE and ip in LOOPBACK:
        ip = handler.headers.get("X-Test-Remote") or ip
    return ip


def is_loopback(handler):
    return client_ip(handler) in LOOPBACK


def _token_from(handler):
    h = handler.headers.get("Authorization") or ""
    if h[:7].lower() == "bearer ":
        return h[7:].strip()
    for part in (handler.headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE and v:
            return v
    return None


def device_for_token(token, ip=None):
    if not token or len(token) > 200:
        return None
    with _con() as c:
        r = c.execute("SELECT id, name, kind FROM devices WHERE token_hash=? AND revoked IS NULL", (_hash(token),)).fetchone()
        if r and ip is not None:
            now = time.time()
            if now - _seen.get(r["id"], 0) > SEEN_EVERY:
                _seen[r["id"]] = now
                c.execute("UPDATE devices SET last_seen=?, last_ip=? WHERE id=?", (now, ip, r["id"]))
    return dict(r) if r else None


def check(handler, path):
    """True if the request may go on. Sets handler.device (None for the Mac itself).
    Otherwise answers 401 (an HTML pairing page for a browser asking for /) and returns False."""
    handler.device = None
    if is_loopback(handler):
        return True
    handler.device = device_for_token(_token_from(handler), client_ip(handler))
    if os.environ.get("YOMU_REMOTE_LOG"):          # debugging only: path + which device, never the token
        print(f"remote {client_ip(handler)} {handler.command} {path} -> {(handler.device or {}).get('name') or ('exempt' if path in EXEMPT else 'DENIED')}", flush=True)
    if handler.device or path in EXEMPT:
        return True
    if path in ("/", "/index.html") and "text/html" in (handler.headers.get("Accept") or ""):
        handler.send(401, PAIR_PAGE.encode(), "text/html; charset=utf-8")
    else:
        handler.send(401, {"error": "device not authorized"})
    return False


def _admin_ok(handler):
    """Device management is for the Mac only, and only from the reader's own page (no other site in the
    Mac's browser can approve a device: Origin and Host must be the loopback reader itself)."""
    if not is_loopback(handler):
        return False
    host = (handler.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1", "yomu.test"):      # yomu.test = this Mac's Caddy proxy
        return False
    origin = handler.headers.get("Origin")
    if origin and not re.fullmatch(r"https?://(127\.0\.0\.1|localhost|\[::1\]|yomu\.test)(:\d+)?", origin):
        return False
    return True


# ---------------------------------------------------------------- pairing

def pair_start(name, kind, ip=None):
    kind = kind if kind in KINDS else "android"
    now = time.time()
    with _con() as c:
        c.execute("DELETE FROM pairings WHERE expires<? AND token_once IS NULL", (now - 86400,))
        n = c.execute("SELECT COUNT(*) FROM pairings WHERE expires>? AND approved_device IS NULL AND denied IS NULL",
                      (now,)).fetchone()[0]
        if n >= MAX_PENDING:
            raise PermissionError("too many pairing requests waiting; approve or deny them on the Mac first")
        pid = secrets.token_urlsafe(16)
        code = f"{secrets.randbelow(10**6):06d}"
        c.execute("INSERT INTO pairings(id, name, kind, code, created, expires, ip) VALUES(?,?,?,?,?,?,?)",
                  (pid, _clean_name(name, "Phone"), kind, code, now, now + PAIR_TTL, ip))
    return {"pair_id": pid, "code": code, "expires_in": PAIR_TTL}


def pair_status(pid):
    """state: pending|approved|denied|expired|unknown. The token comes back exactly once."""
    with _con() as c:
        r = c.execute("SELECT * FROM pairings WHERE id=?", (str(pid or ""),)).fetchone()
        if not r:
            return {"state": "unknown"}
        if r["denied"]:
            return {"state": "denied"}
        if r["approved_device"]:
            out = {"state": "approved", "device_id": r["approved_device"]}
            if r["token_once"]:
                out["token"] = r["token_once"]
                c.execute("UPDATE pairings SET token_once=NULL WHERE id=?", (pid,))
            return out
        if r["expires"] < time.time():
            return {"state": "expired"}
        return {"state": "pending", "expires_in": int(r["expires"] - time.time())}


def pair_approve(pid):
    now = time.time()
    with _con() as c:
        r = c.execute("SELECT * FROM pairings WHERE id=?", (str(pid or ""),)).fetchone()
        if not r or r["denied"] or r["approved_device"]:
            raise LookupError("no such pending request")
        if r["expires"] < now:
            raise LookupError("this request has expired; start pairing again on the device")
        token = secrets.token_urlsafe(32)
        dev = "d_" + secrets.token_hex(8)
        c.execute("INSERT INTO devices(id, name, kind, token_hash, created, last_seen, last_ip) VALUES(?,?,?,?,?,?,?)",
                  (dev, r["name"], r["kind"], _hash(token), now, None, r["ip"]))
        c.execute("UPDATE pairings SET approved_device=?, token_once=? WHERE id=?", (dev, token, pid))
    return {"ok": True, "device_id": dev}


def pair_deny(pid):
    with _con() as c:
        n = c.execute("UPDATE pairings SET denied=? WHERE id=? AND approved_device IS NULL", (time.time(), str(pid or ""))).rowcount
    if not n:
        raise LookupError("no such pending request")
    return {"ok": True}


def devices_payload():
    now = time.time()
    with _con() as c:
        devs = [dict(r) for r in c.execute("SELECT id, name, kind, created, last_seen, last_ip, revoked FROM devices "
                                           "ORDER BY revoked IS NOT NULL, COALESCE(last_seen, created) DESC")]
        pend = [{"pair_id": r["id"], "name": r["name"], "kind": r["kind"], "code": r["code"], "ip": r["ip"],
                 "created": r["created"], "expires_in": int(r["expires"] - now)}
                for r in c.execute("SELECT * FROM pairings WHERE expires>? AND approved_device IS NULL AND denied IS NULL "
                                   "ORDER BY created", (now,))]
    return {"devices": devs, "pending": pend, "network": network_status()}


def revoke(dev_id):
    with _con() as c:
        n = c.execute("UPDATE devices SET revoked=? WHERE id=? AND revoked IS NULL", (time.time(), str(dev_id or ""))).rowcount
    if not n:
        raise LookupError("no such device")
    return {"ok": True}


def rename(dev_id, name):
    with _con() as c:
        n = c.execute("UPDATE devices SET name=? WHERE id=?", (_clean_name(name), str(dev_id or ""))).rowcount
    if not n:
        raise LookupError("no such device")
    return {"ok": True}


def forget(dev_id):
    """Remove a revoked device from the list for good."""
    with _con() as c:
        n = c.execute("DELETE FROM devices WHERE id=? AND revoked IS NOT NULL", (str(dev_id or ""),)).rowcount
    if not n:
        raise LookupError("revoke the device first")
    return {"ok": True}


# ---------------------------------------------------------------- addresses + listeners

def _on(key):
    return str(_cfg.get(key, "off")).lower() in ("on", "yes", "1", "true")


def tailscale_ip():
    for exe in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/usr/local/bin/tailscale",
                "/opt/homebrew/bin/tailscale"):
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for line in out.split():
            try:
                if ipaddress.ip_address(line) in TAILNET:
                    return line
            except ValueError:
                pass
    for ip in _interface_ips():
        if ipaddress.ip_address(ip) in TAILNET:
            return ip
    return None


def _interface_ips():
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", out)


def lan_ip():
    """The address of the interface that carries the default route (no packet is sent), if it's private."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))        # TEST-NET; connect() on UDP only picks a route
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    a = ipaddress.ip_address(ip)
    return ip if a.is_private and not a.is_loopback and a not in TAILNET else None


def wanted_addresses(extra=()):
    """[(address, label)] to listen on, besides loopback."""
    out = []
    if _on("listen_tailscale"):
        ip = tailscale_ip()
        if ip:
            out.append((ip, "Tailscale"))
    if _on("listen_lan"):
        ip = lan_ip()
        if ip:
            out.append((ip, "Home network"))
    for ip in list(_cfg.get("listen") or []) + list(extra):
        ip = str(ip).strip()
        if ip and ip not in LOOPBACK and ip not in [a for a, _ in out]:
            out.append((ip, "Extra"))
    return out


class Listeners:
    """One ThreadingHTTPServer per address on the same port. Loopback runs in the main thread (serve())."""

    def __init__(self, handler, port, extra=()):
        self.handler, self.port, self.extra = handler, port, tuple(extra)
        self.servers = {}       # addr -> (server, label)
        self.errors = {}        # addr -> last bind error
        self.lock = threading.Lock()

    def _start(self, addr, label):
        cls = ThreadingHTTPServer
        if ":" in addr:
            cls = type("V6Server", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6})
        try:
            srv = cls((addr, self.port), self.handler)
        except OSError as ex:
            self.errors[addr] = str(ex)
            return
        srv.daemon_threads = True
        self.errors.pop(addr, None)
        self.servers[addr] = (srv, label)
        threading.Thread(target=srv.serve_forever, daemon=True, name=f"http-{addr}").start()
        print(f"Also listening on http://{addr}:{self.port}  ({label}; paired devices only)")

    def reconcile(self):
        with self.lock:
            want = dict(wanted_addresses(self.extra))
            for addr in [a for a in self.servers if a != "127.0.0.1" and a not in want]:
                srv, label = self.servers.pop(addr)
                srv.shutdown(); srv.server_close()
                print(f"Stopped listening on {addr} ({label})")
            for addr, label in want.items():
                if addr not in self.servers:
                    self._start(addr, label)
            for a in list(self.errors):
                if a not in want:
                    self.errors.pop(a)

    def loop(self, every=30):
        while True:
            time.sleep(every)
            try:
                self.reconcile()
            except Exception as ex:  # noqa: BLE001
                print("listener check failed:", ex)

    def serve(self):
        """Bind loopback (fatal if it fails, like before), start the extras, then block on loopback."""
        global LISTENERS
        LISTENERS = self
        srv = ThreadingHTTPServer(("127.0.0.1", self.port), self.handler)
        srv.daemon_threads = True
        self.servers["127.0.0.1"] = (srv, "This Mac")
        self.reconcile()
        threading.Thread(target=self.loop, daemon=True, name="listeners").start()
        srv.serve_forever()


LISTENERS = None


def network_status():
    ls = LISTENERS
    port = ls.port if ls else None
    listening = [{"addr": a, "label": lab} for a, (_, lab) in (ls.servers.items() if ls else [])]
    return {"port": port, "listening": listening,
            "errors": dict(ls.errors) if ls else {},
            "lan": {"enabled": _on("listen_lan"), "addr": lan_ip()},
            "tailscale": {"enabled": _on("listen_tailscale"), "addr": tailscale_ip()}}


def set_network(b):
    new = {}
    if "lan" in b:
        new["listen_lan"] = "on" if b["lan"] else "off"
    if "tailscale" in b:
        new["listen_tailscale"] = "on" if b["tailscale"] else "off"
    if _save:
        _save(new)
    else:
        _cfg.update(new)
    if LISTENERS:
        LISTENERS.reconcile()
    return network_status()


# ---------------------------------------------------------------- routes

def route(handler, method, p, q):
    """Answer the auth/device/network endpoints. Returns True if it handled the request."""
    if not (p.startswith("/api/pair/") or p.startswith("/api/devices") or p in ("/api/ping", "/api/network")):
        return False
    send = handler.send
    if p == "/api/ping":
        send(200, {"ok": True, "server_version": SERVER_VERSION, "api": API_VERSION,
                   "name": _cfg.get("server_name") or "yomu reader",
                   "device": (getattr(handler, "device", None) or {}).get("id")})
        return True
    if p == "/api/pair/start" and method == "POST":
        b = handler.body()
        try:
            send(200, pair_start(b.get("name"), b.get("kind"), client_ip(handler)))
        except PermissionError as ex:
            send(429, {"error": str(ex)})
        return True
    if p == "/api/pair/status" and method == "GET":
        st = pair_status(q.get("pair_id"))
        if st.get("token") and _kind_of(st["device_id"]) == "browser":
            # a browser keeps the token in an HttpOnly cookie instead of handing it to page scripts
            body = json.dumps({k: v for k, v in st.items() if k != "token"}).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Set-Cookie", f"{COOKIE}={st['token']}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000")
            handler.end_headers(); handler.wfile.write(body)
            return True
        send(200, st)
        return True
    # everything below manages devices: the Mac only
    if not _admin_ok(handler):
        send(403, {"error": "devices can only be managed on the Mac"})
        return True
    try:
        if p == "/api/devices" and method == "GET":
            send(200, devices_payload())
        elif p == "/api/network" and method == "GET":
            send(200, network_status())
        elif p == "/api/network" and method == "POST":
            send(200, set_network(handler.body()))
        elif method == "POST" and p in ("/api/pair/approve", "/api/pair/deny"):
            b = handler.body()
            send(200, (pair_approve if p.endswith("approve") else pair_deny)(b.get("pair_id")))
        elif method == "POST" and p == "/api/devices/revoke":
            send(200, revoke(handler.body().get("id")))
        elif method == "POST" and p == "/api/devices/rename":
            b = handler.body()
            send(200, rename(b.get("id"), b.get("name")))
        elif method == "POST" and p == "/api/devices/forget":
            send(200, forget(handler.body().get("id")))
        else:
            send(404, {"error": "not found"})
    except LookupError as ex:
        send(404, {"error": str(ex)})
    return True


def _kind_of(dev_id):
    with _con() as c:
        r = c.execute("SELECT kind FROM devices WHERE id=?", (dev_id,)).fetchone()
    return r["kind"] if r else None


# A browser on another device that opens the reader without being paired gets this page.
PAIR_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Pair this device</title>
<style>:root{color-scheme:light dark}body{font:16px/1.5 system-ui,sans-serif;max-width:28em;margin:12vh auto;padding:0 16px}
input,button{font:inherit;padding:6px 10px}#code{font-size:2.4em;letter-spacing:.15em;font-weight:600}</style></head>
<body><h1>Pair this device</h1>
<p>This reader only opens on devices you approve on the Mac.</p>
<form id="f"><input id="n" placeholder="Name for this device" maxlength="60" required> <button>Ask the Mac</button></form>
<div id="w" hidden><p>On the Mac, open <b>⚙ Settings → Devices</b> and approve the request showing</p><p id="code"></p><p id="s">Waiting…</p></div>
<script>
const $=s=>document.querySelector(s);
$("#f").onsubmit=async e=>{e.preventDefault();
 const r=await fetch("/api/pair/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:$("#n").value,kind:"browser"})});
 const d=await r.json(); if(!r.ok){$("#s").textContent=d.error||"Failed";$("#w").hidden=false;return;}
 $("#f").hidden=true;$("#w").hidden=false;$("#code").textContent=d.code;
 const t=setInterval(async()=>{const s=await (await fetch("/api/pair/status?pair_id="+encodeURIComponent(d.pair_id))).json();
  if(s.state==="approved"){clearInterval(t);$("#s").textContent="Approved. Opening the reader…";location.reload();}
  else if(s.state!=="pending"){clearInterval(t);$("#s").textContent=s.state==="denied"?"The Mac said no.":"The request expired. Reload to try again.";}},2000);};
</script></body></html>"""
