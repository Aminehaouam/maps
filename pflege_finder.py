#!/usr/bin/env python3
"""
pflege_finder.py - find possible employers for an Ausbildung als
Pflegefachmann/Pflegefachfrau (generalistische Pflegeausbildung) around a
German city, for Initiativbewerbungen.

Pipeline
  1. Ask for a city and a radius (or take --city / --radius).
  2. Geocode the city with Nominatim, then query OpenStreetMap through the
     Overpass API for hospitals, nursing homes, assisted living and
     ambulante Pflegedienste. All API answers are cached on disk and the
     APIs' rate limits are respected.
  3. Remove duplicates (same facility mapped twice, node + building, ...).
  4. Visit each employer's own website (start page, Impressum, Kontakt,
     Karriere, Ausbildung) and record the published e-mail, a contact
     person and whether they mention training Pflegefachleute - each with
     the URL it was found on. E-mails are only ever copied from the site,
     never guessed or built from a pattern.
  5. Write a CSV. Values in the "status" column are kept on later runs.

Only the standard library plus requests and beautifulsoup4 are needed.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import gzip
import hashlib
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

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

USER_AGENT = "PflegeAusbildungFinder/1.0 (research tool for job applications; python-requests)"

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
        return Path(base) / "PflegeFinder" / "cache"
    return Path(__file__).with_name(".cache")


CACHE_DIR = Path(os.environ.get("PFLEGE_CACHE", _default_cache_dir()))
API_CACHE_TTL = 7 * 24 * 3600      # Overpass / Nominatim answers
HTTP_CACHE_TTL = 14 * 24 * 3600    # employer web pages

NOMINATIM_MIN_INTERVAL = 1.1       # Nominatim policy: max 1 request/second
SITE_MIN_INTERVAL = 1.5            # politeness delay per website host
MAX_PAGES_PER_SITE = 10
MAX_BYTES = 3_000_000

CSV_FIELDS = [
    "name", "type", "address", "website", "email", "contact", "trains", "status",
    "match", "email_source", "contact_source", "trains_source", "trains_evidence",
    "website_source", "other_emails", "osm_email", "phone", "notes", "osm_ids", "lat", "lon",
]

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

# The desktop app sets these to show messages and progress in its window.
LOG_HOOK = None        # callable(str)
PROGRESS_HOOK = None   # callable(phase: str, done: int, total: int)


def log(msg: str) -> None:
    if LOG_HOOK:
        LOG_HOOK(msg)
    else:
        print(msg, file=sys.stderr, flush=True)


def progress(phase: str, done: int, total: int) -> None:
    if PROGRESS_HOOK:
        PROGRESS_HOOK(phase, done, total)


class Stopped(Exception):
    """Raised when the user presses Stop in the app."""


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

    def overpass(self, query: str) -> dict:
        key = re.sub(r"\s+", " ", query.strip())
        if not self.refresh:
            hit = self.cache.get("overpass", key, API_CACHE_TTL)
            if hit is not None:
                log("Overpass: using cached result")
                return hit
        last_err = None
        for attempt in range(3):
            for ep in OVERPASS_ENDPOINTS:
                try:
                    log(f"Overpass: querying {urllib.parse.urlparse(ep).netloc} ...")
                    r = self.s.post(ep, data={"data": query}, timeout=240)
                except requests.RequestException as e:
                    last_err = f"{ep}: {type(e).__name__}"
                    continue
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    data = r.json()
                    remark = data.get("remark", "")
                    if "runtime error" in remark.lower():
                        last_err = f"{ep}: {remark[:120]}"
                        continue
                    self.cache.put("overpass", key, data)
                    return data
                if r.status_code in (429, 504):
                    # rate-limited or overloaded: honour Retry-After, try next mirror
                    ra = r.headers.get("Retry-After")
                    pause = min(int(ra), 60) if ra and ra.isdigit() else 10
                    log(f"Overpass: {r.status_code} from {ep}, pausing {pause}s")
                    time.sleep(pause)
                last_err = f"{ep}: HTTP {r.status_code}"
            time.sleep(15 * (attempt + 1))
        raise RuntimeError(f"All Overpass endpoints failed (last: {last_err})")


AMBULANT_NAME_RE = (
    "Pflegedienst|Sozialstation|Diakoniestation|Krankenpflege|ambulante Pflege|"
    "Ambulanter Dienst|Pflegeteam|Hauskrankenpflege|Pflegestation|Seniorenpflege|"
    "Intensivpflege|Heimbeatmung|Pflege daheim|Pflege zu Hause|Pflegeservice"
)
# --broad (default): names of facilities that may be mapped without a usable tag
BROAD_NAME_RE = (
    "Altenheim|Altenpflege|Altenzentrum|Altersheim|Seniorenheim|Seniorenzentrum|Seniorenresidenz|"
    "Seniorenstift|Seniorenwohn|Seniorenhaus|Seniorendomizil|Seniorenpark|Pflegeheim|Pflegezentrum|"
    "Pflegeeinrichtung|Pflegewohn|Pflegehaus|Pflegestift|Wohnstift|Hospiz|Tagespflege|Kurzzeitpflege|"
    "Klinik|Krankenhaus|Spital|Rehazentrum|Reha-Zentrum|Rehabilitationszentrum|Wohnpflege|Pflegeheimat"
)
# never employers for this Ausbildung, even if the name matches
NAME_EXCLUDE_RE = re.compile(
    r"tierklinik|tierarzt|kleintier|pferdeklinik|zahn|kieferorthop|schönheit|beauty|kosmetik|"
    r"haarklinik|autoklinik|kfz|fahrrad|handy|computer|puppen|sanitätshaus|rehatechnik|reha-technik|"
    r"rehasport|reha-sport|orthopädie-?technik|physiotherap|ergotherap|logopäd|apotheke|"
    r"parkplatz|parkhaus|haltestelle|kita\b|kindergarten|kindertages|grundschule|gymnasium|"
    r"jugendhilfe|kinderheim|klinikstra|krankenhausstra|klinikweg|hotel|restaurant|café|cafe\b|"
    r"friedhof|kapelle|kirche\b|sparkasse|volksbank|bank\b|geldautomat|feuerwehr|polizei|forschung|"
    r"labor\b|hörsaal|mensa|hospital|car ästhetik|fahrzeug|aufbereitung|\bmvz\b|ärztehaus|"
    r"praxis\b|praxisgemeinschaft|augenlaser|laserzentrum|radiolog|nuklearmed|werkstätte|werkstatt|"
    r"druckerei|begegnungsstätte|altentagesstätte|seniorentreff|\btreff\b|"
    r"\bauto|car[- ]?(?:cosmetic|care|clean)|fahrzeugpflege|textilpflege|hautpflege|fußpflege|"
    r"nagelpflege|tierpflege|hundepflege|pferdepflege|gartenpflege|grabpflege|gebäudepflege|"
    r"baumpflege|landschaftspflege|denkmalpflege|rasenpflege|bodenpflege",
    re.I)
NOT_ELDERLY = {"child", "children", "juvenile", "youth", "orphan", "family", "migrant", "refugee",
               "homeless", "drug_addicted", "victim"}


def build_queries(lat: float, lon: float, radius_m: int, broad: bool) -> list[tuple[str, str]]:
    """Return (label, query) pairs. Tag query and name query are separate so that a
    slow name search on a big radius cannot cost the tag results."""
    a = f"(around:{radius_m},{lat:.6f},{lon:.6f})"
    tag_filters = [
        '["amenity"="hospital"]', '["amenity"="nursing_home"]',
        '["social_facility"="nursing_home"]', '["social_facility"="assisted_living"]',
        '["social_facility"="ambulatory_care"]', '["social_facility"="outreach"]',
        '["healthcare"="nurse"]', '["healthcare"="home_care"]', '["healthcare"="nursing"]',
    ]
    if broad:
        tag_filters += [
            '["healthcare"="hospital"]', '["amenity"="clinic"]', '["healthcare"="clinic"]',
            '["healthcare"="rehabilitation"]', '["healthcare"="hospice"]', '["amenity"="hospice"]',
            '["social_facility"="hospice"]', '["social_facility"="day_care"]',
            '["social_facility"="group_home"]', '["social_facility:for"="senior"]',
            '["social_facility:for"="disabled"]', '["social_facility:for"="mental_health"]',
            '["social_facility:for"="ill"]',
        ]
    body = "\n".join(f"  nwr{a}{f};" for f in tag_filters)
    queries = [("tags", f"[out:json][timeout:240];\n(\n{body}\n);\nout center tags;\n")]
    name_re = AMBULANT_NAME_RE + ("|" + BROAD_NAME_RE if broad else "")
    queries.append(("names", f'[out:json][timeout:240];\n(\n  nwr{a}["name"~"{name_re}",i];\n'
                             f'  nwr{a}["operator"~"{AMBULANT_NAME_RE}",i]["amenity"];\n);\nout center tags;\n'))
    return queries


_AMB_RE = re.compile(AMBULANT_NAME_RE, re.I)
_BROAD_RE = re.compile(BROAD_NAME_RE, re.I)
_NOT_A_PLACE = ("highway", "railway", "public_transport", "route", "boundary", "landuse", "natural",
                "waterway", "place")
_IRRELEVANT_HC = {"pharmacy", "doctor", "dentist", "physiotherapist", "optometrist", "psychotherapist",
                  "laboratory", "blood_donation", "sample_collection", "speech_therapist",
                  "occupational_therapist", "podiatrist", "alternative", "audiologist"}
_BUSINESS_KEYS = ("amenity", "office", "healthcare", "social_facility", "addr:street", "website",
                  "contact:website", "building", "phone", "contact:phone")
# a name match in the broad search must also carry a care-type tag (a bank or
# bus stop called "Klinikum" must not get in)
_CARE_AMENITY = {"hospital", "clinic", "nursing_home", "social_facility", "hospice", "social_centre"}
_NOT_CARE_SF = {"workshop", "food_bank", "soup_kitchen", "shelter", "clothing_bank", "dairy_kitchen"}
_SENIOR_CARE_NAME = re.compile(r"senior|alten|pflege|demenz|betreut|wohngemeinschaft|\bwg\b", re.I)
_SCHOOL_NAME = re.compile(r"schule|akademie|bildungszentrum|bildungsinstitut|campus", re.I)


def classify(tags: dict, broad: bool = True) -> tuple[str, str] | None:
    """Return (employer type, match reason), or None if not relevant.
    The reason starts with 'core:' (the tags asked for) or 'broad:' (extra rules)."""
    if any(k in tags for k in _NOT_A_PLACE):
        return None
    if tags.get("disused") == "yes" or tags.get("abandoned") == "yes" or "disused:amenity" in tags:
        return None
    name = tags.get("name", "") or tags.get("operator", "")
    if NAME_EXCLUDE_RE.search(name):
        return None
    am = tags.get("amenity", "")
    sf = tags.get("social_facility", "")
    hc = tags.get("healthcare", "")
    sf_for = set(re.split(r"[;, ]+", tags.get("social_facility:for", "").lower())) - {""}
    if hc in _IRRELEVANT_HC or am in ("pharmacy", "doctors", "dentist", "parking", "school", "kindergarten"):
        return None
    if sf in _NOT_CARE_SF:
        return None

    # --- the tags you asked for ---------------------------------------------
    if am == "hospital":
        return "Krankenhaus", "core: amenity=hospital"
    if am == "nursing_home":
        return "Pflegeheim", "core: amenity=nursing_home"
    if sf == "nursing_home":
        return "Pflegeheim", "core: social_facility=nursing_home"
    if sf == "ambulatory_care":
        return "Ambulanter Pflegedienst", "core: social_facility=ambulatory_care"
    if hc in ("nurse", "home_care", "nursing"):
        return "Ambulanter Pflegedienst", f"core: healthcare={hc}"
    if sf == "outreach" and _AMB_RE.search(name):
        return "Ambulanter Pflegedienst", "core: social_facility=outreach + care name"
    if sf == "assisted_living":
        return "Betreutes Wohnen", "core: social_facility=assisted_living"
    if _AMB_RE.search(name) and any(k in tags for k in _BUSINESS_KEYS):
        return "Ambulanter Pflegedienst", f"core: name~{_AMB_RE.search(name).group(0)}"
    if not broad:
        return None

    # --- broad search ------------------------------------------------------
    if _SCHOOL_NAME.search(name):
        # Pflegeschulen are not the Ausbildungsbetrieb, but know who trains
        if _SENIOR_CARE_NAME.search(name) or re.search(r"kranken|gesundheit", name, re.I):
            return "Pflegeschule (kein Arbeitgeber)", "broad: Pflegeschule"
        return None
    if hc == "hospital":
        return "Krankenhaus", "broad: healthcare=hospital"
    if hc == "rehabilitation":
        return "Rehaklinik", "broad: healthcare=rehabilitation"
    if "hospice" in (hc, am, sf):
        return "Hospiz", "broad: hospice"
    if am == "clinic" or hc == "clinic":
        typ = "Rehaklinik" if re.search(r"reha", name, re.I) else "Klinik"
        return typ, f"broad: {'amenity' if am == 'clinic' else 'healthcare'}=clinic"
    if sf_for & NOT_ELDERLY and not (sf_for & {"senior", "disabled", "ill", "mental_health"}):
        return None
    senior = "senior" in sf_for or bool(_SENIOR_CARE_NAME.search(name))
    if sf == "day_care":
        # Tagespflege is a teilstationäre Pflegeeinrichtung; other day centres are not
        if senior or not sf_for:
            return "Tagespflege", "broad: social_facility=day_care"
        return None
    if sf == "group_home":
        # only care/senior group homes; Eingliederungshilfe alone cannot be Ausbildungsbetrieb
        if senior or sf_for & {"ill"}:
            return "Pflege-Wohngemeinschaft", "broad: social_facility=group_home (senior/care)"
        return None
    if "senior" in sf_for and (am == "social_facility" or sf):
        return "Senioreneinrichtung", "broad: social_facility:for=senior"
    m = _BROAD_RE.search(name)
    care_tagged = am in _CARE_AMENITY or (hc and hc not in _IRRELEVANT_HC) or sf or \
        tags.get("office") in ("association", "ngo", "company", "charity", "healthcare") or \
        tags.get("building") in ("hospital", "nursing_home", "retirement_home")
    if m and care_tagged and not tags.get("building:part"):
        word = m.group(0).lower()
        if "hospiz" in word:
            typ = "Hospiz"
        elif "tagespflege" in word:
            typ = "Tagespflege"
        elif re.search(r"klinik|krankenhaus|spital", word):
            typ = "Klinik"
        elif "reha" in word:
            typ = "Rehaklinik"
        else:
            typ = "Pflegeheim"
        return typ, f"broad: name~{m.group(0)}"
    return None


# --------------------------------------------------------------------------
# employers + dedupe
# --------------------------------------------------------------------------

TYPE_RANK = {"Krankenhaus": 0, "Pflegeheim": 1, "Ambulanter Pflegedienst": 2, "Klinik": 3,
             "Rehaklinik": 4, "Hospiz": 5, "Tagespflege": 6, "Pflege-Wohngemeinschaft": 7,
             "Betreutes Wohnen": 8, "Senioreneinrichtung": 9, "Pflegeschule (kein Arbeitgeber)": 10}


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
    email: str = ""
    email_source: str = ""
    other_emails: str = ""
    contact: str = ""
    contact_source: str = ""
    trains: str = "unknown"
    trains_source: str = ""
    trains_evidence: str = ""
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


def elements_to_employers(elements: list, broad: bool) -> list[Employer]:
    out = []
    for el in elements:
        tags = el.get("tags") or {}
        hit = classify(tags, broad)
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
    for i in range(n):
        for j in range(i + 1, n):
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
            try:
                r = self._session().get(url, timeout=20, stream=True, allow_redirects=True)
                ctype = r.headers.get("content-type", "")
                body = b""
                if r.status_code == 200 and ("html" in ctype or "text/plain" in ctype or not ctype):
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
                self.host_last[host] = time.time()
                return {"url": url, "final_url": url, "status": 0, "ctype": "",
                        "text": "", "error": type(e).__name__}

    stop: threading.Event | None = None   # set by run_search: Stopp in the app

    def get(self, url: str) -> dict:
        if self.stop is not None and self.stop.is_set():
            raise Stopped()
        if not self.refresh:
            hit = self.cache.get("http", url, HTTP_CACHE_TTL)
            if hit is not None:
                return hit
        res = self._raw_get(url)
        if res["status"] != 0 and res["status"] != 429:
            self.cache.put("http", url, res)
        return res

    def allowed(self, url: str) -> bool:
        p = urllib.parse.urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        with self.meta_lock:
            known = base in self.robots
        if not known:
            res = self.get(base + "/robots.txt")
            rp = urllib.robotparser.RobotFileParser()
            if res["status"] in (401, 403):
                rp.disallow_all = True
            elif res["status"] == 200 and "<html" not in res["text"][:500].lower():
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
BAD_EMAIL_DOM = ("example.", "sentry", "wixpress", "domain.", "email.de", "beispiel", "muster")

LINK_KEYWORDS = [
    (r"ausbildung|azubi|pflegeschule|generalistik|pflegefach", 10),
    (r"karriere|jobs?\b|stellen|bewerb|arbeiten-bei|mitarbeit|personal", 8),
    (r"impressum|imprint", 7),
    (r"kontakt|contact|ansprechpartner|team", 5),
]
FALLBACK_PATHS = ["/impressum", "/kontakt", "/karriere", "/ausbildung"]

# "Pflegefachkraft" alone is a job title for already trained staff, so it only
# counts as "Ausbildung zur Pflegefachkraft"; bare "Pflegeausbildung" is often
# just a menu entry, so every term also needs a separate training word nearby.
TRAIN_TERM = (r"pflegefach\s*-?\s*(?:mann|frau|leute|person|männer|frauen)"
              r"|generalistisch\w*\s+(?:pflege)?ausbildung|generalistik"
              r"|ausbildung\w*[^.]{0,40}?\bpflegefachkraft\b(?!\w*\s*(?:m/w|w/m))")
TRAIN_CONTEXT = r"ausbildung|azubi|auszubildend|ausbildungsplatz|ausbildungsstart|ausbildungsbeginn|lehrstelle|pflegeschule|berufsfachschule"
TRAIN_RE = re.compile(TRAIN_TERM, re.I)
TRAIN_CTX_RE = re.compile(TRAIN_CONTEXT, re.I)

ROLE_WORDS = [
    ("Praxisanleitung", r"praxisanleit\w*"),
    ("Ausbildungsleitung", r"ausbildungs(?:leitung|leiter\w*|koordinat\w*|beauftragt\w*)"),
    ("Pflegedienstleitung", r"pflegedienstleit\w*|\bpdl\b"),
    ("Personalabteilung", r"personal(?:abteilung|leitung|leiter\w*|referent\w*|wesen|management)|recruit\w*|human resources"),
    ("Einrichtungsleitung", r"einrichtungsleit\w*|heimleit\w*|hausleit\w*|standortleit\w*"),
    ("Ansprechpartner", r"ansprechpart\w*|ihr\w*\s+kontakt|bewerbungen\s+(?:bitte\s+)?an"),
    ("Pflegedirektion", r"pflegedirekt\w*"),
    ("Geschäftsführung", r"geschäftsführ\w*|vorstand|inhaber\w*"),
]
ROLE_PRIORITY = {r: i for i, (r, _) in enumerate(ROLE_WORDS)}
NAME_TOKEN = r"[A-ZÄÖÜ][a-zäöüßéè]+(?:-[A-ZÄÖÜ][a-zäöüßéè]+)?"
# names never span a line break: only spaces between the parts
PERSON_RE = re.compile(
    rf"\b(Frau|Herr|Herrn)[ ]+((?:(?:Dr|Prof)\.[ ]*(?:med\.[ ]*)?)?(?:{NAME_TOKEN}[ ]+){{0,2}}{NAME_TOKEN})(?![\w-])")
PLAIN_NAME_RE = re.compile(
    rf"^[ ]*[:\-–]?[ \n]*((?:(?:Dr|Prof)\.[ ]*)?{NAME_TOKEN}(?:[ ]+{NAME_TOKEN}){{1,2}})[ ]*(?:\n|$|,|\|)")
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


def plausible_name(person: str) -> bool:
    words = [w for w in re.split(r"[ .]+", person) if w and w not in ("Dr", "Prof", "med", "Frau", "Herr")]
    if not words or len(words) > 3:
        return False
    for w in words:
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


def deobfuscate(text: str) -> str:
    t = re.sub(r"\s*[\(\[\{<]\s*(?:at|ät|@)\s*[\)\]\}>]\s*", "@", text, flags=re.I)
    t = re.sub(r"\s*[\(\[\{<]\s*(?:dot|punkt)\s*[\)\]\}>]\s*", ".", t, flags=re.I)
    t = re.sub(r"(\w)\s+@\s+(\w)", r"\1@\2", t)
    return t


def extract_emails(html: str, soup: BeautifulSoup, text: str) -> list[str]:
    found = []
    for a in soup.find_all("a", href=True):
        h = a["href"].strip()
        if h.lower().startswith("mailto:"):
            addr = urllib.parse.unquote(h[7:].split("?")[0]).strip()
            found += EMAIL_RE.findall(addr)
    for el in soup.select("[data-cfemail]"):
        found += EMAIL_RE.findall(decode_cfemail(el.get("data-cfemail", "")))
    found += EMAIL_RE.findall(deobfuscate(text))
    out, seen = [], set()
    for e in found:
        e = e.strip(".").lower()
        if e.endswith(BAD_EMAIL_END) or any(b in e.split("@")[1] for b in BAD_EMAIL_DOM):
            continue
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


def score_email(email: str, site_dom: str, page_kind: str) -> int:
    local, dom = email.split("@", 1)
    s = 0
    if re.search(r"bewerb|karriere|jobs?$|^job|personal|ausbildung|azubi|recruit|^hr$|stellen", local):
        s += 50
    elif re.search(r"pdl|pflegedienst|leitung|heimleit|einrichtung|pflege", local):
        s += 30
    elif re.search(r"^(info|kontakt|contact|mail|post|office|verwaltung|empfang|zentrale)", local):
        s += 15
    if re.search(r"datenschutz|dsb|privacy|webmaster|presse|press|noreply|no-reply|abuse|marketing|rechnung|buchhaltung", local):
        s -= 60
    if registered_domain(dom) == site_dom:
        s += 25
    s += {"ausbildung": 8, "karriere": 6, "kontakt": 3, "impressum": 2}.get(page_kind, 0)
    return s


def page_kind(url: str, link_text: str = "") -> str:
    s = (url + " " + link_text).lower()
    for kind, pat in (("ausbildung", r"ausbildung|azubi|pflegeschule|generalistik"),
                      ("karriere", r"karriere|jobs?|stellen|bewerb|personal"),
                      ("impressum", r"impressum|imprint"),
                      ("kontakt", r"kontakt|contact|ansprech")):
        if re.search(pat, s):
            return kind
    return "start"


def find_trains(text: str) -> str:
    """Return a short evidence snippet if the page mentions training Pflegefachleute."""
    for m in TRAIN_RE.finditer(text):
        lo, hi = max(0, m.start() - 150), min(len(text), m.end() + 150)
        window = text[lo:m.start()] + " | " + text[m.end():hi]
        term = m.group(0).lower()
        # "abgeschlossene Ausbildung als Pflegefachkraft" is a hiring requirement
        if re.search(r"abgeschlossen|voraussetzung|examiniert|qualifikation als|erfolgreich", text[max(0, m.start() - 60):m.end()], re.I):
            continue
        strong = term.startswith("ausbildung") or "generalist" in term
        if strong or TRAIN_CTX_RE.search(window):
            snip = text[max(0, m.start() - 90):m.end() + 90].replace("\n", " ")
            return re.sub(r"\s+", " ", snip).strip()
    return ""


def find_contacts(text: str) -> list[tuple[int, str]]:
    """Return (priority, 'Name (Rolle)') candidates found near role words."""
    results = []
    for role, pat in ROLE_WORDS:
        for m in re.finditer(pat, text, re.I):
            after = text[m.end():m.end() + 160]
            before = text[max(0, m.start() - 100):m.start()]
            person = None
            pm = PERSON_RE.search(after)
            if pm and pm.start() < 120:
                person = f"{pm.group(1).replace('Herrn', 'Herr')} {pm.group(2)}"
            else:
                nm = PLAIN_NAME_RE.match(after)
                if nm:
                    person = nm.group(1)
                else:
                    pb = list(PERSON_RE.finditer(before))
                    if pb and len(before) - pb[-1].end() < 40:
                        person = f"{pb[-1].group(1).replace('Herrn', 'Herr')} {pb[-1].group(2)}"
            if person and plausible_name(person):
                results.append((ROLE_PRIORITY[role], f"{person} ({role})"))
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
        for pat, w in LINK_KEYWORDS:
            if re.search(pat, hay):
                score = max(score, w)
        if re.search(r"pflege", hay) and score:
            score += 2
        if score and (url not in out or out[url][0] < score):
            out[url] = (score, url, txt)
    return sorted(out.values(), key=lambda x: -x[0])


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


def domain_candidates(name: str, city: str) -> list[str]:
    words = [w for w in norm_name(name).split() if w not in DOMAIN_STOP]
    distinct = [w for w in words if w not in DOMAIN_GENERIC and len(w) >= 3 and not w.isdigit()]
    if not distinct:
        return []          # e.g. just "Diakoniestation": any hit would be someone else's site
    generic = [w for w in words if w in DOMAIN_GENERIC]
    d = distinct[:3]
    cands = ["-".join(words[:5]), "".join(words[:5]), "-".join(d), "".join(d)]
    for g in (generic[:1] or []) + ["pflegedienst", "pflege"]:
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
                r = self.s.get("https://www.wikidata.org/w/api.php", timeout=30, params={
                    "action": "wbgetentities", "ids": qid, "props": "claims", "format": "json"})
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

    def verify(self, emp: Employer, url: str) -> str:
        """Return why the site belongs to this employer, or '' if it cannot be shown.
        The employer's postcode plus street (or plus its distinctive name) must be on
        the start page or the Impressum/Kontakt page."""
        pc = emp.tags.get("addr:postcode", "").strip()
        street = _norm_text(emp.tags.get("addr:street", "")).strip()
        distinct = [w for w in norm_name(emp.name).split() if w not in DOMAIN_GENERIC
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
        # 3. domain check: try obvious .de domains, accept only if the site shows
        #    this employer's postcode and street. Nothing is accepted on the name alone.
        if not t.get("addr:postcode") and not emp.phone:
            emp.notes.append("no website found (no postcode/phone in OSM to verify a domain)")
            return
        for dom in domain_candidates(emp.name, t.get("addr:city", "")):
            key = f"{dom}|{emp.osm_ids[0]}"
            hit = None if self.refresh else self.cache.get("sitecheck", key, HTTP_CACHE_TTL * 2)
            if hit is None:
                why = ""
                for url in (f"https://{dom}/", f"https://www.{dom}/"):
                    why = self.verify(emp, url)
                    if why:
                        break
                hit = {"url": url if why else "", "why": why}
                self.cache.put("sitecheck", key, hit)
            if hit["why"]:
                emp.website, emp.website_source = hit["url"], f"domain check: {hit['why']}"
                return
        emp.notes.append("no website found (OSM, Wikidata, domain check)")


def crawl_employer(emp: Employer, fetcher: Fetcher) -> None:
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
    if first["status"] != 200 or not first["text"]:
        # try http/https or root page
        alt = start.replace("https://", "http://", 1) if start.startswith("https://") else start
        root = f"{p0.scheme}://{p0.netloc}/"
        for u in dict.fromkeys([root, alt]):
            if u != start and fetcher.allowed(u):
                first = fetcher.get(u)
                if first["status"] == 200 and first["text"]:
                    break
    if first["status"] != 200 or not first["text"]:
        emp.notes.append(f"website not reachable ({first.get('error') or first['status']})")
        return
    # follow redirects to a new domain (e.g. old domain -> Träger domain)
    final_dom = registered_domain(urllib.parse.urlparse(first["final_url"]).netloc)
    if final_dom != site_dom:
        emp.notes.append(f"website redirects to {final_dom}")
        site_dom = final_dom

    queue: list[tuple[int, str, str]] = [(100, first["final_url"], "")]
    visited: set[str] = set()
    emails: dict[str, tuple[int, str]] = {}
    contacts: list[tuple[int, int, str, str]] = []
    pages = 0
    fallback_added = False

    while queue and pages < MAX_PAGES_PER_SITE:
        queue.sort(key=lambda x: -x[0])
        _, url, ltxt = queue.pop(0)
        key = url.rstrip("/").lower()
        if key in visited:
            continue
        visited.add(key)
        if url != first["final_url"]:
            if not fetcher.allowed(url):
                continue
            res = fetcher.get(url)
        else:
            res = first
        if res["status"] != 200 or not res["text"]:
            continue
        pages += 1
        visited.add(res["final_url"].rstrip("/").lower())
        src = res["final_url"]
        kind = page_kind(src, ltxt)
        soup = BeautifulSoup(res["text"], "html.parser")
        links = collect_links(soup, src, site_dom)
        text = page_text(soup)

        for e in extract_emails(res["text"], soup, text):
            sc = score_email(e, site_dom, kind)
            if e not in emails or emails[e][0] < sc:
                emails[e] = (sc, src)

        kind_bonus = {"ausbildung": 0, "karriere": 1, "kontakt": 2, "start": 3, "impressum": 4}[kind]
        for prio, c in find_contacts(text):
            contacts.append((prio, kind_bonus, c, src))

        if emp.trains != "yes":
            ev = find_trains(text)
            if ev:
                emp.trains, emp.trains_source, emp.trains_evidence = "yes", src, ev[:240]

        for sc, u, t in links:
            if u.rstrip("/").lower() not in visited:
                queue.append((sc, u, t))
        if not fallback_added and pages == 1:
            fallback_added = True
            root = f"{urllib.parse.urlparse(src).scheme}://{urllib.parse.urlparse(src).netloc}"
            have = " ".join(u for _, u, _ in links).lower()
            for path in FALLBACK_PATHS:
                if path.strip("/") not in have:
                    queue.append((1, root + path, ""))

    if emails:
        ranked = sorted(emails.items(), key=lambda kv: -kv[1][0])
        best, (score, src) = ranked[0]
        if score > -30:
            emp.email, emp.email_source = best, src
        emp.other_emails = " ".join(e for e, _ in ranked[1:6])
    if contacts:
        contacts.sort(key=lambda c: (c[0], c[1]))
        emp.contact, emp.contact_source = contacts[0][2], contacts[0][3]
    emp.notes.append(f"{pages} pages checked")


# --------------------------------------------------------------------------
# CSV with status preservation
# --------------------------------------------------------------------------

def row_key(row: dict) -> str:
    return (row.get("osm_ids") or "").split(" ")[0] or norm_name(row.get("name", "")) + "|" + row.get("address", "")


def load_existing(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.DictReader(f, dialect=dialect))
    old = {}
    for r in rows:
        for oid in (r.get("osm_ids") or "").split():
            old[oid] = r
        old["name|" + norm_name(r.get("name", "")) + "|" + r.get("address", "")] = r
    return old


def employer_to_row(e: Employer) -> dict:
    return {
        "name": e.name, "type": e.type, "address": e.address, "website": e.website,
        "email": e.email, "contact": e.contact, "trains": e.trains, "status": "",
        "match": " | ".join(e.match), "website_source": e.website_source, "osm_email": e.osm_email,
        "email_source": e.email_source, "contact_source": e.contact_source,
        "trains_source": e.trains_source, "trains_evidence": e.trains_evidence,
        "other_emails": e.other_emails, "phone": e.phone, "notes": "; ".join(e.notes),
        "osm_ids": " ".join(e.osm_ids), "lat": f"{e.lat:.6f}", "lon": f"{e.lon:.6f}",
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
            row["status"] = prev.get("status", "")
            used_old.add(id(prev))
        rows.append(row)
    # keep rows from earlier runs that this run did not return (other radius,
    # removed from OSM, ...) if you gave them a status, so no status is ever lost
    seen = set()
    for r in old.values():
        if id(r) in used_old or id(r) in seen or not (r.get("status") or "").strip():
            continue
        seen.add(id(r))
        r = {k: r.get(k, "") for k in CSV_FIELDS}
        if "not in latest run" not in r["notes"]:
            r["notes"] = (r["notes"] + "; not in latest run").strip("; ")
        rows.append(r)

    rows.sort(key=lambda r: (r["trains"] != "yes", not r["email"], not r["match"].startswith("core"),
                             TYPE_RANK.get(r["type"], 99), r["name"].lower()))
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, delimiter=delimiter, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)
    return rows


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--city", help="German city (asked interactively if omitted)")
    ap.add_argument("--radius", type=float, help="radius in km (asked interactively if omitted)")
    ap.add_argument("--out", help="CSV file (default: pflege_<city>_<radius>km.csv)")
    ap.add_argument("--delimiter", default=",", help="CSV delimiter, e.g. ';' for German Excel")
    ap.add_argument("--workers", type=int, default=6, help="websites crawled in parallel (default 6)")
    ap.add_argument("--max-sites", type=int, default=0, help="crawl at most N websites (0 = all)")
    ap.add_argument("--no-crawl", action="store_true", help="only OSM data, do not visit websites")
    ap.add_argument("--refresh", action="store_true", help="ignore cached API answers and pages")
    ap.add_argument("--include-assisted-living", action=argparse.BooleanOptionalAction, default=True,
                    help="keep social_facility=assisted_living (often without nursing care)")
    ap.add_argument("--narrow", action="store_true",
                    help="only the core tags (hospital, nursing home, assisted living, ambulante "
                         "Pflegedienste); default is the broad search")
    ap.add_argument("--no-find-websites", action="store_true",
                    help="do not look for websites of employers that have none in OSM")
    args = ap.parse_args(argv)

    city = args.city or ask("Stadt")
    radius = args.radius if args.radius is not None else float(ask("Radius in km", "10").replace(",", "."))
    out = Path(args.out or f"pflege_{slugify(city)}_{max(0.5, min(radius, 100.0)):g}km.csv")
    try:
        run_search(city, radius, out, broad=not args.narrow, find_websites=not args.no_find_websites,
                   crawl=not args.no_crawl, workers=args.workers, delimiter=args.delimiter,
                   include_assisted_living=args.include_assisted_living, refresh=args.refresh,
                   max_sites=args.max_sites)
    except LookupError as ex:
        log(str(ex))
        return 1
    return 0


def run_search(city: str, radius: float, out: Path, *, broad: bool = True, find_websites: bool = True,
               crawl: bool = True, workers: int = 6, delimiter: str = ",",
               include_assisted_living: bool = True, refresh: bool = False, max_sites: int = 0,
               stop: threading.Event | None = None) -> list[dict]:
    """The whole pipeline. Returns the rows written to `out`."""
    stop = stop or threading.Event()

    def check_stop():
        if stop.is_set():
            raise Stopped()

    radius = max(0.5, min(float(radius), 100.0))
    cache = DiskCache(CACHE_DIR)
    osm = OSMClient(cache, refresh=refresh)
    progress("Ort suchen", 0, 1)
    geo = osm.geocode(city)
    if not geo:
        raise LookupError(f"Stadt '{city}' nicht gefunden.")
    log(f"Ort: {geo['display_name']} ({geo['lat']:.4f}, {geo['lon']:.4f}), Radius {radius:g} km")

    elements: dict[str, dict] = {}
    queries = build_queries(geo["lat"], geo["lon"], int(radius * 1000), broad)
    for i, (label, q) in enumerate(queries):
        check_stop()
        progress("OpenStreetMap abfragen", i, len(queries))
        try:
            data = osm.overpass(q)
        except RuntimeError as ex:
            if label == "tags":
                raise
            log(f"WARNING: name search failed ({ex}); continuing with tag results only")
            continue
        for el in data.get("elements", []):
            elements[f"{el['type']}/{el['id']}"] = el
    emps = elements_to_employers(list(elements.values()), broad)
    if not include_assisted_living:
        emps = [e for e in emps if e.type != "Betreutes Wohnen"]
    log(f"OSM ({'broad' if broad else 'narrow'} search): {len(elements)} objects, {len(emps)} relevant")
    emps = dedupe(emps)
    log(f"after removing duplicates: {len(emps)} employers")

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

    if crawl:
        fetcher = Fetcher(cache, refresh=refresh)
        fetcher.stop = stop
        missing = [e for e in emps if not e.website]
        if missing and find_websites:
            log(f"looking for websites of {len(missing)} employers without one in OSM ...")
            finder = WebsiteFinder(cache, fetcher, refresh=refresh)
            for _ in run_pool(finder.find, missing, "Websites suchen"):
                pass
            log(f"  found {sum(1 for e in missing if e.website)} websites")
        elif missing:
            for e in missing:
                e.notes.append("no website in OSM")
        todo = [e for e in emps if e.website]
        if max_sites:
            todo = todo[:max_sites]
        log(f"visiting {len(todo)} websites ({workers} in parallel, "
            f"{SITE_MIN_INTERVAL}s between requests per host, robots.txt respected) ...")
        n = 0
        for e in run_pool(lambda emp: crawl_employer(emp, fetcher), todo, "Websites lesen"):
            n += 1
            log(f"  [{n}/{len(todo)}] {e.name[:50]:50} email={'yes' if e.email else '-':3} trains={e.trains}")

        # employers sharing one application address are one Betrieb for HR
        by_mail: dict[str, list[Employer]] = {}
        for e in emps:
            if e.email:
                by_mail.setdefault(e.email, []).append(e)
        for group in by_mail.values():
            if len(group) > 1:
                for e in group:
                    others = ", ".join(o.name for o in group if o is not e)
                    e.notes.append(f"same email as: {others}")

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = write_csv(out, emps, delimiter)
    n_mail = sum(1 for r in rows if r["email"])
    n_train = sum(1 for r in rows if r["trains"] == "yes")
    log(f"wrote {len(rows)} rows to {out} ({n_mail} with email, {n_train} trains=yes)")
    progress("Fertig", 1, 1)
    return rows


if __name__ == "__main__":
    sys.exit(main())
