#!/usr/bin/env python3
"""
Hermes-on-Render wrapper (stdlib only, ~15MB RAM).

Jobs:
1. Bind $PORT with /health + /status so Render sees a web service and
   keep-alive pings count as inbound traffic (free tier spins down after
   15 min without inbound traffic; 750 free hrs/month covers ONE service
   pinged 24/7 = max 744h).
2. Generate Hermes config.yaml from env vars (LLM provider selection).
3. Restore Hermes state (~/.hermes == $HERMES_HOME) from Google Drive via
   rclone on boot; sync back every SYNC_INTERVAL seconds and on SIGTERM.
   Render free disk is ephemeral — without Drive sync, memory/skills/
   sessions are lost on every spin-down/restart/redeploy.
4. Run `hermes gateway run` as a subprocess; restart with backoff on crash.
   If the gateway cannot start (e.g. no LLM key yet), keep the health
   server up and report the reason on /status instead of crash-looping
   the whole service.
"""
import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERMES_HOME = os.environ.get("HERMES_HOME", "/opt/data")
PORT = int(os.environ.get("PORT", "10000"))
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL", "300"))  # 5 min
DRIVE_REMOTE = "gdrive:hermes-state"
STATE = {"gateway_pid": None, "gateway_restarts": 0, "last_sync": None, "gateway_log": [],
         "last_error": None, "started_at": time.time()}

# ---------------------------------------------------------------- config ---
def write_config():
    """Write $HERMES_HOME/config.yaml from env. Never overwrite user edits
    after first boot unless FORCE_CONFIG=1."""
    os.makedirs(HERMES_HOME, exist_ok=True)
    path = os.path.join(HERMES_HOME, "config.yaml")
    if os.path.exists(path) and os.environ.get("FORCE_CONFIG") == "0":
        return
    provider = os.environ.get("LLM_PROVIDER", "gemini").lower()
    if provider == "custom":
        model_block = (
            'model:\n'
            f'  default: "{os.environ.get("CUSTOM_MODEL", "hermes-4-14b")}"\n'
            '  provider: "custom"\n'
            f'  base_url: "{os.environ.get("CUSTOM_BASE_URL", "")}"\n'
            '  api_key: "${CUSTOM_API_KEY}"\n'
        )
    elif provider == "openrouter":
        model_block = (
            'model:\n'
            f'  default: "{os.environ.get("OPENROUTER_MODEL", "openrouter/free")}"\n'
            '  provider: "openrouter"\n'
            '  base_url: "https://openrouter.ai/api/v1"\n'
        )
    else:  # gemini (free AI Studio key: GEMINI_API_KEY / GOOGLE_API_KEY)
        model_block = (
            'model:\n'
            f'  default: "{os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")}"\n'
            '  provider: "gemini"\n'
        )
    # Lean toolsets: no browser (needs >=2GB), no image/tts on 512MB.
    lean = (
        "\n# --- Render free-tier (512MB) lean profile ---\n"
        "platform_toolsets:\n"
        "  telegram: [terminal, file, web, todo]\n"
        "  api_server: [terminal, file, web, todo]\n"
    )
    api_key = os.environ.get("API_SERVER_KEY", "")
    api_block = ""
    if api_key:
        api_block = (
            "\nplatforms:\n  api_server:\n    enabled: true\n"
            '    extra:\n      key: "${API_SERVER_KEY}"\n'
        )
    public_url = os.environ.get(
        "PUBLIC_URL", "https://hermes-agent-bicky.onrender.com")
    webapp_block = (
        "\nwebapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9120\n"
        f'  public_url: "{public_url}"\n'
        "\ndashboard:\n  trusted_proxies:\n    - \"127.0.0.1\"\n"
    )
    chat_pw = os.environ.get("CHAT_PASSWORD")
    if chat_pw:
        webapp_block += (
            "  basic_auth:\n    username: bicky\n"
            f'    password: "{chat_pw}"\n'
            f'    secret: "{_api_key()}"\n'
        )
    with open(path, "w") as f:
        f.write(model_block + lean + api_block + webapp_block)
    print(f"[wrapper] config written (provider={provider})", flush=True)

# ------------------------------------------------------------- drive sync ---
def rclone_env():
    """Build rclone config from env token; returns env dict or None."""
    token = os.environ.get("RCLONE_DRIVE_TOKEN", "").strip()
    if not token:
        return None
    env = dict(os.environ)
    env.update({
        "RCLONE_CONFIG_GDRIVE_TYPE": "drive",
        "RCLONE_CONFIG_GDRIVE_SCOPE": "drive.file",
        "RCLONE_CONFIG_GDRIVE_TOKEN": token,
    })
    return env

def drive_sync(direction):
    env = rclone_env()
    if env is None:
        return False
    src, dst = ((DRIVE_REMOTE, HERMES_HOME) if direction == "restore"
                else (HERMES_HOME, DRIVE_REMOTE))
    # Exclude caches/logs that bloat sync and churn; keep memory, skills,
    # sessions DB, config, cron.
    cmd = ["rclone", "sync", src, dst, "--transfers", "2",
           "--exclude", "logs/**", "--exclude", "cache/**",
           "--exclude", "*.log", "--exclude", "__pycache__/**"]
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True,
                           timeout=600)
        ok = r.returncode == 0
        STATE["last_sync"] = {"direction": direction, "ok": ok,
                              "at": time.time()}
        if not ok:
            STATE["last_error"] = f"rclone {direction}: {r.stderr[-500:]}"
        print(f"[wrapper] drive {direction}: {'ok' if ok else 'FAILED'}",
              flush=True)
        return ok
    except Exception as e:  # noqa: BLE001
        STATE["last_error"] = f"rclone {direction}: {e}"
        return False

def sync_loop():
    while True:
        time.sleep(SYNC_INTERVAL)
        drive_sync("backup")
        gc.collect()

# ---------------------------------------------------------------- gateway ---

def memory_watchdog():
    """Restart gateway before container OOM kills the whole service."""
    import time, signal
    while True:
        time.sleep(20)
        anon = container_anon_mb()
        pid = STATE.get("gateway_pid")
        if anon and anon > 440 and pid:
            print(f"[wrapper] anon {anon}MB > 440, restarting gateway", flush=True)
            try: os.kill(pid, signal.SIGTERM)
            except OSError: pass
            time.sleep(60)

def gateway_loop():
    backoff = 5
    while True:
        print("[wrapper] starting hermes gateway run", flush=True)
        try:
            proc = subprocess.Popen(
                ["hermes", "gateway", "run"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, env={**os.environ, "MALLOC_TRIM_THRESHOLD_": "65536", "MALLOC_ARENA_MAX": "2", "PYTHONMALLOC": "malloc"})
            STATE["gateway_pid"] = proc.pid
            for line in proc.stdout:
                print(line, end="", flush=True)
                low = line.lower()
                if any(k in low for k in ("webapp", "auth", "error",
                                          "unavailable", "9120", "pairing")):
                    STATE["gateway_log"] = (
                        STATE["gateway_log"] + [line.strip()])[-20:]
            rc = proc.wait()
            STATE["gateway_pid"] = None
            STATE["gateway_restarts"] += 1
            STATE["last_error"] = f"gateway exited rc={rc}"
            print(f"[wrapper] gateway exited rc={rc}; restart in {backoff}s",
                  flush=True)
        except Exception as e:  # noqa: BLE001
            STATE["last_error"] = f"gateway spawn: {e}"
            print(f"[wrapper] gateway spawn failed: {e}", flush=True)
        time.sleep(backoff)
        backoff = min(backoff * 2, 300)


# ------------------------------------------------------------------- chat ---
import urllib.request

def _api_key():
    key = os.environ.get("API_SERVER_KEY")
    if key:
        return key
    path = os.path.join(HERMES_HOME, ".api_server_key")
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        import secrets
        key = secrets.token_urlsafe(32)
        os.makedirs(HERMES_HOME, exist_ok=True)
        with open(path, "w") as f:
            f.write(key)
        return key

CHAT_HTML = b"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Hermes Chat</title><style>
body{font-family:system-ui;margin:0;background:#111;color:#eee;display:flex;flex-direction:column;height:100dvh}
#log{flex:1;overflow:auto;padding:16px;display:flex;flex-direction:column;gap:10px}
.m{max-width:85%;padding:10px 14px;border-radius:16px;white-space:pre-wrap;line-height:1.45}
.me{align-self:flex-end;background:#2563eb}.bot{align-self:flex-start;background:#262626}
form{display:flex;gap:8px;padding:12px;background:#1a1a1a}
input{flex:1;padding:12px;border-radius:12px;border:1px solid #333;background:#111;color:#eee;font-size:16px}
button{padding:12px 18px;border:0;border-radius:12px;background:#2563eb;color:#fff;font-size:16px}
</style></head><body><div id=log></div>
<form id=f><input id=i placeholder="Message Hermes..." autocomplete=off><button>Send</button></form>
<script>
const log=document.getElementById('log'),i=document.getElementById('i');
let pw=localStorage.getItem('hermes_pw')||'';
function add(t,c){const d=document.createElement('div');d.className='m '+c;d.textContent=t;log.appendChild(d);log.scrollTop=log.scrollHeight;return d}
add('Hermes is live. Ask anything.','bot');
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const t=i.value.trim();if(!t)return;i.value='';
if(!pw){pw=prompt('Chat password');if(pw)localStorage.setItem('hermes_pw',pw)}
add(t,'me');const wait=add('...','bot');
try{const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Chat-Password':pw||''},
body:JSON.stringify({message:t})});const j=await r.json();
wait.textContent=j.reply||j.error||'No reply';if(r.status===401){localStorage.removeItem('hermes_pw');pw=''}}
catch(err){wait.textContent='Error: '+err}};
</script></body></html>"""

def chat_reply(message):
    payload = json.dumps({
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": message}],
    }).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8642/v1/chat/completions", data=payload,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {_api_key()}"})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.loads(r.read())
    return data["choices"][0]["message"]["content"]


# ------------------------------------------------------------- webapp proxy --
import http.client

def proxy_webapp(handler, method):
    """Proxy to Hermes gateway Webapp (127.0.0.1:9120) so Hermes Mobile /
    Desktop can connect via this service's HTTPS URL (Render terminates TLS).
    Auth is Hermes' own sign-in gate (basic auth from CHAT_PASSWORD)."""
    n = int(handler.headers.get("Content-Length", 0) or 0)
    body = handler.rfile.read(n) if n else None
    headers = {k: v for k, v in handler.headers.items()
               if k.lower() not in ("host", "content-length", "connection")}
    headers["X-Forwarded-Proto"] = "https"
    headers["X-Forwarded-For"] = handler.client_address[0]
    conn = http.client.HTTPConnection("127.0.0.1", 9120, timeout=120)
    try:
        conn.request(method, handler.path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        handler.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in ("transfer-encoding", "connection",
                                 "content-length"):
                handler.send_header(k, v)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
    except Exception as e:  # noqa: BLE001
        msg = json.dumps({"error": f"webapp proxy: {e}"}).encode()
        handler.send_response(502)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(msg)))
        handler.end_headers()
        handler.wfile.write(msg)
    finally:
        conn.close()


def proxy_websocket(handler):
    """Raw TCP relay for WebSocket upgrade to the gateway Webapp (9120).
    Hermes Mobile/Desktop hold a WS connection; plain HTTP proxying breaks it."""
    import socket, select
    upstream = socket.create_connection(("127.0.0.1", 9120), timeout=30)
    lines = [f"GET {handler.path} HTTP/1.1"]
    for k, v in handler.headers.items():
        if k.lower() == "host":
            v = "127.0.0.1:9120"
        lines.append(f"{k}: {v}")
    lines.append("X-Forwarded-Proto: https")
    upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    client = handler.connection
    client.setblocking(False)
    upstream.setblocking(False)
    try:
        while True:
            r, _, _ = select.select([client, upstream], [], [], 300)
            if not r:
                break
            for src in r:
                data = src.recv(65536)
                if not data:
                    return
                (upstream if src is client else client).sendall(data)
    except OSError:
        pass
    finally:
        try: upstream.close()
        except OSError: pass

# ------------------------------------------------------------------- http ---
def _rss_kb(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0

def mem_mb(pid="self"):
    kb = _rss_kb(pid)
    return round(kb / 1024) if kb else None

def tree_rss_mb(root_pid):
    """RSS of a process plus all its descendants, in MB."""
    if not root_pid:
        return None
    ppid = {}
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat") as f:
                    ppid[int(name)] = int(f.read().rsplit(") ", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return mem_mb(root_pid)
    total, frontier = 0, [root_pid]
    while frontier:
        pid = frontier.pop()
        total += _rss_kb(pid)
        frontier += [p for p, parent in ppid.items() if parent == pid]
    return round(total / 1024) if total else None

def container_anon_mb():
    """Anonymous (real RAM) memory from cgroup memory.stat; memory.current
    also counts reclaimable page cache, which inflates the headline."""
    try:
        with open("/sys/fs/cgroup/memory.stat") as f:
            for line in f:
                if line.startswith("anon "):
                    return round(int(line.split()[1]) / 1048576)
    except (OSError, ValueError):
        pass
    return None

def container_mem_mb():
    """Whole-container memory from cgroup (what Render's 512MB limit sees)."""
    for path in ("/sys/fs/cgroup/memory.current",
                 "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path) as f:
                return round(int(f.read()) / 1048576)
        except (OSError, ValueError):
            continue
    return None

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            proxy_websocket(self)
            return
        if self.path == "/health":
            body, code = b"ok", 200
        elif self.path == "/chat":
            body, code = CHAT_HTML, 200
        elif self.path == "/status":
            body = json.dumps({
                "service": "hermes-render",
                "uptime_s": round(time.time() - STATE["started_at"]),
                "wrapper_rss_mb": mem_mb(),
                "gateway_rss_mb": tree_rss_mb(STATE["gateway_pid"]),
                "container_mem_mb": container_mem_mb(),
                "container_anon_mb": container_anon_mb(),
                "container_limit_mb": 512,
                "gateway_pid": STATE["gateway_pid"],
                "gateway_restarts": STATE["gateway_restarts"],
                "drive_sync_configured": bool(
                    os.environ.get("RCLONE_DRIVE_TOKEN")),
                "last_sync": STATE["last_sync"],
                "last_error": STATE["last_error"],
                "llm_provider": os.environ.get("LLM_PROVIDER", "gemini"),
                "llm_key_present": bool(
                    os.environ.get("GEMINI_API_KEY")
                    or os.environ.get("GOOGLE_API_KEY")
                    or os.environ.get("OPENROUTER_API_KEY")
                    or os.environ.get("CUSTOM_API_KEY")),
                "gateway_log": STATE["gateway_log"],
                "telegram_configured": bool(
                    os.environ.get("TELEGRAM_BOT_TOKEN")),
            }).encode()
            code = 200
        else:
            proxy_webapp(self, "GET")
            return
        self.send_response(code)
        self.send_header("Content-Type", "application/json"
                         if self.path == "/status" else
                         "text/html" if self.path == "/chat" else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/admin/pair":
            # Approving needs the pairing code itself (shown only to the
            # Telegram user who messaged the bot, valid 1 hour). If a
            # CHAT_PASSWORD is set, it is required as well.
            try:
                n = int(self.headers.get("Content-Length", 0))
                code = json.loads(self.rfile.read(n)).get("code", "").strip()
            except Exception:
                code = ""
            pw = os.environ.get("CHAT_PASSWORD")
            if pw and self.headers.get("X-Chat-Password") != pw:
                body, code_http = b'{"error":"Wrong chat password."}', 401
            elif not code.isalnum() or len(code) > 16:
                body, code_http = b'{"error":"Bad pairing code."}', 400
            else:
                r = subprocess.run(
                    ["hermes", "pairing", "approve", "telegram", code],
                    capture_output=True, text=True, timeout=120)
                body = json.dumps({"ok": r.returncode == 0,
                    "out": (r.stdout + r.stderr)[-500:]}).encode()
                code_http = 200 if r.returncode == 0 else 502
            self.send_response(code_http)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/api/chat":
            proxy_webapp(self, "POST")
            return
        elif not os.environ.get("CHAT_PASSWORD"):
            body, code = b'{"error":"Chat password not set on server yet."}', 503
        elif self.headers.get("X-Chat-Password") != os.environ["CHAT_PASSWORD"]:
            body, code = b'{"error":"Wrong chat password."}', 401
        else:
            try:
                n = int(self.headers.get("Content-Length", 0))
                msg = json.loads(self.rfile.read(n)).get("message", "")
                body = json.dumps({"reply": chat_reply(msg)}).encode()
                code = 200
            except Exception as e:  # noqa: BLE001
                body = json.dumps({"error": f"Hermes error: {e}"}).encode()
                code = 502
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep logs (and RAM) lean
        pass

def main():
    gc.freeze()
    write_config()
    if rclone_env():
        drive_sync("restore")
        # Config may have been restored over ours; regenerate only if forced.
        write_config()
        threading.Thread(target=sync_loop, daemon=True).start()
    else:
        print("[wrapper] WARNING: RCLONE_DRIVE_TOKEN not set — Hermes state "
              "will NOT survive spin-down/restart. See README.", flush=True)

    def on_sigterm(signum, frame):
        print("[wrapper] SIGTERM: final drive backup", flush=True)
        drive_sync("backup")
        sys.exit(0)
    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGINT, on_sigterm)

    threading.Thread(target=gateway_loop, daemon=True).start()
    threading.Thread(target=memory_watchdog, daemon=True).start()
    print(f"[wrapper] health server on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
