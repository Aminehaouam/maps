"""
Optional: Google Places (New) "Text Search" to find the website and phone
number of employers that OpenStreetMap has no website for. Used only when
you enter your own Google API key in the app's settings.

Every request is counted per calendar month in places_usage.json (next to
the cache), and the search stops asking Google when your monthly limit is
reached, so you stay inside the free monthly allowance you chose. Answers
are kept for 30 days, so a repeated search does not ask again.
"""
from __future__ import annotations

import difflib
import json
import math
import re
import threading
import time
from pathlib import Path

import requests

URL = "https://places.googleapis.com/v1/places:searchText"
FIELDS = ("places.displayName,places.formattedAddress,places.location,places.websiteUri,"
          "places.nationalPhoneNumber,places.businessStatus")
TTL = 30 * 24 * 3600


def _norm(s: str) -> str:
    s = s.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742000 * math.asin(math.sqrt(a))


GENERIC = {"gmbh", "mbh", "kg", "co", "ag", "ug", "ev", "und", "der", "die", "das", "zum", "zur", "am", "im",
           "hotel", "restaurant", "gasthaus", "gasthof", "gaststaette", "pension", "cafe", "bistro", "pizzeria",
           "elektro", "elektrotechnik", "pflegedienst", "pflege", "ambulanter", "seniorenzentrum", "haus"}


def same_business(name: str, cand: str) -> bool:
    a, b = _norm(name), _norm(cand)
    if not a or not b:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.75:
        return True
    ta = {w for w in a.split() if w not in GENERIC and len(w) >= 3}
    tb = {w for w in b.split() if w not in GENERIC and len(w) >= 3}
    return bool(ta and tb) and (ta <= tb or tb <= ta)   # "Krone" = "Hotel Krone Einbeck"


class PlacesClient:
    def __init__(self, key: str, limit: int, cache, cache_dir: Path, user_agent: str, net=None, log=print):
        self.key, self.limit, self.cache, self.net, self.log = key.strip(), int(limit), cache, net, log
        self.usage_file = Path(cache_dir) / "places_usage.json"
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": user_agent, "X-Goog-Api-Key": self.key,
                               "X-Goog-FieldMask": FIELDS, "Content-Type": "application/json"})
        self.lock = threading.Lock()
        self.disabled = ""      # reason, once Google refused the key
        self.asked = 0

    # ---- monthly counter -------------------------------------------------------
    def _usage(self) -> dict:
        try:
            return json.loads(self.usage_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def used_this_month(self) -> int:
        return int(self._usage().get(time.strftime("%Y-%m"), 0))

    def _count(self) -> bool:
        """Reserve one request; False when the monthly limit is reached."""
        with self.lock:
            u = self._usage()
            month = time.strftime("%Y-%m")
            if int(u.get(month, 0)) >= self.limit:
                return False
            u[month] = int(u.get(month, 0)) + 1
            self.usage_file.parent.mkdir(parents=True, exist_ok=True)
            self.usage_file.write_text(json.dumps(u), encoding="utf-8")
            return True

    # ---- lookup ------------------------------------------------------------------
    def lookup(self, name: str, lat: float, lon: float, where: str, cache_key: str) -> dict | None:
        """The matching Google place ({website, phone, status, address}) or None."""
        hit = self.cache.get("places", cache_key, TTL)
        if hit is not None:
            return hit or None
        if self.disabled or not self._count():
            return None
        body = {"textQuery": f"{name} {where}".strip(), "languageCode": "de", "regionCode": "DE", "pageSize": 3}
        if lat and lon:
            body["locationBias"] = {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": 500.0}}
        gen = self.net.outages if self.net else 0
        try:
            try:
                r = self.s.post(URL, json=body, timeout=20)
            except requests.RequestException:
                if not (self.net and self.net.after_error(gen)):
                    raise
                r = self.s.post(URL, json=body, timeout=20)
        except requests.RequestException:
            return None
        self.asked += 1
        if r.status_code in (400, 401, 403):
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            self.disabled = f"Google lehnt den Schlüssel ab ({r.status_code}): {msg[:160]}"
            self.log(f"WARNING: Google Places: {self.disabled}")
            return None
        if r.status_code != 200:
            return None
        res = {}
        for p in r.json().get("places", []):
            loc = p.get("location", {})
            pname = p.get("displayName", {}).get("text", "")
            near = (not (lat and lon) or not loc
                    or _dist_m(lat, lon, loc.get("latitude", 0), loc.get("longitude", 0)) <= 300)
            if near and same_business(name, pname):
                res = {"website": p.get("websiteUri", ""), "phone": p.get("nationalPhoneNumber", ""),
                       "status": p.get("businessStatus", ""), "address": p.get("formattedAddress", ""),
                       "name": pname}
                break
        self.cache.put("places", cache_key, res)
        return res or None
