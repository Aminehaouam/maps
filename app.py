#!/usr/bin/env python3
"""
JobFinder - desktop app around jobfinder.py.

The interface is an HTML page (ui.html) served from 127.0.0.1 and shown in its
own window via Microsoft Edge's app mode (present on every Windows 10/11 PC);
if Edge is missing it opens in the default browser. The app ends when the
window is closed. Packaged for Windows as JobFinder.exe (see
.github/workflows/build-windows.yml).
"""
from __future__ import annotations

import csv
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import date
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import firmensatz
import fit as fitmod
import jobfinder as pf
from profiles import PROFILES, STATES

APP_NAME = "JobFinder"
OLD_APP_NAME = "PflegeFinder"
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))


def app_dir(name: str = APP_NAME) -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".config")
    p = Path(base) / name
    if name == APP_NAME:
        p.mkdir(parents=True, exist_ok=True)
    return p


def env(name: str, default: str = "") -> str:
    return os.environ.get("JOBFINDER_" + name) or os.environ.get("PFLEGE_" + name) or default


def profile_of(path: Path) -> str:
    """Which section a results file belongs to, from its name ('' if none)."""
    hits = [k for k, p in PROFILES.items() if path.stem.startswith(p.file_prefix + "_")]
    return max(hits, key=lambda k: len(PROFILES[k].file_prefix), default="")


def norm_row(r: dict) -> dict:
    """Files from the first PflegeFinder version had 'trains' instead of 'evidence'."""
    if "evidence" not in r and "trains" in r:
        r["evidence"] = r.pop("trains")
        r["evidence_source"] = r.pop("trains_source", "")
    return r


def default_folder() -> Path:
    docs = Path.home() / "Documents"
    return (docs if docs.exists() else Path.home()) / APP_NAME


def open_path(path: Path) -> None:
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # noqa: S606 - the user's own file or folder
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError:
        pass   # no program to open it with; the file is saved anyway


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
    fields = list(pf.CSV_FIELDS) + [k for k in (rows[0].keys() if rows else [])
                                    if k not in pf.CSV_FIELDS and k not in ("trains", "trains_source")]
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
        self.settings = {}
        # take over the settings (and so the results folder) of the old PflegeFinder app
        for f in (self.settings_file, app_dir(OLD_APP_NAME) / "settings.json"):
            try:
                self.settings = json.loads(f.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError):
                continue
        self.settings.setdefault("folder", str(default_folder()))
        self.settings.setdefault("profile", "pflege")
        self.settings.setdefault("mode", "radius")
        self.settings.setdefault("state", "DE-NI")
        self.settings.setdefault("use_ads", True)
        self.settings.setdefault("zeitarbeit", False)
        self.settings.setdefault("my_name", "")
        self.settings.setdefault("google_key", "")
        self.settings.setdefault("google_limit", 900)
        self.settings.setdefault("claude_key", "")
        self.settings.setdefault("claude_model", "claude-opus-5-5")
        self.settings.setdefault("satz_max", 50)
        self.settings.setdefault("about_me", firmensatz.ABOUT_ME_DEFAULT)
        self.settings.setdefault("fit_deutsch", "B2")
        self.settings.setdefault("fit_fuehrerschein", "unbekannt")
        self.settings.setdefault("fit_abschluss", "bachelor")
        if not self.settings.get("profile_v2"):
            # your letter: Bachelor Elektrotechnik (Universität Guelma). Older settings did not know it.
            if self.settings.get("fit_abschluss") == "ausland":
                self.settings["fit_abschluss"] = "bachelor"
            if self.settings.get("about_me", "").strip() == firmensatz.OLD_ABOUT_ME.strip():
                self.settings["about_me"] = firmensatz.ABOUT_ME_DEFAULT
            self.settings["profile_v2"] = True
        self.settings.setdefault("fit_visum", True)
        self.current_file = ""
        self._contacted_cache: dict = {}
        self.services: dict = {}          # place / map / ads / web -> {level, text, t}
        self.last_activity = time.time()  # any log line, progress step or service answer
        self.started_at = 0.0
        self.install_note = ""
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
            for p in sorted(self.folder().glob("*.csv"), key=lambda p: -p.stat().st_mtime):
                key = profile_of(p)
                if key and not p.stem.endswith(("_stellen", "_firmensaetze")):   # side lists, not result lists
                    out.append({"path": str(p), "profile": key,
                                "name": p.stem[len(PROFILES[key].file_prefix) + 1:], "mtime": p.stat().st_mtime})
        except OSError:
            pass
        return out

    def contacted(self, exclude: Path) -> dict:
        """E-mails and names you already gave a status in your OTHER lists, so the
        same company is not written to twice from two sections."""
        out = {}
        for f in self.files():
            p = Path(f["path"])
            if p == exclude:
                continue
            try:
                mt = p.stat().st_mtime
                hit = self._contacted_cache.get(str(p))
                if not hit or hit[0] != mt:
                    rows, _ = read_csv(p)
                    marks = [(r.get("email", "").lower(), pf.norm_name(r.get("name", "")), r.get("status", ""),
                              r.get("status_date", ""), r.get("name", ""))
                             for r in rows if (r.get("status") or "").strip()]
                    hit = (mt, marks)
                    self._contacted_cache[str(p)] = hit
            except (OSError, csv.Error):
                continue
            label = PROFILES[f["profile"]].label
            for email, nname, status, sdate, name in hit[1]:
                info = {"status": status, "date": sdate, "list": label, "name": name}
                if email:
                    out["mail:" + email] = info
                if nname:
                    out["name:" + nname] = info
        return out

    def applied_keys(self, out: Path) -> set:
        """Companies you already gave a status in your other lists (by e-mail, domain, name)."""
        keys = set()
        for k in self.contacted(out):
            keys.add(k)
            if k.startswith("mail:") and "@" in k:
                dom = pf.registered_domain(k.split("@", 1)[1])
                if dom not in pf.FREEMAIL:
                    keys.add("dom:" + dom)
        return keys

    def on_log(self, msg: str):
        with self.lock:
            self.logs.append(msg)
            del self.logs[:-400]
            self.last_activity = time.time()

    def on_progress(self, phase: str, done: int, total: int):
        with self.lock:
            self.phase, self.done, self.total = phase, done, total
            self.last_activity = time.time()

    def on_status(self, service: str, level: str, text: str):
        with self.lock:
            self.services[service] = {"level": level, "text": text, "t": time.time()}
            self.last_activity = time.time()

    def start(self, profile: str, place: dict) -> str:
        with self.lock:
            if self.running:
                return "Es läuft schon eine Suche."
            self.running, self.error, self.finished_file = True, "", ""
            self.logs, self.phase, self.done, self.total = [], "Vorbereiten", 0, 1
            self.services, self.started_at, self.last_activity = {}, time.time(), time.time()
            self.stop.clear()
        if place["mode"] == "radius":
            place["radius"] = max(0.5, min(place["radius"], 100.0))
            self.settings.update(city=place["city"], radius=place["radius"])
        if place["mode"] == "state":
            self.settings["state"] = place["state"]
        self.settings.update(profile=profile, mode=place["mode"],
                             last_search={"profile": profile, "place": dict(place)})
        self.save_settings()
        out = self.folder() / f"{PROFILES[profile].file_prefix}_{pf.place_slug(place)}.csv"
        self.current_file = str(out)
        threading.Thread(target=self._run, args=(profile, place, out), daemon=True).start()
        return ""

    def _run(self, profile, place, out):
        err, done_file = "", ""
        city = place.get("city", "")
        st = self.settings
        try:
            pf.run_search(profile, place, out, broad=st.get("broad", True), find_websites=st.get("find_websites", True),
                          use_ads=st.get("use_ads", True), zeitarbeit=st.get("zeitarbeit", False),
                          places_key=st.get("google_key", ""), places_limit=int(st.get("google_limit", 900) or 0),
                          satz_key=st.get("claude_key", ""), satz_model=st.get("claude_model", ""),
                          satz_about=st.get("about_me", ""), satz_max=int(st.get("satz_max", 50) or 0),
                          applied=self.applied_keys(out), me=fitmod.Me.from_settings(st),
                          delimiter=";", stop=self.stop)
            done_file = str(out)
            if any("map queries failed" in line for line in self.logs):
                err = ("Die Kartenserver von OpenStreetMap waren zeitweise überlastet, daher fehlen vielleicht "
                       "einige Betriebe. Starte dieselbe Suche später noch einmal: Fehlendes wird ergänzt, "
                       "alles andere geht schnell, weil es schon gespeichert ist.")
        except pf.Stopped:
            err = ("Suche gestoppt. Alles bisher Gefundene ist gespeichert. Starte dieselbe Suche erneut, "
                   "dann geht es dort weiter, wo sie aufgehört hat.")
            done_file = str(out) if out.exists() else ""
        except LookupError:
            err = f"„{city}“ wurde nicht gefunden. Bitte den Ortsnamen prüfen, z. B. „Bad Hersfeld“."
        except PermissionError:
            err = (f"Die Datei {out.name} ist noch geöffnet, wahrscheinlich in Excel. "
                   "Bitte schließen und die Suche erneut starten.")
        except RuntimeError as ex:
            err = (f"OpenStreetMap antwortet gerade nicht ({ex}). Bitte in ein paar Minuten erneut suchen; "
                   "bereits Gefundenes bleibt erhalten.")
        except Exception as ex:  # anything else: show it instead of failing silently
            err = f"Unerwarteter Fehler: {type(ex).__name__}: {ex}"
        with self.lock:
            self.running, self.error, self.finished_file = False, err, done_file
            self.current_file = ""
            if done_file:
                self.settings["last_file"] = done_file
        self.save_settings()

    def snapshot(self) -> dict:
        with self.lock:
            cur = self.current_file if self.current_file and Path(self.current_file).exists() else ""
            return {"running": self.running, "phase": self.phase, "done": self.done, "total": self.total,
                    "logs": self.logs[-200:], "error": self.error, "finished_file": self.finished_file,
                    "current_file": cur, "settings": public_settings(self.settings), "files": self.files(),
                    "services": self.services, "now": time.time(), "started_at": self.started_at,
                    "last_activity": self.last_activity, "install_note": self.install_note}


def public_settings(st: dict) -> dict:
    """The settings for the window: the Google key itself never leaves this program."""
    out = {k: v for k, v in st.items() if k not in ("google_key", "claude_key")}
    ck = st.get("claude_key", "")
    out["claude_key_set"] = bool(ck)
    out["claude_key_hint"] = f"…{ck[-4:]}" if len(ck) > 8 else ""
    key = st.get("google_key", "")
    out["google_key_set"] = bool(key)
    out["google_key_hint"] = f"…{key[-4:]}" if len(key) > 8 else ""
    try:
        u = json.loads((pf.CACHE_DIR / "places_usage.json").read_text(encoding="utf-8"))
        out["google_used"] = int(u.get(time.strftime("%Y-%m"), 0))
    except (OSError, ValueError):
        out["google_used"] = 0
    return out


def static_info() -> dict:
    return {"profiles": [{"key": p.key, "label": p.label, "title": p.title, "kind": p.kind, "rate_fit": p.rate_fit,
                          "evidence_label": p.evidence_label, "evidence_long": p.evidence_long,
                          "mail_subject": p.mail_subject, "mail_body": p.mail_body,
                          "beruf_default": p.beruf_default}
                         for p in PROFILES.values()],
            "states": [[code, name] for code, (name, _) in STATES.items()]}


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
        if u.path.startswith("/fonts/"):   # fonts ship with the app: no internet needed for the window
            host = (self.headers.get("Host") or "").split(":")[0]
            f = (RES_DIR / "fonts" / Path(u.path).name)
            if host not in ("127.0.0.1", "localhost") or not f.is_file():
                return self._send(404, b"", "text/plain")
            ctype = "text/css; charset=utf-8" if f.suffix == ".css" else "font/woff2"
            return self._send(200, f.read_bytes(), ctype)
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
        if u.path == "/api/info":
            return self._json(static_info())
        if u.path == "/api/results":
            path = Path(parse_qs(u.query).get("file", [""])[0])
            if path.suffix != ".csv" or not path.exists():
                return self._json({"error": "Datei nicht gefunden."}, 404)
            try:
                rows, _ = read_csv(path)
            except (OSError, csv.Error) as ex:
                return self._json({"error": str(ex)}, 500)
            if not STATE.running:
                STATE.settings["last_file"] = str(path)
                STATE.save_settings()
            elsewhere = STATE.contacted(path)
            rows = [norm_row(r) for r in rows]
            for r in rows:
                hit = (elsewhere.get("mail:" + (r.get("email") or "").lower()) if r.get("email") else None) \
                    or elsewhere.get("name:" + pf.norm_name(r.get("name", "")))
                if hit:
                    r["elsewhere"] = f"{hit['list']}: {hit['status']}" + (f" ({hit['date']})" if hit["date"] else "")
            return self._json({"file": str(path), "profile": profile_of(path) or "pflege",
                               "mtime": path.stat().st_mtime, "rows": rows})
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
            profile = str(b.get("profile", "pflege"))
            if profile not in PROFILES:
                return self._json({"error": "Unbekannter Bereich."}, 400)
            mode = str(b.get("mode", "radius"))
            if mode == "germany":
                place = {"mode": "germany"}
            elif mode == "state":
                if b.get("state") not in STATES:
                    return self._json({"error": "Bitte ein Bundesland wählen."}, 400)
                place = {"mode": "state", "state": b["state"]}
            else:
                city = str(b.get("city", "")).strip()
                if not city:
                    return self._json({"error": "Bitte eine Stadt eingeben."}, 400)
                try:
                    radius = float(str(b.get("radius", 10)).replace(",", "."))
                except ValueError:
                    return self._json({"error": "Der Radius muss eine Zahl sein, z. B. 10."}, 400)
                place = {"mode": "radius", "city": city, "radius": radius}
            err = STATE.start(profile, place)
            return self._json({"error": err} if err else {"ok": True}, 409 if err else 200)
        if path == "/api/stop":
            STATE.stop.set()
            return self._json({"ok": True})
        if path == "/api/settings":
            for k in ("broad", "find_websites", "use_ads", "zeitarbeit", "fit_visum"):
                if k in b:
                    STATE.settings[k] = bool(b[k])
            for k in ("my_name", "profile", "mode", "state"):
                if k in b:
                    STATE.settings[k] = str(b[k])[:200]
            if b.get("folder"):
                STATE.settings["folder"] = str(b["folder"])
            if "google_key" in b:
                STATE.settings["google_key"] = re.sub(r"\s+", "", str(b["google_key"]))[:100]
            if "claude_key" in b:
                STATE.settings["claude_key"] = re.sub(r"\s+", "", str(b["claude_key"]))[:300]
            if b.get("claude_model") in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
                STATE.settings["claude_model"] = b["claude_model"]
            if b.get("fit_deutsch") in fitmod.LEVELS:
                STATE.settings["fit_deutsch"] = b["fit_deutsch"]
            if b.get("fit_fuehrerschein") in ("ja", "nein", "unbekannt"):
                STATE.settings["fit_fuehrerschein"] = b["fit_fuehrerschein"]
            if b.get("fit_abschluss") in fitmod.ABSCHLUSS:
                STATE.settings["fit_abschluss"] = b["fit_abschluss"]
            if "about_me" in b:
                STATE.settings["about_me"] = str(b["about_me"])[:3000].strip() or firmensatz.ABOUT_ME_DEFAULT
            if "satz_max" in b:
                try:
                    STATE.settings["satz_max"] = max(0, min(5000, int(b["satz_max"])))
                except (TypeError, ValueError):
                    pass
            if "google_limit" in b:
                try:
                    STATE.settings["google_limit"] = max(0, min(100000, int(b["google_limit"])))
                except (TypeError, ValueError):
                    pass
            STATE.save_settings()
            return self._json({"ok": True, "settings": public_settings(STATE.settings)})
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
        if path == "/api/export":
            return self._export(b)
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
        row = hit[0]
        if "status" in b:
            new = str(b.get("status", "")).strip()[:200]
            if new != row.get("status", ""):
                row["status"] = new
                row["status_date"] = date.today().isoformat() if new else ""
        if "my_notes" in b:
            row["my_notes"] = str(b.get("my_notes", "")).replace("\r", "").strip()[:4000]
        try:
            write_rows(path, rows, delim)
        except PermissionError:
            return self._json({"error": "Nicht gespeichert: Die Datei ist geöffnet, wahrscheinlich in Excel. "
                                        "Bitte schließen und erneut versuchen."}, 409)
        return self._json({"ok": True, "status_date": row.get("status_date", "")})

    def _export(self, b: dict):
        """Save the rows currently shown (filtered) as their own CSV and open it."""
        rows = [r for r in b.get("rows", []) if isinstance(r, dict)][:200000]
        name = pf.slugify(str(b.get("name", "auswahl")))[:60] or "auswahl"
        folder = STATE.folder() / "Exporte"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}_{time.strftime('%Y-%m-%d_%H%M')}.csv"
        try:
            write_rows(path, [{k: str(v) for k, v in r.items()} for r in rows], ";")
        except OSError as ex:
            return self._json({"error": f"Export fehlgeschlagen: {ex}"}, 500)
        open_path(path)
        return self._json({"ok": True, "file": str(path)})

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
# install: a fixed copy of the exe plus a desktop and Start menu icon
# --------------------------------------------------------------------------

def install_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / APP_NAME


PS_SHORTCUT = r"""
$ErrorActionPreference = 'Stop'
$ws = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
  if (-not $dir) { continue }
  $lnk = $ws.CreateShortcut((Join-Path $dir 'JobFinder.lnk'))
  $lnk.TargetPath = $env:JF_TARGET
  $lnk.WorkingDirectory = Split-Path $env:JF_TARGET
  $lnk.IconLocation = "$env:JF_TARGET,0"
  $lnk.Description = 'JobFinder: Arbeitgeber und Ausbildungsbetriebe finden'
  $lnk.Save()
}
"""


def install() -> str:
    """Windows .exe only: copy itself to %LOCALAPPDATA%\\Programs\\JobFinder and put a
    JobFinder icon on the desktop and in the Start menu, once. A newer download
    replaces the installed copy. Returns a message for the window, or ''."""
    if not (sys.platform.startswith("win") and getattr(sys, "frozen", False)):
        return ""
    me = Path(sys.executable).resolve()
    target = install_dir() / f"{APP_NAME}.exe"
    msg = ""
    try:
        if me != target.resolve():
            fresh = not target.exists()
            if fresh or me.stat().st_size != target.stat().st_size or me.stat().st_mtime > target.stat().st_mtime:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(me, target)
                msg = "installed" if fresh else "updated"
    except OSError:
        # e.g. the installed copy is open right now: keep using it, or this one if there is none
        target = target if target.exists() else me
    if STATE.settings.get("shortcut_for") == str(target):
        return "Neue Version installiert." if msg == "updated" else ""
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", PS_SHORTCUT], env={**os.environ, "JF_TARGET": str(target)},
                       capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    STATE.settings["shortcut_for"] = str(target)
    STATE.save_settings()
    return ("JobFinder ist jetzt auf deinem Desktop und im Startmenü. "
            "Die heruntergeladene Datei kannst du löschen.")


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


# The window is a separate Edge profile. Without these flags Edge treats it as a
# fresh browser and starts downloading components, extensions, safety lists,
# sync and updates in the background, which the app does not need.
QUIET_BROWSER_FLAGS = [
    "--no-first-run", "--no-default-browser-check", "--disable-default-apps",
    "--disable-component-update", "--disable-background-networking", "--disable-extensions",
    "--disable-component-extensions-with-background-pages", "--disable-sync", "--disable-domain-reliability",
    "--disable-client-side-phishing-detection", "--safebrowsing-disable-auto-update", "--disable-breakpad",
    "--metrics-recording-only", "--no-pings", "--disable-notifications", "--no-service-autorun",
    "--disable-features=Translate,OptimizationHints,MediaRouter,AutofillServerCommunication,"
    "CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions,SpareRendererForSitePerProcess",
]


def open_window(url: str) -> subprocess.Popen | None:
    if env("NO_WINDOW"):
        return None
    exe = find_edge()
    if exe:
        profile = app_dir() / "window"
        return subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1320,860",
                                 *QUIET_BROWSER_FLAGS])
    webbrowser.open(url)
    return None


def serve(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    global STATE
    STATE = State()
    pf.LOG_HOOK = STATE.on_log
    pf.PROGRESS_HOOK = STATE.on_progress
    pf.STATUS_HOOK = STATE.on_status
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
        ok &= PROFILES["pflege"].classify({"amenity": "nursing_home", "name": "Haus Test"})[0] == "Pflegeheim"
        ok &= PROFILES["pflege"].classify({"amenity": "bank", "name": "Sparkasse Klinikum"}) is None
        ok &= PROFILES["elektro-job"].classify({"craft": "electrician", "name": "Elektro Test"}) is not None
        ok &= PROFILES["gastro"].classify({"tourism": "hotel", "name": "Hotel Test"}) is not None
        from profiles import gastro_berufe
        ok &= gastro_berufe("Kaufmann/-frau - Hotelmanagement") == ["Kaufmann für Hotelmanagement (m/w/d)"]
        ok &= gastro_berufe("Fachkraft - Gastronomie (Systemgastronomie)") == []
        ok &= gastro_berufe("Koch/Köchin") == []
        f = fitmod.assess({"stellenangebotsTitel": "Elektroniker (m/w/d)"},
                          {"stellenangebotsBeschreibung": "Fehlersuche an SPS. Gute Deutschkenntnisse (B2)."},
                          "job", fitmod.Me())
        ok &= f["level"] in "AB" and f["fit"] > 50
        la = firmensatz.local_aspekt([{"url": "https://x.de/", "kind": "Startseite", "text":
                                       "Wir errichten Bahnstromanlagen für die BVG. Bahnstrom ist unser Kern."}])
        ok &= la.get("konkreter_aspekt") == "für die BVG Bahnstromanlagen errichten"
        ok &= pf.name_fits_domain("Kone GmbH", "kone.com") and not pf.name_fits_domain("Unruh Personal GmbH",
                                                                                     "elbmonteure-service.de")
        lines.append(f"profiles: {ok}")
        r = requests.get("https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs",
                         params={"was": "Elektroniker", "angebotsart": 4, "size": 1},
                         headers={"X-API-Key": "jobboerse-jobsuche", "User-Agent": pf.USER_AGENT}, timeout=30)
        lines.append(f"Arbeitsagentur: {r.status_code}")
        # Claude SDK packaged and able to reach the API (a made-up key must be refused, not crash)
        try:
            firmensatz.anthropic.Anthropic(api_key="sk-ant-selftest", max_retries=0, timeout=30).models.list()
            claude = "unexpected"
        except firmensatz.anthropic.AuthenticationError:
            claude = "ok"
        except Exception as ex:  # noqa: BLE001 - reported in the build log
            claude = f"{type(ex).__name__}: {ex}"
        lines.append(f"claude sdk: {claude}")
        ok &= claude == "ok"
        rule = {"ueberspringen": False, "firmensatz": "Mir gefällt, dass Sie Aufzüge warten. Ich möchte lernen, wie man Fehler findet.",
                "firmensatz_kurz": "Ihre Arbeit mit Aufzügen interessiert mich sehr.", "firma_im_satz": "bei der Test GmbH"}
        ok &= firmensatz.check(rule, "Mir gefällt, dass Sie", "") == []
        httpd, url = serve()
        html = urllib.request.urlopen(url, timeout=10).read().decode("utf-8")
        ok &= "JobFinder" in html and TOKEN in html
        ok &= "/fonts/fonts.css" in html
        css = urllib.request.urlopen(url.split("?")[0] + "fonts/fonts.css", timeout=10).read().decode("utf-8")
        ok &= ".woff2" in css and "googleapis" not in css
        req = urllib.request.Request(url.split("?")[0] + "api/state", headers={"X-Token": TOKEN})
        st = json.loads(urllib.request.urlopen(req, timeout=10).read())
        ok &= "settings" in st
        lines.append(f"ui + api: {ok}")
        if sys.platform.startswith("win") and getattr(sys, "frozen", False):
            note = install()
            desk = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                                  capture_output=True, text=True, timeout=60).stdout.strip()
            lnk = Path(desk) / "JobFinder.lnk"
            inst = install_dir() / f"{APP_NAME}.exe"
            lines.append(f"install: copy={inst.exists()} desktop icon={lnk.exists()} note={note!r}")
            ok &= inst.exists() and lnk.exists()
        httpd.shutdown()
    except Exception as ex:  # report everything the build should know about
        ok = False
        lines.append(f"FAILED: {type(ex).__name__}: {ex}")
    Path(report).write_text("\n".join(lines + [f"RESULT: {'OK' if ok else 'FAILED'}"]), encoding="utf-8")
    return 0 if ok else 1


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    port = int(env("PORT", "0"))
    httpd, url = serve(port)

    def do_install():
        STATE.install_note = install()
    threading.Thread(target=do_install, daemon=True).start()
    if env("NO_WINDOW"):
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
        if win is None and not env("NO_WINDOW") and time.time() - STATE.last_ping > 300:
            break   # browser tab closed (no ping for 5 minutes)
    STATE.stop.set()
    httpd.shutdown()


if __name__ == "__main__":
    main()
