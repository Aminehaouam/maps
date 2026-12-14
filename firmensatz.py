"""
"Why this company": 1-3 concrete facts from the company's own website, written
as simple sentences a young applicant (B2 German) would really write, for the
Anschreiben ({firmensatz}) and the e-mail ({firmensatz_kurz}).

The facts come only from the pages JobFinder read on the company's website.
The sentences are written by Claude (your own Anthropic API key, set in the
app), then checked here by fixed rules: length, forbidden phrases, marketing
words, no sentence copied from the website, a different opening than the
previous three companies. A sentence that fails is rewritten once; if it still
fails, the company is marked "überspringen" with the reason.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading

import anthropic

PROMPT_VERSION = 3
DEFAULT_MODEL = "claude-opus-5-5"
CACHE_TTL = 60 * 24 * 3600

OLD_ABOUT_ME = (
    "Amine Haouam, 22 Jahre, aus Algerien, Deutsch B2 (ÖSD).\n"
    "Bewirbt sich um eine Ausbildung als Elektroniker (Automatisierungstechnik, Betriebstechnik, "
    "Energie- und Gebäudetechnik, Geräte und Systeme) und als Pflegefachmann.\n"
    "Erfahrung: Praktikum bei Sonelgaz (Schutzrelais, Schaltpläne, Fehlersuche), Praktikum bei Cosider "
    "(SPS, Sensoren, Elektromotoren), Ausbildungszentrum (Leitungen verlegen, Unterverteilungen verdrahten).\n"
    "Pflege: ehrenamtlich beim Algerischen Roten Halbmond, Betreuung älterer Menschen in einem Altenheim."
)
ABOUT_ME_DEFAULT = (
    "Amine Haouam, 22 Jahre, aus Algerien, Deutsch B2 (ÖSD), lernt für C1.\n"
    "Bachelor Elektrotechnik, Universität Guelma (in anabin mit H+ gelistet); im Studium Grundkenntnisse in "
    "Energieverteilung, Netzschutztechnik und industriellen Anlagen.\n"
    "Bewirbt sich um Stellen als Elektroniker / in der Elektrotechnik, um eine Ausbildung als Elektroniker "
    "(Automatisierungstechnik, Betriebstechnik, Energie- und Gebäudetechnik, Geräte und Systeme) und als "
    "Pflegefachmann.\n"
    "Praktika: Sonelgaz (Schutzrelais, Schaltpläne, Fehlersuche), Cosider (SPS, Sensoren, Elektromotoren), "
    "Ausbildungszentrum (Leitungen verlegen, Unterverteilungen verdrahten). Noch keine jahrelange Berufserfahrung.\n"
    "Zeitlich flexibel, auch wechselnde Einsatzorte, Nacht- und Wochenendschichten; ab sofort verfügbar.\n"
    "Pflege: ehrenamtlich beim Algerischen Roten Halbmond, Betreuung älterer Menschen in einem Altenheim."
)

BERUF = {
    "pflege": "eine Ausbildung zum Pflegefachmann",
    "elektro-ausbildung": "eine Ausbildung zum Elektroniker (Fachrichtungen Automatisierungstechnik, "
                          "Betriebstechnik, Energie- und Gebäudetechnik, Geräte und Systeme)",
    "elektro-job": "eine Stelle als Elektroniker / in der Elektrotechnik (mit Bachelor Elektrotechnik, "
                   "noch ohne jahrelange Berufserfahrung)",
    "gastro": "eine Ausbildung zur Fachkraft für Restaurants- und Veranstaltungsgastronomie",
}

# openings for sentence 1, used in turn: no company gets the same opening as the three before it
STARTERS = [
    "Auf Ihrer Website habe ich gelesen, dass",
    "Ich habe gesehen, dass Sie",
    "Mich interessiert, dass Sie",
    "Besonders gut finde ich, dass",
    "Mir gefällt, dass Sie",
    "Auf Ihrer Seite habe ich entdeckt, dass",
]

FORBIDDEN = [
    r"spricht mich (?:besonders )?an", r"meine begeisterung", r"nicht nur\b.*\bsondern auch", r"leidenschaft",
    r"wertvolle erfahrung", r"spannende herausforderung", r"innovativ", r"führend", r"qualität",
    r"kundenorientiert", r"zukunftsorientiert", r"\bmodern(?:e|en|er|es|ste\w*)?\b", r"dynamisch", r"kompetenz", r"\bfamilie\b",
    r"beeindruck", r"hervorragend", r"renommiert", r"exzellen", r"spitzen", r"einzigartig", r"perfekt",
    r"\b(?:din|vde|iec|iso|en)\s*\d", r"\b[a-z]{1,4}-?\d{2,}[a-z]*\b",
]
FORBIDDEN_RE = re.compile("|".join(FORBIDDEN), re.I)

SYSTEM = """Du hilfst einem jungen Bewerber, Firmen für Initiativbewerbungen auszuwählen und einen kurzen, ehrlichen Satz zu schreiben, warum genau diese Firma.

Du bekommst: den Bewerber (Über mich), das Ziel (Ausbildung oder Stelle), den Firmennamen aus der Karte und die Texte der Seiten, die auf der Website der Firma gelesen wurden, und – wenn vorhanden – die Stellenanzeige(n) der Firma bei der Arbeitsagentur (Seitenart "stellenanzeige"), jeweils mit URL. Andere Quellen gibt es nicht. Nutze nur diese Texte. In einer Stellenanzeige zählen nur Aussagen über die Firma selbst (was sie macht, Kunden, Projekte, wie sie neue Mitarbeiter einarbeitet), nicht die allgemeinen Benefits jeder Firma (Obstkorb, Sommerfest, Corporate Benefits). Bei einer Zeitarbeitsfirma oder Personalvermittlung zählt nur, was über den eigentlichen Einsatzbetrieb gesagt wird.

SCHRITT 1 – WO SUCHEN (in dieser Reihenfolge): Startseite; "Über uns"/"Unternehmen"/"Geschichte"; "Leistungen"/"Produkte"/"Branchen"; "Karriere"/"Ausbildung"/"Jobs"/"Azubis"; "Referenzen"/"Projekte"/"Aktuelles". Für Pflege auch: "Unser Haus", "Pflegekonzept", "Wohnbereiche", "Leitbild".

SCHRITT 2 – WAS HERAUSSUCHEN: 1–3 KONKRETE Fakten, die ein Besucher auf der Website prüfen kann:
- was sie machen oder herstellen (Produkt, Dienstleistung, Art der Kunden), z. B. "baut Maschinen für die Holzbearbeitung", "plant Elektroanlagen für Krankenhäuser", "wartet Aufzüge in Berlin", "installiert Photovoltaikanlagen"
- für wen sie arbeiten: Industrie, Privathäuser, öffentliche Gebäude, Krankenhäuser, Landwirtschaft …
- ein sichtbares Projekt oder eine Referenz
- etwas über ihre Azubis: wie viele, seit wann sie ausbilden, eine Ausbildungswerkstatt, Azubi-Projekte, Übernahme nach der Ausbildung, ein genannter Ausbildungsleiter
- Familienbetrieb / gegründet im Jahr X / in der n-ten Generation (nur wenn sie es selbst schreiben)
- Pflege: Art der Einrichtung (Wohngruppen, Demenz-Wohnbereich, ambulant), ein Pflegekonzept, kirchlicher/sozialer Träger (Caritas, Diakonie, AWO), Größe, eigene Pflegeschule
Nimm lieber Fakten, die zur Ausbildung oder zur Erfahrung des Bewerbers passen (z. B. Firma arbeitet mit SPS → er hat bei Cosider eine SPS gesehen; Firma macht Service und Fehlersuche → er mag Fehlersuche).
SCHLECHTE Fakten (nie verwenden): Werbewörter wie innovativ, führend, Qualität, kundenorientiert, zukunftsorientiert, modern, dynamisch, Leidenschaft, Kompetenz, "Familie" als Slogan; Dinge, die für jede Firma dieser Art gelten ("Sie betreuen elektrische Anlagen", "Sie pflegen Menschen", "Sie bilden aus"); alles Geratene. Was nicht in den Texten steht, gibt es nicht.

SCHRITT 3 – DIE SÄTZE (Deutsch, aus Sicht des Bewerbers, "ich", wie ein 22-Jähriger mit Deutsch B2 schreibt):
- firmensatz (Anschreiben): 1–2 Sätze, zusammen höchstens 35 Wörter. Satz 1 = der Fakt (wo ich ihn gesehen habe). Satz 2 = warum er MICH für die Ausbildung interessiert (einfach, persönlich). Satz 1 beginnt genau mit dem vorgegebenen Satzanfang.
- firmensatz_kurz (E-Mail): 1 Satz, höchstens 18 Wörter. Der Fakt + kurzes Interesse.
Stil: einfache Wörter, kurze Sätze, normale Wortstellung, B2. Keine Fachwörter, die ein Azubi nicht benutzt. OK: Steuerung, SPS, Motor, Schaltschrank, Photovoltaik, Gebäudetechnik, Aufzug, Wartung. NICHT OK: Typennummern, Normen (DIN/VDE-Nummern), Ingenieur-Fachsprache von der Website. Keine Sätze von der Website abschreiben, eigene einfache Wörter. Die Firma nicht loben ("beeindruckend", "hervorragend", "renommiert"). Nie verwenden: "Bei Ihnen spricht mich besonders an", "Meine Begeisterung", "nicht nur … sondern auch", "Leidenschaft", "wertvolle Erfahrungen", "spannende Herausforderung".

BEISPIELE (gut):
- Elektroniker Betriebstechnik, Maschinenbau: firmensatz "Auf Ihrer Website habe ich gelesen, dass Sie Maschinen für die Holzbearbeitung bauen. Ich möchte lernen, wie solche Maschinen elektrisch aufgebaut und repariert werden." firmensatz_kurz "Ihre Maschinen für die Holzbearbeitung interessieren mich sehr."
- Elektroniker Energie- und Gebäudetechnik: "Ich habe gesehen, dass Sie viele Photovoltaikanlagen auf Wohnhäusern installieren. Bei meinem Praktikum habe ich Leitungen verlegt und möchte jetzt lernen, wie solche Anlagen angeschlossen werden." kurz "Mich interessiert besonders Ihre Arbeit mit Photovoltaikanlagen."
- Automatisierungstechnik: "Mir gefällt, dass Sie Schaltschränke und Steuerungen für Fabriken selbst bauen. Bei Cosider habe ich zum ersten Mal eine SPS gesehen und möchte das jetzt richtig lernen."
- Pflege: "Auf Ihrer Website habe ich gelesen, dass Sie einen eigenen Wohnbereich für Menschen mit Demenz haben. Ich möchte lernen, wie man diese Menschen mit Ruhe und Geduld begleitet." kurz "Ihr Wohnbereich für Menschen mit Demenz interessiert mich sehr."
- Ausbildungsfakt: "Ich habe gelesen, dass Sie schon seit vielen Jahren Azubis ausbilden und die meisten danach übernehmen. Das ist mir wichtig, weil ich langfristig bleiben möchte."
SCHLECHT (nie so): "Bei Ihnen spricht mich besonders an, dass Sie elektrische Anlagen betreuen." (allgemein) · "Als innovatives und führendes Unternehmen bieten Sie …" (Werbung) · "Ihre Expertise im Bereich der industriellen Prozessautomatisierung nach IEC 61131 …" (zu technisch) · "Ihr Unternehmen beeindruckt mich sehr." (leeres Lob)

SCHRITT 3b – KONKRETER ASPEKT (nur wenn in der Aufgabe verlangt, sonst leer lassen):
Der Bewerber hat ein festes Anschreiben mit diesem Satz:
"Deshalb möchte ich mein Wissen nun praktisch in Ihrem Unternehmen einsetzen, da Sie nicht nur hochwertige Technik anbieten, sondern auch {konkreter_aspekt}."
Schreib den Teil {konkreter_aspekt}: das Ende dieses Nebensatzes. "Sie" (die Firma) ist das Subjekt, das Verb steht am Ende, kein Punkt. 5–18 Wörter.
- Ein konkreter, prüfbarer Fakt aus den Texten, etwas anderes als "hochwertige Technik". Am besten etwas, das zum Bewerber passt: Energieverteilung, Netze, Schutztechnik, Schaltanlagen, Umspannwerke, Industrieanlagen, Steuerungen, Elektroinstallation; oder wie die Firma neue Mitarbeiter einarbeitet und weiterbildet (eigene Akademie, Paten, Schulungen) oder Bewerber aus dem Ausland unterstützt – wenn das dort steht.
- Gute Beispiele: "Schaltanlagen für Stadtwerke und Netzbetreiber in ganz Niedersachsen bauen und warten" · "neue Mitarbeiter in einer eigenen Akademie Schritt für Schritt einarbeiten" · "die Elektroinstallation großer Wohnprojekte vom Rohbau bis zur Übergabe übernehmen" · "Photovoltaikanlagen mit Speicher für Landwirtschaftsbetriebe planen und anschließen" · "die Steuerungen Ihrer Verpackungsmaschinen selbst programmieren und in Betrieb nehmen"
- Schlecht: "innovative Lösungen anbieten" (Werbung) · "ein tolles Team haben" (leer) · "elektrische Anlagen betreuen" (gilt für jede Firma) · "hochwertige Produkte herstellen" (wiederholt den Satz) · "in der Energietechnik tätig sind" (zu allgemein, aber "das Mittelspannungsnetz der Region betreiben" ist gut).
- Keine Werbewörter, kein Lob, keine Normen oder Typennummern, nicht von der Website abschreiben.
- aspekt_fakt: der Fakt in Stichworten zum Prüfen, mit der Seite (URL) in aspekt_quelle.
- Fachbegriffe und Kundennamen von der Website darfst du übernehmen (z. B. "Bahnstromanlagen", "Weichenheizanlagen", "BVG"), nur keine ganzen Sätze abschreiben.
- Fast jede Firmenseite sagt, was die Firma macht, für wen (Kunden, Projekte, Region) und womit. Daraus wird der Aspekt, z. B. bei einem Bahntechnik-Betrieb: "für die BVG und die Deutsche Bahn Bahnstromanlagen und Weichenheizanlagen errichten".
Nur wenn die Texte gar nichts Konkretes über die Arbeit der Firma sagen: konkreter_aspekt leer lassen (firmensatz kann es trotzdem geben).

SCHRITT 4 – WEITERE DATEN:
- firma_offiziell: offizieller Name wie auf der Website (Impressum).
- firma_im_satz: wie man die Firma in einem deutschen Satz schreibt, MIT Artikel/Präposition: "bei der Michael Weinig AG", "beim Seniorenzentrum St. Anna", "bei der AWO Kulmbach", "bei der Gemeinde Oppenweiler", "bei Elektro Müller". Nie CamelCase, IDs, Abkürzungen allein oder nur ein Ortsname.
- ansprechpartner: Name mit Herr/Frau der Ausbildungs- oder Personal-Ansprechperson, wenn auf den Seiten genannt (Titel wie Dipl., Dr. nicht als Name); sonst leer.
- bildet_aus: ja (die Website nennt Ausbildung, Azubis oder IHK/HWK-Ausbildung) / nein (sagt klar, dass sie nicht ausbilden) / unklar.
- berufe_ausbildung: die Ausbildungsberufe, die sie nennen (Liste, sonst leer).
- fakt_original: die Fakten in kurzen Stichpunkten, damit der Bewerber sie prüfen kann.
- quelle_url: die Seite(n), wo die Fakten stehen (nur URLs aus den gegebenen Seiten).
- sicherheit: hoch (klar auf der Website) / mittel / niedrig.

SCHRITT 5 – ÜBERSPRINGEN: setze ueberspringen=true mit kurzem Grund (Deutsch) und lass die Sätze leer, wenn: die Seiten keinen konkreten Fakt enthalten; die Firma klar nicht ausbildet (bei einer Ausbildung) oder diese Arbeit nicht macht (z. B. ein Elektrohandel ohne Handwerk, ein Arzt statt Pflege); die Seiten zu einer anderen Firma gehören."""

SCHEMA = {
    "type": "object",
    "properties": {
        "ueberspringen": {"type": "boolean"},
        "grund": {"type": "string"},
        "firma_offiziell": {"type": "string"},
        "firma_im_satz": {"type": "string"},
        "ansprechpartner": {"type": "string"},
        "bildet_aus": {"type": "string", "enum": ["ja", "nein", "unklar"]},
        "berufe_ausbildung": {"type": "array", "items": {"type": "string"}},
        "firmensatz": {"type": "string"},
        "firmensatz_kurz": {"type": "string"},
        "fakt_original": {"type": "string"},
        "quelle_url": {"type": "array", "items": {"type": "string"}},
        "sicherheit": {"type": "string", "enum": ["hoch", "mittel", "niedrig"]},
        "konkreter_aspekt": {"type": "string"},
        "aspekt_fakt": {"type": "string"},
        "aspekt_quelle": {"type": "string"},
    },
    "required": ["ueberspringen", "grund", "firma_offiziell", "firma_im_satz", "ansprechpartner", "bildet_aus",
                 "berufe_ausbildung", "firmensatz", "firmensatz_kurz", "fakt_original", "quelle_url", "sicherheit",
                 "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle"],
    "additionalProperties": False,
}

FIELDS = ["firma_offiziell", "firma_im_satz", "ansprechpartner", "email_bewerbung", "bildet_aus",
          "berufe_ausbildung", "firmensatz", "firmensatz_kurz", "fakt_original", "quelle_url", "sicherheit",
          "konkreter_aspekt", "aspekt_fakt", "aspekt_quelle", "satz_status"]

# the sentence of your Anschreiben that {konkreter_aspekt} completes
ASPEKT_FRAME = ("Deshalb möchte ich mein Wissen nun praktisch in Ihrem Unternehmen einsetzen, da Sie nicht nur "
                "hochwertige Technik anbieten, sondern auch {konkreter_aspekt}.")


# --------------------------------------------------------------------------
# the rules, checked in code
# --------------------------------------------------------------------------

def words(s: str) -> list[str]:
    return re.findall(r"[\wäöüÄÖÜß-]+", s)


def sentences(s: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+", s.strip()) if x]


def _norm(s: str) -> str:
    s = s.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return " ".join(re.findall(r"[a-z0-9]+", s))


def copied(sentence: str, source: str, n: int = 6) -> str:
    """A run of n words that also stands on the website, or ''."""
    w = _norm(sentence).split()
    src = " " + _norm(source) + " "
    for i in range(len(w) - n + 1):
        chunk = " ".join(w[i:i + n])
        if f" {chunk} " in src:
            return chunk
    return ""


def starter_of(s: str) -> str:
    for st in STARTERS:
        if s.startswith(st.rsplit(",", 1)[0]):
            return st
    return " ".join(s.split()[:3])


def check_aspekt(a: str, source: str) -> list[str]:
    """{konkreter_aspekt} must finish the sentence ASPEKT_FRAME: object first, verb last, no full stop."""
    a = (a or "").strip()
    if not a:
        return []
    errs = []
    w = words(a)
    if not 4 <= len(w) <= 20:
        errs.append(f"konkreter_aspekt hat {len(w)} Wörter, erlaubt sind 4–20")
    if re.search(r"[.!?;:]\s*$", a) or len(sentences(a)) > 1:
        errs.append("konkreter_aspekt ist das Ende eines Nebensatzes: kein Punkt, kein zweiter Satz")
    if re.match(r"(?i)(sie|dass|da|auch|sondern|nicht nur|weil)\b", a):
        errs.append("konkreter_aspekt beginnt direkt mit dem Inhalt, nicht mit „Sie“, „dass“ oder „auch“")
    if w and not re.fullmatch(r"[a-zäöüß]+(?:en|ern|eln)|sind|tun", w[-1]):
        errs.append("konkreter_aspekt muss mit dem Verb in der Sie-Form enden (z. B. „… bauen“, „… anbieten“, "
                    "„… einarbeiten“), weil er den Satz „da Sie … sondern auch …“ beendet")
    m = FORBIDDEN_RE.search(a.replace("nicht nur", "")) or re.search(r"hochwertig|toll|super|großartig", a, re.I)
    if m:
        errs.append(f'konkreter_aspekt enthält das verbotene Wort "{m.group(0)}"')
    c = copied(a, source, 9)     # technical terms may be taken over; whole copied phrases not
    if c:
        errs.append(f'konkreter_aspekt ist abgeschrieben ("{c}"): eigene Wörter benutzen')
    return errs


def check(r: dict, starter: str, source: str) -> list[str]:
    """Rule violations of one answer (empty list = fine)."""
    if r.get("ueberspringen"):
        return []
    errs = check_aspekt(r.get("konkreter_aspekt", ""), source)
    fs, fk = r.get("firmensatz", "").strip(), r.get("firmensatz_kurz", "").strip()
    if not fs or not fk:
        return ["firmensatz und firmensatz_kurz dürfen nicht leer sein (oder ueberspringen=true)"]
    if len(words(fs)) > 35:
        errs.append(f"firmensatz hat {len(words(fs))} Wörter, erlaubt sind höchstens 35")
    if not 1 <= len(sentences(fs)) <= 2:
        errs.append("firmensatz muss aus 1 oder 2 Sätzen bestehen")
    if len(words(fk)) > 18:
        errs.append(f"firmensatz_kurz hat {len(words(fk))} Wörter, erlaubt sind höchstens 18")
    if len(sentences(fk)) != 1:
        errs.append("firmensatz_kurz muss genau 1 Satz sein")
    if not fs.startswith(starter.rsplit(",", 1)[0]):
        errs.append(f'firmensatz muss mit "{starter}" beginnen')
    for name, text in (("firmensatz", fs), ("firmensatz_kurz", fk)):
        m = FORBIDDEN_RE.search(text)
        if m:
            errs.append(f'{name} enthält das verbotene Wort/die verbotene Wendung "{m.group(0)}"')
        c = copied(text, source)
        if c:
            errs.append(f'{name} ist von der Website abgeschrieben ("{c}"): eigene einfache Wörter benutzen')
    if not re.search(r"\b(ich|mich|mir|mein\w*)\b", fs, re.I):
        errs.append("firmensatz muss aus meiner Sicht geschrieben sein (ich/mich/mir)")
    fis = r.get("firma_im_satz", "")
    if fis and not re.match(r"^(bei|beim)\s", fis):
        errs.append('firma_im_satz muss mit "bei der", "beim" oder "bei" beginnen')
    return errs


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------

class Writer:
    def __init__(self, key: str, model: str, about_me: str, profile_key: str, cache, log=print,
                 aspekt: bool = False):
        self.client = anthropic.Anthropic(api_key=key, max_retries=3, timeout=180)
        self.model = model or DEFAULT_MODEL
        self.about = (about_me or ABOUT_ME_DEFAULT).strip()
        self.profile_key = profile_key
        self.aspekt = aspekt
        self.cache, self.log = cache, log
        self.lock = threading.Lock()
        self.calls = 0
        self.tokens_in = self.tokens_out = 0
        self.disabled = ""          # reason, once the key was refused
        self.use_fallbacks = True   # a declined request is answered by a fallback model

    def cache_key(self, website: str, pages: list[dict]) -> str:
        h = hashlib.sha256(json.dumps([PROMPT_VERSION, self.model, self.profile_key, self.about, self.aspekt, website,
                                       [p["text"] for p in pages]], ensure_ascii=False).encode()).hexdigest()
        return h[:40]

    def _ask(self, messages: list) -> tuple[dict | None, list, str]:
        """One request. Returns (answer, assistant content, error)."""
        extra = ({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
                 if self.use_fallbacks else {})
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=8000,
                **extra,
                system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=messages,
            )
        except anthropic.AuthenticationError:
            self.disabled = "Der Anthropic-API-Schlüssel wurde abgelehnt."
            return None, [], self.disabled
        except anthropic.PermissionDeniedError as e:
            self.disabled = f"Keine Berechtigung: {e.message}"
            return None, [], self.disabled
        except anthropic.BadRequestError as e:
            if self.use_fallbacks and "fallback" in str(e.message).lower():
                self.use_fallbacks = False          # not offered for this model/account: ask without it
                return self._ask(messages)
            if "credit" in str(e.message).lower() or "billing" in str(e.message).lower():
                self.disabled = "Kein Guthaben auf dem Anthropic-Konto."
            return None, [], f"Anfrage abgelehnt: {e.message}"
        except anthropic.RateLimitError:
            return None, [], "Zu viele Anfragen (Rate Limit)"
        except anthropic.APIStatusError as e:
            return None, [], f"API-Fehler {e.status_code}"
        except anthropic.APIConnectionError:
            return None, [], "Keine Verbindung zur Anthropic-API"
        with self.lock:
            self.calls += 1
            self.tokens_in += (resp.usage.input_tokens or 0) + (resp.usage.cache_read_input_tokens or 0)
            self.tokens_out += resp.usage.output_tokens or 0
        if resp.stop_reason == "refusal":
            return None, [], "vom Modell abgelehnt"
        if resp.stop_reason == "max_tokens":
            return None, [], "Antwort zu lang"
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text), resp.content, ""
        except ValueError:
            return None, [], "Antwort war kein gültiges JSON"

    def write(self, emp, pages: list[dict], starter: str) -> dict:
        """The result row for one company (see FIELDS)."""
        if self.disabled:
            return {"satz_status": f"überspringen: {self.disabled}"}
        key = self.cache_key(emp.website, pages)
        hit = self.cache.get("firmensatz", key, CACHE_TTL)
        if hit is not None and (hit.get("ueberspringen") or hit.get("firmensatz", "").startswith(
                starter.rsplit(",", 1)[0])):
            return hit
        source = "\n".join(p["text"] for p in pages)
        doc = "\n\n".join(f"### Seite ({p['kind']}): {p['url']}\n{p['text']}" for p in pages)
        task = (f"ÜBER MICH:\n{self.about}\n\nZIEL: {BERUF.get(self.profile_key, 'eine Ausbildung')}\n\n"
                f"FIRMA (Name aus der Karte): {emp.name}\nAdresse: {emp.address}\nWebsite: {emp.website}\n"
                f"Ansprechperson laut JobFinder (kann fehlen): {emp.contact}\n\n"
                f"VORGEGEBENER SATZANFANG für Satz 1 von firmensatz: \"{starter} …\" "
                f"(passe den Rest grammatisch an)\n\n"
                + (f"KONKRETER ASPEKT: ja, schreib konkreter_aspekt für diesen Satz:\n„{ASPEKT_FRAME}“\n\n"
                   if self.aspekt else "KONKRETER ASPEKT: nein, lass konkreter_aspekt, aspekt_fakt und "
                                       "aspekt_quelle leer.\n\n")
                + f"SEITEN DER WEBSITE UND STELLENANZEIGEN:\n{doc}")
        messages = [{"role": "user", "content": task}]
        r, content, err = self._ask(messages)
        if r is None:
            return {"satz_status": f"überspringen: {err}"} if err else {}
        errs = check(r, starter, source)
        if errs:
            messages += [{"role": "assistant", "content": content},
                         {"role": "user", "content": "Diese Regeln sind verletzt:\n- " + "\n- ".join(errs)
                          + "\nSchreib die Antwort neu und halte alle Regeln ein."}]
            r2, _, err = self._ask(messages)
            if r2 is not None:
                r = r2
                errs = check(r, starter, source)
        if errs and all(e.startswith("konkreter_aspekt") for e in errs):
            # the sentences are fine, only the aspect is not: keep them, leave the aspect out
            r = dict(r, konkreter_aspekt="", aspekt_fakt=r.get("aspekt_fakt", ""),
                     aspekt_grund="Aspekt erfüllt die Regeln nicht: " + "; ".join(errs[:2]))
            errs = []
        if errs:
            r = dict(r, ueberspringen=True, grund="Satz erfüllt die Regeln nicht: " + "; ".join(errs[:2]))
        self.cache.put("firmensatz", key, r)
        return r


def to_row(r: dict, emp) -> dict:
    """The answer in the CSV columns."""
    if not r:
        return {}
    if "satz_status" in r and len(r) == 1:
        return {"satz_status": r["satz_status"]}
    skip = bool(r.get("ueberspringen"))
    return {
        "firma_offiziell": r.get("firma_offiziell", ""),
        "firma_im_satz": r.get("firma_im_satz", ""),
        "ansprechpartner": r.get("ansprechpartner", "") or emp.contact.split(" (")[0],
        "email_bewerbung": emp.email,
        "bildet_aus": r.get("bildet_aus", ""),
        "berufe_ausbildung": ", ".join(r.get("berufe_ausbildung") or []),
        "firmensatz": "" if skip else r.get("firmensatz", ""),
        "firmensatz_kurz": "" if skip else r.get("firmensatz_kurz", ""),
        "fakt_original": r.get("fakt_original", ""),
        "quelle_url": " ".join(r.get("quelle_url") or []),
        "sicherheit": r.get("sicherheit", ""),
        "konkreter_aspekt": r.get("konkreter_aspekt", "").strip().rstrip("."),
        "aspekt_fakt": r.get("aspekt_fakt", "") or r.get("aspekt_grund", ""),
        "aspekt_quelle": r.get("aspekt_quelle", ""),
        "satz_status": f"überspringen: {r.get('grund') or 'kein konkreter Fakt'}" if skip else "ok",
    }


# --------------------------------------------------------------------------
# {konkreter_aspekt} without Claude: built from what the company's own pages
# say it does (a fixed list of electrical fields, each with a verb), plus
# named customers and "deutschlandweit" when the pages say so
# --------------------------------------------------------------------------

# (pattern, object, verb, weight: fields close to the applicant's degree count more)
LOCAL_FIELDS = [
    (r"bahnstrom|fahrstrom", "Bahnstromanlagen", "errichten", 3),
    (r"oberleitung|fahrleitung", "Oberleitungsanlagen", "bauen", 3),
    (r"stromschiene", "Stromschienenanlagen", "errichten", 3),
    (r"weichenheiz", "Weichenheizanlagen", "bauen", 2),
    (r"umspannwerk|umspannanlage", "Umspannwerke", "errichten", 3),
    (r"schaltanlage", "Schaltanlagen", "bauen", 3),
    (r"mittelspannung|hochspannung", "Mittel- und Hochspannungsanlagen", "bauen", 3),
    (r"trafostation|transformatorenstation|ortsnetzstation|netzstation", "Trafostationen", "errichten", 3),
    (r"netzschutz|schutztechnik|selektivschutz|schutzprüfung", "Schutztechnik", "prüfen und in Betrieb nehmen", 3),
    (r"energieverteilung|niederspannungsverteil|hauptverteil|unterverteil", "Energieverteilungen", "bauen", 3),
    (r"freileitung|kabelnetz|netzbau|leitungsbau|stromnetz|verteilnetz", "Stromnetze", "bauen und warten", 3),
    (r"kabeltiefbau|kabelverleg|kabelmontage|kabelzug", "Kabeltrassen", "verlegen", 1),
    (r"industrieanlage|anlagenbau|industrieelektr|produktionsanlage", "Industrieanlagen", "elektrisch ausrüsten", 3),
    (r"schaltschr|steuerungsbau", "Schaltschränke", "bauen", 2),
    (r"\bsps\b|steuerungstechnik|automatisierungstechnik|prozessautomation", "Steuerungen für Anlagen",
     "programmieren und in Betrieb nehmen", 2),
    (r"inbetriebnahme", "Anlagen", "in Betrieb nehmen", 1),
    (r"photovoltaik|pv-anlage|solaranlage|solarpark", "Photovoltaikanlagen", "installieren", 2),
    (r"batteriespeicher|stromspeicher|energiespeicher", "Stromspeicher", "anschließen", 2),
    (r"ladeinfrastruktur|ladesäule|ladestation|wallbox|e-mobilität|elektromobilität",
     "Ladeinfrastruktur für Elektroautos", "aufbauen", 2),
    (r"windenergie|windkraft|windpark", "Windenergieanlagen", "warten", 2),
    (r"blitzschutz|erdungsanlage", "Blitzschutz- und Erdungsanlagen", "bauen", 1),
    (r"beleuchtung|lichttechnik|lichtanlage", "Beleuchtungsanlagen", "planen und bauen", 1),
    (r"gebäudeautomation|gebäudeleittechnik|\bknx\b|smart home", "Gebäudeautomation", "einrichten", 1),
    (r"brandmelde|sicherheitstechnik|einbruchmelde|videoüberwachung|zutrittskontroll",
     "Sicherheits- und Brandmeldetechnik", "installieren", 1),
    (r"aufzug|fahrtreppe", "Aufzugsanlagen", "warten und modernisieren", 1),
    (r"kältetechnik|klimatechnik|klimaanlage|kälteanlage", "Klima- und Kälteanlagen", "warten", 1),
    (r"rechenzentr", "Rechenzentren", "elektrisch ausrüsten", 2),
    (r"elektroinstallation|elektroinstallationen", "Elektroinstallationen", "ausführen", 1),
    (r"prüfung (?:elektrischer|ortsveränderlicher)|e-check|anlagenprüfung", "elektrische Anlagen", "prüfen", 1),
]
# customers are named only with a field they belong to: rail customers with rail work, utilities with grid work
RAIL_OBJ = {"Bahnstromanlagen", "Oberleitungsanlagen", "Stromschienenanlagen", "Weichenheizanlagen"}
GRID_OBJ = {"Umspannwerke", "Schaltanlagen", "Mittel- und Hochspannungsanlagen", "Trafostationen", "Schutztechnik",
            "Energieverteilungen", "Stromnetze"}
LOCAL_CUSTOMERS = [
    (r"deutsche[nrs]? bahn|\bdb (?:netz|station|energie|infrago)|\bdb ag\b", "die Deutsche Bahn", RAIL_OBJ),
    (r"\bbvg\b", "die BVG", RAIL_OBJ), (r"s-bahn", "die S-Bahn", RAIL_OBJ), (r"\büstra\b", "die Üstra", RAIL_OBJ),
    (r"stadtwerke", "Stadtwerke", GRID_OBJ), (r"netzbetreiber", "Netzbetreiber", GRID_OBJ),
]
# where a job ad stops describing the company and starts describing the job
AD_JOB_PART_RE = re.compile(r"\b(?:ihre|deine|eure|die)\s+aufgaben|aufgaben\s*:|aufgabengebiet|tätigkeiten\s*:|"
                            r"das\s+erwartet|was\s+(?:sie|dich)\s+erwartet|ihr\s+profil|dein\s+profil|"
                            r"wir\s+erwarten|anforderungen|was\s+(?:sie|du)\s+mitbring|wir\s+bieten|"
                            r"unser\s+angebot|deine\s+benefits|ihre\s+vorteile|stellenbeschreibung", re.I)
AD_AGENCY_RE = re.compile(r"für\s+unseren?\s+(?:kunden|mandanten|partner)|unser(?:en?)?\s+(?:kunde|mandant)\b|"
                          r"im\s+auftrag\s+unser|personalvermittlung|arbeitnehmerüberlassung|zeitarbeit", re.I)


def company_part(page: dict) -> str:
    """The text of a page that is about the company: for a job ad only what comes
    before the job's tasks and requirements, and nothing if it is an agency's ad."""
    t = page.get("text", "")
    if page.get("kind") != "stellenanzeige":
        return t
    if AD_AGENCY_RE.search(t):
        return ""
    m = AD_JOB_PART_RE.search(t)
    return t[:m.start()] if m else t[:600]
NATIONWIDE_RE = re.compile(r"deutschlandweit|bundesweit|in ganz deutschland", re.I)


def local_aspekt(pages: list[dict]) -> dict:
    """{konkreter_aspekt}, aspekt_fakt, aspekt_quelle from the pages alone (no Claude); {} if none.
    Only what the texts say about the company counts (for a job ad: its company part),
    and a field must be named at least twice (grid and energy work) or three times (anything else)."""
    texts = [(p.get("url", ""), company_part(p)) for p in pages]
    hits = []
    for pat, obj, verb, weight in LOCAL_FIELDS:
        n, best_url, best_n = 0, "", 0
        for url, t in texts:
            k = len(re.findall(pat, t, re.I))
            n += k
            if k > best_n:
                best_url, best_n = url, k
        if n >= (2 if weight == 3 and obj != "Industrieanlagen" else 3):   # side fields need more proof
            hits.append((n * weight + (2 if weight == 3 else 0), n, obj, verb, best_url, pat, weight))
    if not hits:
        return {}
    hits.sort(key=lambda h: (h[2] == "Anlagen", -h[0]))     # "Anlagen in Betrieb nehmen" only as the second part
    first = hits[0]
    if first[2] == "Anlagen":
        return {}
    second = next((h for h in hits[1:2] if h[0] >= first[0] / 3), None)
    if second is not None and " und " in first[3]:
        second = None              # "… programmieren und in Betrieb nehmen" already has its "und"
    allt = " ".join(t for _, t in texts)
    cust = [label for pat, label, fits in LOCAL_CUSTOMERS if first[2] in fits and re.search(pat, allt, re.I)]
    cust = list(dict.fromkeys(cust))
    lead = ("für " + " und ".join(cust[:2]) + " ") if cust else ("deutschlandweit " if NATIONWIDE_RE.search(allt) else "")
    if second is None:
        body = f"{first[2]} {first[3]}"
    elif second[2] == "Anlagen":                    # "… bauen und in Betrieb nehmen"
        body = f"{first[2]} {first[3]} und {second[3]}"
    elif second[3] == first[3]:
        body = f"{first[2]} und {second[2]} {first[3]}"
    else:
        body = f"{first[2]} {first[3]} und {second[2]} {second[3]}"
    aspekt = (lead + body).strip()
    if len(words(aspekt)) > 14:
        aspekt = (lead + f"{first[2]} {first[3]}").strip()
    fakt = "automatisch aus den Texten (ohne Claude): " + ", ".join(
        f"{'Inbetriebnahme' if h[2] == 'Anlagen' else h[2]} {h[1]}×" for h in hits[:4])
    if cust:
        fakt += "; Kunden genannt: " + ", ".join(cust)
    return {"konkreter_aspekt": aspekt, "aspekt_fakt": fakt, "aspekt_quelle": first[4]}
