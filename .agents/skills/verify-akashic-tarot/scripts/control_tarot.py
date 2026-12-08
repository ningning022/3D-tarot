#!/usr/bin/env python3
"""Zero-dependency verification harness for Akashic Tarot.

Drives an isolated Akashic Tarot server (disposable SQLite DB, never touching
data/tarot.sqlite3) and a real headless Chromium browser via Chrome DevTools
Protocol (CDP) using only the Python standard library.

Commands:
  launch   --run-id <id> [--port 0] [--seed] [--no-browser]
  doctor   --run-id <id>
  browser  --run-id <id> <goto|click|fill|select|press|wait|eval|snapshot|screenshot> ...
  api      --run-id <id> <METHOD> <path> [--json <body-json>]
  db       --run-id <id> --sql <SELECT ...>
  cleanup  --run-id <id>
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]  # .agents/skills/verify-akashic-tarot/scripts -> repo root
EVIDENCE_ROOT = REPO_ROOT / "tmp" / "verify-akashic-tarot"


def _run_dir(run_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in run_id)
    if not safe:
        raise ValueError("run-id must contain at least one alphanumeric character")
    return Path(tempfile.gettempdir()) / f"akashic-verify-{safe}"


def _state_path(run_id: str) -> Path:
    return _run_dir(run_id) / "state.json"


def _load_state(run_id: str) -> dict:
    p = _state_path(run_id)
    if not p.exists():
        raise SystemExit(f"[ERROR] No active verification run for run-id={run_id!r} ({p} missing)")
    return json.loads(p.read_text(encoding="utf-8"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _git_rev() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _find_browser() -> str | None:
    env_bin = os.environ.get("AKASHIC_VERIFY_BROWSER", "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if platform.system() == "Windows":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    if platform.system() == "Windows":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if not _pid_alive(pid):
                    return
                time.sleep(0.1)
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _http_json(method: str, base_url: str, path: str, body: dict | None = None, timeout: float = 5.0) -> tuple[int, dict, object]:
    parsed = urllib.parse.urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        headers = {"Accept": "application/json"}
        raw_body = b""
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        conn.request(method.upper(), path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = dict(resp.getheaders())
        text = data.decode("utf-8", errors="replace")
        try:
            parsed_body = json.loads(text) if text else None
        except json.JSONDecodeError:
            parsed_body = text
        return resp.status, resp_headers, parsed_body
    finally:
        conn.close()


# ── Minimal RFC 6455 WebSocket + CDP client (stdlib only) ─────────────


class _CDPClient:
    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 1

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)

        # Read HTTP 101 response headers
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
            self._buf.extend(chunk)
        header_end = self._buf.index(b"\r\n\r\n") + 4
        header_text = self._buf[:header_end].decode("ascii", errors="replace")
        del self._buf[:header_end]
        if " 101 " not in header_text.splitlines()[0]:
            raise RuntimeError(f"CDP WebSocket handshake failed: {header_text.splitlines()[0]}")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP WebSocket closed while reading frame")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length) if length else b""
            if masked:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # close
                raise RuntimeError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict | None = None) -> dict:
        req_id = self._next_id
        self._next_id += 1
        msg = {"id": req_id, "method": method, "params": params or {}}
        self._send_frame(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        while True:
            raw = self._recv_message()
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return data.get("result") or {}


def _cdp_page_ws(cdp_port: int) -> str:
    # Use http.client.HTTPConnection directly so Windows system HTTP proxies
    # never intercept 127.0.0.1 CDP requests.
    conn = http.client.HTTPConnection("127.0.0.1", cdp_port, timeout=5)
    try:
        conn.request("GET", "/json/list")
        resp = conn.getresponse()
        targets = json.loads(resp.read().decode("utf-8"))
        for t in targets:
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"]
        conn.request("PUT", "/json/new?about:blank")
        resp2 = conn.getresponse()
        target = json.loads(resp2.read().decode("utf-8"))
        return target["webSocketDebuggerUrl"]
    finally:
        conn.close()


def _cdp_eval(cdp: _CDPClient, expr: str, *, await_promise: bool = True):
    res = cdp.call(
        "Runtime.evaluate",
        {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
        },
    )
    if "exceptionDetails" in res:
        exc = res["exceptionDetails"]
        text = exc.get("text") or ""
        desc = ((exc.get("exception") or {}).get("description")) or ""
        raise RuntimeError(f"JS evaluation error: {text} {desc}".strip())
    return (res.get("result") or {}).get("value")


# ── Baseline seed data ────────────────────────────────────────────────


def _seed_baseline(base_url: str, db_path: Path) -> dict:
    """Seed deterministic baseline data via real APIs + a sample agent trace."""
    sample_cards = [
        {
            "slot": 1, "slotLabel": "过去 / Past", "cardId": 9,
            "zh": "隐士", "en": "The Hermit", "imageFile": "RWS_Tarot_09_Hermit.jpg", "isReversed": False,
        },
        {
            "slot": 2, "slotLabel": "现在 / Present", "cardId": 10,
            "zh": "命运之轮", "en": "Wheel of Fortune", "imageFile": "RWS_Tarot_10_Wheel_of_Fortune.jpg", "isReversed": True,
        },
        {
            "slot": 3, "slotLabel": "未来 / Future", "cardId": 19,
            "zh": "太阳", "en": "The Sun", "imageFile": "RWS_Tarot_19_Sun.jpg", "isReversed": False,
        },
    ]
    st1, _, c1 = _http_json(
        "POST",
        base_url,
        "/api/consultations",
        {
            "language": "zh",
            "moduleType": "general_reading",
            "inputMode": "manual",
            "userQuery": "接下来一个季度我应该专注深耕当前项目还是转向新方向？",
            "userContext": "基线验证种子咨询记录",
            "modulePayload": {},
            "spreadNumber": 1,
            "templateKey": "three_timeline",
            "templateName": "三张牌 / Past Present Future",
            "cards": sample_cards,
        },
    )
    if st1 != 201 or not isinstance(c1, dict):
        raise RuntimeError(f"Failed to seed consultation: HTTP {st1} {c1}")

    st2, _, r2 = _http_json(
        "POST",
        base_url,
        "/api/readings",
        {
            "kind": "spread",
            "templateKey": "free",
            "templateName": "基线测试牌阵 / Seeded Spread",
            "spreadNumber": 2,
            "cards": [sample_cards[0]],
        },
    )
    if st2 != 201 or not isinstance(r2, dict):
        raise RuntimeError(f"Failed to seed reading: HTTP {st2} {r2}")

    # Seed one inspectable agent trace for telemetry verification (external LLM boundary)
    sys.path.insert(0, str(REPO_ROOT))
    import interpret_agent  # noqa: E402

    rid = int(c1["readingId"])
    trace_id = interpret_agent.new_trace_id()
    with sqlite3.connect(db_path) as conn:
        steps = [
            interpret_agent.AgentStep(
                step="classify", model="seed-fixture", duration_ms=42,
                input_summary="接下来一个季度我应该专注深耕当前项目还是转向新方向？",
                output={"topic": "career", "intent": "decision", "tone": "curious"},
                ok=True,
            ),
            interpret_agent.AgentStep(
                step="retrieve", model="nomic-embed-text", duration_ms=18,
                input_summary="cards=3 topic_bias=career",
                output={"count": 3, "cards": ["隐士", "命运之轮", "太阳"]},
                ok=True,
            ),
            interpret_agent.AgentStep(
                step="generate", model="seed-fixture", duration_ms=310,
                input_summary="prompt_hash=seed0001",
                output={"length": 64, "preview": "隐士提示先沉淀，命运之轮带来转折，太阳指向清晰推进。"},
                ok=True,
            ),
            interpret_agent.AgentStep(
                step="critique", model="seed-fixture", duration_ms=35,
                input_summary="answer_len=64",
                output={"score": 9, "issues": [], "needs_retry": False, "summary": "基线样本通过审查"},
                ok=True,
            ),
        ]
        for idx, step in enumerate(steps):
            interpret_agent.record_step(conn, reading_id=rid, trace_id=trace_id, step_index=idx, step=step)

    return {"seededConsultationId": c1["id"], "seededReadingId": rid, "seededPlainReadingId": r2["id"]}


# ── Subcommands ───────────────────────────────────────────────────────


def cmd_launch(args: argparse.Namespace) -> int:
    run_id = args.run_id
    rdir = _run_dir(run_id)
    if _state_path(run_id).exists():
        existing = _load_state(run_id)
        if _pid_alive(existing.get("server_pid")):
            raise SystemExit(
                f"[ERROR] run-id={run_id!r} already running (pid={existing['server_pid']}, url={existing['url']}). "
                "Use a new --run-id or run cleanup first."
            )
    rdir.mkdir(parents=True, exist_ok=True)
    evidence_dir = EVIDENCE_ROOT / run_id
    evidence_dir.mkdir(parents=True, exist_ok=True)

    port = args.port if args.port and args.port > 0 else _free_port()
    db_path = rdir / "tarot.sqlite3"
    server_log = rdir / "server.log"

    # Spawn isolated server overriding server.DB_PATH before server.run()
    boot_code = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import server; "
        f"server.DB_PATH = Path({str(db_path)!r}); "
        f"server.run(port={port}, host='127.0.0.1')"
    )
    popen_kwargs: dict = {
        "cwd": str(REPO_ROOT),
        "stdin": subprocess.DEVNULL,
    }
    if platform.system() == "Windows":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    log_fh = server_log.open("wb")
    try:
        server_proc = subprocess.Popen(
            [sys.executable, "-u", "-c", boot_code],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    finally:
        log_fh.close()

    base_url = f"http://127.0.0.1:{port}"
    # Wait until server + migrations + consultation modules + main page are genuinely ready
    deadline = time.monotonic() + 15.0
    ready = False
    last_err = ""
    while time.monotonic() < deadline:
        if server_proc.poll() is not None:
            last_err = server_log.read_text(encoding="utf-8", errors="replace")[-600:]
            raise SystemExit(f"[ERROR] Server exited early (code={server_proc.returncode}):\n{last_err}")
        try:
            s_health, _, b_health = _http_json("GET", base_url, "/api/health", timeout=1.5)
            s_mods, _, b_mods = _http_json("GET", base_url, "/api/consultation-modules", timeout=1.5)
            s_html, _, _ = _http_json("GET", base_url, "/Three.html", timeout=1.5)
            if (
                s_health == 200
                and isinstance(b_health, dict)
                and b_health.get("ok") is True
                and s_mods == 200
                and isinstance(b_mods, list)
                and len(b_mods) >= 3
                and s_html == 200
            ):
                ready = True
                break
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.15)

    if not ready:
        _kill_pid(server_proc.pid)
        raise SystemExit(f"[ERROR] Server did not become ready within 15s: {last_err}")

    seed_info = _seed_baseline(base_url, db_path) if args.seed else {}

    browser_pid = None
    cdp_port = None
    browser_bin = None
    if not args.no_browser:
        browser_bin = _find_browser()
        if not browser_bin:
            _kill_pid(server_proc.pid)
            raise SystemExit("[ERROR] No Chrome/Edge binary found. Set AKASHIC_VERIFY_BROWSER or pass --no-browser.")
        cdp_port = _free_port()
        profile_dir = rdir / "chrome-profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        chrome_log = rdir / "chrome.log"
        clog_fh = chrome_log.open("wb")
        try:
            browser_proc = subprocess.Popen(
                [
                    browser_bin,
                    "--headless=new",
                    f"--remote-debugging-port={cdp_port}",
                    "--remote-allow-origins=*",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=1440,900",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-gpu-sandbox",
                    "--enable-unsafe-swiftshader",
                    f"{base_url}/Three.html?control=mouse",
                ],
                stdout=clog_fh,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
        finally:
            clog_fh.close()
        browser_pid = browser_proc.pid

        cdp_deadline = time.monotonic() + 20.0
        cdp_ready = False
        ws_url = None
        while time.monotonic() < cdp_deadline:
            try:
                ws_url = _cdp_page_ws(cdp_port)
                cdp_ready = True
                break
            except Exception:
                time.sleep(0.15)
        if not cdp_ready or not ws_url:
            _kill_pid(browser_pid)
            _kill_pid(server_proc.pid)
            raise SystemExit(f"[ERROR] Headless browser CDP did not respond on port {cdp_port}")

        # Wait until Three.html finishes loading Three.js + main.js init() and binds handlers
        # (Ready means interactive/usable, not just that CDP opened.)
        cdp = _CDPClient(ws_url)
        try:
            ui_ready = False
            while time.monotonic() < cdp_deadline:
                try:
                    hydrated = _cdp_eval(
                        cdp,
                        "Boolean(document.querySelector('#new-reading-button[data-intent]'))",
                    )
                    if hydrated:
                        ui_ready = True
                        break
                except Exception:
                    pass
                time.sleep(0.15)
        finally:
            cdp.close()
        if not ui_ready:
            _kill_pid(browser_pid)
            _kill_pid(server_proc.pid)
            raise SystemExit(
                "[ERROR] Three.html did not finish JS hydration (#new-reading-button[data-intent]) within 20s"
            )

    state = {
        "run_id": run_id,
        "url": base_url,
        "port": port,
        "server_pid": server_proc.pid,
        "browser_pid": browser_pid,
        "browser_bin": browser_bin,
        "cdp_port": cdp_port,
        "db_path": str(db_path),
        "run_dir": str(rdir),
        "evidence_dir": str(evidence_dir),
        "git_rev": _git_rev(),
        "seed": seed_info,
        "launched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _state_path(run_id).write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(state, indent=2, ensure_ascii=False), flush=True)
    if args.hold:
        try:
            while _pid_alive(server_proc.pid):
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    checks: dict[str, object] = {}
    ok = True

    server_alive = _pid_alive(state.get("server_pid"))
    checks["server_pid_alive"] = server_alive
    if not server_alive:
        ok = False

    db_path = Path(state["db_path"])
    prod_db = (REPO_ROOT / "data" / "tarot.sqlite3").resolve()
    isolated = db_path.resolve() != prod_db and db_path.exists()
    checks["db_isolated_and_present"] = isolated
    checks["db_path"] = str(db_path)
    if not isolated:
        ok = False

    current_rev = _git_rev()
    checks["git_rev_match"] = current_rev == state.get("git_rev")
    checks["git_rev"] = current_rev

    try:
        s_h, _, b_h = _http_json("GET", state["url"], "/api/health", timeout=3.0)
        s_m, _, b_m = _http_json("GET", state["url"], "/api/consultation-modules", timeout=3.0)
        checks["api_health"] = s_h == 200 and isinstance(b_h, dict) and b_h.get("ok") is True
        checks["consultation_modules_count"] = len(b_m) if s_m == 200 and isinstance(b_m, list) else 0
        if not checks["api_health"] or checks["consultation_modules_count"] < 3:
            ok = False
    except Exception as exc:
        checks["api_health"] = False
        checks["api_error"] = str(exc)
        ok = False

    if state.get("cdp_port"):
        b_alive = _pid_alive(state.get("browser_pid"))
        checks["browser_pid_alive"] = b_alive
        try:
            ws = _cdp_page_ws(int(state["cdp_port"]))
            checks["cdp_reachable"] = bool(ws)
        except Exception as exc:
            checks["cdp_reachable"] = False
            checks["cdp_error"] = str(exc)
            ok = False
        if not b_alive:
            ok = False

    report = {"ok": ok, "run_id": args.run_id, "url": state["url"], "evidence_dir": state["evidence_dir"], "checks": checks}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if ok else 1


def _js_locate_expr(selector: str | None, text: str | None, aria: str | None, nth: int = 0) -> str:
    return f"""(() => {{
        const sel = {json.dumps(selector)};
        const txt = {json.dumps(text)};
        const aria = {json.dumps(aria)};
        const idx = {int(nth)};
        const isVisible = (el) => {{
            if (!el) return false;
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden') return false;
            if (el.closest('[hidden]')) return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 0 || rect.height > 0;
        }};
        const pick = (list) => list[idx] || null;
        if (sel) {{
            const all = Array.from(document.querySelectorAll(sel));
            const vis = all.filter(isVisible);
            return pick(vis.length ? vis : all);
        }}
        if (aria) {{
            const all = Array.from(document.querySelectorAll('[aria-label]')).filter(el => el.getAttribute('aria-label') === aria);
            const vis = all.filter(isVisible);
            return pick(vis.length ? vis : all);
        }}
        if (txt) {{
            const candidates = Array.from(document.querySelectorAll('button, a, [role="button"], label, option')).filter(isVisible);
            const exact = candidates.filter(el => (el.textContent || '').trim() === txt);
            if (exact.length) return pick(exact);
            const partial = candidates.filter(el => (el.textContent || '').includes(txt));
            return pick(partial);
        }}
        return null;
    }})()"""


def cmd_browser(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    cdp_port = state.get("cdp_port")
    if not cdp_port:
        raise SystemExit("[ERROR] This run was launched with --no-browser")
    ws_url = _cdp_page_ws(int(cdp_port))
    cdp = _CDPClient(ws_url)
    try:
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        action = args.action

        if action == "goto":
            target = args.target
            if target.startswith("/"):
                target = state["url"].rstrip("/") + target
            cdp.call("Page.navigate", {"url": target})
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                ready = _cdp_eval(cdp, "document.readyState")
                if ready == "complete":
                    break
                time.sleep(0.1)
            time.sleep(0.25)
            print(json.dumps({"ok": True, "url": _cdp_eval(cdp, "location.href"), "title": _cdp_eval(cdp, "document.title")}, ensure_ascii=False))
            return 0

        if action == "click":
            loc = _js_locate_expr(args.selector, args.text, args.aria, args.nth)
            expr = f"""(() => {{
                const el = {loc};
                if (!el) return {{ ok: false, error: 'Element not found' }};
                if (el.disabled) return {{ ok: false, error: 'Element is disabled: ' + (el.textContent || el.id) }};
                el.scrollIntoView({{ block: 'center', inline: 'center' }});
                el.click();
                return {{ ok: true, tag: el.tagName, id: el.id || null, text: (el.textContent || '').trim().slice(0, 80) }};
            }})()"""
            res = _cdp_eval(cdp, expr)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if (res and res.get("ok")) else 1

        if action == "fill":
            loc = _js_locate_expr(args.selector, args.text, args.aria, args.nth)
            expr = f"""(() => {{
                const el = {loc};
                if (!el) return {{ ok: false, error: 'Input not found' }};
                el.focus();
                const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter) setter.call(el, {json.dumps(args.value)});
                else el.value = {json.dumps(args.value)};
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return {{ ok: true, id: el.id || null, value: el.value }};
            }})()"""
            res = _cdp_eval(cdp, expr)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if (res and res.get("ok")) else 1

        if action == "select":
            loc = _js_locate_expr(args.selector, args.text, args.aria)
            expr = f"""(() => {{
                const el = {loc};
                if (!el) return {{ ok: false, error: 'Select not found' }};
                el.value = {json.dumps(args.value)};
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return {{ ok: true, id: el.id || null, value: el.value }};
            }})()"""
            res = _cdp_eval(cdp, expr)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if (res and res.get("ok")) else 1

        if action == "press":
            key = args.key
            code = f"Key{key.upper()}" if len(key) == 1 and key.isalpha() else key
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "code": code, "text": key if len(key) == 1 else ""})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code})
            print(json.dumps({"ok": True, "key": key}, ensure_ascii=False))
            return 0

        if action == "wait":
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                if args.selector or args.aria:
                    loc = _js_locate_expr(args.selector, None, args.aria)
                    found = _cdp_eval(cdp, f"Boolean({loc})")
                else:
                    found = _cdp_eval(cdp, f"(document.body && document.body.innerText || '').includes({json.dumps(args.text)})")
                if found:
                    print(json.dumps({"ok": True, "matched": args.selector or args.aria or args.text}, ensure_ascii=False))
                    return 0
                time.sleep(0.15)
            print(json.dumps({"ok": False, "error": f"Timed out waiting for {args.selector or args.aria or args.text}"}, ensure_ascii=False))
            return 1

        if action == "eval":
            val = _cdp_eval(cdp, args.expr)
            print(json.dumps({"ok": True, "value": val}, ensure_ascii=False))
            return 0

        if action == "snapshot":
            snap = _cdp_eval(
                cdp,
                """(() => {
                    const isVisible = (el) => {
                        const s = window.getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden') return false;
                        if (el.closest('[hidden]')) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 || r.height > 0;
                    };
                    const collect = (sel) => Array.from(document.querySelectorAll(sel))
                        .filter(isVisible)
                        .map(el => ({
                            tag: el.tagName.toLowerCase(),
                            id: el.id || null,
                            role: el.getAttribute('role') || null,
                            ariaLabel: el.getAttribute('aria-label') || null,
                            text: (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
                            disabled: Boolean(el.disabled),
                        }));
                    return {
                        url: location.href,
                        title: document.title,
                        theme: document.documentElement.dataset.theme || null,
                        controlMode: document.body.dataset.controlMode || null,
                        headings: collect('h1, h2, h3, h4'),
                        statuses: collect('[role="status"], [role="alert"], #status, #admin-status, #consultation-flow-status'),
                        buttons: collect('button').slice(0, 40),
                        visibleText: (document.body.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1200),
                    };
                })()""",
            )
            out_path = Path(args.out)
            if not out_path.is_absolute():
                out_path = Path(state["evidence_dir"]) / out_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
            print(json.dumps({"ok": True, "path": str(out_path), "url": snap["url"], "theme": snap["theme"]}, ensure_ascii=False))
            return 0

        if action == "screenshot":
            res = cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
            png_bytes = base64.b64decode(res["data"])
            out_path = Path(args.out)
            if not out_path.is_absolute():
                out_path = Path(state["evidence_dir"]) / out_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(png_bytes)
            print(json.dumps({"ok": True, "path": str(out_path), "bytes": len(png_bytes)}, ensure_ascii=False))
            return 0

        raise SystemExit(f"[ERROR] Unknown browser action: {action}")
    finally:
        cdp.close()


def cmd_api(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    body = json.loads(args.json) if args.json else None
    status, headers, parsed = _http_json(args.method, state["url"], args.path, body=body)
    out = {"status": status, "headers": headers, "body": parsed}
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = Path(state["evidence_dir"]) / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if 200 <= status < 400 else 1


def cmd_db(args: argparse.Namespace) -> int:
    state = _load_state(args.run_id)
    db_path = Path(state["db_path"])
    # Open read-only via SQLite URI so db inspection can never mutate state
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(args.sql).fetchall()]
    finally:
        conn.close()
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = Path(state["evidence_dir"]) / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    run_id = args.run_id
    rdir = _run_dir(run_id)
    evidence_dir = EVIDENCE_ROOT / run_id
    killed: dict[str, int | None] = {"server_pid": None, "browser_pid": None}
    if _state_path(run_id).exists():
        state = _load_state(run_id)
        evidence_dir = Path(state.get("evidence_dir", evidence_dir))
        if state.get("browser_pid"):
            _kill_pid(int(state["browser_pid"]))
            killed["browser_pid"] = int(state["browser_pid"])
        if state.get("server_pid"):
            _kill_pid(int(state["server_pid"]))
            killed["server_pid"] = int(state["server_pid"])
        time.sleep(0.3)

    removed_scratch = False
    if rdir.exists():
        shutil.rmtree(rdir, ignore_errors=True)
        removed_scratch = not rdir.exists()

    # Evidence directory MUST survive cleanup
    evidence_files = sorted(str(p.relative_to(evidence_dir)) for p in evidence_dir.rglob("*") if p.is_file()) if evidence_dir.exists() else []
    print(
        json.dumps(
            {
                "ok": True,
                "run_id": run_id,
                "killed": killed,
                "scratch_removed": removed_scratch,
                "evidence_dir": str(evidence_dir),
                "evidence_preserved": evidence_files,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Akashic Tarot isolated verification harness")
    sub = p.add_subparsers(dest="command", required=True)

    p_launch = sub.add_parser("launch", help="Start isolated server + disposable DB + headless browser")
    p_launch.add_argument("--run-id", required=True)
    p_launch.add_argument("--port", type=int, default=0, help="0 picks an ephemeral free port")
    p_launch.add_argument("--seed", action="store_true", help="Seed deterministic baseline consultation/reading/trace")
    p_launch.add_argument("--no-browser", action="store_true", help="Start server only without headless browser")
    p_launch.add_argument("--hold", action="store_true", help="Keep foreground process alive (for daemon/job-object runners)")
    p_launch.set_defaults(func=cmd_launch)

    p_doc = sub.add_parser("doctor", help="Read-only health, isolation, and ownership check")
    p_doc.add_argument("--run-id", required=True)
    p_doc.set_defaults(func=cmd_doctor)

    p_br = sub.add_parser("browser", help="Drive the headless browser via CDP")
    p_br.add_argument("--run-id", required=True)
    p_br.add_argument("action", choices=["goto", "click", "fill", "select", "press", "wait", "eval", "snapshot", "screenshot"])
    p_br.add_argument("target", nargs="?", help="URL or path for goto")
    p_br.add_argument("--selector", help="CSS selector")
    p_br.add_argument("--text", help="Visible text match")
    p_br.add_argument("--aria", help="Exact aria-label match")
    p_br.add_argument("--nth", type=int, default=0, help="0-based index when multiple visible elements match")
    p_br.add_argument("--value", help="Value for fill/select")
    p_br.add_argument("--key", help="Key name for press")
    p_br.add_argument("--expr", help="JS expression for eval")
    p_br.add_argument("--out", help="Output file path (relative paths resolve under evidence_dir)")
    p_br.add_argument("--timeout", type=float, default=10.0)
    p_br.set_defaults(func=cmd_browser)

    p_api = sub.add_parser("api", help="Send UTF-8 HTTP request to the isolated server")
    p_api.add_argument("--run-id", required=True)
    p_api.add_argument("method", choices=["GET", "POST", "PUT", "DELETE"])
    p_api.add_argument("path")
    p_api.add_argument("--json", help="JSON request body string")
    p_api.add_argument("--out", help="Optional evidence output file")
    p_api.set_defaults(func=cmd_api)

    p_db = sub.add_parser("db", help="Run a read-only SQL query against the disposable DB")
    p_db.add_argument("--run-id", required=True)
    p_db.add_argument("--sql", required=True)
    p_db.add_argument("--out", help="Optional evidence output file")
    p_db.set_defaults(func=cmd_db)

    p_cln = sub.add_parser("cleanup", help="Stop recorded PIDs and delete scratch dir (preserves evidence)")
    p_cln.add_argument("--run-id", required=True)
    p_cln.set_defaults(func=cmd_cleanup)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
