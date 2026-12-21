#!/usr/bin/env python3
"""
jobfinder.py - find employers to apply to (Initiativbewerbung or open ad) in
Germany, for four searches ("profiles", see profiles.py):

  pflege              Ausbildung Pflegefachmann/-frau
  elektro-ausbildung  Ausbildung Elektroniker/in (all specialties)
  elektro-job         job as Elektroniker/in
  gastro              Ausbildung Fachkraft für Restaurants und Veranstaltungsgastronomie

Where: a radius around a city, one Bundesland, or all of Germany.

Pipeline
  1. OpenStreetMap (Overpass API) for matching businesses, plus current ads
     from the Arbeitsagentur job search. Rate limits are respected and every
     answer is cached on disk.
  2. Remove duplicates and merge ads into the businesses they belong to.
  3. Visit each employer's own website (start page, Impressum, Kontakt,
     Karriere, Ausbildung) and record the published e-mail, a contact
     person, evidence that they train / hire for the profession, and hints
     that international applicants are welcome or housing is offered -
     each with the URL it was found on. E-mails are only ever copied from
     the site or the ad, never guessed.
  4. Write a CSV, saved while the search runs. Your status, status date and
     notes are kept on later runs, and a repeated search continues where the
     last one stopped (employers already read are not read again).

Only the standard library plus requests and beautifulsoup4 are needed.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import gzip
import hashlib
import html as htmllib
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import arbeitsagentur as ba
import firmensatz
import firstnames
import fit as fitmod
import places
from profiles import (gastro_berufe, HOUSING_RE, PROFILES, international_flag, STATES, Profile, find_evidence,
                      find_flag)

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

# no "python-requests" in it: many web firewalls block that word on sight
USER_AGENT = "JobFinder/2.1 (research tool for job applications)"

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

def _default_cache_dir() -> Path:
    if getattr(sys, "frozen", False):   # packaged .exe: keep the cache in the user profile
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
        new, old = Path(base) / "JobFinder" / "cache", Path(base) / "PflegeFinder" / "cache"
        if old.is_dir() and not new.exists():   # keep what the old PflegeFinder app already read
            try:
                new.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new)
            except OSError:
                pass
        return new
    return Path(__file__).with_name(".cache")


CACHE_DIR = Path(os.environ.get("JOBFINDER_CACHE", _default_cache_dir()))
API_CACHE_TTL = 7 * 24 * 3600      # Overpass / Nominatim answers
HTTP_CACHE_TTL = 14 * 24 * 3600    # employer web pages

NOMINATIM_MIN_INTERVAL = 1.1       # Nominatim policy: max 1 request/second
NOMINATIM_LOCK = threading.Lock()
NOMINATIM_LAST = [0.0]
SITE_MIN_INTERVAL = 1.5            # politeness delay per website host
MAX_PAGES_PER_SITE = 10
MAX_BYTES = 3_000_000

CSV_FIELDS = [
    "name", "type", "address", "website", "email", "ad_email", "contact", "anrede", "stellenbezeichnung",
    "ausbildungen",
    "evidence", "status",
    "status_date", "my_notes", "score",
    "ad_title", "ad_url", "ad_start", "ad_count", "referenznummer", "ba_referenznummer",
    "prioritaet", "passung", "passt", "spricht_dagegen", "pruefen", "fachrichtung", "anforderungen",
    "alle_stellen", "website_stellen",
    "international", "housing",
    "firma_offiziell", "firma_im_satz", "ansprechpartner", "email_bewerbung", "bildet_aus", "berufe_ausbildung",
    "firmensatz", "firmensatz_kurz", "fakt_original", "quelle_url", "sicherheit",
    "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle", "satz_status",
    "match", "email_source", "contact_source", "evidence_source", "evidence_text",
    "international_source", "housing_source",
    "website_source", "other_emails", "osm_email", "contact_form", "phone", "notes", "osm_ids", "lat", "lon",
]
USER_FIELDS = ("status", "status_date", "my_notes")   # yours: kept on every run
RESULT_VERSION = 16   # bump when website extraction changes, so cached results are re-read

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

# The desktop app sets these to show messages and progress in its window.
LOG_HOOK = None        # callable(str)
PROGRESS_HOOK = None   # callable(phase: str, done: int, total: int)
STATUS_HOOK = None     # callable(service: str, level: "busy"|"ok"|"warn"|"error", text: str)


def log(msg: str) -> None:
    if LOG_HOOK:
        LOG_HOOK(msg)
    else:
        print(msg, file=sys.stderr, flush=True)


def progress(phase: str, done: int, total: int) -> None:
    if PROGRESS_HOOK:
        PROGRESS_HOOK(phase, done, total)


def status(service: str, level: str, text: str) -> None:
    """Tell the app how an online service is doing: place, map, ads, web."""
    if STATUS_HOOK:
        STATUS_HOOK(service, level, text)


class Stopped(Exception):
    """Raised when the user presses Stop in the app."""


class NetGuard:
    """Notices when the internet connection itself is gone (not just one website),
    makes every request wait until it is back, and then lets it try again, so
    nothing is skipped or wrongly remembered as "not reachable"."""
    PROBES = ("https://nominatim.openstreetmap.org/status", "https://rest.arbeitsagentur.de/",
              "https://www.wikidata.org/")

    def __init__(self):
        self.lock = threading.Lock()
        self.outages = 0          # goes up by one for every outage
        self.checked_at = 0.0     # last time a probe showed the internet works
        self.stop: threading.Event | None = None

    def _probe(self) -> bool:
        for url in self.PROBES:
            try:
                requests.head(url, timeout=8, headers={"User-Agent": USER_AGENT})
                return True       # any answer at all: the internet works
            except requests.RequestException:
                continue
        return False

    def after_error(self, gen: int) -> bool:
        """Call when a request failed with a connection error; `gen` is `outages`
        read before the request. True: the internet was gone and is back now,
        so retry the request. False: the internet works, the failure belongs
        to that one site."""
        with self.lock:
            if self.outages != gen:
                return True       # an outage happened meanwhile: retry
            if time.time() - self.checked_at < 5 or self._probe():
                self.checked_at = time.time()
                return False
            self.outages += 1
            t0 = time.time()
            log("WARNING: internet connection lost. Waiting; the search continues by itself when it is back.")
            while True:
                mins = int((time.time() - t0) // 60)
                status("net", "error", "Keine Internetverbindung" + (f" seit {mins} Min." if mins else "") +
                       ". JobFinder wartet und macht automatisch weiter. Nichts wird übersprungen.")
                if self.stop is not None:
                    if self.stop.wait(15):
                        raise Stopped()
                else:
                    time.sleep(15)
                if self._probe():
                    break
            self.checked_at = time.time()
            took = max(1, round((time.time() - t0) / 60))
            log(f"internet connection is back after about {took} min; continuing where it stopped")
            status("net", "ok", f"wieder da (war etwa {took} Min. weg), es geht weiter")
            return True


NET = NetGuard()


def slugify(s: str) -> str:
    for a, b in (("ß", "ss"), ("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def norm_name(s: str) -> str:
    s = s.lower().replace("ß", "ss")
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        s = s.replace(a, b)
    s = re.sub(r"\b(ggmbh|gmbh|ev|e\s*v|mbh|ag|kg|ug|gbr)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


_MULTI_SUFFIX = {"co.uk", "org.uk", "com.au", "co.at", "or.at", "ac.at"}


def registered_domain(host: str) -> str:
    host = (host or "").lower().split(":")[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _MULTI_SUFFIX:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def normalize_website(url: str) -> str:
    url = (url or "").strip().split(";")[0].strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    return url


# --------------------------------------------------------------------------
# disk cache
# --------------------------------------------------------------------------

class DiskCache:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, ns: str, key: str) -> Path:
        h = hashlib.sha256(key.encode()).hexdigest()
        d = self.root / ns / h[:2]
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{h}.json.gz"

    def get(self, ns: str, key: str, ttl: float):
        p = self._path(ns, key)
        if not p.exists() or time.time() - p.stat().st_mtime > ttl:
            return None
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def put(self, ns: str, key: str, value) -> None:
        p = self._path(ns, key)
        tmp = p.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(value, f)
        tmp.replace(p)


# --------------------------------------------------------------------------
# Nominatim + Overpass
# --------------------------------------------------------------------------

class OSMClient:
    def __init__(self, cache: DiskCache, refresh: bool = False):
        self.cache = cache
        self.refresh = refresh
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self._last_nominatim = 0.0

    def geocode(self, city: str) -> dict | None:
        key = f"nominatim|{city.lower().strip()}"
        if not self.refresh:
            hit = self.cache.get("nominatim", key, API_CACHE_TTL * 4)
            if hit is not None:
                return hit or None
        wait = NOMINATIM_MIN_INTERVAL - (time.time() - self._last_nominatim)
        if wait > 0:
            time.sleep(wait)
        r = self.s.get(NOMINATIM_URL, params={
            "q": city, "countrycodes": "de", "format": "jsonv2", "limit": 1,
            "accept-language": "de", "addressdetails": 0, "featureType": "settlement",
        }, timeout=30)
        self._last_nominatim = time.time()
        r.raise_for_status()
        data = r.json()
        res = {}
        if data:
            d = data[0]
            res = {"lat": float(d["lat"]), "lon": float(d["lon"]),
                   "display_name": d.get("display_name", city)}
        self.cache.put("nominatim", key, res)
        return res or None

    def overpass(self, query: str, attempts: int = 3) -> dict:
        key = re.sub(r"\s+", " ", query.strip())
        if not self.refresh:
            hit = self.cache.get("overpass", key, API_CACHE_TTL)
            if hit is not None and not hit.get("elements") and self.cache.get("overpass", key, 3600) is None:
                hit = None   # an empty answer is trusted for one hour only, in case a server was wrong
            if hit is not None:
                log("Overpass: using cached result")
                status("map", "ok", "aus dem Speicher (schon einmal abgefragt)")
                return hit
        last_err = None
        for attempt in range(attempts):
            for ep in OVERPASS_ENDPOINTS:
                try:
                    host = urllib.parse.urlparse(ep).netloc
                    log(f"Overpass: querying {host} ...")
                    status("map", "busy", f"fragt {host} (Versuch {attempt + 1})")
                    gen = NET.outages
                    try:
                        r = self.s.post(ep, data={"data": query}, timeout=240)
                    except requests.RequestException:
                        if not NET.after_error(gen):
                            raise
                        r = self.s.post(ep, data={"data": query}, timeout=240)   # internet back: once more
                except requests.RequestException as e:
                    last_err = f"{ep}: {type(e).__name__}"
                    status("map", "warn", f"{host} nicht erreichbar, nächster Server")
                    continue
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    data = r.json()
                    remark = data.get("remark", "")
                    if "runtime error" in remark.lower():
                        last_err = f"{ep}: {remark[:120]}"
                        continue
                    self.cache.put("overpass", key, data)
                    status("map", "ok", f"{host} hat geantwortet")
                    return data
                if r.status_code in (429, 504):
                    # rate-limited or overloaded: honour Retry-After, try next mirror
                    ra = r.headers.get("Retry-After")
                    pause = min(int(ra), 60) if ra and ra.isdigit() else 10
                    log(f"Overpass: {r.status_code} from {ep}, pausing {pause}s")
                    status("map", "warn", f"{host} ist überlastet, warte {pause} s und frage den nächsten")
                    time.sleep(pause)
                last_err = f"{ep}: HTTP {r.status_code}"
            if attempt + 1 < attempts:
                time.sleep(15 * (attempt + 1))
        status("map", "error", "alle Kartenserver überlastet oder nicht erreichbar")
        raise RuntimeError(f"All Overpass endpoints failed (last: {last_err})")


def place_label(place: dict) -> str:
    if place["mode"] == "germany":
        return "ganz Deutschland"
    if place["mode"] == "state":
        return STATES[place["state"]][0]
    return f"{place['radius']:g} km um {place['city']}"


def place_slug(place: dict) -> str:
    if place["mode"] == "germany":
        return "deutschland"
    if place["mode"] == "state":
        return slugify(STATES[place["state"]][0])
    return f"{slugify(place['city'])}_{place['radius']:g}km"


def build_queries(profile: Profile, place: dict, broad: bool) -> list[tuple[str, str]]:
    """(label, query) pairs. For one Bundesland or all of Germany the search is
    split by Bundesland so each query stays small enough for the public servers."""
    filters = profile.tag_filters + (profile.broad_tag_filters if broad else [])
    name_re = profile.name_re + ("|" + profile.broad_name_re if broad and profile.broad_name_re else "")
    if place["mode"] == "radius":
        areas = [("", f"(around:{int(place['radius'] * 1000)},{place['lat']:.6f},{place['lon']:.6f})")]
    else:
        codes = list(STATES) if place["mode"] == "germany" else [place["state"]]
        areas = [(c, "(area.a)") for c in codes]
    out = []
    for code, sel in areas:
        head = f'[out:json][timeout:300][maxsize:536870912];\n'
        if code:
            head += f'area["ISO3166-2"="{code}"]["admin_level"="4"]->.a;\n'
        body = "\n".join(f"  nwr{sel}{f};" for f in filters)
        label = f"tags {code}".strip()
        out.append((label, f"{head}(\n{body}\n);\nout center tags;\n"))
        if name_re:
            out.append((f"names {code}".strip(),
                        f'{head}(\n  nwr{sel}["name"~"{name_re}",i];\n);\nout center tags;\n'))
    return out


# --------------------------------------------------------------------------
# employers + dedupe
# --------------------------------------------------------------------------

TYPE_RANK: dict = {}   # set per search from the profile (lower = applied to first)


@dataclass
class Employer:
    name: str
    type: str
    lat: float
    lon: float
    tags: dict
    osm_ids: list = field(default_factory=list)
    match: list = field(default_factory=list)
    website: str = ""
    website_source: str = ""
    address: str = ""
    phone: str = ""
    osm_email: str = ""
    contact_form: str = ""
    fact_pages: list = field(default_factory=list)   # page texts for "why this company"
    ad_pages: list = field(default_factory=list)     # the company's own ad texts, also a source for it
    site_alts: list = field(default_factory=list)    # (homepage, why) other websites named in its ads
    satz: dict = field(default_factory=dict)         # firmensatz columns
    ad_email: str = ""          # what the Arbeitsagentur ad names, even if the website names another
    email_dead: bool = False
    email: str = ""
    email_source: str = ""
    other_emails: str = ""
    contact: str = ""
    contact_source: str = ""
    evidence: str = "unknown"
    evidence_source: str = ""
    evidence_text: str = ""
    international: str = ""
    international_source: str = ""
    housing: str = ""
    housing_source: str = ""
    ads: list = field(default_factory=list)      # Arbeitsagentur ads of this employer
    site_ausbildungen: str = ""  # Gastro: Ausbildungen the website names ("Hotelfachmann (m/w/d); …")
    site_jobs: str = ""          # job titles on the company's own website: "title | url ;; ..."
    notes: list = field(default_factory=list)


def address_from_tags(t: dict) -> str:
    street = " ".join(x for x in (t.get("addr:street") or t.get("addr:place", ""),
                                  t.get("addr:housenumber", "")) if x).strip()
    city = " ".join(x for x in (t.get("addr:postcode", ""), t.get("addr:city", "")) if x).strip()
    return ", ".join(x for x in (street, city) if x)


def website_from_tags(t: dict) -> tuple[str, str]:
    for k in ("website", "contact:website", "url", "website:de"):
        if t.get(k):
            return normalize_website(t[k]), f"OSM {k}"
    return "", ""


def elements_to_employers(elements: list, broad: bool, profile: Profile) -> list[Employer]:
    out = []
    for el in elements:
        tags = el.get("tags") or {}
        hit = profile.classify(tags, broad)
        if not hit:
            continue
        typ, reason = hit
        name = tags.get("name") or tags.get("operator") or ""
        if not name:
            continue  # nameless polygons (building parts etc.) cannot be applied to
        if "center" in el:
            lat, lon = el["center"]["lat"], el["center"]["lon"]
        else:
            lat, lon = el.get("lat"), el.get("lon")
        if lat is None:
            continue
        site, site_src = website_from_tags(tags)
        out.append(Employer(
            name=name.strip(), type=typ, lat=lat, lon=lon, tags=tags,
            osm_ids=[f"{el['type']}/{el['id']}"], match=[reason],
            website=site, website_source=site_src, address=address_from_tags(tags),
            phone=tags.get("phone") or tags.get("contact:phone", ""),
            osm_email=(tags.get("email") or tags.get("contact:email", "")).strip(),
        ))
    return out


def _site_key(url: str) -> str:
    if not url:
        return ""
    p = urllib.parse.urlparse(url)
    return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/").lower())


def _lead(a: str, b: str) -> int:
    """Number of identical leading words that are not just generic words."""
    n = 0
    for x, y in zip(a.split(), b.split()):
        if x != y:
            break
        n += 1
    generic = {"haus", "seniorenzentrum", "pflegeheim", "altenheim", "ambulanter", "pflegedienst",
               "klinik", "evangelisches", "st", "sankt", "diakonie", "caritas", "awo", "drk"}
    lead = a.split()[:n]
    return n if not all(w in generic for w in lead) else 0


def dedupe(emps: list[Employer]) -> list[Employer]:
    n = len(emps)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        pi, pj = find(i), find(j)
        if pi != pj:
            parent[pj] = pi

    names = [norm_name(e.name) for e in emps]
    sites = [_site_key(e.website) for e in emps]
    # only compare places in the same or a neighbouring ~1.6 km grid cell
    cell = lambda e: (int(e.lat // 0.015), int(e.lon // 0.022))
    grid: dict[tuple, list[int]] = {}
    for i, e in enumerate(emps):
        grid.setdefault(cell(e), []).append(i)

    def pairs():
        for i, e in enumerate(emps):
            cy, cx = cell(e)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for j in grid.get((cy + dy, cx + dx), ()):
                        if j > i:
                            yield i, j

    for i, j in pairs():
        if True:
            d = haversine_m(emps[i].lat, emps[i].lon, emps[j].lat, emps[j].lon)
            if d > 1500:
                continue
            if names[i] == names[j] and d < 1500:
                union(i, j)
            elif sites[i] and sites[i] == sites[j] and d < 300:
                union(i, j)
            elif d < 80 and difflib.SequenceMatcher(None, names[i], names[j]).ratio() > 0.8:
                union(i, j)
            elif d < 250 and _lead(names[i], names[j]) >= 2:
                union(i, j)
            elif (emps[i].address and emps[i].address == emps[j].address
                  and difflib.SequenceMatcher(None, names[i], names[j]).ratio() > 0.6):
                union(i, j)

    groups: dict[int, list[Employer]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(emps[i])

    merged = []
    for g in groups.values():
        # most complete element first
        g.sort(key=lambda e: (-(bool(e.website) + bool(e.address) + bool(e.phone)),
                              TYPE_RANK.get(e.type, 9), -len(e.tags)))
        base = g[0]
        for other in g[1:]:
            base.osm_ids += other.osm_ids
            base.match += [m for m in other.match if m not in base.match]
            if not base.website and other.website:
                base.website, base.website_source = other.website, other.website_source
            base.osm_email = base.osm_email or other.osm_email
            base.ads += other.ads
            for k, v in other.tags.items():
                base.tags.setdefault(k, v)
            base.address = base.address or other.address
            base.phone = base.phone or other.phone
            if TYPE_RANK.get(other.type, 9) < TYPE_RANK.get(base.type, 9):
                base.type = other.type
        if len(g) > 1:
            base.notes.append(f"merged {len(g)} OSM objects")
        merged.append(base)
    return merged


# --------------------------------------------------------------------------
# polite website fetching
# --------------------------------------------------------------------------

class Fetcher:
    def __init__(self, cache: DiskCache, refresh: bool = False):
        self.cache = cache
        self.refresh = refresh
        self.local = threading.local()
        self.host_locks: dict[str, threading.Lock] = {}
        self.host_last: dict[str, float] = {}
        self.robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.meta_lock = threading.Lock()

    def _session(self) -> requests.Session:
        s = getattr(self.local, "s", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"User-Agent": USER_AGENT,
                              "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                              "Accept-Language": "de-DE,de;q=0.9"})
            self.local.s = s
        return s

    def _host_lock(self, host: str) -> threading.Lock:
        with self.meta_lock:
            return self.host_locks.setdefault(host, threading.Lock())

    def _raw_get(self, url: str) -> dict:
        host = urllib.parse.urlparse(url).netloc.lower()
        with self._host_lock(host):
            wait = SITE_MIN_INTERVAL - (time.time() - self.host_last.get(host, 0))
            if wait > 0:
                time.sleep(wait)
            for _ in range(20):
                gen = NET.outages
                try:
                    r = self._session().get(url, timeout=20, stream=True, allow_redirects=True)
                    break
                except requests.RequestException as e:
                    if NET.after_error(gen):
                        continue          # the internet was gone: same request again
                    self.host_last[host] = time.time()
                    return {"url": url, "final_url": url, "status": 0, "ctype": "",
                            "text": "", "error": type(e).__name__}
            else:
                return {"url": url, "final_url": url, "status": 0, "ctype": "", "text": "", "error": "offline"}
            try:
                ctype = r.headers.get("content-type", "")
                body = b""
                if r.status_code == 200 and ("html" in ctype or "text/plain" in ctype or "xml" in ctype or not ctype):
                    for chunk in r.iter_content(65536):
                        body += chunk
                        if len(body) > MAX_BYTES:
                            break
                r.close()
                enc = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else None
                try:
                    text = body.decode(enc or "utf-8", errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                if r.status_code == 429:
                    ra = r.headers.get("Retry-After", "")
                    self.host_last[host] = time.time() + (min(int(ra), 120) if ra.isdigit() else 30)
                else:
                    self.host_last[host] = time.time()
                return {"url": url, "final_url": r.url, "status": r.status_code,
                        "ctype": ctype, "text": text}
            except requests.RequestException as e:
                # broke off mid-page: if the internet is gone this waits for it; the
                # outage is then noticed by crawl_cached and nothing is remembered
                NET.after_error(gen)
                self.host_last[host] = time.time()
                return {"url": url, "final_url": url, "status": 0, "ctype": "",
                        "text": "", "error": type(e).__name__}

    stop: threading.Event | None = None   # set by run_search: Stopp in the app

    def get(self, url: str) -> dict:
        if self.stop is not None and self.stop.is_set():
            raise Stopped()
        if not self.refresh:
            hit = self.cache.get("http2", url, HTTP_CACHE_TTL)
            if hit is not None:
                return hit
        res = self._raw_get(url)
        # only real answers are remembered; a refusal (403, 429, 503 ...) is tried again next time
        if res["status"] in (200, 404, 410) or 300 <= res["status"] < 400:
            self.cache.put("http2", url, res)
        return res

    def allowed(self, url: str) -> bool:
        p = urllib.parse.urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        with self.meta_lock:
            known = base in self.robots
        if not known:
            res = self.get(base + "/robots.txt")
            rp = urllib.robotparser.RobotFileParser()
            # RFC 9309: a robots.txt that answers 4xx means "no rules"; only real rules are obeyed
            if res["status"] == 200 and "<html" not in res["text"][:500].lower():
                rp.parse(res["text"].splitlines())
            else:
                rp.allow_all = True
            with self.meta_lock:
                self.robots[base] = rp
        rp = self.robots[base]
        return rp.can_fetch(USER_AGENT, url) and rp.can_fetch("*", url)


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------

EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")
BAD_EMAIL_END = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
BAD_EMAIL_DOM = ("example.", "sentry", "wixpress", "domain.", "email.de", "beispiel", "muster", "ihre-firma",
                 "yourdomain", "test.", "mysite", "w3.org", "schema.org", "jimdo.com", "wix.com", "godaddy")

LINK_KEYWORDS = [
    (r"ausbildung|azubi|pflegeschule|generalistik|pflegefach|lehrstelle|nachwuchs|schüler", 10),
    (r"karriere|jobs?\b|stellen|bewerb|arbeiten-bei|mitarbeit|personal|team-werden|wir-suchen", 8),
    (r"impressum|imprint", 7),
    (r"kontakt|contact|ansprechpartner|team|ueber-uns|über uns|wir-ueber-uns", 5),
]
# pages that say what the company does (only read when sentences are written)
FACT_LINKS = (r"ueber-uns|uber-uns|über uns|wir-ueber|wir über|unternehmen|firma|geschichte|historie|tradition|"
              r"philosophie|leitbild|leistung|produkt|branche|referenz|projekt|unser-haus|pflegekonzept|"
              r"wohnbereich|wohngruppe|konzept|azubi|portrait|profil", 6)
FACT_KINDS = [("über uns", r"ueber-uns|uber-uns|über uns|wir-ueber|unternehmen|firma|geschichte|historie|tradition|"
                           r"philosophie|leitbild|portrait|profil"),
              ("leistungen", r"leistung|produkt|branche|service|angebot|portfolio|loesung|lösung"),
              ("referenzen", r"referenz|projekt|aktuell|news|neuigkeit|blog"),
              ("einrichtung", r"unser-haus|pflegekonzept|wohnbereich|wohngruppe|konzept|einrichtung")]
COLLECT_FACTS = False      # set by run_search when sentences are written
FALLBACK_PATHS = ["/impressum", "/kontakt", "/karriere", "/ausbildung", "/jobs", "/team", "/ueber-uns"]
# second round, only when no good e-mail was found yet: the Impressum must name one by law (§ 5 DDG)
HUNT_PATHS = ["/impressum/", "/impressum.html", "/impressum.php", "/de/impressum", "/imprint", "/kontakt/",
              "/kontakt.html", "/kontakt.php", "/de/kontakt", "/contact", "/datenschutz", "/datenschutzerklaerung"]
HUNT_RE = re.compile(r"impressum|imprint|kontakt|contact|datenschutz|privacy|anfahrt|ansprechpartner|karriere|"
                     r"jobs?\b|stellen|ausbildung|team|ueber-uns|about", re.I)
BLOCK_CODES = (401, 403, 405, 406, 429, 451, 503)
MAX_HUNT_PAGES = 6
LINK_BOOST = r"pflege"   # set per section in run_search: links with this word are read first

ROLE_WORDS = [
    ("Praxisanleitung", r"praxisanleit\w*"),
    ("Ausbildungsleitung", r"ausbildungs(?:leitung|leiter\w*|koordinat\w*|beauftragt\w*)"),
    ("Pflegedienstleitung", r"pflegedienstleit\w*|\bpdl\b"),
    ("Personalabteilung", r"personal(?:abteilung|leitung|leiter\w*|referent\w*|wesen|management)|recruit\w*|human resources"),
    ("Einrichtungsleitung", r"einrichtungsleit\w*|heimleit\w*|hausleit\w*|standortleit\w*"),
    ("Betriebsleitung", r"betriebsleit\w*|niederlassungsleit\w*|elektromeister\w*|technische\w* leit\w*"),
    ("Hotel-/Restaurantleitung", r"hoteldirekt\w*|hotelleit\w*|restaurantleit\w*|f&b|food\s*(?:&|and)\s*beverage|"
                                 r"bankettleit\w*|direktor(?:in)?\b|betreiber\w*"),
    ("Ansprechpartner", r"ansprechpart\w*|ihr\w*\s+kontakt|bewerbungen\s+(?:bitte\s+)?an|"
                        r"(?:fragen|bewerbung)\w*\s+(?:richten\s+sie\s+)?an|wende\w*\s+(?:dich|sie\s+sich)\s+an"),
    ("Pflegedirektion", r"pflegedirekt\w*"),
    ("Geschäftsführung", r"geschäftsführ\w*|vorstand|inhaber\w*"),
]
ROLE_PRIORITY = {r: i for i, (r, _) in enumerate(ROLE_WORDS)}
# who you should write to, best first. For an Ausbildung the person in charge
# of trainees; for a job the person the company names for applications. The
# owner/Geschäftsführung (from the Impressum) is the fallback: in a small
# Betrieb that is the right person anyway.
CONTACT_ORDER = {
    "ausbildung": ["Ausbildungsleitung", "Praxisanleitung", "Ansprechpartner", "Personalabteilung",
                   "Pflegedienstleitung", "Einrichtungsleitung", "Betriebsleitung", "Hotel-/Restaurantleitung",
                   "Pflegedirektion", "Geschäftsführung"],
    "job": ["Ansprechpartner", "Personalabteilung", "Betriebsleitung", "Einrichtungsleitung",
            "Hotel-/Restaurantleitung", "Pflegedienstleitung", "Ausbildungsleitung", "Pflegedirektion",
            "Praxisanleitung", "Geschäftsführung"],
}
APPLY_NEAR_RE = re.compile(r"bewerb|ansprechpart|fragen\s+(?:zur|zum|rund)|kontakt\s+für|wende\w*\s+(?:dich|sie)", re.I)


def contact_score(c: tuple, kind: str, emails, page_bonus: int = 0) -> int:
    """Lower is better: role for this kind of search, then application context,
    page type, and whether the person's surname is in the chosen e-mail."""
    near_apply, name = c[1], c[2]
    order = CONTACT_ORDER[kind]
    role = name.rsplit("(", 1)[-1].rstrip(")")
    sc = (order.index(role) if role in order else len(order)) * 10 + page_bonus * 4
    if near_apply:
        sc -= 15
    surname = re.sub(r"\s*\(.*$", "", name).split()[-1].lower() if name.strip() else ""
    surname = surname.translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    if isinstance(emails, str):
        emails = [emails]
    locals_ = [e.split("@")[0].replace("-", "").replace(".", "") for e in emails if e]
    if len(surname) >= 3 and any(surname in loc for loc in locals_):
        sc -= 25   # t.riechel@… belongs to Tanja Riechel: write to her
    return sc
NAME_TOKEN = r"[A-ZÄÖÜ][a-zäöüßéè]+(?:-[A-ZÄÖÜ][a-zäöüßéè]+)?"
# names never span a line break: only spaces between the parts
PERSON_RE = re.compile(
    rf"\b(Frau|Herr|Herrn)[ ]+((?:(?:Dr|Prof)\.[ ]*(?:med\.[ ]*)?)?(?:{NAME_TOKEN}[ ]+){{0,2}}{NAME_TOKEN})(?![\w-])")
PLAIN_NAME_RE = re.compile(
    rf"^[ ]*[:\-–]?[ \n]*((?:(?:Dr|Prof)\.[ ]*)?{NAME_TOKEN}(?:[ ]+{NAME_TOKEN}){{1,2}})[ ]*(?:\n|$|,|\|)")
NAME_BEFORE_RE = re.compile(
    rf"(?:^|\n)[ ]*((?:(?:Dr|Prof)\.[ ]*)?{NAME_TOKEN}(?:[ ]+{NAME_TOKEN}){{1,2}})[ ]*(?:\n|[ ]*[,|–-][ ]*)[ ]*$")
# words ending like this are nouns/adjectives, not surnames
NOT_NAME_SUFFIX = re.compile(r"(ung|heit|keit|ion|tät|schaft|nis|zeiten|ives|iches|liche|lichen|ische|isches|"
                             r"üre|üren|menü|punkt|broschüren|nachweis|zentrum)$", re.I)
NAME_STOP = {
    "Pflege", "Pflegedienst", "Team", "Ihre", "Ihr", "Bitte", "Telefon", "Tel", "Fax", "Mail",
    "Kontakt", "Leitung", "Ausbildung", "Bewerbung", "Bewerbungen", "Personal", "Und", "Der", "Die",
    "Das", "Den", "Sie", "Wir", "Uns", "Unser", "Unsere", "Gmbh", "Haus", "Senioren", "Zentrum",
    "Klinik", "Klinikum", "Krankenhaus", "Station", "Abteilung", "Verwaltung", "Geschäftsführer",
    "Geschäftsführerin", "Mehr", "Hier", "Jetzt", "Stand", "Straße", "Str", "Postfach", "Sitz",
    "Registergericht", "Amtsgericht", "Vertreten", "Verantwortlich", "Datenschutz", "Impressum",
    "Bei", "Fragen", "Deine", "Dein", "Euer", "Eure", "Ihnen", "Gerne", "Gern", "Öffnet", "Suche",
    "Planung", "Fachbereich", "Bürozeiten", "Stationär", "Stationäre", "Ambulant", "Ambulante",
    "Attraktives", "Gehalt", "Standort", "Info", "Infos", "Telefonisch", "Montag", "Freitag",
    "Herzlich", "Willkommen", "Kontaktformular", "Nachricht", "Anfrage", "Online", "Mitarbeiter",
    "Mitarbeiterin", "Leiter", "Leiterin", "Pflegedienstleitung", "Pflegedienstleiter", "Praxisanleiter",
    "Praxisanleiterin", "Einrichtungsleitung", "Heimleitung", "Personalabteilung", "Ansprechpartner",
    "Ansprechpartnerin", "Hospiz", "Stationäres", "Stellvertretung", "Stellv", "Wohnbereich", "Wohnbereichsleitung",
}


PLACEHOLDER_RE = re.compile(r"^(?:x+|mustermann|musterfrau|muster|beispiel|vorname|nachname|name|test)$", re.I)


def clean_person(person: str) -> str:
    """'Frau Paulina Tschernjavskij Herr' -> 'Frau Paulina Tschernjavskij' (next person's title)."""
    return re.sub(r"(?:\s+(?:Frau|Herr|Herrn|und|sowie))+$", "", person.strip())


def plausible_name(person: str) -> bool:
    words = [w for w in re.split(r"[ .]+", person) if w and w not in ("Dr", "Prof", "med", "Frau", "Herr")]
    if not words or len(words) > 3:
        return False
    if any(w in ("Frau", "Herr", "Herrn") for w in re.split(r"[ .]+", person)[1:]):
        return False   # two people run together
    for w in words:
        if PLACEHOLDER_RE.match(w) or re.fullmatch(r"(\w)\1{2,}", w.lower()):
            return False   # "Frau Xxxx", "Max Mustermann": template text, not a person
        if w in NAME_STOP or any(part in NAME_STOP for part in w.split("-")):
            return False
        if len(w) > 3 and NOT_NAME_SUFFIX.search(w):
            return False
    return True


def page_text(soup: BeautifulSoup) -> str:
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    text = soup.get_text("\n")
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def decode_cfemail(hexstr: str) -> str:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


SPELLED_RE = re.compile(
    r"\b([A-Za-z0-9][\w.+-]{0,40})\s+(?:at|ät|bei)\s+([A-Za-z0-9][\w-]{1,60}(?:\s+(?:dot|punkt)\s+[\w-]{2,30})*)"
    r"\s+(?:dot|punkt)\s+(de|com|net|org|eu|info|biz|berlin|hamburg|koeln|bayern|nrw)\b", re.I)


def deobfuscate(text: str) -> str:
    t = text.replace("＠", "@").replace("\u0040", "@")
    t = re.sub(r"\s*[\(\[\{<]\s*(?:at|ät|@|et)\s*[\)\]\}>]\s*", "@", t, flags=re.I)
    t = re.sub(r"\s*[\(\[\{<]\s*(?:dot|punkt|\.)\s*[\)\]\}>]\s*", ".", t, flags=re.I)
    t = re.sub(r"(\w)\s+@\s+(\w)", r"\1@\2", t)
    t = re.sub(r"(\w)@\s*([\w-]+)\s*\.\s*(de|com|net|org|eu|info)\b", r"\1@\2.\3", t)
    return t


def _spelled(m: re.Match) -> str:
    host = re.sub(r"\s+(?:dot|punkt)\s+", ".", m.group(2), flags=re.I)
    return f"{m.group(1)}@{host}.{m.group(3)}"


def typo3_decrypt(enc: str) -> str:
    """TYPO3 'linkTo_UnCryptMailto': the mailto link is shifted by a few letters."""
    for offset in range(-3, 4):
        out = []
        for ch in enc:
            n = ord(ch)
            for lo, hi in ((0x2B, 0x3A), (0x40, 0x5A), (0x61, 0x7A)):
                if lo <= n <= hi:
                    n = lo + (n - lo + offset) % (hi - lo + 1)
                    break
            out.append(chr(n))
        dec = "".join(out)
        if dec.lower().startswith("mailto:"):
            return dec[7:]
    return ""


def script_emails(html: str) -> list[str]:
    """Addresses that only appear after JavaScript put them together."""
    found = []
    for m in re.finditer(r"linkTo_UnCryptMailto\(\s*(?:%27|&#0?39;|['\"])(.*?)(?:%27|&#0?39;|['\"])", html):
        found += EMAIL_RE.findall(typo3_decrypt(htmllib.unescape(urllib.parse.unquote(m.group(1)))))
    # Joomla e-mail cloaking: addy = 'info' + '&#64;'; addy = addy + 'hotel' + '&#46;' + 'de';
    for block in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I):
        if "addy" in block:
            js = htmllib.unescape(block)
            for var in dict.fromkeys(re.findall(r"\b(addy\d+)\s*=", js)):
                parts = [p for st in re.findall(rf"\b{var}\s*=\s*([^;]*);", js) for p in re.findall(r"'([^']*)'", st)]
                found += EMAIL_RE.findall("".join(parts))
        if "String.fromCharCode" in block:
            for codes in re.findall(r"String\.fromCharCode\(([\d,\s]+)\)", block):
                try:
                    found += EMAIL_RE.findall("".join(chr(int(c)) for c in codes.split(",") if c.strip()))
                except ValueError:
                    pass
    # JSON-LD, data attributes, page-builder JSON (Wix, Jimdo, Webflow ...)
    raw = htmllib.unescape(urllib.parse.unquote(html.replace("\\u0040", "@").replace("\\/", "/")))
    found += EMAIL_RE.findall(raw)
    return found


def extract_emails(html: str, soup: BeautifulSoup, text: str, site_dom: str = "") -> list[str]:
    found = []
    # "info at hotel-krone dot de" (written out so robots cannot read it): only the site's own domain,
    # so that ordinary sentences are never read as an address
    for m in SPELLED_RE.finditer(text):
        e = EMAIL_RE.findall(_spelled(m))
        if (e and site_dom and registered_domain(e[0].split("@")[1]) == site_dom
                and m.group(1).lower() not in ("sind", "ist", "wir", "uns", "sie", "mag", "bin", "und", "oder", "auch")):
            found += e
    for a in soup.find_all("a", href=True):
        h = a["href"].strip()
        if h.lower().startswith("mailto:"):
            addr = urllib.parse.unquote(h[7:].split("?")[0]).strip()
            found += EMAIL_RE.findall(deobfuscate(addr))
    for el in soup.select("[data-cfemail]"):
        found += EMAIL_RE.findall(decode_cfemail(el.get("data-cfemail", "")))
    for el in soup.select("a[href*='/cdn-cgi/l/email-protection#']"):
        found += EMAIL_RE.findall(decode_cfemail(el["href"].split("#", 1)[1]))
    found += EMAIL_RE.findall(deobfuscate(text))
    found += script_emails(html)
    out, seen = [], set()
    for e in found:
        e = e.strip(".").lower()
        if e.startswith(("u003e", "u003c", "x3e")):
            e = e[5:] if e.startswith("u00") else e[3:]
        local, _, dom = e.partition("@")
        if (not dom or e.endswith(BAD_EMAIL_END) or any(b in dom for b in BAD_EMAIL_DOM)
                or re.search(r"\d+x\d*$|@\d|^[0-9a-f]{20,}$", e) or len(local) > 40):
            continue
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


EMAIL_DEPT_RE = r"pdl|pflegedienst|leitung|heimleit|einrichtung|pflege"   # set per section in run_search
EMAIL_SCHOOL_RE = r"^bfs|pflegeschule|schule|akademie|bildungszentrum|bildung"
JUNK_LOCAL_RE = re.compile(
    r"datenschutz|dsb|privacy|webmaster|presse|press|noreply|no-reply|abuse|marketing|rechnung|"
    r"buchhaltung|newsletter|shop|bestellung|order|support|reklamation|fundbuero|fundbüro|fundsache|"
    r"ticket|kasse|reservier|booking|buchung|gutschein|spende|patient|termin|besuch")
FOREIGN_TLD = (".ch", ".at", ".fr", ".it", ".nl", ".pl", ".es", ".uk", ".be", ".lu", ".dk", ".cz", ".se", ".no")
GENERIC_LOCAL = re.compile(r"bewerb|karriere|jobs?|personal|ausbildung|azubi|recruit|^hr$|stellen|info|kontakt|"
                           r"contact|mail|post|office|verwaltung|empfang|zentrale|team|service|hotel|rezeption|"
                           r"reservierung|leitung|pdl|pflege|direktion|gm$|fb$")


FREEMAIL = {"gmail.com", "googlemail.com", "web.de", "gmx.de", "gmx.net", "t-online.de", "yahoo.de", "yahoo.com",
            "hotmail.com", "hotmail.de", "outlook.com", "outlook.de", "live.de", "freenet.de", "arcor.de", "icloud.com"}
# big German cities: an address naming one of these belongs to another branch (unless it is this town)
OTHER_CITY_RE = re.compile(
    r"(?<![a-z])(?:berlin|hamburg|muenchen|munich|koeln|frankfurt|stuttgart|duesseldorf|dortmund|essen|leipzig|bremen|dresden|"
    r"hannover|nuernberg|duisburg|bochum|wuppertal|bielefeld|bonn|muenster|mannheim|karlsruhe|augsburg|wiesbaden|"
    r"moenchengladbach|gelsenkirchen|aachen|braunschweig|kiel|chemnitz|halle|magdeburg|freiburg|krefeld|mainz|"
    r"luebeck|erfurt|oberhausen|rostock|kassel|hagen|potsdam|saarbruecken|hamm|ludwigshafen|oldenburg|osnabrueck|"
    r"leverkusen|heidelberg|darmstadt|solingen|regensburg|herne|paderborn|neuss|ingolstadt|offenbach|fuerth|"
    r"wuerzburg|ulm|heilbronn|pforzheim|wolfsburg|goettingen|bottrop|reutlingen|koblenz|bremerhaven|recklinghausen|"
    r"erlangen|bergischgladbach|remscheid|jena|trier|salzgitter|moers|siegen|hildesheim|cottbus|kaiserslautern)(?![a-z])")


def surname_of(contact: str) -> str:
    name = re.sub(r"\s*\(.*$", "", contact or "").split()
    sur = name[-1].lower() if name else ""
    return sur.translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "é": "e"}))


def looks_personal(local: str) -> bool:
    """m.negm, tanja.riechel, triechel: a person's own address, not a department."""
    return bool(re.fullmatch(r"[a-z]{1,12}[._-][a-z-]{2,20}", local)) and not GENERIC_LOCAL.search(local)


def score_email(email: str, site_dom: str, page_kind: str, near_apply: bool = False, town: str = "",
                contact_surname: str = "") -> int:
    """Higher is better. Application addresses first, then department, then
    general; where it was written (next to "Bewerbung", on the Ausbildung or
    Karriere page); own domain; own town rather than another branch; and the
    contact person's own address rather than someone else's."""
    local, dom = email.split("@", 1)
    plain = local.replace("-", "").replace(".", "").replace("_", "")
    s = 0
    if re.search(r"bewerb|karriere|jobs?$|^job|jobservice|personal|ausbildung|azubi|recruit|^hr$|stellen", local):
        s += 50
    elif EMAIL_SCHOOL_RE and re.search(EMAIL_SCHOOL_RE, local):
        s += 45   # bfs-pflege@, pflegeschule@: the school takes the Ausbildung applications
    elif EMAIL_DEPT_RE and re.search(EMAIL_DEPT_RE, local):
        s += 30
    elif re.search(r"^(info|kontakt|contact|mail|post|office|verwaltung|empfang|zentrale)", local):
        s += 15
    if JUNK_LOCAL_RE.search(local) or local.count("-") >= 3:
        s -= 60   # a campaign address like bahn-azubis-gegen-hass-und-gewalt@ is not for applications
    if re.search(r"praktikum|praktika|werkstudent|schuelerpraktik|ehrenamt|fsj|bfd|freiwillig", local):
        s -= 30   # internships / volunteering, not Ausbildung or a job
    if dom.lower() in FREEMAIL:
        s -= 20   # a private mailbox; the company's own address is safer
    other = OTHER_CITY_RE.search(local.lower() + " " + dom.lower())
    if other and other.group(0) != town:
        s -= 40   # jobs@vapiano-duesseldorf.de for the restaurant in Göttingen
    if registered_domain(dom) == site_dom:
        s += 25
    if dom.endswith(FOREIGN_TLD) and not site_dom.endswith(dom.rsplit(".", 1)[-1]):
        s -= 35   # e.g. basel.plaza@losteria.ch for a restaurant in Göttingen
    if near_apply:
        s += 20   # written right next to "Bewerbungen an", "Ihre Ansprechpartnerin" ...
    if town and len(town) >= 4 and (town in plain or town in dom.replace("-", "")):
        s += 20   # goettingen@..., the branch in this town
    if contact_surname and len(contact_surname) >= 3 and contact_surname in plain and dom.lower() not in FREEMAIL:
        s += 30   # the contact person's own address at the company
    elif looks_personal(local):
        s -= 15   # someone else's personal address
    s += {"ausbildung": 8, "karriere": 6, "kontakt": 3, "impressum": 2, "offtopic": -10}.get(page_kind, 0)
    return s


# pages about courses, internships, volunteering or press: their "Bewerbung" is not yours
OFFTOPIC_PAGE_RE = re.compile(r"fortbildung|weiterbildung|fachweiterbildung|praktik|ehrenamt|freiwillig|fsj|bfd|"
                              r"presse|news|aktuelles|veranstaltung|kurs|seminar|studium|patienten|besucher")


def email_near_apply(email: str, text: str) -> bool:
    i = text.lower().find(email.lower())
    return i >= 0 and bool(APPLY_NEAR_RE.search(text[max(0, i - 220):i + len(email) + 60]))


def town_slug(emp) -> str:
    town = emp.tags.get("addr:city") or (re.search(r"\d{5}\s+([^,]+)$", emp.address or "") or [None, ""])[1]
    words = [slugify(w).replace("_", "") for w in re.split(r"[\s./()-]+", town or "")]
    words = [w for w in words if len(w) >= 4 and w not in ("stadt", "kreis", "landkreis", "bad")]
    return max(words, key=len) if words else ""


def page_kind(url: str, link_text: str = "") -> str:
    s = (url + " " + link_text).lower()
    for kind, pat in (("ausbildung", r"ausbildung|azubi|pflegeschule|generalistik"),
                      ("karriere", r"karriere|jobs?|stellen|bewerb|personal"),
                      ("impressum", r"impressum|imprint"),
                      ("kontakt", r"kontakt|contact|ansprech")):
        if re.search(pat, s):
            return kind
    return "start"


# the feminine form of a role word states that the person is a woman (the masculine form is used for everyone)
FEMININE_ROLE_RE = re.compile(r"(?:erin|entin|orin|eurin|ärztin|beauftragte)$", re.I)


def starts_with_first_name(person: str) -> bool:
    """A contact named without Herr/Frau counts only if it starts with a real first name."""
    words = [w for w in re.split(r"[ ]+", person) if w and not re.fullmatch(r"(?:Dr|Prof|med)\.?", w)]
    return len(words) >= 2 and firstnames.is_first_name(words[0])


def valid_contact(contact: str) -> bool:
    """A contact saved by an earlier version: kept only if it passes today's name rules."""
    name = (contact or "").split(" (")[0].strip()
    return bool(re.match(r"(?:Frau|Herrn?)\s", name)) or starts_with_first_name(name)


def find_contacts(text: str) -> list[tuple[int, bool, str]]:
    """Return (role priority, near application words, 'Name (Rolle)') candidates."""
    results = []
    for role, pat in ROLE_WORDS:
        for m in re.finditer(pat, text, re.I):
            after = text[m.end():m.end() + 160]
            before = text[max(0, m.start() - 100):m.start()]
            person, titled = None, True
            pm = PERSON_RE.search(after)
            if pm and pm.start() < 120:
                person = f"{pm.group(1).replace('Herrn', 'Herr')} {pm.group(2)}"
            else:
                nm = PLAIN_NAME_RE.match(after)
                if nm:
                    person, titled = nm.group(1), False
                else:
                    pb = list(PERSON_RE.finditer(before))
                    if pb and len(before) - pb[-1].end() < 40:
                        person = f"{pb[-1].group(1).replace('Herrn', 'Herr')} {pb[-1].group(2)}"
                    else:
                        # team pages: "Max Müller" on one line, "Ausbildungsleiter" below it,
                        # or "Max Müller, Inhaber" / "Max Müller | Küchenchef"
                        nb = NAME_BEFORE_RE.search(before)
                        if nb:
                            person, titled = nb.group(1), False
            person = clean_person(person) if person else person
            if person and not titled and not starts_with_first_name(person):
                person = None     # "Alle Beiträge", "Hohe Stückzahlen": page text, not a person
            if person and not titled and FEMININE_ROLE_RE.search(m.group(0)):
                person = "Frau " + person     # "Ansprechpartnerin", "Personalreferentin": the page says so
            if person and plausible_name(person):
                near = bool(APPLY_NEAR_RE.search(text[max(0, m.start() - 250):m.end() + 250]))
                results.append((ROLE_PRIORITY[role], near, f"{person} ({role})"))
    return results


def collect_links(soup: BeautifulSoup, base_url: str, site_dom: str) -> list[tuple[int, str, str]]:
    out = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = urllib.parse.urljoin(base_url, href).split("#")[0]
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or registered_domain(p.netloc) != site_dom:
            continue
        if re.search(r"\.(pdf|jpe?g|png|gif|zip|docx?|xlsx?|mp4|ics)$", p.path, re.I):
            continue
        txt = a.get_text(" ", strip=True)[:80]
        hay = (p.path + " " + txt).lower()
        score = 0
        for pat, w in LINK_KEYWORDS + ([FACT_LINKS] if COLLECT_FACTS else []):
            if re.search(pat, hay):
                score = max(score, w)
        if LINK_BOOST and re.search(LINK_BOOST, hay) and score:
            score += 2
        if score and (url not in out or out[url][0] < score):
            out[url] = (score, url, txt)
    return sorted(out.values(), key=lambda x: -x[0])


def sitemap_urls(fetcher: Fetcher, root: str, site_dom: str, limit: int = 400) -> list[str]:
    """Page addresses from the site's sitemap (named in robots.txt or at the usual place)."""
    rp = fetcher.robots.get(root)
    maps = list((rp.site_maps() if rp else None) or []) + [root + "/sitemap.xml", root + "/wp-sitemap.xml",
                                                          root + "/sitemap_index.xml"]
    urls: list[str] = []
    fetched = 0
    seen = set()
    while maps and fetched < 4 and len(urls) < limit:
        m = maps.pop(0)
        if m in seen or registered_domain(urllib.parse.urlparse(m).netloc) != site_dom:
            continue
        seen.add(m)
        if not fetcher.allowed(m):
            continue
        res = fetcher.get(m)
        fetched += 1
        if res["status"] != 200 or "<loc" not in res["text"][:20000]:
            continue
        locs = [htmllib.unescape(x.strip()) for x in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", res["text"])]
        subs = [x for x in locs if re.search(r"\.xml(\.gz)?$", x)]
        # in a sitemap index the page lists come first, posts and products last
        subs.sort(key=lambda x: (not re.search(r"page|seite", x, re.I), bool(re.search(r"post|product|news", x, re.I))))
        maps = subs[:3] + maps if subs else maps
        urls += [x for x in locs if x not in subs and registered_domain(urllib.parse.urlparse(x).netloc) == site_dom]
        if not subs and urls:
            break
    return urls[:limit]


JOBBOARD_DOMAINS = {"arbeitsagentur.de", "stepstone.de", "indeed.com", "indeed.de", "join.com", "personio.de",
                    "softgarden.io", "softgarden.de", "jobs.de", "kimeta.de", "meinestadt.de", "azubiyo.de",
                    "ausbildung.de", "aubi-plus.de", "jobware.de", "monster.de", "xing.com", "linkedin.com",
                    "workwise.io", "heyjobs.co", "talents.studysmarter.de", "recruitee.com", "smartrecruiters.com",
                    # boards and applicant systems the Arbeitsagentur ads link to
                    "compleet.com", "bewerbung.jobs", "europersonal.com", "jobboerse-direkt.de", "stellenanzeigen.de",
                    "regio-jobanzeiger.de", "berliner-jobanzeiger.de", "shjft.de", "myworkdayjobs.com",
                    "workday.com", "successfactors.com", "successfactors.eu", "dvinci.de", "dvinci-easy.com",
                    "rexx-systems.com", "onlyfy.jobs", "jobs.personio.de", "jobs.personio.com", "jobvite.com",
                    "greenhouse.io", "lever.co", "concludis.de", "connectoor.com", "talention.de", "kununu.com",
                    "jobninja.com", "jobrapido.com", "stellenonline.de", "yourfirm.de", "jobanzeiger.de",
                    "hokify.de", "jobmensa.de", "absolventa.de", "zvoove.com", "zvoove.cloud", "wa.me",
                    "safelinks.protection.outlook.com", "outlook.com", "niiid.io", "bit.ly", "youtube.com",
                    "tiktok.com", "kenjo.io", "umantis.com", "haufe.com", "piloga.de", "jobteaser.com",
                    "ausbildung.net", "bewerbung.net", "nilohealth.com", "jobrad.org", "corporate-benefits.de",
                    "urban-sports-club.com", "egym.com", "hansefit.de", "wellpass.de", "deutschlandticket.de"}

# national/umbrella homepages that OSM mappers sometimes put on a local branch:
# they are not the employer's own website, so contact data there would be wrong
UMBRELLA_DOMAINS = {"diakonie.de", "caritas.de", "drk.de", "awo.org", "paritaet.org",
                    "der-paritaetische.de", "johanniter.de", "malteser.de", "asb.de",
                    "volkssolidaritaet.de", "facebook.com", "instagram.com", "google.com"}


# --------------------------------------------------------------------------
# finding a website for employers that have none in OSM
# --------------------------------------------------------------------------

DOMAIN_STOP = {"und", "der", "die", "das", "des", "dem", "den", "fuer", "mit", "am", "an", "im", "in",
               "zum", "zur", "von", "vom", "bei", "auf", "st", "e", "v"}
DOMAIN_GENERIC = {
    "ambulanter", "ambulante", "ambulantes", "ambulant", "pflegedienst", "pflege", "pflegeteam",
    "krankenpflege", "hauskrankenpflege", "intensivpflege", "seniorenpflege", "altenpflege",
    "sozialstation", "diakoniestation", "pflegestation", "haus", "seniorenzentrum", "seniorenheim",
    "seniorenresidenz", "seniorenstift", "seniorenhaus", "seniorenwohnpark", "altenheim", "altenzentrum",
    "pflegeheim", "pflegezentrum", "pflegeeinrichtung", "team", "service", "pflegeservice", "residenz",
    "mobile", "mobiler", "haeusliche", "haeuslicher", "alten", "senioren", "tagespflege", "wohnpark",
    "wohnstift", "stift", "zentrum", "klinik", "klinikum", "krankenhaus", "fachklinik", "hospiz",
    "dienst", "dienste", "betreuung", "gemeindepflegedienst", "ggmbh", "gmbh", "mbh", "ev", "ug",
}


DOMAIN_GENERIC_EXTRA: set = set()   # set per search from the profile
DOMAIN_PREFIXES: list = ["pflegedienst", "pflege"]


def domain_candidates(name: str, city: str) -> list[str]:
    words = [w for w in norm_name(name).split() if w not in DOMAIN_STOP]
    generic_all = DOMAIN_GENERIC | DOMAIN_GENERIC_EXTRA
    distinct = [w for w in words if w not in generic_all and len(w) >= 3 and not w.isdigit()]
    if not distinct:
        return []          # e.g. just "Diakoniestation": any hit would be someone else's site
    generic = [w for w in words if w in generic_all]
    d = distinct[:3]
    cands = ["-".join(words[:5]), "".join(words[:5]), "-".join(d), "".join(d)]
    for g in (generic[:1] or []) + DOMAIN_PREFIXES:
        cands += [f"{g}-{'-'.join(d)}", f"{g}{''.join(d)}", f"{'-'.join(d)}-{g}"]
    c = norm_name(city).replace(" ", "-")
    if c:
        cands.append(f"{'-'.join(words[:4])}-{c}")
    out = []
    for x in cands:
        x = x.strip("-")
        if 3 <= len(x) <= 63 and x not in out:
            out.append(x)
    return [x + ".de" for x in out[:10]]


def _norm_text(t: str) -> str:
    t = t.lower().replace("ß", "ss").replace("strasse", "str").replace("str.", "str")
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        t = t.replace(a, b)
    return re.sub(r"[\s\-]+", " ", t)


class WebsiteFinder:
    def __init__(self, cache: DiskCache, fetcher: Fetcher, refresh: bool = False):
        self.cache, self.fetcher, self.refresh = cache, fetcher, refresh
        self.dns = MailCheck(cache)     # guessed domains: check they exist before asking them
        self.s = requests.Session()
        self.s.headers["User-Agent"] = USER_AGENT
        self.wd_lock = threading.Lock()
        self.wd_last = 0.0

    def wikidata_site(self, qid: str) -> str:
        qid = qid.strip().split(";")[0]
        if not re.fullmatch(r"Q\d+", qid):
            return ""
        if not self.refresh:
            hit = self.cache.get("wikidata", qid, API_CACHE_TTL * 4)
            if hit is not None:
                return hit.get("site", "")
        with self.wd_lock:
            wait = 1.0 - (time.time() - self.wd_last)
            if wait > 0:
                time.sleep(wait)
            try:
                gen = NET.outages
                params = {"action": "wbgetentities", "ids": qid, "props": "claims", "format": "json"}
                try:
                    r = self.s.get("https://www.wikidata.org/w/api.php", timeout=30, params=params)
                except requests.RequestException:
                    if not NET.after_error(gen):
                        raise
                    r = self.s.get("https://www.wikidata.org/w/api.php", timeout=30, params=params)
                claims = r.json()["entities"][qid].get("claims", {})
                vals = [c["mainsnak"]["datavalue"]["value"] for c in claims.get("P856", [])
                        if c["mainsnak"].get("datavalue")]
                site = vals[0] if vals else ""
            except (requests.RequestException, ValueError, KeyError):
                return ""
            finally:
                self.wd_last = time.time()
        self.cache.put("wikidata", qid, {"site": site})
        return site

    reverse_budget = 400   # Nominatim asks for at most one request per second: keep it reasonable

    def reverse_address(self, emp: Employer) -> None:
        """Postcode and street from the map position, for entries mapped without an address."""
        key = f"rev|{emp.lat:.5f}|{emp.lon:.5f}"
        hit = None if self.refresh else self.cache.get("nominatim", key, API_CACHE_TTL * 8)
        if hit is None:
            with NOMINATIM_LOCK:
                if WebsiteFinder.reverse_budget <= 0:
                    return
                WebsiteFinder.reverse_budget -= 1
                wait = NOMINATIM_MIN_INTERVAL - (time.time() - NOMINATIM_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                gen = NET.outages
                try:
                    try:
                        r = self.s.get("https://nominatim.openstreetmap.org/reverse", timeout=30, params={
                            "lat": emp.lat, "lon": emp.lon, "format": "jsonv2", "zoom": 18,
                            "addressdetails": 1, "accept-language": "de"})
                    except requests.RequestException:
                        if not NET.after_error(gen):
                            raise
                        r = self.s.get("https://nominatim.openstreetmap.org/reverse", timeout=30, params={
                            "lat": emp.lat, "lon": emp.lon, "format": "jsonv2", "zoom": 18,
                            "addressdetails": 1, "accept-language": "de"})
                    a = r.json().get("address", {}) if r.status_code == 200 else None
                except (requests.RequestException, ValueError):
                    a = None
                finally:
                    NOMINATIM_LAST[0] = time.time()
            if a is None:
                return
            hit = {"postcode": a.get("postcode", ""), "street": a.get("road", ""),
                   "housenumber": a.get("house_number", ""),
                   "city": a.get("city") or a.get("town") or a.get("village") or a.get("municipality", "")}
            self.cache.put("nominatim", key, hit)
        t = emp.tags
        if hit.get("postcode") and re.fullmatch(r"\d{5}", hit["postcode"]):
            t["addr:postcode"] = hit["postcode"]
            if hit.get("street") and not t.get("addr:street"):
                t["addr:street"] = hit["street"]
            if hit.get("city") and not t.get("addr:city"):
                t["addr:city"] = hit["city"]
            if not emp.address:
                street = f"{hit.get('street', '')} {hit.get('housenumber', '')}".strip()
                emp.address = ", ".join(x for x in (street, f"{hit['postcode']} {hit.get('city', '')}".strip()) if x)
                emp.notes.append("address taken from the map position (approximate)")

    def verify(self, emp: Employer, url: str) -> str:
        """Return why the site belongs to this employer, or '' if it cannot be shown.
        The employer's postcode plus street (or plus its distinctive name) must be on
        the start page or the Impressum/Kontakt page."""
        pc = emp.tags.get("addr:postcode", "").strip()
        street = _norm_text(emp.tags.get("addr:street", "")).strip()
        distinct = [w for w in norm_name(emp.name).split() if w not in DOMAIN_GENERIC | DOMAIN_GENERIC_EXTRA
                    and w not in DOMAIN_STOP and len(w) >= 3]
        phone = re.sub(r"\D", "", emp.phone.split(";")[0])[-8:]
        if not (pc and (street or distinct)) and len(phone) < 7:
            return ""
        if not self.fetcher.allowed(url):
            return ""
        res = self.fetcher.get(url)
        if res["status"] != 200 or not res["text"]:
            return ""
        texts = [res["text"]]
        soup = BeautifulSoup(res["text"], "html.parser")
        dom = registered_domain(urllib.parse.urlparse(res["final_url"]).netloc)
        for _, link, _ in collect_links(soup, res["final_url"], dom)[:20]:
            if re.search(r"impressum|imprint|kontakt", link, re.I) and self.fetcher.allowed(link):
                r2 = self.fetcher.get(link)
                if r2["status"] == 200:
                    texts.append(r2["text"])
                break
        txt = _norm_text(" ".join(page_text(BeautifulSoup(t, "html.parser")) for t in texts))
        if len(phone) >= 7 and phone in re.sub(r"\D", "", txt):
            return "phone number from OSM found on site"
        if not pc or pc not in txt:
            return ""
        if street and street in txt:
            return "postcode + street found on site"
        if distinct and all(w in txt for w in distinct):
            return "postcode + name found on site"
        return ""

    def find(self, emp: Employer) -> None:
        t = emp.tags
        # 1. the operator's (Träger's) site, as mapped in OSM
        for k in ("operator:website", "brand:website"):
            if t.get(k):
                emp.website, emp.website_source = normalize_website(t[k]), f"OSM {k} (Träger)"
                return
        # 2. Wikidata item linked from OSM
        for k in ("wikidata", "operator:wikidata", "brand:wikidata"):
            if t.get(k):
                site = self.wikidata_site(t[k])
                if site:
                    emp.website, emp.website_source = normalize_website(site), f"Wikidata {t[k]} ({k})"
                    return
        # 3. the domain of its own e-mail address (from the map entry or its job ad)
        for mail in (emp.osm_email.split(";")[0], emp.email):
            dom = registered_domain(mail.strip().split("@")[-1]) if "@" in mail else ""
            if dom and dom not in FREEMAIL and dom not in UMBRELLA_DOMAINS and dom not in JOBBOARD_DOMAINS:
                emp.website, emp.website_source = f"https://{dom}/", f"domain of its e-mail address {mail.strip()}"
                return
        # 4. domain check: try obvious .de domains, accept only if the site shows
        #    this employer's postcode and street. Nothing is accepted on the name alone.
        if not t.get("addr:postcode") and emp.lat:
            self.reverse_address(emp)
        if not t.get("addr:postcode") and not emp.phone:
            emp.notes.append("no website found (no postcode/phone in OSM to verify a domain)")
            return
        for dom in domain_candidates(emp.name, t.get("addr:city", "")):
            key = f"{dom}|{emp.osm_ids[0]}"
            hit = None if self.refresh else self.cache.get("sitecheck3", key, HTTP_CACHE_TTL * 2)
            if hit is None and self.dns.exists(dom) is False:
                continue          # the guessed domain does not exist
            if hit is None:
                gen = NET.outages
                why = ""
                for url in (f"https://{dom}/", f"https://www.{dom}/"):
                    why = self.verify(emp, url)
                    if why:
                        break
                hit = {"url": url if why else "", "why": why}
                if why or NET.outages == gen:      # a "no" from an outage is not remembered
                    self.cache.put("sitecheck3", key, hit)
            if hit["why"]:
                emp.website, emp.website_source = hit["url"], f"domain check: {hit['why']}"
                return
        emp.notes.append("no website found (OSM, Wikidata, domain check)")


# --------------------------------------------------------------------------
# does the e-mail's domain take mail at all? (DNS check; nothing is sent)
# --------------------------------------------------------------------------

DOH_URLS = ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve")


class MailCheck:
    def __init__(self, cache: DiskCache):
        self.cache = cache
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/dns-json"})
        self.lock = threading.Lock()
        self.mem: dict[str, bool | None] = {}

    def _query(self, name: str, rtype: str) -> list | None:
        for url in DOH_URLS:
            gen = NET.outages
            try:
                try:
                    r = self.s.get(url, params={"name": name, "type": rtype}, timeout=15)
                except requests.RequestException:
                    if not NET.after_error(gen):
                        raise
                    r = self.s.get(url, params={"name": name, "type": rtype}, timeout=15)
                d = r.json()
            except (requests.RequestException, ValueError):
                continue
            if d.get("Status") == 3:        # NXDOMAIN: the domain does not exist
                return []
            if d.get("Status") == 0:
                return [a for a in d.get("Answer", []) if a.get("type") in (15, 1, 5)]
        return None                          # could not ask: no judgement

    def exists(self, domain: str) -> bool | None:
        """Does the domain (or www.domain) have an address at all? None = could not ask.
        Guessed domains that do not exist are skipped this way in milliseconds instead
        of waiting for a connection error on each of them."""
        domain = domain.lower().strip(".")
        hit = self.cache.get("dns-a", domain, 30 * 24 * 3600)
        if hit is not None:
            return hit["ok"]
        a = self._query(domain, "A")
        if a is None:
            return None
        ok = bool(a)
        if not ok:
            w = self._query("www." + domain, "A")
            if w is None:
                return None
            ok = bool(w)
        self.cache.put("dns-a", domain, {"ok": ok})
        return ok

    def accepts_mail(self, domain: str) -> bool | None:
        domain = domain.lower().strip(".")
        if domain in FREEMAIL:
            return True
        with self.lock:
            if domain in self.mem:
                return self.mem[domain]
        hit = self.cache.get("mx", domain, 30 * 24 * 3600)
        if hit is not None:
            ok = hit["ok"]
        else:
            mx = self._query(domain, "MX")
            if mx is None:
                return None
            ok = bool(mx)
            if not ok:   # no MX: mail is delivered to the A record, if there is one
                a = self._query(domain, "A")
                if a is None:
                    return None
                ok = bool(a)
            self.cache.put("mx", domain, {"ok": ok})
        with self.lock:
            self.mem[domain] = ok
        return ok

    def check(self, emp: Employer) -> None:
        if not emp.email:
            return
        dom = emp.email.split("@")[-1]
        if self.accepts_mail(dom) is not False:
            return
        bad = emp.email
        for alt in emp.other_emails.split():
            if self.accepts_mail(alt.split("@")[-1]):
                emp.email = alt
                emp.other_emails = " ".join(e for e in emp.other_emails.split() if e != alt)
                emp.notes.append(f"{bad} cannot receive mail (its domain has no mail server): using {alt}")
                return
        emp.notes.append(f"{bad}: the domain {dom} has no mail server, the e-mail would come back. "
                         f"Call instead or use the contact form")
        emp.email_dead = True


def from_ad(source: str) -> bool:
    """True if a value was taken from an Arbeitsagentur ad (the website wins over it)."""
    return source.startswith("https://www.arbeitsagentur.de/")


def ad_mail_better(emp: Employer, site_email: str, site_score: int | None = None) -> bool:
    """True if the e-mail from the ad (bewerbung@…) suits an application better than the
    website's (info@…): then the ad's address stays and the website's goes to other_emails."""
    if not emp.email or not from_ad(emp.email_source) or emp.email == site_email:
        return False
    site_dom = registered_domain(urllib.parse.urlparse(emp.website).netloc)
    sur, town = surname_of(emp.contact), town_slug(emp)
    ad_s = score_email(emp.email, site_dom, "karriere", True, town, sur)
    if site_score is None:
        site_score = score_email(site_email, site_dom, "karriere", False, town, sur)
    return ad_s > site_score


def set_email(emp: Employer, email: str, source: str, others=()) -> None:
    """Set the e-mail. An address from the ad that the website replaces is
    kept in other_emails, and a note says the ad names another one."""
    old = emp.email if emp.email and emp.email != email else ""
    if old and from_ad(emp.email_source):
        emp.notes.append(f"ad names a different e-mail: {old}")
    emp.email, emp.email_source = email, source
    pool = [old, *others, *emp.other_emails.split()]
    emp.other_emails = " ".join(dict.fromkeys(e for e in pool if e and e != email))


def set_contact(emp: Employer, contact: str, source: str) -> None:
    if emp.contact and from_ad(emp.contact_source) and emp.contact.split(" (")[0] != contact.split(" (")[0]:
        emp.notes.append(f"ad names contact: {emp.contact}")
    emp.contact, emp.contact_source = contact, source


def keep_fact_page(emp: Employer, soup: BeautifulSoup, url: str, ltxt: str, kind: str) -> None:
    """Keep the readable text of a page that may say what the company does."""
    path = urllib.parse.urlparse(url).path.lower()
    if re.search(r"datenschutz|privacy|agb|cookie|login|warenkorb|cart|kontakt|contact|anfahrt", path):
        return
    hay = path + " " + ltxt.lower()
    fk = next((k for k, pat in FACT_KINDS if re.search(pat, hay)), None) or {
        "start": "Startseite", "karriere": "Karriere", "ausbildung": "Ausbildung", "impressum": "Impressum"}.get(kind)
    if not fk or len(emp.fact_pages) >= 10 or any(p["url"] == url for p in emp.fact_pages):
        return
    for t in soup(["nav", "header", "footer", "form", "aside"]):
        t.decompose()
    for t in soup.select("[class*=cookie], [id*=cookie], [class*=consent], [id*=consent], [class*=menu]"):
        t.decompose()
    text = page_text(soup)
    lines = [ln for ln in text.splitlines() if len(ln) > 2]
    text = "\n".join(dict.fromkeys(lines))      # repeated menu lines once
    limit = 1500 if fk == "Impressum" else 3500
    if len(text) >= 80:
        emp.fact_pages.append({"kind": fk, "url": url, "text": text[:limit]})


GENDER_RE = re.compile(r"\(\s*[mwdxfgn]{1,3}\s*/\s*[mwdxfgn]{1,3}(?:\s*/\s*[mwdxfgn]{1,3})?\s*\)|"
                       r"\b[mw]\s*/\s*[wm]\s*/\s*[dx]\b|\(all genders?\)|\(gn\)|\(d/m/w\)|\(w/m/d\)", re.I)


def add_site_jobs(emp: Employer, text: str, url: str, profile: Profile) -> None:
    """Openings the company lists on its own website, often not at the Arbeitsagentur."""
    rel = re.compile(profile.ba_title_re, re.I)
    excl = re.compile(profile.ba_title_exclude, re.I)
    want_ausb = profile.kind == "ausbildung"
    have = {t.split(" | ")[0].lower() for t in emp.site_jobs.split(" ;; ") if t}
    # a page about one single opening often names its number (Kennziffer, Job-ID ...)
    titled = [ln for ln in text.split("\n") if GENDER_RE.search(ln) and rel.search(ln) and len(ln) <= 140]
    page_ref = fitmod.reference(text) if len({t.strip().lower() for t in titled}) == 1 else ""
    for line in text.split("\n"):
        line = line.strip(" -•*|>")
        if not (8 <= len(line) <= 140) or not GENDER_RE.search(line) or not rel.search(line):
            continue
        is_ausb = bool(re.search(r"ausbildung|azubi|auszubildende", line, re.I))
        if is_ausb != want_ausb or (not want_ausb and excl.search(line)):
            continue
        title = re.sub(r"\s+", " ", line)
        if title.lower() in have or len(have) >= 8:
            continue
        have.add(title.lower())
        entry = f"{title} | {url}" + (f" | {page_ref}" if page_ref else "")
        emp.site_jobs = " ;; ".join(x for x in (emp.site_jobs, entry) if x)


def crawl_employer(emp: Employer, fetcher: Fetcher, profile: Profile) -> None:
    if not emp.website:
        emp.notes.append("no website in OSM")
        return
    start = emp.website
    p0 = urllib.parse.urlparse(start)
    site_dom = registered_domain(p0.netloc)
    if site_dom in UMBRELLA_DOMAINS and p0.path.strip("/") == "":
        emp.notes.append(f"OSM website is the {site_dom} umbrella homepage, not the employer's own site")
        return
    if not fetcher.allowed(start):
        emp.notes.append("robots.txt disallows crawling")
        return
    first = fetcher.get(start)
    tried = [first]
    if first["status"] != 200 or not first["text"]:
        # try the root page, https/http and with/without www
        host = p0.netloc
        other_host = host[4:] if host.startswith("www.") else "www." + host
        alts = [f"{p0.scheme}://{host}/", f"https://{host}/", f"http://{host}/",
                f"https://{other_host}/", f"http://{other_host}/"]
        for u in dict.fromkeys(alts):
            if u != start and fetcher.allowed(u):
                first = fetcher.get(u)
                tried.append(first)
                if first["status"] == 200 and first["text"]:
                    break
    if first["status"] != 200 or not first["text"]:
        codes = [t["status"] for t in tried]
        if any(c in BLOCK_CODES for c in codes):
            code = next(c for c in codes if c in BLOCK_CODES)
            emp.notes.append(f"website blocks automatic reading (HTTP {code}): open it yourself")
        else:
            emp.notes.append(f"website not reachable ({first.get('error') or first['status']})")
        return
    # follow redirects to a new domain (e.g. old domain -> Träger domain)
    final_dom = registered_domain(urllib.parse.urlparse(first["final_url"]).netloc)
    if final_dom != site_dom:
        emp.notes.append(f"website redirects to {final_dom}")
        site_dom = final_dom

    queue: list[tuple[int, str, str]] = [(100, first["final_url"], "")]
    visited: set[str] = set()
    emails: dict[str, tuple] = {}    # address -> (score, page, page kind, next to application words)
    town = town_slug(emp)
    contacts: list[tuple[int, int, str, str]] = []
    forms: list[tuple[int, str]] = []
    pages = 0

    def read(url: str, ltxt: str) -> list | None:
        """Read one page of the site; returns its links, or None if it could not be read."""
        nonlocal pages
        key = url.rstrip("/").lower()
        if key in visited:
            return None
        visited.add(key)
        if url != first["final_url"]:
            if not fetcher.allowed(url):
                return None
            res = fetcher.get(url)
        else:
            res = first
        if res["status"] != 200 or not res["text"]:
            return None
        if registered_domain(urllib.parse.urlparse(res["final_url"]).netloc) != site_dom:
            return None     # redirected to another site (booking portal, Facebook ...)
        pages += 1
        visited.add(res["final_url"].rstrip("/").lower())
        src = res["final_url"]
        kind = page_kind(src, ltxt)
        soup = BeautifulSoup(res["text"], "html.parser")
        links = collect_links(soup, src, site_dom)
        for f in ([] if re.search(r"datenschutz|privacy|impressum|anfahrt|agb", src, re.I) else soup.find_all("form")):
            if f.find("textarea") and not re.search(r"search|suche|newsletter|login|comment", str(f.attrs), re.I):
                forms.append(({"kontakt": 0, "karriere": 1, "ausbildung": 1}.get(kind, 2), src))
                break
        text = page_text(soup)

        offtopic = OFFTOPIC_PAGE_RE.search(urllib.parse.urlparse(src).path.lower())
        privacy = re.search(r"datenschutz|privacy", urllib.parse.urlparse(src).path, re.I)
        low_text, low_html = text.lower(), res["text"].lower()
        for e in extract_emails(res["text"], soup, text, site_dom):
            own = registered_domain(e.split("@")[1]) == site_dom
            if privacy and not own:
                continue    # the outside data-protection officer, not the employer
            if not own and e not in low_text and "mailto:" + e not in low_html:
                continue    # only hidden in some script of another company (widget, plug-in)
            near = email_near_apply(e, text) and not offtopic
            mkind = "offtopic" if offtopic else kind
            sc = score_email(e, site_dom, mkind, near, town)
            if e not in text.lower() and not near:
                sc -= 3     # only in the page code, not in the visible text
            if e not in emails or emails[e][0] < sc:
                emails[e] = (sc, src, mkind, near)

        kind_bonus = {"ausbildung": 0, "karriere": 1, "kontakt": 2, "start": 3, "impressum": 4}[kind]
        for prio, near, c in find_contacts(text):
            contacts.append((prio, near, c, src, kind_bonus))

        if profile.key == "gastro":
            have = [b for b in emp.site_ausbildungen.split("; ") if b]
            for b in gastro_berufe(text, need_context=True):
                if b not in have:
                    have.append(b)
            emp.site_ausbildungen = "; ".join(have)
        if emp.evidence != "yes":
            ev = find_evidence(text, profile.evidence)
            if ev:
                emp.evidence, emp.evidence_source, emp.evidence_text = "yes", src, ev[:240]
        if not emp.international or not emp.international.startswith("nein"):
            fl = international_flag(text)
            if fl and emp.international and not fl.startswith("nein"):
                fl = ""
            if fl:
                emp.international, emp.international_source = fl[:200], src
        if not emp.housing:
            fl = find_flag(text, HOUSING_RE)
            if fl:
                emp.housing, emp.housing_source = fl[:200], src
        if COLLECT_FACTS:
            keep_fact_page(emp, soup, src, ltxt, kind)
        if profile.rate_fit and kind in ("karriere", "ausbildung", "start") and not offtopic:
            add_site_jobs(emp, text, src, profile)
        return links

    root = f"{urllib.parse.urlparse(first['final_url']).scheme}://{urllib.parse.urlparse(first['final_url']).netloc}"
    fallback_added = False
    while queue and pages < MAX_PAGES_PER_SITE + (4 if COLLECT_FACTS else 0):
        queue.sort(key=lambda x: -x[0])
        _, url, ltxt = queue.pop(0)
        links = read(url, ltxt)
        if links is None:
            continue
        for sc, u, t in links:
            if u.rstrip("/").lower() not in visited:
                queue.append((sc, u, t))
        if not fallback_added and pages == 1:
            fallback_added = True
            have = " ".join(u for _, u, _ in links).lower()
            for path in FALLBACK_PATHS:
                if path.strip("/") not in have:
                    queue.append((1, root + path, ""))

    # 2nd round: no usable e-mail (or no person) yet. Look for the Impressum, Kontakt
    # and team pages in the sitemap and at the usual addresses. Sites built with
    # JavaScript menus often have no normal links at all.
    def good_mail() -> bool:
        return any(sc >= 15 for sc, *_ in emails.values())
    if not good_mail() or not contacts:
        cands = [(sc, u, t) for sc, u, t in queue if u.rstrip("/").lower() not in visited]
        for u in sitemap_urls(fetcher, root, site_dom):
            if HUNT_RE.search(urllib.parse.urlparse(u).path):
                sc = max([w for pat, w in LINK_KEYWORDS if re.search(pat, u.lower())] or [1])
                cands.append((sc + 1, u, ""))
        cands += [(0, root + p, "") for p in HUNT_PATHS]
        cands.sort(key=lambda x: -x[0])
        hunted = 0
        for sc, u, t in cands:
            if hunted >= MAX_HUNT_PAGES or (good_mail() and contacts):
                break
            if u.rstrip("/").lower() in visited:
                continue
            if read(u, t) is not None:
                hunted += 1

    # 1. the person to write to (a person whose own address is on the site counts more)
    if contacts and (not emp.contact or from_ad(emp.contact_source)):
        contacts.sort(key=lambda c: contact_score(c, profile.kind, list(emails), c[4]))
        set_contact(emp, contacts[0][2], contacts[0][3])
    # 2. the address that fits: application address or that person's own, not someone else's
    if emails:
        sur = surname_of(emp.contact)
        ranked = sorted(((e, score_email(e, site_dom, kind_, near, town, sur), src)
                         for e, (_, src, kind_, near) in emails.items()), key=lambda x: -x[1])
        best, score, src = ranked[0]
        b_local, b_dom = best.split("@", 1)
        # a small Betrieb's only address may be t-online/gmx or a person's: lower rank, never dropped
        usable = score > -30 or (not JUNK_LOCAL_RE.search(b_local)
                                 and (b_dom.lower() in FREEMAIL or registered_domain(b_dom) == site_dom))
        if usable and (not emp.email or from_ad(emp.email_source)) and not ad_mail_better(emp, best, score):
            set_email(emp, best, src, [e for e, _, _ in ranked[1:6]])
        else:
            emp.other_emails = " ".join(dict.fromkeys(e for e, _, _ in ranked[1:6] if e != emp.email))
    if forms and not emp.email:
        forms.sort()
        emp.contact_form = forms[0][1]
        emp.notes.append(f"no e-mail on the website, only a contact form: {forms[0][1]}")
    elif forms:
        emp.contact_form = sorted(forms)[0][1]
    emp.notes.append(f"{pages} pages checked")


# --------------------------------------------------------------------------
# CSV: your status, status date and notes are kept on every run
# --------------------------------------------------------------------------

def read_rows(path: Path) -> tuple[list[dict], str]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
        except csv.Error:
            delim = ";"
        return list(csv.DictReader(f, delimiter=delim)), delim


def load_existing(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    rows, _ = read_rows(path)
    old = {}
    for r in rows:
        for oid in (r.get("osm_ids") or "").split():
            old[oid] = r
        old["name|" + norm_name(r.get("name", "")) + "|" + r.get("address", "")] = r
    return old


APPLY_LOCAL = re.compile(r"bewerb|karriere|jobs?$|^job|personal|ausbildung|azubi|recruit|^hr$|stellen")


def score_employer(e: Employer) -> int:
    """How promising this employer is to write to (higher first)."""
    s = 0
    if e.evidence == "yes":
        s += 4
    if e.ads:
        s += 4
    if e.email:
        s += 3
        if APPLY_LOCAL.search(e.email.split("@")[0]):
            s += 1
    if e.contact:
        s += 1
    if e.international.startswith("nein"):
        s -= 3
    elif e.international:
        s += 2
    if e.housing:
        s += 1
    if any(m.startswith("core") or m.startswith("ad") for m in e.match):
        s += 1
    if e.email_dead:
        s -= 3
    if any("permanently closed" in n for n in e.notes):
        s -= 10
    if "kein Arbeitgeber" in e.type:
        s -= 6
    if any("Zeitarbeit" in n or "Personalvermittlung" in n for n in e.notes):
        s -= 2
    if RATE_FIT:
        s += {"A": 4, "B": 2, "C": 0, "D": -3}[prioritize(e, PROFILE_KIND)["prioritaet"]]
    return s


def anrede_for(contact: str) -> str:
    """The salutation line: "Sehr geehrte Frau X," / "Sehr geehrter Herr X," when the page says
    Frau/Herr (or uses a feminine role word), "Guten Tag Vorname Nachname," for a named person
    whose title is not known (no guessing from the first name), else "Sehr geehrte Damen und Herren,"."""
    m = re.search(r"\b(Frau|Herrn?)\s+((?:(?:Dr|Prof)\.\s*)*)([^()]+?)\s*(?:\(|$)", contact or "")
    if m:
        title, grad, name = m.group(1), m.group(2).strip(), m.group(3).strip().split()
        last = " ".join(([grad] if grad else []) + name[-1:])
        return f"Sehr geehrte Frau {last}," if title == "Frau" else f"Sehr geehrter Herr {last},"
    name = (contact or "").split(" (")[0].strip()
    if name and starts_with_first_name(name) and plausible_name(name):
        return f"Guten Tag {name},"
    return "Sehr geehrte Damen und Herren,"


JOB_WORD_RE = re.compile(r"elektr|mechatron|techniker|monteur|installateur|instandhalt|helfer|meister|"
                         r"fachkraft|mitarbeiter|pflege|koch|service|restaurant|hotel|ausbildung|azubi", re.I)


def stellenbezeichnung(title: str, ort: str = "", beruf: str = "") -> str:
    """The job title for "Bewerbung als …": without place, salary and slogans, with (m/w/d)."""
    t = re.sub(r"\s+", " ", title or "").strip()
    if beruf and (not t or not JOB_WORD_RE.search(t)):      # a slogan as title: use the Arbeitsagentur Beruf
        t = re.sub(r"/in\b|/-in\b", "", beruf.split(" - ")[0]).strip()
    if not t:
        return ""
    t = t.split(" | ")[0]
    # "Wir suchen Elektroniker", "Verstärkung gesucht: Elektriker", "Jetzt bewerben als …"
    t = re.sub(r"^(?:verstärke[n]?\s+(?:sie|du)\s+unser\s+team(?:\s+ab\s+sofort)?|wir\s+suchen|gesucht|"
               r"verstärkung\s+gesucht|jetzt\s+bewerben|werde|starte)\s*"
               r"(?:(?:dich|sie|euch)\s+)?(?:als\s+|:\s*)?(?:eine?n?\s+)?", "", t, flags=re.I)
    t = t[:1].upper() + t[1:]
    t = re.sub(r"\s*(?:ab\s*)?\d+[\d,.\s–-]*(?:€|euro|eur)\b.*$", "", t, flags=re.I)
    if ort:
        t = re.sub(rf"\s*(?:[-–,]\s*|\bin\s+){re.escape(ort)}\b.*$", "", t, flags=re.I)
    t = re.sub(r"\s*[-–]\s*(?:ab sofort|in vollzeit|vollzeit|teilzeit|unbefristet)\b.*$", "", t, flags=re.I)
    t = t.strip(" -–,")
    g = GENDER_RE.search(t)
    if g and len(t[:g.start()].split()) >= 1:
        head, marker, tail = t[:g.start()].strip(" -–,"), g.group(0), t[g.end():]
        tail = title_focus(tail, ort)
        # "Monteur (m/w/d) Mess- und Zählertechnik" -> "Monteur Mess- und Zählertechnik (m/w/d)"
        t = f"{head} {tail} {marker}" if tail else f"{head} {marker}"
    if not GENDER_RE.search(t):
        t += " (m/w/d)"
    return re.sub(r"\s+", " ", t).strip()


FOCUS_STOP_RE = re.compile(
    r"\s*(?:[|]|\bin\s+(?:voll|teil)zeit|\bvollzeit|\bteilzeit|\bunbefristet|\bab\s+sofort|\bbefristet|"
    r"\bmit\s+(?:firmen|dienst)wagen|\bbis\s+zu\b|\bremote\b|\bhomeoffice|\bquereinst|\bgesucht|!|"
    r"\btop\b|\bgehalt|\bfirmenwagen|\bdienstwagen|\bprämie|\bbonus|\battraktiv|\bsuper\b|[+€]|\bschicht|"
    r"\bmontage(?:tätigkeit)?\s+deutschlandweit|\bjetzt\b|"
    r"\bmit\s+reisebereitschaft|\breisebereit|\bgute[rsn]?\s+(?:einarbeitung|verdienst|bezahlung)|\s[-–]\s|"
    r"(?:\b(?:im|in der|in|am|aus|der)\s+)?"
    r"\(?\b(?:raum|region|großraum|standort|bei|für unseren?|im auftrag|deutschlandweit|bundesweit|"
    r"nahe|nähe|umgebung|landkreis|kreis|stadt)\b|\bin\s+[A-ZÄÖÜ]|\bam\s+[A-ZÄÖÜ]|\d{5}).*$", re.I)


def title_focus(tail: str, ort: str = "") -> str:
    """What follows (m/w/d) in an ad title, if it is the job's focus ("für Gaswarntechnik",
    "Schwerpunkt Elektro"), without place, working time and slogans; '' otherwise."""
    if re.match(r"\s*,", tail or ""):         # "(m/w/d), Stuttgart": a place, not a focus
        return ""
    tail = re.sub(r"^[\s\-–:,]+", "", tail or "")
    tail = FOCUS_STOP_RE.sub("", tail)
    tail = re.sub(r"(?:\s+\b(?:im|in|am|an|bei|für|mit|und|oder|der|die|das|zum|zur|als))+\s*$", "", tail,
                  flags=re.I)
    if ort:
        tail = re.sub(rf"\s*[-–,]?\s*{re.escape(ort)}\b.*$", "", tail, flags=re.I)
    tail = tail.strip(" -–,:;/")
    if not tail or len(tail.split()) > 8 or not re.search(r"[a-zäöü]", tail):
        return ""
    return tail


DEFAULT_TITLE = {"elektro-job": "Elektroniker (m/w/d)",
                 "elektro-ausbildung": "Auszubildender zum Elektroniker (m/w/d)",
                 "pflege": "Auszubildender zum Pflegefachmann (m/w/d)",
                 "gastro": "Fachkraft für Restaurants und Veranstaltungsgastronomie (m/w/d)"}
PROFILE_KEY = ""


def employer_to_row(e: Employer) -> dict:
    row = _employer_row(e)
    ad = next((a for a in e.ads if a["title"] == row["ad_title"]), {})
    if PROFILE_KEY == "gastro":
        found = employer_ausbildungen(e)
        row["ausbildungen"] = "; ".join(found)
        row["stellenbezeichnung"] = found[0] if found else DEFAULT_TITLE["gastro"]
        return row
    row["stellenbezeichnung"] = stellenbezeichnung(row["ad_title"], ad.get("ort", ""),
                                                   (ad.get("item") or {}).get("hauptberuf", "")) or \
        DEFAULT_TITLE.get(PROFILE_KEY, "")
    return row


def employer_ausbildungen(e: Employer) -> list[str]:
    """Gastro: the Ausbildungen this company offers: from its ads first, then from its website."""
    out = []
    for a in e.ads:
        item = a.get("item") or {}
        for b in gastro_berufe(item.get("hauptberuf", "") + " | " + a.get("title", "")):
            if b not in out:
                out.append(b)
    for b in e.site_ausbildungen.split("; "):
        if b and b not in out:
            out.append(b)
    return out


def _employer_row(e: Employer) -> dict:
    ad = e.ads[0] if e.ads else {}
    return {
        "name": e.name, "type": e.type, "address": e.address, "website": e.website,
        "email": e.email, "contact": e.contact, "evidence": e.evidence, "status": "",
        "status_date": "", "my_notes": "", "score": str(score_employer(e)),
        "ad_title": ad.get("title", ""), "ad_url": ad.get("url", ""), "ad_start": ad.get("start", ""),
        "ad_count": str(len(e.ads)) if e.ads else "",
        "referenznummer": ad.get("ref", ""), "ba_referenznummer": ad.get("refnr", ""),
        **(prioritize(e, PROFILE_KIND) if RATE_FIT else {}),
        "anrede": anrede_for(e.satz.get("ansprechpartner") or e.contact),
        "international": e.international, "housing": e.housing,
        "match": " | ".join(e.match), "website_source": e.website_source, "osm_email": e.osm_email, "contact_form": e.contact_form, "ad_email": e.ad_email,
        **{k: e.satz.get(k, "") for k in firmensatz.FIELDS},
        "email_source": e.email_source, "contact_source": e.contact_source,
        "evidence_source": e.evidence_source, "evidence_text": e.evidence_text,
        "international_source": e.international_source, "housing_source": e.housing_source,
        "other_emails": e.other_emails, "phone": e.phone, "notes": "; ".join(dict.fromkeys(e.notes)),
        "osm_ids": " ".join(e.osm_ids), "lat": f"{e.lat:.6f}" if e.lat else "", "lon": f"{e.lon:.6f}" if e.lon else "",
    }


def write_csv(path: Path, emps: list[Employer], delimiter: str) -> list[dict]:
    old = load_existing(path)
    rows, used_old = [], set()
    for e in emps:
        row = employer_to_row(e)
        prev = None
        for oid in e.osm_ids:
            prev = prev or old.get(oid)
        prev = prev or old.get("name|" + norm_name(e.name) + "|" + e.address)
        if prev is not None:
            for k in USER_FIELDS:
                row[k] = prev.get(k, "")
            old_ok = (prev.get("satz_status") or "") == "ok"
            if (not e.satz and (prev.get("satz_status") or "").strip()) or (
                    old_ok and e.satz.get("satz_status") != "ok"):
                for k in firmensatz.FIELDS:      # sentences from an earlier run stay
                    row[k] = prev.get(k, "")
                if not row.get("konkreter_aspekt") and e.satz.get("konkreter_aspekt"):
                    for k in ("konkreter_aspekt", "aspekt_fakt", "aspekt_quelle"):
                        row[k] = e.satz.get(k, "")
            used_old.add(id(prev))
        rows.append(row)
    # keep rows from earlier runs that this run did not return, if you gave
    # them a status or a note, so nothing of yours is ever lost
    seen = set()
    for r in old.values():
        if id(r) in used_old or id(r) in seen or not any((r.get(k) or "").strip() for k in USER_FIELDS):
            continue
        seen.add(id(r))
        r = {k: r.get(k, "") for k in CSV_FIELDS}
        if "not in latest run" not in r["notes"]:
            r["notes"] = (r["notes"] + "; not in latest run").strip("; ")
        rows.append(r)

    rows.sort(key=lambda r: (PRIO_RANK.get(r.get("prioritaet") or "", 2.5), -int(r.get("passung") or 0),
                             -int(r.get("score") or 0), TYPE_RANK.get(r["type"], 99), r["name"].lower()))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, delimiter=delimiter, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)
    return rows


# --------------------------------------------------------------------------
# Arbeitsagentur ads -> employers
# --------------------------------------------------------------------------

# temp agencies and recruiters that the Arbeitsagentur's own "no Zeitarbeit" filter misses
AGENCY_RE = re.compile(
    r"zeitarbeit|personaldienst|personalservice|personal\s*service|personalvermittlung|personalberatung"
    r"|personalleasing|arbeitnehmerüberlassung|job\s*&\s*karriere|jobmedia|tempton|randstad|adecco|manpower"
    r"|persona\s+service|orizon|hays\b|gulp\b|amadeus\s+fire|dis\s+ag|piening|timepartner|actief|unique\s+personal"
    r"|start\s+nrw|trenkwalder|i\.k\.\s*hofmann|ikh\b|jobactive|teamwork\s+personal|careerteam|recruit"
    r"|headhunt|stellenmarkt|jobs?\s*(?:gmbh|ug|ag)\b|pers\.?-?dienst", re.I)


def fetch_ads(profile: Profile, place: dict, client: ba.BAClient, zeitarbeit: bool) -> list[dict]:
    title_re = re.compile(profile.ba_title_re, re.I)
    t_excl, b_excl, terms = profile.ba_title_exclude, profile.ba_beruf_exclude, list(profile.ba_terms)
    if profile.rate_fit and profile.kind == "job" and ME.abschluss == "bachelor":
        # your Bachelor in Elektrotechnik opens engineering jobs: search them and keep them
        from profiles import ELEKTRO_DEGREE_TERMS
        terms += ELEKTRO_DEGREE_TERMS
        drop = lambda rx: "|".join(x for x in rx.split("|") if not re.search(r"ingenieur|bachelor|engineer", x))
        t_excl, b_excl = drop(t_excl), drop(b_excl)
        title_re = re.compile(profile.ba_title_re + r"|ingenieur|engineer|netzplan|schutztechni", re.I)
    excl_re = re.compile(t_excl, re.I)
    beruf_excl = re.compile(b_excl, re.I) if b_excl else None
    zeitarbeit = zeitarbeit or profile.always_agencies
    items: dict[str, dict] = {}
    for i, term in enumerate(terms):
        status("ads", "busy", f"sucht „{term}“ ({i + 1} von {len(terms)})")
        kw = {}
        if place["mode"] == "radius":
            kw = {"wo": place["city"], "umkreis": max(1, int(round(place["radius"])))}
        elif place["mode"] == "state":
            kw = {"wo": STATES[place["state"]][0]}
        res = client.search(term, profile.ba_angebotsart, zeitarbeit=zeitarbeit,
                            on_page=lambda n, t: progress("Stellenanzeigen laden", n, t), **kw)
        for it in res:
            title = it.get("stellenangebotsTitel", "")
            berufe = " | ".join([it.get("hauptberuf", ""), *(it.get("alleBerufe") or [])])
            if not title_re.search(title + " " + berufe) or excl_re.search(title):
                continue
            if beruf_excl and beruf_excl.search(it.get("hauptberuf", "")) and not re.search(r"elektr", title, re.I):
                continue
            if profile.beruf_keep:
                hb = it.get("hauptberuf", "")
                if not (re.search(profile.beruf_keep, hb, re.I) if hb else title_re.search(title)):
                    continue
            items[it.get("referenznummer", "")] = it
    out = list(items.values())
    if not zeitarbeit:
        out = [it for it in out if not AGENCY_RE.search(it.get("firma", ""))]
    if place["mode"] == "state":
        region = STATES[place["state"]][1]
        out = [it for it in out if ba.ad_location(it)["region"] in (region, "")]
    return out


AD_ITEM_KEYS = ("stellenangebotsTitel", "hauptberuf", "alleBerufe", "quereinstiegGeeignet", "entfernung",
                "datumErsteVeroeffentlichung", "eintrittszeitraum", "arbeitszeitVollzeit", "vertragsdauer")


def ads_to_employers(items: list[dict], profile: Profile) -> list[Employer]:
    groups: dict[str, list[dict]] = {}
    for it in items:
        loc = ba.ad_location(it)
        key = norm_name(ba.clean_firma(it.get("firma", ""))) + "|" + (loc["ort"] or loc["plz"]).lower()
        groups.setdefault(key, []).append(it)
    out = []
    for group in groups.values():
        first = group[0]
        loc = ba.ad_location(first)
        a = ((first.get("stellenlokationen") or [{}])[0].get("adresse") or {})
        tags = {k: v for k, v in (("addr:postcode", loc["plz"]), ("addr:city", loc["ort"]),
                                   ("addr:street", a.get("strasse", ""))) if v}
        emp = Employer(name=ba.clean_firma(first.get("firma", "")) or "(ohne Namen)",
                       type="Stellenanzeige", lat=loc["lat"] or 0.0, lon=loc["lon"] or 0.0, tags=tags,
                       osm_ids=[f"ba/{first.get('referenznummer', '')}"], match=["ad: Arbeitsagentur"],
                       address=", ".join(x for x in (loc["street"], f"{loc['plz']} {loc['ort']}".strip()) if x))
        for it in group:
            refnr = it.get("referenznummer", "")
            emp.ads.append({"refnr": refnr, "title": it.get("stellenangebotsTitel", ""),
                            "start": (it.get("eintrittszeitraum") or {}).get("von", ""),
                            "published": it.get("datumErsteVeroeffentlichung", ""),
                            "url": ba.DETAIL_PAGE.format(refnr=refnr), "ort": ba.ad_location(it)["ort"],
                            "item": {k: it[k] for k in AD_ITEM_KEYS if k in it}})
        out.append(emp)
    return out


_GENERIC_FIRM_WORDS = {"gmbh", "ggmbh", "mbh", "ag", "kg", "co", "ev", "ug", "und", "the", "der", "die",
                       "das", "fuer", "niederlassung", "nl", "filiale", "standort", "gruppe", "group"}


def _distinct_tokens(name: str) -> set:
    generic = DOMAIN_GENERIC | DOMAIN_GENERIC_EXTRA | _GENERIC_FIRM_WORDS
    return {w for w in norm_name(name).split() if len(w) >= 4 and w not in generic}


def merge_ads(osm_emps: list[Employer], ad_emps: list[Employer]) -> list[Employer]:
    """Attach each ad employer to the OSM employer it belongs to; keep the rest."""
    cell = lambda lat, lon: (int(lat // 0.03), int(lon // 0.045))
    grid: dict[tuple, list[Employer]] = {}
    for e in osm_emps:
        grid.setdefault(cell(e.lat, e.lon), []).append(e)
    rest = []
    for ad in ad_emps:
        best, best_score = None, 0.0
        if ad.lat:
            toks = _distinct_tokens(ad.name)
            cy, cx = cell(ad.lat, ad.lon)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for e in grid.get((cy + dy, cx + dx), ()):
                        d = haversine_m(ad.lat, ad.lon, e.lat, e.lon)
                        if d > 2500:
                            continue
                        ratio = difflib.SequenceMatcher(None, norm_name(ad.name), norm_name(e.name)).ratio()
                        overlap = len(toks & _distinct_tokens(e.name))
                        sc = ratio + 0.5 * overlap - d / 5000
                        if (overlap and d < 2500) or ratio > 0.75 or (ratio > 0.55 and d < 300):
                            if sc > best_score:
                                best, best_score = e, sc
        if best:
            best.ads += ad.ads
            best.osm_ids += ad.osm_ids
            if "ad: Arbeitsagentur" not in best.match:
                best.match.append("ad: Arbeitsagentur")
            best.address = best.address or ad.address
            for k, v in ad.tags.items():
                best.tags.setdefault(k, v)
        else:
            rest.append(ad)
    return osm_emps + rest


def merge_by_website(emps: list[Employer]) -> list[Employer]:
    """Second matching pass, after websites were found for the ad companies:
    an ad company whose website is that of a map company nearby is the same
    company. Its ads are moved there and the extra row disappears."""
    by_dom: dict[str, list[Employer]] = {}
    for e in emps:
        if e.website and e.type != "Stellenanzeige":
            by_dom.setdefault(registered_domain(urllib.parse.urlparse(e.website).netloc), []).append(e)
    gone = set()
    for ad in emps:
        if ad.type != "Stellenanzeige" or not ad.website:
            continue
        cands = by_dom.get(registered_domain(urllib.parse.urlparse(ad.website).netloc), [])
        town = (ad.tags.get("addr:postcode", ""), ad.tags.get("addr:city", "").lower())
        best, best_d = None, 15000.0
        for e in cands:
            if ad.lat and e.lat:
                d = haversine_m(ad.lat, ad.lon, e.lat, e.lon)
            elif town[0] and town[0] == e.tags.get("addr:postcode") or town[1] and town[1] == e.tags.get("addr:city", "").lower():
                d = 0.0
            else:
                continue
            if d < best_d:
                best, best_d = e, d
        if best:
            best.ads += ad.ads
            best.osm_ids += ad.osm_ids
            if "ad: Arbeitsagentur" not in best.match:
                best.match.append("ad: Arbeitsagentur")
            if ad.evidence == "yes" and best.evidence != "yes":
                best.evidence, best.evidence_source, best.evidence_text = ad.evidence, ad.evidence_source, ad.evidence_text
            for k in ("email", "contact", "international", "housing"):
                if getattr(ad, k) and not getattr(best, k):
                    setattr(best, k, getattr(ad, k))
                    setattr(best, k + "_source", getattr(ad, k + "_source"))
            best.notes += [n for n in ad.notes if n.startswith(("Zeitarbeit", "Personalvermittlung"))]
            gone.add(id(ad))
    if gone:
        log(f"matched {len(gone)} more ad companies to map companies by their website")
    return [e for e in emps if id(e) not in gone]


AD_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'()\[\]{},;]+", re.I)
_TRADE_WORDS = {"elektro", "technik", "elektrotechnik", "elektronik", "service", "personal", "energie", "energietechnik",
                "gebaeudetechnik", "haustechnik", "installation", "anlagenbau", "industrie", "montage", "bau",
                "berlin", "berliner", "deutschland", "germany", "international", "solutions", "systems", "gruppe",
                "engineering", "consulting", "holding", "facility", "management", "jobs", "karriere", "personaldienst",
                "zeitarbeit", "personalservice", "dienstleistungen", "elektroanlagen", "elektrobau", "sicherheit"}
_SHORT_GENERIC = {"und", "the", "der", "die", "das", "von", "fuer", "mit", "ihr", "neu", "nord", "sued", "ost", "west"}


def name_fits_domain(name: str, dom: str) -> bool:
    """True if the domain is plainly this company's: a distinctive word of its name is in it."""
    label = re.sub(r"[^a-z0-9]", "", dom.split(".")[0] if dom.count(".") == 1 else dom.rsplit(".", 2)[-2])
    if len(label) < 3 or label in _TRADE_WORDS or OTHER_CITY_RE.fullmatch(label):
        return False     # berlin.de, elektro.de …: a city portal or trade word, not this company
    words = [w for w in norm_name(name).split() if w not in _GENERIC_FIRM_WORDS]
    if any(len(w) >= 4 and w in label and w not in _TRADE_WORDS and not OTHER_CITY_RE.fullmatch(w)
           for w in _distinct_tokens(name)):
        return True
    if any(w == label for w in words if len(w) >= 3 and w not in _SHORT_GENERIC):
        return True
    joined = "".join(words[:3])
    if len(label) >= 5 and (label.startswith(joined[:max(5, len(label))]) or joined.startswith(label)):
        return True
    generic = DOMAIN_GENERIC | DOMAIN_GENERIC_EXTRA | _GENERIC_FIRM_WORDS | _SHORT_GENERIC | _TRADE_WORDS
    first = words[0] if words else ""
    if len(first) >= 3 and first not in generic and not OTHER_CITY_RE.fullmatch(first) and label.startswith(first) \
            and (len(label) == len(first) or not label[len(first)].isdigit()):
        return True     # "gpc Ges. für …" -> gpc-berlin.de, "ISS Integrated …" -> issworld.com
    initials = "".join(w[0] for w in words if w not in _SHORT_GENERIC and len(w) > 1)
    return len(initials) >= 3 and (label == initials or label.startswith(initials) and len(label) <= len(initials) + 6)


def ad_site_candidates(d: dict, firma: str) -> list[tuple[str, str]]:
    """Websites an Arbeitsagentur ad names for the company: (homepage, why), best first.
    A link counts only if its domain carries the company's name or is the domain of the
    ad's own e-mail address; job boards, applicant systems and benefit sites never count."""
    text = deobfuscate(ba.description_text(d) or "")
    bad = FREEMAIL | UMBRELLA_DOMAINS | JOBBOARD_DOMAINS
    mail_doms = []
    for m in EMAIL_RE.findall(text):
        dom = registered_domain(m.split("@")[1].lower().strip("."))
        if dom and dom not in bad and not m.lower().endswith(BAD_EMAIL_END) and dom not in mail_doms:
            mail_doms.append(dom)
    links = [("link in the ad text", u) for u in AD_URL_RE.findall(text)]
    links += [("company link of the ad", d.get("allianzpartnerUrl") or ""),
              ("application link of the ad", d.get("externeURL") or "")]
    named, by_mail = [], []
    for why, u in links:
        u = urllib.parse.unquote(u.strip().rstrip(".:"))
        if not u:
            continue
        host = urllib.parse.urlparse(normalize_website(u)).netloc.lower()
        dom = registered_domain(host)
        if not dom or "." not in dom or dom in bad or any(dom.endswith("." + b) for b in bad):
            continue
        if name_fits_domain(firma, dom):
            named.append((f"https://{dom}/", f"{why}: {u[:80]}"))
        elif dom in mail_doms:
            by_mail.append((f"https://{dom}/", f"{why}, same domain as the ad's e-mail: {u[:80]}"))
    for dom in mail_doms:
        why = "domain of the ad's e-mail address"
        (named if name_fits_domain(firma, dom) else by_mail).append((f"https://{dom}/", why + f" ({dom})"))
    out, seen = [], set()
    for url, why in named + by_mail:
        if url not in seen:
            seen.add(url)
            out.append((url, why))
    return out


def apply_ad_details(emp: Employer, client: ba.BAClient, profile: Profile, max_ads: int = 2) -> None:
    """Use the ads themselves: they prove hiring/training and often name the
    contact person and an application e-mail."""
    if not emp.ads:
        return
    if profile.rate_fit:
        # every ad asks for something else: read them all (up to 8 per company) and rate each one
        max_ads = 8
        emp.ads.sort(key=lambda a: a.get("published", ""), reverse=True)
        for ad in emp.ads[max_ads:]:
            ad["fit"] = fitmod.assess(ad.get("item") or {"stellenangebotsTitel": ad["title"]}, {},
                                      profile.kind, ME)
    ad0 = emp.ads[0]
    if emp.evidence != "yes":
        emp.evidence, emp.evidence_source = "yes", ad0["url"]
        emp.evidence_text = f"Stellenanzeige der Arbeitsagentur: {ad0['title']}"
    for ad in emp.ads[:max_ads]:
        d = client.details(ad["refnr"])
        if d:     # the employer's own number for this opening (Kennziffer, Job-ID, Chiffre)
            ad["ref"] = fitmod.reference(ba.description_text(d), d.get("chiffrenummer") or "")
        if profile.rate_fit:
            ad["fit"] = fitmod.assess(ad.get("item") or {"stellenangebotsTitel": ad["title"]}, d or {},
                                      profile.kind, ME)
        if not d:
            continue
        for url, why in ad_site_candidates(d, emp.name):
            if url not in [u for u, _ in emp.site_alts]:
                emp.site_alts.append((url, f"Stellenanzeige ({why})"))
        if d.get("istArbeitnehmerUeberlassung"):
            emp.notes.append("Zeitarbeit (laut Anzeige)")
        if d.get("istPrivateArbeitsvermittlung"):
            emp.notes.append("Personalvermittlung, nicht der Arbeitgeber selbst (laut Anzeige)")
        text = ba.description_text(d)
        if not text:
            continue
        if len(emp.ad_pages) < 2 and not any(pg["url"] == ad["url"] for pg in emp.ad_pages):
            emp.ad_pages.append({"url": ad["url"], "kind": "stellenanzeige", "text": text[:3500]})
        mails = [m.lower().strip(".") for m in EMAIL_RE.findall(deobfuscate(text))]
        mails = [m for m in mails if not m.endswith(BAD_EMAIL_END)]
        ba_mails = [m for m in mails if registered_domain(m.split("@")[1]) == "arbeitsagentur.de"]
        if ba_mails:      # e.g. zav@arbeitsagentur.de: the agency's service, not the company's address
            note = (f"Anzeige: Bewerbung über die Arbeitsagentur/ZAV möglich ({ba_mails[0]}); "
                    "die ZAV hilft auch Bewerbern aus dem Ausland")
            if note not in emp.notes:
                emp.notes.append(note)
            mails = [m for m in mails if m not in ba_mails]
        if mails and not emp.ad_email:
            sur = surname_of(emp.contact)
            emp.ad_email = max(mails, key=lambda m: score_email(m, registered_domain(m.split("@")[1]), "karriere",
                                                                email_near_apply(m, text), town_slug(emp), sur))
        if mails and not emp.email:
            sur = surname_of(emp.contact)
            mails.sort(key=lambda m: -score_email(m, registered_domain(m.split("@")[1]), "karriere",
                                                  email_near_apply(m, text), town_slug(emp), sur))
            emp.email, emp.email_source = mails[0], ad["url"]
            emp.other_emails = " ".join(dict.fromkeys(mails[1:6]))
        elif mails and mails[0] != emp.email:
            emp.other_emails = " ".join(dict.fromkeys([*emp.other_emails.split(), *mails[:3]]))
        if not emp.contact:
            cands = find_contacts(text)
            if cands:
                cands.sort(key=lambda c: contact_score(c, profile.kind, emp.email))
                emp.contact, emp.contact_source = cands[0][2], ad["url"]
        if not emp.international or not emp.international.startswith("nein"):
            fl = international_flag(text)
            if fl and emp.international and not fl.startswith("nein"):
                fl = ""
            if fl:
                emp.international, emp.international_source = fl[:200], ad["url"]
        if not emp.housing:
            fl = find_flag(text, HOUSING_RE)
            if fl:
                emp.housing, emp.housing_source = fl[:200], ad["url"]
    if not emp.website and emp.site_alts:     # the ad names the company's website
        emp.website, emp.website_source = emp.site_alts[0]


# --------------------------------------------------------------------------
# priority: how well each company and each of its openings fits you
# --------------------------------------------------------------------------

ME = fitmod.Me()          # set per search from the settings
RATE_FIT = False          # set per search from the profile
PROFILE_KIND = "job"
PRIO_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}


def site_job_list(e: Employer) -> list[tuple[str, str, str]]:
    """(title, url, reference) of the openings on the company's website."""
    out = []
    for part in e.site_jobs.split(" ;; "):
        bits = part.split(" | ")
        if len(bits) >= 2:
            out.append((bits[0], bits[1], bits[2] if len(bits) > 2 else ""))
    return out


def openings(e: Employer, kind: str) -> list[dict]:
    """All openings of this company, rated: its Arbeitsagentur ads and the jobs on its own website."""
    out = []
    ad_titles = {norm_name(a["title"]) for a in e.ads}
    agency = bool(AGENCY_RE.search(e.name))
    for a in e.ads:
        f = dict(a.get("fit") or fitmod.assess(a.get("item") or {"stellenangebotsTitel": a["title"]}, {}, kind, ME))
        if agency and not f.get("zeitarbeit"):
            f = dict(f, fit=max(0, f["fit"] - 15), zeitarbeit=True,
                     minus=f["minus"] + ["Name klingt nach Zeitarbeit/Personalvermittlung: prüfen"])
            f["level"] = fitmod.level_of(f["fit"], ME.visum and kind == "job")
        out.append({**f, "title": a["title"], "url": a["url"], "source": "Arbeitsagentur", "ort": a.get("ort", ""),
                    "start": a.get("start", ""), "ba_ref": a.get("refnr", "")})
    for title, url, ref in site_job_list(e):
        if norm_name(title) in ad_titles:
            continue
        f = fitmod.assess_title(title, kind, ME)
        if f["level"] == "A":
            f["level"] = "B"      # only the title is known: read the page before counting on it
        out.append({**f, "title": title, "url": url, "source": "Website", "ort": "", "start": "", "ref": ref,
                    "ba_ref": ""})
    out.sort(key=lambda o: (PRIO_RANK[o["level"]], -o["fit"]))
    return out


def prioritize(e: Employer, kind: str) -> dict:
    """The CSV columns prioritaet, passung, passt, spricht_dagegen, pruefen ..."""
    ops = openings(e, kind)
    best = ops[0] if ops else None
    plus, minus, check = [], [], []
    if best:
        prio, score = best["level"], best["fit"]
        plus, minus, check = list(best["plus"]), list(best["minus"]), list(best["check"])
        if best["source"] == "Website":
            plus.insert(0, f"offene Stelle auf der Website: {best['title']}")
    else:
        score = ""
        if "kein Arbeitgeber" in e.type or any("permanently closed" in n for n in e.notes):
            prio = "D"
            minus.append("kein Arbeitgeber oder geschlossen")
        elif e.evidence == "yes":
            prio = "B"
            plus.append("Website zeigt: " + ("sucht Elektroniker" if kind == "job" else "bildet aus"))
        elif e.email or e.contact_form or e.website or e.phone:
            prio = "C"
            plus.append(f"{e.type}: Initiativbewerbung")
        else:       # still a company that may hire: kept, only the way to apply is harder
            prio = "C"
            minus.append("keine Website, keine E-Mail, kein Telefon gefunden: Bewerbung per Post an die Adresse "
                         "oder persönlich vorbeigehen")
    if e.international.startswith("nein") and ME.visum:
        prio = "D"
        minus.append("Website: keine Bewerbungen aus dem Ausland")
    elif e.international and not any("Ausland" in x for x in plus):
        plus.append("Website: offen für Bewerber aus dem Ausland")
    if e.housing and not any("Wohnung" in x for x in plus):
        plus.append("Website: Hilfe bei der Wohnung")
    if e.email_dead:
        check.append("E-Mail-Domain hat keinen Mailserver")
    req = ""
    if best:
        req = " · ".join(x for x in (best.get("beruf"), best.get("arbeitszeit"), best.get("vertrag"),
                                     best.get("gehalt"), "Quereinstieg möglich" if best.get("quereinstieg") else "",
                                     "Zeitarbeit" if best.get("zeitarbeit") else "") if x)
    return {
        "prioritaet": prio, "passung": str(score),
        "passt": " · ".join(dict.fromkeys(plus)), "spricht_dagegen": " · ".join(dict.fromkeys(minus)),
        "pruefen": " · ".join(dict.fromkeys(check)), "fachrichtung": best.get("fachrichtung", "") if best else "",
        "anforderungen": req,
        **({"ad_title": best["title"], "ad_url": best["url"], "ad_start": best.get("start", "")}
           if best and best["source"] == "Arbeitsagentur" else {}),
        "referenznummer": best.get("ref", "") if best else "",
        "ba_referenznummer": best.get("ba_ref", "") if best else "",
        "alle_stellen": " ;; ".join(f"{o['level']} {o['fit']} | {o['title']} | {o['url']} | {o['source']} | "
                                    f"{o.get('ref', '')} | {o.get('ba_ref', '')}" for o in ops[:15]),
        "website_stellen": e.site_jobs,
    }


# same column names as the main list wherever the meaning is the same, so the sender reads both
STELLEN_FIELDS = ["beste_stelle", "prioritaet", "passung", "name", "stellenbezeichnung", "ad_title", "referenznummer",
                  "ba_referenznummer", "ad_url", "bewerbung_online", "email", "ad_email", "contact", "anrede",
                  "phone", "website", "address", "ort", "entfernung_km", "beruf", "fachrichtung", "passt",
                  "spricht_dagegen", "pruefen", "quereinstieg", "zeitarbeit", "arbeitszeit", "vertrag", "gehalt",
                  "ad_start", "veroeffentlicht", "quelle", "firma_offiziell", "firma_im_satz", "firmensatz",
                  "firmensatz_kurz", "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle", "satz_status",
                  "status", "status_date", "my_notes"]
STELLEN_FROM_ROW = ("email", "ad_email", "contact", "anrede", "phone", "website", "address", "firma_offiziell",
                    "firma_im_satz", "firmensatz", "firmensatz_kurz", "konkreter_aspekt", "aspekt_fakt",
                    "aspekt_quelle", "satz_status", "status", "status_date", "my_notes")


def write_openings(out: Path, emps: list[Employer], kind: str, rows: list[dict]) -> None:
    """Every single opening as its own row, best fit first: <list>_stellen.csv.
    beste_stelle = "ja" marks the one opening per company to apply for (the main list's ad);
    a company appears once with "ja", so sending only those rows never mails a company twice."""
    row_of = {(r.get("name"), r.get("address")): r for r in rows}
    lines = []
    for e in emps:
        ops = openings(e, kind)
        if not ops:
            continue
        best = min(range(len(ops)), key=lambda k: (PRIO_RANK[ops[k]["level"]], -ops[k]["fit"]))
        row = row_of.get((e.name, e.address), {})
        for k, o in enumerate(ops):
            ort = o.get("ort") or town_of(e.address)
            line = {
                "beste_stelle": "ja" if k == best else "", "prioritaet": o["level"], "passung": o["fit"],
                "name": e.name, "stellenbezeichnung": stellenbezeichnung(o["title"], ort, o.get("beruf", "")),
                "ad_title": o["title"], "referenznummer": o.get("ref", ""), "ba_referenznummer": o.get("ba_ref", ""),
                "ad_url": o["url"], "bewerbung_online": o.get("apply_url", ""),
                "ort": ort, "entfernung_km": o.get("entfernung", ""),
                "beruf": o.get("beruf", ""), "fachrichtung": o.get("fachrichtung", ""),
                "passt": " · ".join(o["plus"]), "spricht_dagegen": " · ".join(o["minus"]),
                "pruefen": " · ".join(o["check"]), "quereinstieg": "ja" if o.get("quereinstieg") else "",
                "zeitarbeit": "ja" if o.get("zeitarbeit") else "", "arbeitszeit": o.get("arbeitszeit", ""),
                "vertrag": o.get("vertrag", ""), "gehalt": o.get("gehalt", ""), "ad_start": o.get("start", ""),
                "veroeffentlicht": o.get("published", ""), "quelle": o["source"],
            }
            for f in STELLEN_FROM_ROW:
                line[f] = row.get(f, "")
            if not line["email"]:
                line["email"] = e.email
            lines.append(line)
    lines.sort(key=lambda r: (PRIO_RANK[r["prioritaet"]], -r["passung"], r["name"].lower()))
    side = out.with_name(out.stem + "_stellen.csv")
    try:
        with open(side, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=STELLEN_FIELDS, delimiter=";", extrasaction="ignore")
            w.writeheader()
            w.writerows(lines)
        log(f"wrote {len(lines)} openings, best fit first, to {side.name}")
    except PermissionError:
        log(f"WARNING: could not write {side.name} (open in Excel?)")


def town_of(address: str) -> str:
    m = re.search(r"\d{5}\s+(.+)$", address or "")
    return m.group(1) if m else ""


# --------------------------------------------------------------------------
# resume: remember what was found on each website
# --------------------------------------------------------------------------

UNREAD_NOTES = ("website not reachable", "website blocks automatic reading")
CRAWL_FIELDS = ("email", "email_source", "other_emails", "contact", "contact_source", "evidence",
                "evidence_source", "evidence_text", "international", "international_source",
                "housing", "housing_source", "contact_form", "site_jobs", "site_ausbildungen")


def crawl_with_alts(emp: Employer, fetcher: Fetcher, profile: Profile, cache: DiskCache, refresh: bool) -> None:
    """Read the website; if it does not load, try the other websites its job ads name."""
    tried = {registered_domain(urllib.parse.urlparse(emp.website).netloc)}
    while True:
        n0, gen = len(emp.notes), NET.outages
        crawl_cached(emp, fetcher, profile, cache, refresh)
        dead = any(n.startswith("website not reachable") for n in emp.notes[n0:])
        if not dead or NET.outages != gen:
            return
        nxt = next(((u, why) for u, why in emp.site_alts
                    if registered_domain(urllib.parse.urlparse(u).netloc) not in tried), None)
        if not nxt:
            return
        old = emp.website
        tried.add(registered_domain(urllib.parse.urlparse(nxt[0]).netloc))
        emp.website, emp.website_source = nxt
        emp.notes = emp.notes[:n0] + [f"{old} does not work; using {nxt[0]} from the job ad instead"]


def crawl_cached(emp: Employer, fetcher: Fetcher, profile: Profile, cache: DiskCache, refresh: bool) -> bool:
    """Crawl unless this website was already read for this profile. True if read from cache."""
    key = f"v{RESULT_VERSION}|{profile.key}|{emp.website}" + ("|facts" if COLLECT_FACTS else "") + \
        ("|berufe" if profile.key == "gastro" else "")
    hit = None if refresh else cache.get("result", key, 30 * 24 * 3600)
    if hit is None:
        before = {k: getattr(emp, k) for k in CRAWL_FIELDS}
        n0 = len(emp.notes)
        for attempt in range(3):
            gen = NET.outages
            crawl_employer(emp, fetcher, profile)
            if NET.outages == gen:
                break
            # the internet dropped while this site was read: read it again now that it is back
            # (pages already read come from memory, so this is quick)
            for k, v in before.items():
                setattr(emp, k, v)
            del emp.notes[n0:]
            emp.fact_pages = []
        found = {k: getattr(emp, k) for k in CRAWL_FIELDS
                 if getattr(emp, k) != before[k] and not k.startswith(("email", "contact", "other_emails"))}
        # remember what the website itself says (not what came from the ad)
        if emp.email and not from_ad(emp.email_source):
            found.update(email=emp.email, email_source=emp.email_source)
        if emp.contact and not from_ad(emp.contact_source):
            found.update(contact=emp.contact, contact_source=emp.contact_source)
        if emp.fact_pages:
            found["fact_pages"] = emp.fact_pages
        site_others = [e for e in emp.other_emails.split() if e not in before["other_emails"].split()]
        if site_others:
            found["other_emails"] = " ".join(site_others)
        unreachable = any(n.startswith(UNREAD_NOTES) for n in emp.notes[n0:])
        if unreachable or NET.outages != gen:
            return False   # not remembered: the next run tries this website again
        cache.put("result", key, {"found": found, "notes": emp.notes[n0:]})
        return False
    found = hit["found"]
    if found.get("email") and (not emp.email or from_ad(emp.email_source)) and not ad_mail_better(emp, found["email"]):
        set_email(emp, found["email"], found.get("email_source", emp.website), found.get("other_emails", "").split())
    elif found.get("other_emails") or found.get("email"):
        pool = emp.other_emails + " " + found.get("email", "") + " " + found.get("other_emails", "")
        emp.other_emails = " ".join(dict.fromkeys(e for e in pool.split() if e != emp.email))
    if found.get("contact") and (not emp.contact or from_ad(emp.contact_source)) and valid_contact(found["contact"]):
        set_contact(emp, found["contact"], found.get("contact_source", emp.website))
    if found.get("fact_pages"):
        emp.fact_pages = found["fact_pages"]
    for k, v in found.items():
        if k.startswith(("email", "other_emails", "contact")) or k == "fact_pages":
            continue
        if k == "evidence" or k.startswith("evidence_"):
            if emp.evidence != "yes":
                setattr(emp, k, v)
        elif not getattr(emp, k):
            setattr(emp, k, v)
    emp.notes += [n for n in hit["notes"] if not n.startswith(("ad names", "same email"))]
    return True


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def _dom(s: str) -> str:
    s = s.strip().lower()
    host = s.split("@", 1)[1] if "@" in s else urllib.parse.urlparse(s if "//" in s else "//" + s).netloc
    return registered_domain(host) if host else ""


SATZ_COLUMNS = ["firma_offiziell", "firma_im_satz", "ansprechpartner", "email_bewerbung", "bildet_aus",
                "berufe_ausbildung", "firmensatz", "firmensatz_kurz", "fakt_original", "quelle_url",
                "sicherheit", "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle", "status"]


def quick_aspect(e) -> None:
    """Elektroniker sections: {konkreter_aspekt} as soon as the company's texts are read, so
    it is in the list while the search still runs (Claude may replace it at the end)."""
    if not PROFILE_KEY.startswith("elektro") or (e.satz.get("konkreter_aspekt") or "").strip():
        return
    if any(n.startswith(("Zeitarbeit", "Personalvermittlung")) for n in e.notes) or AGENCY_RE.search(e.name):
        return
    r = firmensatz.local_aspekt(e.fact_pages + e.ad_pages)
    if r:
        e.satz = {**e.satz, **r}


def local_aspects(emps) -> None:
    """{konkreter_aspekt} written by the app itself from the website and ad texts, wherever
    Claude did not write one (no key, over the limit, or Claude found nothing)."""
    n = 0
    for e in emps:
        if e.satz == {} or (e.satz.get("konkreter_aspekt") or "").strip():
            continue          # kept from an earlier run, or Claude wrote one
        if any(n.startswith(("Zeitarbeit", "Personalvermittlung")) for n in e.notes) or AGENCY_RE.search(e.name):
            continue          # an agency's own pages say nothing about the company you would work for
        r = firmensatz.local_aspekt(e.fact_pages + e.ad_pages)
        if r:
            if e.satz.get("aspekt_fakt"):
                r["aspekt_fakt"] += f" (Claude: {e.satz['aspekt_fakt'][:120]})"
            e.satz = {**e.satz, **r}
            n += 1
    if n:
        log(f"  {n} companies got their {{konkreter_aspekt}} from the app itself (keywords of their pages)")


def write_sentences(emps, profile, out: Path, cache, run_pool, key, model, about, max_n, applied: set) -> None:
    """Write {firmensatz} and {firmensatz_kurz} for the companies you can apply to."""
    # already applied: a status in this list or (from the app) in your other lists, by domain or name
    done = set(applied)
    have_ok = set()          # written in an earlier run: kept as they are, not paid for again
    want_aspekt = profile.key.startswith("elektro")
    for row in load_existing(out).values():
        # kept only if it already has everything this section needs (older runs had no aspect)
        if row.get("satz_status") == "ok" and row.get("website") and (
                not want_aspekt or row.get("konkreter_aspekt")):
            have_ok.add(row["website"])
        if (row.get("status") or "").strip():
            for v in (row.get("email", ""), row.get("website", "")):
                if _dom(v) and _dom(v) not in FREEMAIL:
                    done.add("dom:" + _dom(v))
            if row.get("email"):
                done.add("mail:" + row["email"].lower())
            done.add("name:" + norm_name(row.get("name", "")))

    def already(e) -> bool:
        doms = {_dom(e.email), _dom(e.website)} - {""} - FREEMAIL
        return (any("dom:" + d in done for d in doms) or f"mail:{e.email.lower()}" in done
                or "name:" + norm_name(e.name) in done)

    targets = []
    for e in emps:
        # an ad can be answered online even without an e-mail address; its text is a source too
        if (not e.email or e.email_dead) and not e.ads:
            e.satz = {"satz_status": "überspringen: keine E-Mail-Adresse"}
        elif not e.website and not e.ad_pages:
            e.satz = {"satz_status": "überspringen: keine Website"}
        elif already(e):
            e.satz = {"satz_status": "überspringen: schon beworben (gleiche Firma oder Domain)"}
        elif e.website and e.website in have_ok:
            e.satz = {}
        elif not e.fact_pages and not e.ad_pages:
            e.satz = {"satz_status": "überspringen: kein lesbarer Text auf der Website (nur Bilder/JavaScript oder nicht erreichbar)"}
        elif RATE_FIT and prioritize(e, PROFILE_KIND)["prioritaet"] == "D":
            e.satz = {"satz_status": "überspringen: Priorität D (passt schlecht, siehe Passung)"}
        else:
            targets.append(e)
    if RATE_FIT:       # the openings that fit you best first
        def rank(e):
            pr = prioritize(e, PROFILE_KIND)
            return (PRIO_RANK.get(pr["prioritaet"], 9), -int(pr.get("passung") or 0), -score_employer(e))
        targets.sort(key=rank)
    else:
        targets.sort(key=lambda e: -score_employer(e))
    if not key:
        for e in targets:
            e.satz = {"satz_status": "später: Firmensätze brauchen den Anthropic-Schlüssel (Einstellungen)"}
        targets = []
    if len(targets) > max_n:
        log(f"  {len(targets) - max_n} more companies get their sentences in the next run "
            f"(at most {max_n} per search, see settings)")
        for e in targets[max_n:]:
            e.satz = {"satz_status": f"später: nächste Suche (höchstens {max_n} Firmen pro Suche, siehe Einstellungen)"}
    targets = targets[:max_n]
    if want_aspekt:
        local_aspects(emps)
    if not targets:
        return
    writer = firmensatz.Writer(key, model, about, profile.key, cache, log, aspekt=want_aspekt)
    log(f"writing 'why this company' sentences for {len(targets)} companies ({writer.model}) ...")
    status("claude", "busy", f"schreibt Firmensätze für {len(targets)} Betriebe")
    starters = {id(e): firmensatz.STARTERS[i % len(firmensatz.STARTERS)] for i, e in enumerate(targets)}

    def one(e, starter=None):
        st = starter or starters[id(e)]
        starters[id(e)] = st
        e.satz = firmensatz.to_row(writer.write(e, e.fact_pages + e.ad_pages, st), e)
    for _ in run_pool(one, targets, "Firmensätze schreiben"):
        pass
    # before saving: no company opens like one of the three before it
    last: list[str] = []
    for e in targets:
        if e.satz.get("satz_status") != "ok":
            continue
        st = firmensatz.starter_of(e.satz["firmensatz"])
        if st in last[-3:]:
            free = [x for x in firmensatz.STARTERS if x not in last[-3:]]
            one(e, free[0])
            if e.satz.get("satz_status") != "ok":
                continue
            st = firmensatz.starter_of(e.satz["firmensatz"])
        last.append(st)
    if want_aspekt:
        local_aspects(targets)
    ok = sum(1 for e in targets if e.satz.get("satz_status") == "ok")
    if writer.disabled:
        status("claude", "error", writer.disabled)
    else:
        status("claude", "ok", f"{ok} Firmensätze geschrieben, {len(targets) - ok} übersprungen")
    log(f"  {ok} sentences written, {len(targets) - ok} skipped ({writer.calls} requests, "
        f"{writer.tokens_in} input / {writer.tokens_out} output tokens)")
    # the same columns as their own file, in the order you asked for
    side = out.with_name(out.stem + "_firmensaetze.csv")
    try:
        with open(side, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["name", "website"] + SATZ_COLUMNS, delimiter=";")
            w.writeheader()
            for e in emps:
                if e.satz and (e.satz.get("satz_status") or "").startswith(("ok", "überspringen")):
                    row = {k: e.satz.get(k, "") for k in SATZ_COLUMNS[:-1]}
                    w.writerow({"name": e.name, "website": e.website, **row, "status": e.satz["satz_status"]})
    except PermissionError:
        log(f"WARNING: could not write {side.name} (open in Excel?)")


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            v = input(f"{prompt}{suffix}: ").strip()
        except EOFError:
            v = ""
        if v or default:
            return v or default
        print("Bitte einen Wert eingeben.")


def default_out(profile_key: str, place: dict) -> Path:
    return Path(f"{PROFILES[profile_key].file_prefix}_{place_slug(place)}.csv")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", choices=list(PROFILES), default="pflege", help="what to search (default pflege)")
    ap.add_argument("--city", help="German city (asked interactively if no --state/--germany)")
    ap.add_argument("--radius", type=float, help="radius in km")
    ap.add_argument("--state", choices=list(STATES), help="one Bundesland, e.g. DE-NI")
    ap.add_argument("--germany", action="store_true", help="all of Germany")
    ap.add_argument("--out", help="CSV file (default: <profile>_<place>.csv)")
    ap.add_argument("--delimiter", default=";", help="CSV delimiter (default ';' for German Excel)")
    ap.add_argument("--workers", type=int, default=0, help="websites read in parallel (default 6, 12 for big searches)")
    ap.add_argument("--max-sites", type=int, default=0, help="read at most N websites this run (0 = all)")
    ap.add_argument("--no-crawl", action="store_true", help="do not visit websites")
    ap.add_argument("--no-ads", action="store_true", help="do not use the Arbeitsagentur job search")
    ap.add_argument("--zeitarbeit", action="store_true", help="include temp agencies in ads")
    ap.add_argument("--refresh", action="store_true", help="ignore everything cached")
    ap.add_argument("--narrow", action="store_true", help="only the core tags; default is the broad search")
    ap.add_argument("--no-find-websites", action="store_true", help="do not look for missing websites")
    ap.add_argument("--google-key", default=os.environ.get("JOBFINDER_GOOGLE_KEY", ""),
                    help="optional Google Places API key: finds websites OSM does not know")
    ap.add_argument("--google-limit", type=int, default=900, help="max Google requests per month (default 900)")
    ap.add_argument("--claude-key", default=os.environ.get("ANTHROPIC_API_KEY", ""),
                    help="optional Anthropic API key: write 'why this company' sentences")
    ap.add_argument("--claude-model", default=firmensatz.DEFAULT_MODEL, help="model for the sentences")
    ap.add_argument("--satz-max", type=int, default=50, help="at most N companies get sentences per run")
    ap.add_argument("--deutsch", default="B2", choices=fitmod.LEVELS, help="your German level (for the fit score)")
    ap.add_argument("--fuehrerschein", default="unbekannt", choices=["ja", "nein", "unbekannt"],
                    help="driving licence class B")
    ap.add_argument("--abschluss", default="ausland", choices=list(fitmod.ABSCHLUSS),
                    help="your qualification: bachelor (Elektrotechnik), recognised Ausbildung, from abroad, none")
    ap.add_argument("--kein-visum", action="store_true", help="you do not need a visa / work permit")
    args = ap.parse_args(argv)
    me = fitmod.Me.from_settings({"fit_deutsch": args.deutsch, "fit_fuehrerschein": args.fuehrerschein,
                                  "fit_abschluss": args.abschluss, "fit_visum": not args.kein_visum})

    if args.germany:
        place = {"mode": "germany"}
    elif args.state:
        place = {"mode": "state", "state": args.state}
    else:
        city = args.city or ask("Stadt")
        radius = args.radius if args.radius is not None else float(ask("Radius in km", "10").replace(",", "."))
        place = {"mode": "radius", "city": city, "radius": max(0.5, min(radius, 100.0))}
    out = Path(args.out) if args.out else default_out(args.profile, place)
    try:
        run_search(args.profile, place, out, broad=not args.narrow, find_websites=not args.no_find_websites,
                   crawl=not args.no_crawl, workers=args.workers, delimiter=args.delimiter,
                   refresh=args.refresh, max_sites=args.max_sites, use_ads=not args.no_ads,
                   zeitarbeit=args.zeitarbeit, places_key=args.google_key, places_limit=args.google_limit,
                   satz_key=args.claude_key, satz_model=args.claude_model, satz_max=args.satz_max, me=me)
    except LookupError as ex:
        log(str(ex))
        return 1
    return 0


def run_search(profile_key: str, place: dict, out: Path, *, broad: bool = True, find_websites: bool = True,
               crawl: bool = True, workers: int = 0, delimiter: str = ";", refresh: bool = False,
               max_sites: int = 0, use_ads: bool = True, zeitarbeit: bool = False,
               places_key: str = "", places_limit: int = 900,
               satz_key: str = "", satz_model: str = "", satz_about: str = "", satz_max: int = 50,
               applied: set | None = None, me: fitmod.Me | None = None,
               stop: threading.Event | None = None) -> list[dict]:
    """The whole pipeline. Saves `out` while it runs; returns the final rows."""
    global TYPE_RANK, DOMAIN_GENERIC_EXTRA, DOMAIN_PREFIXES, LINK_BOOST, EMAIL_DEPT_RE, EMAIL_SCHOOL_RE, COLLECT_FACTS
    global ME, RATE_FIT, PROFILE_KIND, PROFILE_KEY
    stop = stop or threading.Event()
    COLLECT_FACTS = (bool(satz_key) or profile_key.startswith("elektro")) and crawl   # elektro: {konkreter_aspekt}
    profile = PROFILES[profile_key]
    global PROFILE_KEY
    ME, RATE_FIT, PROFILE_KIND, PROFILE_KEY = me or fitmod.Me(), profile.rate_fit, profile.kind, profile.key
    TYPE_RANK = profile.type_rank
    DOMAIN_GENERIC_EXTRA = set(profile.domain_generic)
    DOMAIN_PREFIXES = ["pflegedienst", "pflege"] if profile.key == "pflege" else (
        ["elektro", "elektrotechnik"] if profile.key.startswith("elektro") else ["hotel", "restaurant"])
    EMAIL_SCHOOL_RE = r"^bfs|pflegeschule|schule|akademie|bildungszentrum|bildung" if profile.key == "pflege" else ""
    EMAIL_DEPT_RE = {"pflege": r"pdl|pflegedienst|leitung|heimleit|einrichtung|pflege",
                     "gastro": r"leitung|hotel|restaurant|direktion|^gm$|bankett|event|veranstaltung|rezeption",
                     }.get(profile.key, r"leitung|technik|elektro|betrieb")
    LINK_BOOST = {"pflege": r"pflege", "gastro": r"restaurant|service|gastro|hotelfach|veranstaltung"}.get(
        profile.key, r"elektro")
    big = place["mode"] != "radius"
    workers = workers or (12 if big else 6)
    out = Path(out)

    def check_stop():
        if stop.is_set():
            raise Stopped()

    cache = DiskCache(CACHE_DIR)
    osm = OSMClient(cache, refresh=refresh)
    NET.stop = stop
    NET.checked_at = 0.0
    if place["mode"] == "radius":
        place = dict(place, radius=max(0.5, min(float(place["radius"]), 100.0)))
        progress("Ort suchen", 0, 1)
        status("place", "busy", f"sucht {place['city']}")
        try:
            gen = NET.outages
            try:
                geo = osm.geocode(place["city"])
            except requests.RequestException:
                if not NET.after_error(gen):
                    raise
                geo = osm.geocode(place["city"])
        except requests.RequestException as ex:
            status("place", "error", "Ortssuche nicht erreichbar. Internetverbindung prüfen.")
            raise RuntimeError(f"Nominatim: {type(ex).__name__}") from ex
        if not geo:
            status("place", "error", f"„{place['city']}“ nicht gefunden")
            raise LookupError(f"Stadt '{place['city']}' nicht gefunden.")
        status("place", "ok", geo["display_name"].split(",")[0] + " gefunden")
        place.update(lat=geo["lat"], lon=geo["lon"])
        log(f"Ort: {geo['display_name']} ({geo['lat']:.4f}, {geo['lon']:.4f}), Radius {place['radius']:g} km")
    log(f"Suche: {profile.label}, {place_label(place)}")

    # 1. OpenStreetMap ------------------------------------------------------------
    elements: dict[str, dict] = {}
    osm_failed: list[str] = []
    queries = build_queries(profile, place, broad)
    for i, (label, q) in enumerate(queries):
        check_stop()
        progress("OpenStreetMap abfragen", i, len(queries))
        try:
            data = osm.overpass(q, attempts=1 if (big and label.startswith("names")) else 3)
        except RuntimeError as ex:
            # the map servers are sometimes overloaded: keep going with what we have;
            # finished queries are cached, so the next run only repeats the failed one
            osm_failed.append(label)
            log(f"WARNING: {label} failed ({ex}); continuing without it")
            continue
        for el in data.get("elements", []):
            elements[f"{el['type']}/{el['id']}"] = el
    emps = elements_to_employers(list(elements.values()), broad, profile)
    if big and profile.key == "gastro":
        # all restaurants of a Bundesland are too many: keep those you can reach online
        emps = [e for e in emps if e.type != "Restaurant" or e.website]
    log(f"OSM ({'broad' if broad else 'narrow'} search): {len(elements)} objects, {len(emps)} relevant")
    emps = dedupe(emps)
    log(f"after removing duplicates: {len(emps)} employers")

    # 2. Arbeitsagentur ads --------------------------------------------------------
    ba_client = ba.BAClient(cache, USER_AGENT, refresh=refresh, stop=stop, net=NET)
    if not use_ads:
        status("ads", "ok", "ausgeschaltet (Einstellungen)")
    if use_ads:
        check_stop()
        status("ads", "busy", "lädt Stellenanzeigen")
        try:
            items = fetch_ads(profile, place, ba_client, zeitarbeit)
            status("ads", "ok" if ba_client.failures == 0 or items else "warn",
                   f"{len(items)} passende Anzeigen" + (f", {ba_client.failures} Anfragen fehlgeschlagen"
                                                       if ba_client.failures else ""))
            ad_emps = ads_to_employers(items, profile)
            n_before = len(emps)
            emps = merge_ads(emps, ad_emps)
            log(f"Arbeitsagentur: {len(items)} ads from {len(ad_emps)} employers; "
                f"{len(ad_emps) - (len(emps) - n_before)} matched to OSM, {len(emps) - n_before} new")
        except Stopped:
            raise
        except Exception as ex:  # the ads are a bonus; never lose the OSM results over them
            log(f"WARNING: Arbeitsagentur search failed ({type(ex).__name__}: {ex})")
            status("ads", "error", "Jobsuche der Arbeitsagentur nicht erreichbar. Die Suche läuft ohne Anzeigen weiter.")
    if osm_failed:
        if not emps:
            raise RuntimeError("OpenStreetMap-Server überlastet")
        log(f"WARNING: {len(osm_failed)} of {len(queries)} map queries failed. Start the same search again "
            f"later to add what is missing; everything else is kept.")
    write_csv(out, emps, delimiter)
    log(f"saved {len(emps)} employers to {out} (details follow)")

    def run_pool(fn, items, phase):
        done = 0
        progress(phase, 0, len(items))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = {pool.submit(fn, it): it for it in items}
            try:
                for fut in as_completed(futs):
                    it = futs[fut]
                    try:
                        fut.result()
                    except Stopped:
                        pass
                    except Exception as ex:  # one broken site must not stop the run
                        it.notes.append(f"error: {type(ex).__name__}")
                    done += 1
                    progress(phase, done, len(items))
                    yield it
                    check_stop()
            except Stopped:
                for f in futs:
                    f.cancel()
                raise

    def save_now():
        try:
            write_csv(out, emps, delimiter)
        except PermissionError:
            log("WARNING: could not save (file open in Excel?) - will try again")

    try:
        # 3. ad texts: contact person, e-mail, international/housing hints --------
        with_ads = [e for e in emps if e.ads]
        if with_ads:
            limit = 3000 if big else len(with_ads)
            log(f"reading {min(limit, len(with_ads))} ads of {len(with_ads)} employers ...")
            n = 0
            for e in run_pool(lambda e: apply_ad_details(e, ba_client, profile), with_ads[:limit],
                              "Stellenanzeigen lesen"):
                quick_aspect(e)
                n += 1
                if n % 100 == 0:
                    save_now()
            if not zeitarbeit and not profile.always_agencies:
                # the ad itself says it is a temp agency or recruiter: not the employer you want
                agency = {id(e) for e in with_ads if e.type == "Stellenanzeige" and any(
                    n.startswith(("Zeitarbeit", "Personalvermittlung")) for n in e.notes)}
                if agency:
                    emps = [e for e in emps if id(e) not in agency]
                    log(f"removed {len(agency)} temp agencies / recruiters found in the ad texts")
            for e in with_ads[limit:]:   # ads not read this time still prove hiring
                if e.evidence != "yes":
                    e.evidence, e.evidence_source = "yes", e.ads[0]["url"]
                    e.evidence_text = f"Stellenanzeige der Arbeitsagentur: {e.ads[0]['title']}"
            save_now()

        if crawl:
            fetcher = Fetcher(cache, refresh=refresh)
            fetcher.stop = stop
            prio = lambda e: (not e.ads, -max([a.get("fit", {}).get("fit", 0) for a in e.ads] or [0]),
                              e.type not in profile.priority_types, TYPE_RANK.get(e.type, 99))
            missing = sorted([e for e in emps if not e.website], key=prio)
            WebsiteFinder.reverse_budget = 300 if big else 400
            if missing and find_websites:
                cap = 1500 if big else len(missing)
                log(f"looking for websites of {min(cap, len(missing))} of {len(missing)} employers without one ...")
                finder = WebsiteFinder(cache, fetcher, refresh=refresh)
                for _ in run_pool(finder.find, missing[:cap], "Websites suchen"):
                    pass
                log(f"  found {sum(1 for e in missing if e.website)} websites")
                emps = merge_by_website(emps)
            still = [e for e in missing if not e.website]
            if still and places_key:
                pc = places.PlacesClient(places_key, places_limit, cache, CACHE_DIR, USER_AGENT, net=NET, log=log)
                left = max(0, places_limit - pc.used_this_month())
                status("google", "busy", f"sucht {min(left, len(still))} Websites bei Google")
                log(f"Google Places: looking up {len(still)} employers without website "
                    f"({pc.used_this_month()} of {places_limit} requests used this month) ...")

                def g_find(e: Employer) -> None:
                    where = e.address or e.tags.get("addr:city", "") or place.get("city", "")
                    g = pc.lookup(e.name, e.lat, e.lon, where, f"{e.osm_ids[0] if e.osm_ids else e.name}")
                    if not g:
                        return
                    if g.get("status") == "CLOSED_PERMANENTLY":
                        e.notes.append("Google: permanently closed (dauerhaft geschlossen)")
                    elif g.get("status") == "CLOSED_TEMPORARILY":
                        e.notes.append("Google: temporarily closed")
                    if g.get("website") and registered_domain(urllib.parse.urlparse(g["website"]).netloc) \
                            not in UMBRELLA_DOMAINS | JOBBOARD_DOMAINS:
                        e.website, e.website_source = normalize_website(g["website"]), "Google Places"
                        e.notes = [n for n in e.notes if not n.startswith("no website")]
                    if g.get("phone") and not e.phone:
                        e.phone = g["phone"]
                    if g.get("address") and not e.address:
                        e.address = g["address"].replace(", Deutschland", "")
                for _ in run_pool(g_find, still, "Google Places"):
                    pass
                found_g = sum(1 for e in still if e.website)
                if pc.disabled:
                    status("google", "error", pc.disabled)
                else:
                    status("google", "ok", f"{found_g} Websites gefunden, {pc.used_this_month()} von "
                                           f"{places_limit} Abfragen diesen Monat")
                log(f"  Google Places: {found_g} websites found ({pc.asked} new requests)")
                emps = merge_by_website(emps)
            for e in emps:
                if not e.website and not any(n.startswith("no website") for n in e.notes):
                    e.notes.append("no website in OSM")
            todo = sorted([e for e in emps if e.website], key=prio)
            if max_sites:
                todo = todo[:max_sites]
            log(f"visiting {len(todo)} websites ({workers} in parallel, {SITE_MIN_INTERVAL}s between "
                f"requests per host, robots.txt respected; websites read before are taken from memory) ...")
            n = bad = 0
            status("web", "busy", f"liest {len(todo)} Websites")
            for e in run_pool(lambda emp: crawl_with_alts(emp, fetcher, profile, cache, refresh), todo,
                              "Websites lesen"):
                if e.fact_pages and (e.satz.get("aspekt_fakt") or "").startswith("automatisch aus den Texten"):
                    e.satz = {}       # now with the website's pages, not only the ad
                quick_aspect(e)
                n += 1
                bad += any(x.startswith(UNREAD_NOTES) for x in e.notes)
                if n >= 8 and bad == n:
                    status("web", "error", f"Keine der {n} Websites erreichbar. Internetverbindung prüfen.")
                else:
                    status("web", "warn" if bad > n / 2 and n >= 8 else "ok",
                           f"{n - bad} von {n} gelesen" + (f", {bad} nicht lesbar" if bad else ""))
                log(f"  [{n}/{len(todo)}] {e.name[:50]:50} email={'yes' if e.email else '-':3} "
                    f"trains={e.evidence}")
                if n % 25 == 0:
                    save_now()

        # e-mail mapped in OpenStreetMap: used when the website names none
        for e in emps:
            if not e.email and e.osm_email:
                e.email, e.email_source = e.osm_email.split(";")[0].strip().lower(), "OpenStreetMap (map entry)"
            elif e.osm_email and e.osm_email.lower() not in (e.email + " " + e.other_emails):
                e.other_emails = " ".join(dict.fromkeys([*e.other_emails.split(), e.osm_email.split(";")[0].lower()]))
        # does each address's domain take mail at all? (DNS lookup only)
        with_mail = [e for e in emps if e.email]
        if with_mail:
            log(f"checking that the {len(with_mail)} e-mail domains can receive mail ...")
            mc = MailCheck(cache)
            for _ in run_pool(mc.check, with_mail, "E-Mail-Adressen prüfen"):
                pass
            dead = sum(1 for e in with_mail if e.email_dead)
            if dead:
                log(f"  {dead} addresses cannot receive mail (see notes)")

        # "why this company": facts from the website as sentences for Anschreiben and e-mail
        if COLLECT_FACTS:
            write_sentences(emps, profile, out, cache, run_pool, satz_key, satz_model, satz_about, satz_max,
                            applied or set())
    finally:
        # employers sharing one application address are one Betrieb for HR
        by_mail: dict[str, list[Employer]] = {}
        for e in emps:
            if e.email:
                by_mail.setdefault(e.email, []).append(e)
        for group in by_mail.values():
            if 1 < len(group) <= 20:
                for e in group:
                    others = ", ".join(o.name for o in group if o is not e)
                    e.notes.append(f"same email as: {others}")
        save_now()   # also when stopped: everything found so far is kept

    rows = write_csv(out, emps, delimiter)
    if RATE_FIT:
        write_openings(out, emps, profile.kind, rows)
        by = {k: sum(1 for r in rows if r.get("prioritaet") == k) for k in "ABCD"}
        log(f"priority: A (sehr passend) {by['A']}, B {by['B']}, C {by['C']}, D (schwierig) {by['D']}")
    n_mail = sum(1 for r in rows if r["email"])
    n_ev = sum(1 for r in rows if r["evidence"] == "yes")
    log(f"wrote {len(rows)} rows to {out} ({n_mail} with email, {n_ev} with evidence)")
    progress("Fertig", 1, 1)
    return rows


if __name__ == "__main__":
    sys.exit(main())
