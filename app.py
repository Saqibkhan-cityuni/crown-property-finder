#!/usr/bin/env python3
"""
Web app for Crown Property Finder, built to run on Render.

- Shows the latest report behind a password (APP_PASSWORD).
- Every few hours it checks whether HM Land Registry has published a new
  monthly file. When it has, it reruns the whole search automatically.
- A "Run now" button starts a fresh search by hand.

Settings (environment variables):
  CH_API_KEY    Companies House REST API key
  LR_API_KEY    HM Land Registry API key
  APP_PASSWORD  Password for the web page (user name can be anything)
  DATA_DIR      Where results are kept; should be a persistent disk (default /var/data)
  YEARS_BACK    How many years of dissolutions to search (default 12)
  CHECK_HOURS   How often to look for new Land Registry data (default 6)
"""

from __future__ import annotations

import base64
import datetime as dt
import hmac
import html
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
FINDER = HERE / "crown_property_finder.py"
DATA = Path(os.environ.get("DATA_DIR", "/var/data"))
WORK = DATA / "work"
CURRENT = DATA / "current"
STATE = DATA / "state.json"
LOG = DATA / "last_run.log"
PASSWORD = os.environ.get("APP_PASSWORD", "")
YEARS_BACK = int(os.environ.get("YEARS_BACK", "12"))
CHECK_HOURS = float(os.environ.get("CHECK_HOURS", "6"))

_lock = threading.Lock()
_running = threading.Event()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def write_state(**kw) -> None:
    s = read_state()
    s.update(kw)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE)


def latest_lr_file() -> str | None:
    """Name of the newest full CCOD file on the Land Registry, e.g. CCOD_FULL_2026_12.zip."""
    key = os.environ.get("LR_API_KEY")
    if not key:
        return None
    req = urllib.request.Request(
        "https://use-land-property-data.service.gov.uk/api/v1/datasets/ccod",
        headers={"Authorization": key, "Accept": "application/json", "User-Agent": "Mozilla/5.0 (crown-property-finder)"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        info = json.loads(r.read())
    names = [x.get("file_name", "") for x in (info.get("result") or info).get("resources", [])]
    full = sorted(n for n in names if "FULL" in n.upper())
    return full[-1] if full else None


def run_search(reason: str) -> None:
    """Run the finder in a separate process so its memory is freed afterwards."""
    if not _lock.acquire(blocking=False):
        return
    _running.set()
    try:
        WORK.mkdir(parents=True, exist_ok=True)
        lr_file = None
        try:
            lr_file = latest_lr_file()
        except Exception as e:
            print(f"Could not check Land Registry: {e}", flush=True)
        # Remove old Land Registry downloads to save disk space
        for old in WORK.glob("CCOD_FULL_*.zip"):
            if lr_file and old.name != lr_file:
                old.unlink(missing_ok=True)
        start = (dt.date.today() - dt.timedelta(days=round(365.25 * YEARS_BACK))).isoformat()
        write_state(status="running", started=now(), reason=reason)
        with LOG.open("w") as logf:
            logf.write(f"Started {now()} ({reason})\n")
            logf.flush()
            rc = subprocess.call(
                [sys.executable, str(FINDER), "--from", start, "--out", str(WORK)],
                stdout=logf, stderr=subprocess.STDOUT, cwd=str(HERE),
            )
        if rc == 0 and (WORK / "report.html").exists():
            CURRENT.mkdir(parents=True, exist_ok=True)
            for name in ("report.html", "matches.csv", "dissolved_companies.csv"):
                src = WORK / name
                if src.exists():
                    shutil.copy2(src, CURRENT / (name + ".new"))
                    (CURRENT / (name + ".new")).replace(CURRENT / name)
            write_state(status="ok", finished=now(), lr_file=lr_file or read_state().get("lr_file"))
        else:
            write_state(status=f"failed (exit code {rc})", finished=now())
    except Exception as e:
        write_state(status=f"failed: {e}", finished=now())
    finally:
        _running.clear()
        _lock.release()


def scheduler() -> None:
    """Rerun whenever the Land Registry publishes a new monthly file."""
    time.sleep(20)
    while True:
        try:
            st = read_state()
            have_report = (CURRENT / "report.html").exists()
            latest = latest_lr_file()
            if not have_report:
                run_search("first run")
            elif latest and latest != st.get("lr_file"):
                run_search(f"new Land Registry data: {latest}")
        except Exception as e:
            print(f"Scheduler check failed: {e}", flush=True)
        time.sleep(CHECK_HOURS * 3600)


PAGE = """<!DOCTYPE html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Crown Property Finder</title>
<style>body{{margin:0;font:16px/1.5 system-ui,sans-serif;background:#f6f5f1;color:#1d2321}}
main{{max-width:720px;margin:48px auto;padding:0 24px}}h1{{font:600 30px Georgia,serif;margin:0 0 6px}}
.card{{background:#fff;border:1px solid #dfe3df;border-radius:10px;padding:20px 24px;margin:20px 0}}
a.btn,button{{display:inline-block;background:#1f5c4a;color:#fff;border:0;border-radius:6px;padding:10px 16px;font:inherit;text-decoration:none;cursor:pointer;margin:4px 8px 4px 0}}
button.alt{{background:#fff;color:#1f5c4a;border:1px solid #1f5c4a}}dt{{color:#5d6763;font-size:13px}}dd{{margin:0 0 10px}}
pre{{background:#1d2321;color:#e8ece9;padding:12px;border-radius:8px;font-size:12px;overflow:auto;max-height:260px}}</style></head>
<body><main><h1>Crown Property Finder</h1><p style="color:#5d6763">Property in England &amp; Wales still registered to dissolved companies.</p>
<div class="card">{links}</div>
<div class="card"><dl><dt>Status</dt><dd>{status}</dd><dt>Last finished</dt><dd>{finished}</dd>
<dt>Land Registry data used</dt><dd>{lr_file}</dd><dt>Search covers</dt><dd>Property companies dissolved in the last {years} years</dd></dl>
<form method="post" action="/run"><button class="alt" {disabled}>{run_label}</button></form>
<p style="font-size:13px;color:#5d6763">It reruns by itself each month when the Land Registry publishes new data. A full run takes about 15 minutes.</p></div>
<details><summary>Run log</summary><pre>{log}</pre></details></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _authed(self) -> bool:
        if not PASSWORD:
            return False
        hdr = self.headers.get("Authorization", "")
        if hdr.startswith("Basic "):
            try:
                _, pw = base64.b64decode(hdr[6:]).decode().split(":", 1)
                return hmac.compare_digest(pw, PASSWORD)
            except Exception:
                return False
        return False

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Crown Property Finder"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        msg = "Password required." if PASSWORD else "Set APP_PASSWORD on Render to use this page."
        self.wfile.write(msg.encode())

    def _send(self, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path, ctype: str, download: str | None = None):
        if not path.exists():
            self.send_error(404, "Not ready yet: the first search is still running.")
            return
        extra = {"Content-Disposition": f'attachment; filename="{download}"'} if download else None
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        with path.open("rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(b"ok", "text/plain")
        if not self._authed():
            return self._deny()
        if self.path in ("/", "/index.html"):
            st = read_state()
            ready = (CURRENT / "report.html").exists()
            links = (
                '<a class="btn" href="/report">Open the report</a>'
                '<a class="btn" href="/matches.csv">Download spreadsheet (CSV)</a>'
                if ready else "<p>The first search is running. Come back in about 15 minutes.</p>"
            )
            try:
                log = LOG.read_text()[-6000:]
            except Exception:
                log = "No run yet."
            page = PAGE.format(
                links=links,
                status=html.escape("running now…" if _running.is_set() else st.get("status", "not run yet")),
                finished=html.escape(st.get("finished", "—")),
                lr_file=html.escape(st.get("lr_file") or "—"),
                years=YEARS_BACK,
                disabled="disabled" if _running.is_set() else "",
                run_label="Running…" if _running.is_set() else "Run a new search now",
                log=html.escape(log),
            )
            return self._send(page.encode(), "text/html; charset=utf-8")
        if self.path == "/report":
            return self._file(CURRENT / "report.html", "text/html; charset=utf-8")
        if self.path == "/matches.csv":
            return self._file(CURRENT / "matches.csv", "text/csv; charset=utf-8", "dissolved-company-property.csv")
        self.send_error(404)

    def do_POST(self):
        if not self._authed():
            return self._deny()
        if self.path == "/run":
            if not _running.is_set():
                threading.Thread(target=run_search, args=("started by hand",), daemon=True).start()
                time.sleep(0.5)
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()
            return
        self.send_error(404)

    def log_message(self, fmt, *args):
        if "/healthz" not in (args[0] if args else ""):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    st = read_state()
    if st.get("status") == "running":  # server restarted mid-run
        write_state(status="interrupted (server restarted)")
    threading.Thread(target=scheduler, daemon=True).start()
    port = int(os.environ.get("PORT", "10000"))
    print(f"Listening on port {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
