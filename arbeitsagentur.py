"""
Arbeitsagentur job search (public API of the Bundesagentur für Arbeit, as
documented at https://jobsuche.api.bund.dev). Gives real, current Ausbildung
and job ads with employer name and address; the ad text often names the
contact person and an application e-mail.
"""
from __future__ import annotations

import base64
import re
import threading
import time

import requests

API = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
HEADERS = {"X-API-Key": "jobboerse-jobsuche"}
DETAIL_PAGE = "https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}"
MIN_INTERVAL = 0.35          # be gentle with the public API
PAGE_SIZE = 100


class BAClient:
    def __init__(self, cache, user_agent: str, refresh: bool = False, stop=None, net=None):
        self.cache, self.refresh, self.stop, self.net = cache, refresh, stop, net
        self.s = requests.Session()
        self.s.headers.update({**HEADERS, "User-Agent": user_agent})
        self.lock = threading.Lock()
        self.last = 0.0
        self.failures = 0     # requests that failed after all retries (shown in the app)

    def _get(self, url: str, params: dict | None = None) -> dict | None:
        if self.stop is not None and self.stop.is_set():
            from jobfinder import Stopped
            raise Stopped()
        with self.lock:
            wait = MIN_INTERVAL - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
        attempt = 0
        while attempt < 3:
            gen = self.net.outages if self.net else 0
            try:
                r = self.s.get(url, params=params, timeout=30)
            except requests.RequestException:
                if self.net and self.net.after_error(gen):
                    continue          # the internet was gone and is back: try again, it does not count
                attempt += 1
                time.sleep(2 * attempt)
                continue
            attempt += 1
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    return None
            if r.status_code in (429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            self.failures += 1
            return None
        self.failures += 1
        return None

    def search(self, was: str, angebotsart: int, wo: str | None = None, umkreis: int | None = None,
               zeitarbeit: bool = True, max_pages: int = 100, on_page=None) -> list[dict]:
        """All ads for one search (cached for 1 day)."""
        params = {"was": was, "angebotsart": angebotsart, "size": PAGE_SIZE}
        if wo:
            params["wo"] = wo
            if umkreis:
                params["umkreis"] = int(umkreis)
        if not zeitarbeit:
            params["zeitarbeit"] = "false"
        key = "|".join(f"{k}={v}" for k, v in sorted(params.items()))
        if not self.refresh:
            hit = self.cache.get("ba-search", key, 24 * 3600)
            if hit is not None:
                return hit
        out, page, total, complete = [], 1, None, True
        while page <= max_pages:
            d = self._get(f"{API}/pc/v6/jobs", {**params, "page": page})
            if not d:
                complete = page > 1 and total is not None and len(out) >= total
                break
            items = d.get("ergebnisliste") or []
            total = d.get("maxErgebnisse", total)
            out += items
            if on_page:
                on_page(len(out), total or len(out))
            if len(items) < PAGE_SIZE or (total and len(out) >= total):
                break
            page += 1
        if complete:          # an incomplete list (connection trouble) is not remembered
            self.cache.put("ba-search", key, out)
        return out

    def details(self, refnr: str) -> dict:
        """Full ad (cached for 14 days). Empty dict if it cannot be loaded."""
        if not self.refresh:
            hit = self.cache.get("ba-detail4", refnr, 14 * 24 * 3600)
            if hit is not None:
                return hit
        code = base64.b64encode(refnr.encode()).decode()
        d = self._get(f"{API}/pc/v4/jobdetails/{code}") or {}
        keep = {k: d.get(k) for k in ("stellenangebotsTitel", "stellenangebotsBeschreibung", "firma",
                                      "istPrivateArbeitsvermittlung", "istArbeitnehmerUeberlassung",
                                      "eintrittszeitraum", "verguetungsangabe", "arbeitgeberAdresse",
                                      "quereinstiegGeeignet", "hauptberuf", "alternativBeruf1", "alternativBeruf2",
                                      "arbeitszeitVollzeit", "vertragsdauer", "gehaltsspanneVon",
                                      "gehaltsspanneBis", "artDerVerguetung", "istGeringfuegigeBeschaeftigung",
                                      "datumErsteVeroeffentlichung", "allianzpartnerUrl", "allianzpartnerName",
                                      "externeURL", "chiffrenummer",
                                      "referenznummer")
                if k in d}
        if d:
            self.cache.put("ba-detail4", refnr, keep)
        return keep


def ad_location(item: dict) -> dict:
    loc = (item.get("stellenlokationen") or [{}])[0]
    a = loc.get("adresse") or {}
    return {"street": " ".join(x for x in (a.get("strasse", ""), a.get("hausnummer", "")) if x).strip(),
            "plz": a.get("plz", ""), "ort": a.get("ort", ""), "region": a.get("region", ""),
            "lat": loc.get("breite"), "lon": loc.get("laenge")}


def clean_firma(firma: str) -> str:
    """'Agitalis GmbH 40002 DOREAFAMILIE Hardegsen' -> keep as is, but drop internal branch numbers."""
    return re.sub(r"\s+\d{4,6}\s+", " ", firma or "").strip()


def description_text(detail: dict) -> str:
    t = detail.get("stellenangebotsBeschreibung") or ""
    return re.sub(r"[*_#>]+", "", t)
