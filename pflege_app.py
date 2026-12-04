#!/usr/bin/env python3
"""
PflegeFinder - desktop app around pflege_finder.py.

The interface is an HTML page (ui.html) served from 127.0.0.1 and shown in its
own window via Microsoft Edge's app mode (present on every Windows 10/11 PC);
if Edge is missing it opens in the default browser. The app ends when the
window is closed. Packaged for Windows as PflegeFinder.exe (see
.github/workflows/build-windows.yml).
"""
from __future__ import annotations

import csv
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pflege_finder as pf

APP_NAME = "PflegeFinder"
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))


def app_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".config")
    p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def default_folder() -> Path:
    docs = Path.home() / "Documents"
    return (docs if docs.exists() else Path.home()) / APP_NAME


def open_path(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # noqa: S606 - the user's own file or folder
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def read_csv(path: Path) -> tuple[list[dict], str]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
        except csv.Error:
            delim = ";"
        return list(csv.DictReader(f, delimiter=delim)), delim


def write_rows(path: Path, rows: list[dict], delim: str) -> None:
    fields = list(pf.CSV_FIELDS) + [k for k in (rows[0].keys() if rows else []) if k not in pf.CSV_FIELDS]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter=delim, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# application state (shared between the HTTP handler and the search thread)
# --------------------------------------------------------------------------

class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.settings_file = app_dir() / "settings.json"
        try:
            self.settings = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.settings = {}
        self.settings.setdefault("folder", str(default_folder()))
        self.settings.setdefault("broad", True)
        self.settings.setdefault("find_websites", True)
        self.settings.setdefault("radius", 10)
        self.settings.setdefault("city", "")
        self.running = False
        self.phase, self.done, self.total = "", 0, 0
        self.logs: list[str] = []
        self.error = ""
        self.finished_file = ""
        self.stop = threading.Event()
        self.last_ping = time.time()
        self.main_calls: queue.Queue = queue.Queue()   # work that must run on the main thread

    def save_settings(self):
        try:
            self.settings_file.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        except OSError:
            pass

    def folder(self) -> Path:
        return Path(self.settings.get("folder") or default_folder())

    def files(self) -> list[dict]:
        out = []
        try:
            for p in sorted(self.folder().glob("pflege_*.csv"), key=lambda p: -p.stat().st_mtime):
                out.append({"path": str(p), "name": p.stem.removeprefix("pflege_"),
                            "mtime": p.stat().st_mtime})
        except OSError:
            pass
        return out

    def on_log(self, msg: str):
        with self.lock:
            self.logs.append(msg)
            del self.logs[:-400]

    def on_progress(self, phase: str, done: int, total: int):
        with self.lock:
            self.phase, self.done, self.total = phase, done, total

    def start(self, city: str, radius: float, broad: bool, find: bool) -> str:
        with self.lock:
            if self.running:
                return "Es läuft schon eine Suche."
            self.running, self.error, self.finished_file = True, "", ""
            self.logs, self.phase, self.done, self.total = [], "Ort suchen", 0, 1
            self.stop.clear()
        radius = max(0.5, min(radius, 100.0))
        self.settings.update(city=city, radius=radius, broad=broad, find_websites=find)
        self.save_settings()
        out = self.folder() / f"pflege_{pf.slugify(city)}_{radius:g}km.csv"
        threading.Thread(target=self._run, args=(city, radius, out, broad, find), daemon=True).start()
        return ""

    def _run(self, city, radius, out, broad, find):
        err, done_file = "", ""
        try:
            pf.run_search(city, radius, out, broad=broad, find_websites=find,
                          delimiter=";", stop=self.stop)
            done_file = str(out)
        except pf.Stopped:
            err = "Suche gestoppt. Bereits gelesene Seiten sind gespeichert, der nächste Lauf geht schneller."
        except LookupError:
            err = f"„{city}“ wurde nicht gefunden. Bitte den Ortsnamen prüfen, z. B. „Bad Hersfeld“."
        except PermissionError:
            err = (f"Die Datei {out.name} ist noch geöffnet, wahrscheinlich in Excel. "
                   "Bitte schließen und die Suche erneut starten.")
        except RuntimeError as ex:
            err = f"OpenStreetMap antwortet gerade nicht ({ex}). Bitte in ein paar Minuten erneut suchen."
        except Exception as ex:  # anything else: show it instead of failing silently
            err = f"Unerwarteter Fehler: {type(ex).__name__}: {ex}"
        with self.lock:
            self.running, self.error, self.finished_file = False, err, done_file
            if done_file:
                self.settings["last_file"] = done_file
        self.save_settings()

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "phase": self.phase, "done": self.done, "total": self.total,
                    "logs": self.logs[-200:], "error": self.error, "finished_file": self.finished_file,
                    "settings": self.settings, "files": self.files()}


STATE: State | None = None
TOKEN = secrets.token_urlsafe(24)


def call_on_main(fn, *args):
    fut: Future = Future()
    STATE.main_calls.put((fn, args, fut))
    return fut.result(timeout=600)


def pick_folder_dialog(initial: str) -> str:
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(initialdir=initial or str(Path.home()),
                                       title="Ordner für die Ergebnisse wählen") or ""
    finally:
        root.destroy()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = APP_NAME

    def log_message(self, *a):  # keep the console quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost") and self.headers.get("X-Token") == TOKEN

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            if parse_qs(u.query).get("t", [""])[0] != TOKEN:
                return self._send(403, b"Forbidden", "text/plain")
            html = (RES_DIR / "ui.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if not self._authorized():
            return self._json({"error": "forbidden"}, 403)
        STATE.last_ping = time.time()
        if u.path == "/api/state":
            return self._json(STATE.snapshot())
        if u.path == "/api/results":
            path = Path(parse_qs(u.query).get("file", [""])[0])
            if path.suffix != ".csv" or not path.exists():
                return self._json({"error": "Datei nicht gefunden."}, 404)
            try:
                rows, _ = read_csv(path)
            except OSError as ex:
                return self._json({"error": str(ex)}, 500)
            STATE.settings["last_file"] = str(path)
            STATE.save_settings()
            return self._json({"file": str(path), "rows": rows})
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            return self._json({"error": "forbidden"}, 403)
        STATE.last_ping = time.time()
        path = urlparse(self.path).path
        b = self._body()
        if path == "/api/ping":
            return self._json({"ok": True})
        if path == "/api/search":
            city = str(b.get("city", "")).strip()
            if not city:
                return self._json({"error": "Bitte eine Stadt eingeben."}, 400)
            try:
                radius = float(str(b.get("radius", 10)).replace(",", "."))
            except ValueError:
                return self._json({"error": "Der Radius muss eine Zahl sein, z. B. 10."}, 400)
            err = STATE.start(city, radius, bool(b.get("broad", True)), bool(b.get("find_websites", True)))
            return self._json({"error": err} if err else {"ok": True}, 409 if err else 200)
        if path == "/api/stop":
            STATE.stop.set()
            return self._json({"ok": True})
        if path == "/api/settings":
            for k in ("broad", "find_websites"):
                if k in b:
                    STATE.settings[k] = bool(b[k])
            if b.get("folder"):
                STATE.settings["folder"] = str(b["folder"])
            STATE.save_settings()
            return self._json({"ok": True, "settings": STATE.settings})
        if path == "/api/pickfolder":
            folder = call_on_main(pick_folder_dialog, STATE.settings.get("folder", ""))
            if folder:
                STATE.settings["folder"] = folder
                STATE.save_settings()
            return self._json({"folder": folder})
        if path == "/api/status":
            return self._save_status(b)
        if path == "/api/open":
            return self._open(b)
        return self._json({"error": "not found"}, 404)

    def _save_status(self, b: dict):
        path = Path(str(b.get("file", "")))
        if path.suffix != ".csv" or not path.exists():
            return self._json({"error": "Datei nicht gefunden."}, 404)
        rows, delim = read_csv(path)
        key_ids, key_name = b.get("osm_ids", ""), b.get("name", "")
        hit = [r for r in rows if r.get("osm_ids", "") == key_ids and r.get("name", "") == key_name]
        if not hit:
            return self._json({"error": "Eintrag nicht gefunden. Bitte die Liste neu laden."}, 404)
        hit[0]["status"] = str(b.get("status", "")).strip()
        try:
            write_rows(path, rows, delim)
        except PermissionError:
            return self._json({"error": "Nicht gespeichert: Die Datei ist geöffnet, wahrscheinlich in Excel. "
                                        "Bitte schließen und erneut versuchen."}, 409)
        return self._json({"ok": True})

    def _open(self, b: dict):
        kind, value = b.get("kind"), str(b.get("value", ""))
        if kind == "url" and value.startswith(("http://", "https://", "mailto:")):
            webbrowser.open(value)
        elif kind == "file" and value.endswith(".csv") and Path(value).exists():
            open_path(Path(value))
        elif kind == "folder":
            f = STATE.folder()
            f.mkdir(parents=True, exist_ok=True)
            open_path(f)
        else:
            return self._json({"error": "Kann nicht geöffnet werden."}, 400)
        return self._json({"ok": True})


# --------------------------------------------------------------------------
# window
# --------------------------------------------------------------------------

def find_edge() -> str | None:
    cands = [shutil.which("msedge"), shutil.which("microsoft-edge"), shutil.which("microsoft-edge-stable")]
    for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    return next((c for c in cands if c and Path(c).exists()), None)


def open_window(url: str) -> subprocess.Popen | None:
    if os.environ.get("PFLEGE_NO_WINDOW"):
        return None
    exe = find_edge()
    if exe:
        profile = app_dir() / "window"
        return subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}",
                                 "--window-size=1320,860", "--no-first-run", "--no-default-browser-check",
                                 "--disable-features=Translate"])
    webbrowser.open(url)
    return None


def serve(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    global STATE
    STATE = State()
    pf.LOG_HOOK = STATE.on_log
    pf.PROGRESS_HOOK = STATE.on_progress
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/?t={TOKEN}"


def selftest(report: str) -> int:
    """Used by the build: checks that the packaged exe has everything it needs."""
    import urllib.request
    lines, ok = [], True
    try:
        import bs4, certifi, requests, tkinter  # noqa: F401
        lines.append(f"certifi: {Path(certifi.where()).exists()}")
        r = requests.get("https://nominatim.openstreetmap.org/status", timeout=30,
                         headers={"User-Agent": pf.USER_AGENT})
        lines.append(f"HTTPS: {r.status_code}")
        ok &= r.status_code == 200
        ok &= pf.classify({"amenity": "nursing_home", "name": "Haus Test"})[0] == "Pflegeheim"
        ok &= pf.classify({"amenity": "bank", "name": "Sparkasse Klinikum"}) is None
        httpd, url = serve()
        html = urllib.request.urlopen(url, timeout=10).read().decode("utf-8")
        ok &= "PflegeFinder" in html and TOKEN in html
        req = urllib.request.Request(url.split("?")[0] + "api/state", headers={"X-Token": TOKEN})
        st = json.loads(urllib.request.urlopen(req, timeout=10).read())
        ok &= "settings" in st
        lines.append(f"ui + api: {ok}")
        httpd.shutdown()
    except Exception as ex:  # report everything the build should know about
        ok = False
        lines.append(f"FAILED: {type(ex).__name__}: {ex}")
    Path(report).write_text("\n".join(lines + [f"RESULT: {'OK' if ok else 'FAILED'}"]), encoding="utf-8")
    return 0 if ok else 1


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    port = int(os.environ.get("PFLEGE_PORT", "0"))
    httpd, url = serve(port)
    if os.environ.get("PFLEGE_NO_WINDOW"):
        print(url, flush=True)
    win = open_window(url)
    started = time.time()
    # main thread: run dialogs for the UI, and end when the window is gone
    while True:
        try:
            fn, args, fut = STATE.main_calls.get(timeout=0.5)
            try:
                fut.set_result(fn(*args))
            except Exception as ex:
                fut.set_exception(ex)
        except queue.Empty:
            pass
        if win is not None and win.poll() is not None:
            if time.time() - started < 15:
                win = None   # launcher handed over to a running browser: fall back to pings
            else:
                break        # app window closed
        if win is None and not os.environ.get("PFLEGE_NO_WINDOW") and time.time() - STATE.last_ping > 300:
            break   # browser tab closed (no ping for 5 minutes)
    STATE.stop.set()
    httpd.shutdown()


if __name__ == "__main__":
    main()
