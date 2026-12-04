#!/usr/bin/env python3
"""
PflegeFinder - desktop app (tkinter) around pflege_finder.py.

Search employers for an Ausbildung als Pflegefachmann/-frau, look through the
results, open sources, copy e-mails and keep your own status per employer.
Packaged for Windows as PflegeFinder.exe (see .github/workflows).
"""
from __future__ import annotations

import csv
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pflege_finder as pf

APP_NAME = "PflegeFinder"
STATUS_CHOICES = ["", "beworben", "Antwort erhalten", "Vorstellungsgespräch", "Zusage",
                  "Absage", "später", "nicht passend"]

COLUMNS = [  # (csv field, heading, width)
    ("name", "Name", 220),
    ("type", "Art", 130),
    ("address", "Adresse", 190),
    ("email", "E-Mail", 210),
    ("contact", "Ansprechpartner", 180),
    ("trains", "Bildet aus", 70),
    ("status", "Status", 120),
]
TRAINS_DE = {"yes": "ja", "unknown": "?"}


def settings_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".config")
    p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p / "settings.json"


def default_folder() -> Path:
    docs = Path.home() / "Documents"
    return (docs if docs.exists() else Path.home()) / APP_NAME


def open_path(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # noqa: S606 - opens the user's own file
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
        rows = list(csv.DictReader(f, delimiter=delim))
    return rows, delim


def write_rows(path: Path, rows: list[dict], delim: str) -> None:
    fields = list(pf.CSV_FIELDS) + [k for k in (rows[0].keys() if rows else []) if k not in pf.CSV_FIELDS]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter=delim, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} – Ausbildung Pflegefachmann/-frau")
        self.geometry("1200x760")
        self.minsize(1000, 640)
        self.q: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.rows: list[dict] = []
        self.delim = ";"
        self.csv_path: Path | None = None
        self.sort_col, self.sort_rev = None, False
        self.settings = self._load_settings()

        self._build_ui()
        pf.LOG_HOOK = lambda m: self.q.put(("log", m))
        pf.PROGRESS_HOOK = lambda ph, d, t: self.q.put(("progress", (ph, d, t)))
        self.after(100, self._poll)
        last = self.settings.get("last_file")
        if last and Path(last).exists():
            self.load_csv(Path(last))
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ settings
    def _load_settings(self) -> dict:
        try:
            return json.loads(settings_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_settings(self) -> None:
        self.settings.update({
            "city": self.city_var.get(), "radius": self.radius_var.get(),
            "folder": self.folder_var.get(), "broad": self.broad_var.get(),
            "find_websites": self.find_var.get(),
            "last_file": str(self.csv_path) if self.csv_path else "",
        })
        try:
            settings_path().write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))
        style.configure("Treeview", rowheight=24)

        # --- search bar -------------------------------------------------------
        top = ttk.LabelFrame(self, text="Suche", padding=8)
        top.pack(fill="x", padx=10, pady=(10, 4))
        row1 = ttk.Frame(top)
        row1.pack(fill="x")
        ttk.Label(row1, text="Stadt:").pack(side="left")
        self.city_var = tk.StringVar(value=self.settings.get("city", ""))
        city = ttk.Entry(row1, textvariable=self.city_var, width=26)
        city.pack(side="left", padx=(4, 14))
        city.bind("<Return>", lambda e: self.start_search())
        city.focus_set()
        ttk.Label(row1, text="Radius (km):").pack(side="left")
        self.radius_var = tk.StringVar(value=str(self.settings.get("radius", "10")))
        ttk.Spinbox(row1, from_=1, to=100, increment=5, textvariable=self.radius_var, width=5)\
            .pack(side="left", padx=(4, 14))
        self.start_btn = ttk.Button(row1, text="▶  Suche starten", style="Accent.TButton",
                                    command=self.start_search)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(row1, text="■  Stopp", command=self.stop_search, state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 0))
        ttk.Button(row1, text="Gespeichertes Ergebnis öffnen …", command=self.open_csv_dialog)\
            .pack(side="right")

        row2 = ttk.Frame(top)
        row2.pack(fill="x", pady=(8, 0))
        self.broad_var = tk.BooleanVar(value=self.settings.get("broad", True))
        ttk.Checkbutton(row2, text="Breite Suche (auch Kliniken, Reha, Hospiz, Tagespflege)",
                        variable=self.broad_var).pack(side="left")
        self.find_var = tk.BooleanVar(value=self.settings.get("find_websites", True))
        ttk.Checkbutton(row2, text="Fehlende Websites suchen", variable=self.find_var)\
            .pack(side="left", padx=(14, 0))
        ttk.Button(row2, text="Ändern …", command=self.pick_folder).pack(side="right")
        self.folder_var = tk.StringVar(value=self.settings.get("folder", str(default_folder())))
        ttk.Entry(row2, textvariable=self.folder_var, width=34).pack(side="right", padx=4)
        ttk.Label(row2, text="Speichern in:").pack(side="right")

        # --- progress --------------------------------------------------------------
        prog = ttk.Frame(self)
        prog.pack(fill="x", padx=10)
        self.phase_var = tk.StringVar(value="Bereit.")
        ttk.Label(prog, textvariable=self.phase_var).pack(side="left")
        self.pbar = ttk.Progressbar(prog, mode="determinate", length=320)
        self.pbar.pack(side="right")

        # --- tabs: results / log ----------------------------------------------------
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=6)
        res = ttk.Frame(nb, padding=4)
        logf = ttk.Frame(nb, padding=4)
        nb.add(res, text="Ergebnisse")
        nb.add(logf, text="Protokoll")
        self.nb = nb

        # filters
        flt = ttk.Frame(res)
        flt.pack(fill="x", pady=(0, 4))
        ttk.Label(flt, text="Filter:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *a: self.refresh_table())
        ttk.Entry(flt, textvariable=self.filter_var, width=28).pack(side="left", padx=(4, 12))
        self.only_mail = tk.BooleanVar(value=False)
        self.only_trains = tk.BooleanVar(value=False)
        self.only_core = tk.BooleanVar(value=False)
        self.hide_done = tk.BooleanVar(value=False)
        for text, var in (("nur mit E-Mail", self.only_mail), ("nur „bildet aus“", self.only_trains),
                          ("nur Kern-Treffer", self.only_core), ("Status gesetzte ausblenden", self.hide_done)):
            ttk.Checkbutton(flt, text=text, variable=var, command=self.refresh_table).pack(side="left", padx=4)
        self.count_var = tk.StringVar()
        ttk.Label(flt, textvariable=self.count_var).pack(side="right")

        # table
        pan = ttk.PanedWindow(res, orient="vertical")
        pan.pack(fill="both", expand=True)
        tf = ttk.Frame(pan)
        self.tree = ttk.Treeview(tf, columns=[c[0] for c in COLUMNS], show="headings", selectmode="browse")
        for key, head, width in COLUMNS:
            self.tree.heading(key, text=head, command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=width, anchor="w", stretch=True)
        self.tree.tag_configure("yes", background="#e8f6ea")
        self.tree.tag_configure("done", foreground="#888888")
        ysb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        self.tree.bind("<Double-1>", lambda e: self.open_url("website"))
        pan.add(tf, weight=4)

        # detail panel
        det = ttk.LabelFrame(pan, text="Details", padding=6)
        pan.add(det, weight=1)
        left = ttk.Frame(det)
        left.pack(side="left", fill="both", expand=True)
        self.detail = tk.Text(left, height=7, wrap="word", relief="flat", font=("Segoe UI", 9))
        self.detail.pack(fill="both", expand=True)
        self.detail.configure(state="disabled")
        right = ttk.Frame(det)
        right.pack(side="right", fill="y", padx=(8, 0))
        ttk.Label(right, text="Mein Status:").grid(row=0, column=0, columnspan=2, sticky="w")
        self.status_var = tk.StringVar()
        self.status_box = ttk.Combobox(right, textvariable=self.status_var, values=STATUS_CHOICES, width=22)
        self.status_box.grid(row=1, column=0, sticky="we")
        self.status_box.bind("<<ComboboxSelected>>", lambda e: self.save_status())
        self.status_box.bind("<Return>", lambda e: self.save_status())
        ttk.Button(right, text="Status speichern", command=self.save_status)\
            .grid(row=1, column=1, sticky="we", padx=(4, 0))
        actions = (("E-Mail kopieren", self.copy_email),
                   ("Website öffnen", lambda: self.open_url("website")),
                   ("Quelle E-Mail", lambda: self.open_url("email_source")),
                   ("Quelle „bildet aus“", lambda: self.open_url("trains_source")),
                   ("Quelle Ansprechpartner", lambda: self.open_url("contact_source")),
                   ("Auf Karte zeigen", self.open_map))
        for i, (text, cmd) in enumerate(actions):
            ttk.Button(right, text=text, command=cmd).grid(
                row=2 + i // 2, column=i % 2, sticky="we", padx=(0 if i % 2 == 0 else 4, 0),
                pady=(8 if i < 2 else 2, 0))

        # bottom buttons
        bot = ttk.Frame(res)
        bot.pack(fill="x", pady=(4, 0))
        self.file_var = tk.StringVar(value="Keine Datei geladen.")
        ttk.Label(bot, textvariable=self.file_var).pack(side="left")
        ttk.Button(bot, text="Ordner öffnen", command=self.open_folder).pack(side="right")
        ttk.Button(bot, text="In Excel öffnen", command=self.open_in_excel).pack(side="right", padx=4)

        # log
        self.logtext = tk.Text(logf, wrap="none", font=("Consolas", 9))
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.logtext.yview)
        self.logtext.configure(yscrollcommand=lsb.set)
        self.logtext.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # ------------------------------------------------------------------ search
    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get() or str(Path.home()))
        if d:
            self.folder_var.set(d)

    def start_search(self):
        if self.worker and self.worker.is_alive():
            return
        city = self.city_var.get().strip()
        if not city:
            messagebox.showinfo(APP_NAME, "Bitte eine Stadt eingeben.")
            return
        try:
            radius = float(self.radius_var.get().replace(",", "."))
        except ValueError:
            messagebox.showinfo(APP_NAME, "Bitte einen Radius in km eingeben, z. B. 10.")
            return
        radius = max(0.5, min(radius, 100.0))
        folder = Path(self.folder_var.get() or default_folder())
        out = folder / f"pflege_{pf.slugify(city)}_{radius:g}km.csv"
        self.stop_event.clear()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.logtext.delete("1.0", "end")
        self.phase_var.set("Suche läuft …")
        self.pbar.configure(value=0, maximum=1)
        opts = dict(broad=self.broad_var.get(), find_websites=self.find_var.get(),
                    delimiter=";", stop=self.stop_event)
        self.worker = threading.Thread(target=self._run, args=(city, radius, out, opts), daemon=True)
        self.worker.start()
        self._save_settings()

    def _run(self, city, radius, out, opts):
        t0 = time.time()
        try:
            for attempt in range(2):
                try:
                    pf.run_search(city, radius, out, **opts)
                    break
                except PermissionError:
                    if attempt:
                        raise
                    self.q.put(("excel_locked", str(out)))
                    time.sleep(20)  # give the user time to close the file
            self.q.put(("done", (str(out), time.time() - t0)))
        except pf.Stopped:
            self.q.put(("stopped", None))
        except LookupError as ex:
            self.q.put(("error", str(ex)))
        except PermissionError:
            self.q.put(("error", f"Die Datei ist noch geöffnet (z. B. in Excel):\n{out}\n"
                                 "Bitte schließen und die Suche erneut starten. Dank Zwischenspeicher "
                                 "geht der zweite Lauf schnell."))
        except Exception as ex:  # show anything unexpected instead of dying silently
            self.q.put(("error", f"{type(ex).__name__}: {ex}"))

    def stop_search(self):
        self.stop_event.set()
        self.stop_btn.configure(state="disabled")
        self.phase_var.set("Wird gestoppt … (laufende Websites werden noch beendet)")

    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self.logtext.insert("end", val + "\n")
                    self.logtext.see("end")
                elif kind == "progress":
                    phase, done, total = val
                    self.pbar.configure(maximum=max(total, 1), value=done)
                    self.phase_var.set(f"{phase} … {done}/{total}" if total > 1 else f"{phase} …")
                elif kind == "excel_locked":
                    messagebox.showwarning(APP_NAME, "Die Ergebnisdatei ist gerade geöffnet (z. B. in Excel).\n"
                                           "Bitte innerhalb von 20 Sekunden schließen, dann wird gespeichert.")
                elif kind in ("done", "stopped", "error"):
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    if kind == "done":
                        path, secs = val
                        self.load_csv(Path(path))
                        n_mail = sum(1 for r in self.rows if r.get("email"))
                        n_yes = sum(1 for r in self.rows if r.get("trains") == "yes")
                        self.phase_var.set(f"Fertig in {secs:.0f} s: {len(self.rows)} Einrichtungen, "
                                           f"{n_mail} mit E-Mail, {n_yes} bilden nachweislich aus.")
                        self.nb.select(0)
                    elif kind == "stopped":
                        self.phase_var.set("Gestoppt. (Bereits gelesene Seiten sind zwischengespeichert.)")
                    else:
                        self.phase_var.set("Fehler – siehe Meldung.")
                        messagebox.showerror(APP_NAME, val)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # ------------------------------------------------------------------ results
    def open_csv_dialog(self):
        p = filedialog.askopenfilename(initialdir=self.folder_var.get(), filetypes=[("CSV", "*.csv")])
        if p:
            self.load_csv(Path(p))

    def load_csv(self, path: Path):
        try:
            self.rows, self.delim = read_csv(path)
        except OSError as ex:
            messagebox.showerror(APP_NAME, f"Datei kann nicht gelesen werden:\n{ex}")
            return
        self.csv_path = path
        self.file_var.set(f"Datei: {path}")
        self._save_settings()
        self.refresh_table()

    def visible_rows(self) -> list[tuple[int, dict]]:
        f = self.filter_var.get().strip().lower()
        out = []
        for i, r in enumerate(self.rows):
            if self.only_mail.get() and not r.get("email"):
                continue
            if self.only_trains.get() and r.get("trains") != "yes":
                continue
            if self.only_core.get() and not (r.get("match", "core").startswith("core")):
                continue
            if self.hide_done.get() and r.get("status", "").strip():
                continue
            if f and f not in " ".join(str(v) for v in r.values()).lower():
                continue
            out.append((i, r))
        if self.sort_col:
            out.sort(key=lambda ir: str(ir[1].get(self.sort_col, "")).lower(), reverse=self.sort_rev)
        return out

    def refresh_table(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        vis = self.visible_rows()
        for i, r in vis:
            vals = [TRAINS_DE.get(r.get(k, ""), r.get(k, "")) if k == "trains" else r.get(k, "")
                    for k, _, _ in COLUMNS]
            tags = []
            if r.get("trains") == "yes":
                tags.append("yes")
            if r.get("status", "").strip():
                tags.append("done")
            self.tree.insert("", "end", iid=str(i), values=vals, tags=tags)
        self.count_var.set(f"{len(vis)} von {len(self.rows)} angezeigt")
        if sel and self.tree.exists(sel[0]):
            self.tree.selection_set(sel[0])
            self.tree.see(sel[0])

    def sort_by(self, col):
        self.sort_rev = (not self.sort_rev) if self.sort_col == col else False
        self.sort_col = col
        self.refresh_table()

    def current(self) -> dict | None:
        sel = self.tree.selection()
        return self.rows[int(sel[0])] if sel else None

    def show_detail(self):
        r = self.current()
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if r:
            lines = [
                ("Name", r.get("name")), ("Art", r.get("type")), ("Adresse", r.get("address")),
                ("Telefon", r.get("phone")), ("Website", r.get("website")),
                ("E-Mail", r.get("email")), ("  gefunden auf", r.get("email_source")),
                ("Weitere E-Mails", r.get("other_emails")), ("E-Mail laut OSM", r.get("osm_email")),
                ("Ansprechpartner", r.get("contact")), ("  gefunden auf", r.get("contact_source")),
                ("Bildet aus", TRAINS_DE.get(r.get("trains", ""), r.get("trains"))),
                ("  Beleg", r.get("trains_evidence")), ("  gefunden auf", r.get("trains_source")),
                ("Treffer", r.get("match")), ("Website-Quelle", r.get("website_source")),
                ("Hinweise", r.get("notes")),
            ]
            for k, v in lines:
                if v:
                    self.detail.insert("end", f"{k}: ", ("k",))
                    self.detail.insert("end", f"{v}\n")
            self.detail.tag_configure("k", font=("Segoe UI", 9, "bold"))
            self.status_var.set(r.get("status", ""))
        self.detail.configure(state="disabled")

    def save_status(self):
        r = self.current()
        if not r or not self.csv_path:
            return
        r["status"] = self.status_var.get().strip()
        try:
            write_rows(self.csv_path, self.rows, self.delim)
        except PermissionError:
            messagebox.showwarning(APP_NAME, "Speichern nicht möglich: Die Datei ist geöffnet "
                                             "(z. B. in Excel). Bitte schließen und erneut speichern.")
            return
        self.refresh_table()
        self.phase_var.set(f"Status gespeichert: {r.get('name')} → {r['status'] or '(leer)'}")

    def copy_email(self):
        r = self.current()
        if r and r.get("email"):
            self.clipboard_clear()
            self.clipboard_append(r["email"])
            self.phase_var.set(f"Kopiert: {r['email']}")

    def open_url(self, field):
        r = self.current()
        if r and r.get(field):
            webbrowser.open(r[field])

    def open_map(self):
        r = self.current()
        if r and r.get("lat") and r.get("lon"):
            webbrowser.open(f"https://www.openstreetmap.org/?mlat={r['lat']}&mlon={r['lon']}#map=17/{r['lat']}/{r['lon']}")

    def open_in_excel(self):
        if self.csv_path and self.csv_path.exists():
            open_path(self.csv_path)

    def open_folder(self):
        folder = Path(self.folder_var.get() or default_folder())
        folder.mkdir(parents=True, exist_ok=True)
        open_path(folder)

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_NAME, "Die Suche läuft noch. Trotzdem beenden?"):
                return
            self.stop_event.set()
        self._save_settings()
        self.destroy()


def selftest(report: str) -> int:
    """Used by the build: checks that the packaged exe has everything it needs."""
    lines, ok = [], True
    try:
        import bs4, certifi, requests  # noqa: F401
        lines.append(f"certifi bundle: {certifi.where()} exists={Path(certifi.where()).exists()}")
        r = requests.get("https://nominatim.openstreetmap.org/status", timeout=30,
                         headers={"User-Agent": pf.USER_AGENT})
        lines.append(f"HTTPS: {r.status_code}")
        ok &= r.status_code == 200
        ok &= pf.classify({"amenity": "nursing_home", "name": "Haus Test"})[0] == "Pflegeheim"
        ok &= pf.classify({"amenity": "bank", "name": "Sparkasse Klinikum"}) is None
        lines.append(f"classify: {ok}")
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        lines.append("tkinter: ok")
    except Exception as ex:  # report everything the build should know about
        ok = False
        lines.append(f"FAILED: {type(ex).__name__}: {ex}")
    Path(report).write_text("\n".join(lines + [f"RESULT: {'OK' if ok else 'FAILED'}"]), encoding="utf-8")
    return 0 if ok else 1


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    if sys.platform.startswith("win"):
        try:  # sharp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
