"""
How well one job or Ausbildung ad fits *you*: every company asks for something
different (a German Gesellenbrief, a driving licence, C1 German, a Meister ...).
Each ad gets a score 0-100, a priority A-D and plain reasons: what fits, what
speaks against it and what you should check before applying.

Only rules on the ad's own text and its Arbeitsagentur fields - nothing guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

LEVELS = ["A1", "A2", "B1", "B2", "C1", "C2"]

# your experience, as groups of words an ad may ask for
SKILLS_DEFAULT: dict[str, str] = {
    "SPS / Steuerungen": r"\bsps\b|\bs7\b|tia[ -]?portal|step ?7|speicherprogrammierbar|steuerungstechni|"
                         r"steuerungen",
    "Schutztechnik / Mittelspannung": r"schutzrelais|schutztechni|selektivität|mittelspannung|hochspannung|"
                                      r"umspannwerk|schaltanlage|energieverteil|netzstation|trafostation|"
                                      r"stromnetz|netzbetrieb",
    "Schaltpläne lesen": r"schaltpl[aä]n|stromlaufpl[aä]n|elektropl[aä]n|technische\w* zeichnung|"
                         r"elektrische\w* pl[aä]ne|plänen lesen",
    "Fehlersuche / Instandhaltung": r"fehlersuche|fehlerdiagnose|störungs(?:suche|beseitigung|behebung)|"
                                    r"instandhaltung|instandsetzung|wartung|reparatur",
    "Sensoren": r"sensor",
    "Elektromotoren / Antriebe": r"elektromotor|\bmotoren\b|antrieb|frequenzumrichter|umrichter",
    "Installation / Unterverteilungen": r"installation|leitungen\s+verlegen|kabel\w*\s+verlegen|"
                                        r"unterverteil|verdrahtung|verdrahten|schaltschr[aä]nk|"
                                        r"zählerschr[aä]nk|elektroinstallation",
}
SKILLS_AUSBILDUNG_POINTS = 2      # in an Ausbildung ad your experience is a bonus, not a must
SKILL_POINTS = 4
SKILL_MAX = 20

FACHRICHTUNGEN = [
    ("Energie- und Gebäudetechnik", r"energie-?\s*und\s*gebäudetechni|gebäudetechni|elektroinstallat"),
    ("Betriebstechnik", r"betriebstechni|betriebselektri|industrieelektri|instandhalt"),
    ("Automatisierungstechnik", r"automatisierung|steuerungstechni|\bsps\b|inbetriebnahme"),
    ("Geräte und Systeme", r"geräte\s*und\s*system|gerätetechni|elektronikfertig|baugruppen"),
    ("Maschinen und Antriebstechnik", r"maschinen-?\s*und\s*antriebstechni|antriebstechni|elektromaschinen"),
    ("Informations- und Systemtechnik", r"informations-?\s*und\s*(?:system|telekommunikations)techni|"
                                        r"kommunikationstechni|netzwerktechni"),
    ("Sicherheits- / Brandmeldetechnik", r"sicherheitstechni|brandmelde|alarmanlage|einbruchmelde"),
    ("Aufzugstechnik", r"aufzug"),
    ("Photovoltaik / Solar", r"photovoltaik|\bpv\b|solar"),
]
WANTED_DEFAULT = ("Energie- und Gebäudetechnik", "Betriebstechnik", "Automatisierungstechnik", "Geräte und Systeme")

# what kind of job the ad is, from title and Arbeitsagentur Beruf
CORE_RE = re.compile(r"elektroni|elektriker|elektroinstallat|elektroanlagenmonteur|elektromonteur|"
                     r"elektrofachkr|elektrotechnik(?!er)|energieelektroni|elektrotechnisch", re.I)
HELPER_RE = re.compile(r"helfer|hilfskraft|hilfsarbeit|aushilfe|angelernt|ungelernt|montagehelfer|"
                       r"produktionshelfer|mitarbeiter\w*\s+(?:produktion|montage)", re.I)
HIGHER_TITLE_RE = re.compile(r"(?<!haus)(?<!platz)meister|techniker/in - |staatlich\s+gepr|\btechniker\s+(?:für|elektro)|"
                             r"elektrotechniker|projektleiter|bauleiter|teamleiter|abteilungsleiter|"
                             r"bachelor|ingenieur", re.I)
RELATED_RE = re.compile(r"mechatroni|instandhalt|servicetechni|kundendienst|aufzug|kälte|klima|"
                        r"anlagenmechani|haustechni|hausmeister|hauswart|wartung|prüftechni|monteur|"
                        r"maschinen- und anlagenführer|anlagenführer|inbetriebnahme|messtechni", re.I)

# --- what the ad asks for ---------------------------------------------------------
NEED_ABSCHLUSS_RE = re.compile(
    r"(?:abgeschlossene|erfolgreich\s+abgeschlossene|absolvierte|fertige)\w*\s+(?:\w+\s+){0,3}"
    r"(?:berufs)?ausbildung|gesellenbrief|gesellenprüfung|facharbeiterbrief|"
    r"ausbildung\s+als\s+elektr\w+[^.\n]{0,40}(?:voraussetzung|erforderlich|zwingend)|"
    r"elektrofachkraft\s+(?:nach|gemäß|i\.\s*s\.)\s*(?:din|dguv|vde)", re.I)
SOFT_ABSCHLUSS_RE = re.compile(
    r"oder\s+(?:eine\s+)?vergleichbar|vergleichbare\w*\s+(?:qualifikation|ausbildung|abschluss|kenntnisse)|"
    r"oder\s+(?:mehrjährige\s+)?(?:berufs)?erfahrung|bzw\.\s+vergleichbar|o\.\s*ä\.|oder\s+ähnlich|"
    r"wünschenswert|von\s+vorteil|idealerweise", re.I)
QUEREIN_RE = re.compile(
    r"quereinsteiger|quereinstieg|auch\s+ohne\s+(?:abgeschlossene\s+)?(?:berufs)?ausbildung|"
    r"ohne\s+(?:vorkenntnisse|berufserfahrung|ausbildung)|keine\s+ausbildung\s+(?:erforderlich|notwendig|nötig)|"
    r"angelernt|anlernen|wir\s+lernen\s+(?:sie|dich)\s+an|gründliche\s+einarbeitung|"
    r"umfassende\s+einarbeitung|berufseinsteiger|berufsanfänger", re.I)
HIGHER_NEED_RE = re.compile(
    r"meisterbrief|meisterprüfung|(?<!haus)(?:elektrotechnik|elektro|industrie)?meister(?:in)?\s*(?:/|oder|bzw)|"
    r"(?:staatlich\s+geprüfte?r?\s+)?techniker(?:ausbildung|abschluss)|staatlich\s+geprüfte?r?\s+techniker",
    re.I)
STUDIUM_NEED_RE = re.compile(
    r"abgeschlossene\w*\s+(?:\w+\s+){0,3}studium|studium\s+(?:der|im\s+bereich|in)\s+(?:\w+\s+)?elektro|"
    r"hochschulabschluss|bachelor|diplom-?ingenieur|ingenieurstudium|studium\s+der\s+(?:ingenieur|technik)", re.I)
ELEKTRO_FIELD_RE = re.compile(r"elektr|energie|automatis|netz|schutz|gebäudetechn|steuerung|hardware|knx|"
                              r"inbetrieb|fpga|pcb|leistungs|antrieb|mess|regel|sps|schaltanlag|electric|electronic|power|tga", re.I)
ENGINEER_TITLE_RE = re.compile(r"ingenieur|engineer|bachelor|elektrotechniker(?!meister)", re.I)
ANERKENNUNG_RE = re.compile(
    r"anerkennungs(?:partnerschaft|verfahren)|anerkennung\s+(?:ihres|deines|ausländischer|des)|"
    r"ausländische\w*\s+(?:abschlüsse|berufsabschl|qualifikation)|im\s+ausland\s+erworben|"
    r"internationale\w*\s+(?:fachkräfte|bewerber)|aus\s+dem\s+ausland|visum|relocation|"
    r"unterstützung\s+bei\s+(?:behörden|amtsgängen|der\s+anerkennung|visum)", re.I)
YEARS_RE = re.compile(r"(?:mindestens|mind\.|min\.)\s*(\d+)\s*jahr|(\d+)\+?\s*jahre?\w*\s+(?:berufs)?erfahrung|"
                      r"mehrjährige\w*\s+(?:berufs)?erfahrung", re.I)
FS_RE = re.compile(r"führerschein|fahrerlaubnis", re.I)
FS_NEED_RE = re.compile(r"(?:führerschein|fahrerlaubnis)\w*\s*(?:der\s+)?(?:klasse\s*|kl\.\s*)?"
                        r"(b|be|c1|c1e|c|ce|3)\b|pkw-?führerschein|(?:führerschein|fahrerlaubnis)\s+"
                        r"(?:erforderlich|zwingend|notwendig|voraussetzung|ist\s+(?:erforderlich|ein\s+muss|"
                        r"pflicht))", re.I)
FS_SOFT_RE = re.compile(r"(?:führerschein|fahrerlaubnis)[^.\n]{0,40}(?:wünschenswert|von\s+vorteil|"
                        r"vorteilhaft|idealerweise|gerne)|(?:wünschenswert|von\s+vorteil|idealerweise)"
                        r"[^.\n]{0,40}(?:führerschein|fahrerlaubnis)", re.I)
FS_BENEFIT_RE = re.compile(r"führerschein\w*\s*(?:zuschuss|finanzierung)|(?:zuschuss|finanzier\w*|übernehm\w*|"
                           r"bezahl\w*|unterstütz\w*)[^.\n]{0,40}führerschein|führerschein[^.\n]{0,40}"
                           r"(?:finanzier|bezahlt|übernommen|zuschuss|machen\s+lassen)", re.I)
DE_LEVEL_RE = re.compile(r"deutsch\w*[^\n]{0,40}?\b(A1|A2|B1|B2|C1|C2)\b|\b(A1|A2|B1|B2|C1|C2)\b[^\n]{0,25}"
                         r"deutsch", re.I)
DE_HIGH_RE = re.compile(r"(?:verhandlungssicher|fließend|muttersprach|exzellent|perfekt|"
                        r"sehr\s+gut|hervorragend)\w*\s+(?:\w+\s+){0,2}deutsch|deutsch\w*\s+(?:\w+\s+){0,3}"
                        r"(?:verhandlungssicher|fließend|muttersprach)", re.I)
DE_LOW_RE = re.compile(r"(?:gute|grund|ausreichende|solide|basis)\w*\s+(?:\w+\s+){0,2}deutsch|"
                       r"keine\s+deutschkenntnisse|deutsch\w*\s+(?:\w+\s+){0,2}"
                       r"(?:von\s+vorteil|wünschenswert|grundkenntnisse)|englisch\s+(?:oder|bzw\.?)\s+deutsch", re.I)
SCHICHT_RE = re.compile(r"schichtbetrieb|schichtdienst|wechselschicht|nachtschicht|\d-schicht|rufbereitschaft|"
                        r"bereitschaftsdienst", re.I)
MONTAGE_RE = re.compile(r"bundesweit\w*\s+(?:montage|einsatz|einsätze|baustellen)|montagetätigkeit|"
                        r"reisebereitschaft|reisetätigkeit|auswärtstätigkeit|europaweit|weltweit\w*\s+einsätze", re.I)
TARIF_RE = re.compile(r"tarifvertrag|tarifgebunden|nach\s+tarif|tarifliche|\btv[öo]d\b|ig\s*metall|tarifgehalt", re.I)
HOUSING_RE = re.compile(r"(?:mitarbeiter|personal|azubi)(?:wohnung|unterkunft|zimmer|apartment)|"
                        r"unterkunft\s+(?:wird\s+)?(?:gestellt|möglich|vorhanden)|hilfe\s+bei\s+der\s+wohnungssuche|"
                        r"unterstützung\s+bei\s+der\s+wohnungssuche", re.I)
NO_FOREIGN_RE = re.compile(r"keine\s+bewerbungen\s+aus\s+dem\s+ausland|aus\s+dem\s+ausland\s+(?:können|werden)\s+"
                           r"(?:leider\s+)?(?:nicht|keine)|kein\s+visum|keine\s+visa|"
                           r"(?:gültige|bestehende)\s+arbeitserlaubnis\s+(?:ist\s+)?(?:erforderlich|voraussetzung)",
                           re.I)
APPLY_URL_RE = re.compile(r"\]\((https?://[^)\s]+)\)|(https?://\S+)")
# the employer's own number for this opening: to be named in the application
REF_RE = re.compile(
    r"(?:kennziffer|kennzahl|kennnummer|kenn-?nr\.?|referenz(?:nummer|-?nr\.?|code)?|ref\.?\s*-?\s*nr\.?|"
    r"ref(?:erence)?\s*(?:no\.?|number|id|code)|stellen-?(?:id|nummer|nr\.?|kennziffer)|job-?(?:id|nr\.?|nummer|code)|"
    r"chiffre(?:nummer)?|ausschreibungs-?(?:nummer|nr\.?|kennziffer)|vakanz-?(?:nummer|nr\.?)|requisition\s*(?:id|no\.?)|"
    r"projekt-?nr\.?|ausschreibung\s+nr\.?)"
    r"\s*(?:lautet|ist|der\s+stelle)?\s*[:#.]?\s*[\"„“'(]?\s*([A-Za-z0-9][A-Za-z0-9\-_/.]{1,30}[A-Za-z0-9])", re.I)


def reference(text: str, chiffre: str = "") -> str:
    """The employer's reference for this opening (Kennziffer, Job-ID, Chiffre ...), '' if none is named."""
    ok = lambda r: bool(re.search(r"\d", r)) and not re.fullmatch(r"\d{1,2}|(?:19|20)\d\d", r) and len(r) <= 40
    chiffre = (chiffre or "").strip()
    if chiffre and ok(chiffre) and " " not in chiffre:   # companies sometimes type a word into this field
        return chiffre
    for m in REF_RE.finditer(text or ""):
        ref = m.group(1).rstrip(".")
        if ok(ref):
            return ref
    return ""


ABSCHLUSS = ("bachelor", "anerkannt", "ausland", "keiner")


@dataclass
class Me:
    """What the score compares the ad with (from the settings)."""
    deutsch: str = "B2"
    fuehrerschein: str = "unbekannt"     # "ja" | "nein" | "unbekannt"
    abschluss: str = "ausland"           # "bachelor" | "anerkannt" | "ausland" | "keiner"
    visum: bool = True                   # needs a visa / work permit for Germany
    wanted: tuple = WANTED_DEFAULT
    skills: dict = field(default_factory=lambda: dict(SKILLS_DEFAULT))

    @classmethod
    def from_settings(cls, st: dict) -> "Me":
        de = str(st.get("fit_deutsch") or "B2").upper()
        fs = str(st.get("fit_fuehrerschein") or "unbekannt").lower()
        ab = str(st.get("fit_abschluss") or "ausland").lower()
        return cls(deutsch=de if de in LEVELS else "B2",
                   fuehrerschein=fs if fs in ("ja", "nein", "unbekannt") else "unbekannt",
                   abschluss=ab if ab in ABSCHLUSS else "ausland",
                   visum=bool(st.get("fit_visum", True)))


def _hit(rx: re.Pattern, text: str, width: int = 70) -> str:
    """The line (or bullet point) around the first match, to show where a reason comes from."""
    m = rx.search(text)
    if not m:
        return ""
    lo = max(text.rfind("\n", 0, m.start()) + 1, m.start() - width)
    hi = text.find("\n", m.end())
    hi = min(hi if hi >= 0 else len(text), m.end() + width)
    while lo > 0 and text[lo - 1] not in " \n" and lo < m.start():
        lo += 1
    while hi < len(text) and text[hi] not in " \n" and hi > m.end():
        hi -= 1
    return re.sub(r"\s+", " ", text[lo:hi]).strip(" -*•·:;,")


def fachrichtung(*texts: str) -> str:
    hay = " ".join(t for t in texts if t)
    found = [name for name, rx in FACHRICHTUNGEN if re.search(rx, hay, re.I)]
    return ", ".join(found[:3])


def job_kind(title: str, berufe: str) -> str:
    """core | helper | higher | related | other"""
    t, b = title or "", berufe or ""
    if HIGHER_TITLE_RE.search(t) and not re.search(r"servicetechni|prüftechni", t, re.I):
        return "higher"
    if re.search(r"ingenieur|engineer", b, re.I):      # the Arbeitsagentur files it as an engineering job
        return "higher"
    if re.search(r"helfer/in - elektro", b, re.I) or (HELPER_RE.search(t) and re.search(r"elektr", t + b, re.I)):
        return "helper"
    if HELPER_RE.search(t) or re.search(r"helfer/in", b, re.I):
        return "helper"
    if CORE_RE.search(t) or CORE_RE.search(b):
        return "core"
    if RELATED_RE.search(t) or RELATED_RE.search(b):
        return "related"
    return "other"


def level_of(score: int, blocked: bool) -> str:
    if blocked or score < 40:
        return "D"
    if score >= 70:
        return "A"
    if score >= 55:
        return "B"
    return "C"


LEVEL_TEXT = {"A": "sehr passend", "B": "passend", "C": "möglich", "D": "schwierig"}


def assess(item: dict, detail: dict, kind: str, me: Me, today: date | None = None) -> dict:
    """item: one entry of the Arbeitsagentur search list, detail: its full ad
    (may be empty), kind: "job" | "ausbildung". Returns the score and the reasons."""
    today = today or date.today()
    title = item.get("stellenangebotsTitel") or detail.get("stellenangebotsTitel") or ""
    berufe = " | ".join(x for x in [item.get("hauptberuf") or detail.get("hauptberuf") or "",
                                    *(item.get("alleBerufe") or []), detail.get("alternativBeruf1") or "",
                                    detail.get("alternativBeruf2") or ""] if x)
    text = re.sub(r"[*_#>]+", "", detail.get("stellenangebotsBeschreibung") or "")
    low = text.lower()
    plus, minus, check = [], [], []
    score = 50
    blocked = False
    job = kind == "job"

    # 1. what kind of work it is
    k = job_kind(title, berufe)
    if job:
        if k == "core":
            score += 10
            plus.append("Elektro-Stelle, genau dein Beruf")
        elif k == "helper":
            if me.visum:
                score += 2
                plus.append("Helfer-Stelle: ohne deutschen Abschluss möglich")
                check.append("Helfer-Stelle: ein Arbeitsvisum gibt es meist nur für Fachkräfte. Frag, ob sie "
                             "dich über eine Anerkennungspartnerschaft oder Ausbildung einstellen würden")
            else:
                score += 12
                plus.append("Helfer-Stelle: ohne deutschen Abschluss möglich, guter Einstieg")
        elif k == "related":
            plus.append("verwandter Beruf, deine Elektro-Erfahrung hilft")
        elif k == "higher" and me.abschluss == "bachelor" and ENGINEER_TITLE_RE.search(title) \
                and not re.search(r"meister|leiter|staatlich", title, re.I) and ELEKTRO_FIELD_RE.search(title):
            k = "engineer"
            score += 5
            plus.append("Ingenieur-Stelle: dein Bachelor Elektrotechnik passt")
            check.append("frag, ob Berufseinsteiger ohne jahrelange Erfahrung genommen werden")
        elif k == "higher":
            score -= 25
            minus.append("Stelle für Meister/Techniker/Leitung" + (" oder Ingenieure außerhalb der Elektrotechnik"
                                                                    if me.abschluss == "bachelor" else "/Ingenieure"))
        else:
            score -= 10
            minus.append("kaum Elektro-Bezug")
    fr = fachrichtung(title, berufe, low[:1500])
    if fr:
        if any(w in fr for w in me.wanted):
            score += 5
            plus.append(f"Fachrichtung {fr}")
        else:
            check.append(f"Fachrichtung {fr}")

    # 2. qualification asked for
    querein = bool(item.get("quereinstiegGeeignet") or detail.get("quereinstiegGeeignet"))
    q_snip = _hit(QUEREIN_RE, text)
    if job:
        if querein or q_snip:
            score += 15
            plus.append("Quereinstieg möglich" + (f": „{q_snip}“" if q_snip else " (laut Arbeitsagentur)"))
        need = _hit(NEED_ABSCHLUSS_RE, text, 90)
        if need and re.search(r"\bkeine?n?\s+(?:deutschen\s+)?(?:gesellenbrief|abschluss|ausbildung)", need, re.I):
            score += 8
            plus.append(f"kein deutscher Abschluss nötig: „{need}“")
            need = ""
        if need and k not in ("helper", "engineer") and me.abschluss == "bachelor":
            soft = SOFT_ABSCHLUSS_RE.search(need) or re.search(r"studium|hochschul", need, re.I)
            if not soft:
                score -= 3
            check.append("verlangt eine abgeschlossene Berufsausbildung, du hast einen Bachelor Elektrotechnik: im Anschreiben kurz erklären, "
                         "Zeugnisbewertung der ZAB beilegen")
            need = ""
        if need and k != "helper" and me.abschluss != "anerkannt":
            soft = SOFT_ABSCHLUSS_RE.search(need)
            if soft or querein or q_snip:
                score -= 6
                minus.append(f"wünscht abgeschlossene Ausbildung, „vergleichbar“ zählt auch: „{need}“")
            else:
                score -= 15
                minus.append(f"verlangt abgeschlossene Ausbildung: „{need}“")
            if me.abschluss == "ausland":
                check.append("dein ausländischer Abschluss: Anerkennung beantragen (anerkennung-in-deutschland.de)")
        higher = _hit(HIGHER_NEED_RE, text)
        if higher and k not in ("higher", "engineer"):
            score -= 20
            minus.append(f"verlangt Meister/Techniker: „{higher}“")
        studium = _hit(STUDIUM_NEED_RE, text)
        if studium:
            if me.abschluss == "bachelor":
                score += 8
                plus.append(f"verlangt ein Studium, dein Bachelor Elektrotechnik passt: „{studium}“")
            elif k != "higher":
                score -= 20
                minus.append(f"verlangt ein Studium: „{studium}“")
        ym = YEARS_RE.search(text)
        if ym:
            years = int(ym.group(1) or ym.group(2) or 3)
            if years >= 3 or "mehrjährig" in ym.group(0).lower():
                score -= 15 if k == "engineer" else 6
                minus.append(f"will mehrere Jahre Berufserfahrung: „{_hit(YEARS_RE, text, 40)}“")
            elif years >= 1:
                check.append(f"Berufserfahrung: „{_hit(YEARS_RE, text, 40)}“ (deine Praktika nennen)")
    else:
        if k in ("core", "helper") and re.search(r"elektroni", title + berufe, re.I):
            score += 10
            plus.append("Ausbildung zum Elektroniker, genau dein Ziel")
        start = (detail.get("eintrittszeitraum") or item.get("eintrittszeitraum") or {}).get("von", "")
        if start[:4].isdigit():
            y, m = int(start[:4]), int(start[5:7] or 1)
            if (y, m) < (today.year, today.month) and today.month >= 9:
                score -= 8
                check.append(f"Beginn {start}: schon vorbei, frag nach einem Platz für {today.year + 1}")
            elif y > today.year:
                score += 3
                plus.append(f"Beginn {y}")
        if querein or q_snip:
            score += 3

    # 3. your experience in the ad's tasks and profile
    pts = SKILL_POINTS if job else SKILLS_AUSBILDUNG_POINTS
    matched = [name for name, rx in me.skills.items() if re.search(rx, low)]
    if matched:
        score += min(SKILL_MAX, pts * len(matched))
        plus.append("passt zu deiner Erfahrung: " + ", ".join(matched))

    # 4. German
    lv = DE_LEVEL_RE.search(text)
    mine = LEVELS.index(me.deutsch)
    if lv:
        need = (lv.group(1) or lv.group(2)).upper()
        if LEVELS.index(need) > mine:
            score -= 12
            minus.append(f"verlangt Deutsch {need} (du: {me.deutsch})")
        else:
            score += 4
            plus.append(f"Deutsch {need} verlangt, dein {me.deutsch} reicht")
    elif DE_HIGH_RE.search(text):
        if mine >= LEVELS.index("C1"):
            plus.append("sehr gutes Deutsch verlangt, passt")
        else:
            score -= 6
            minus.append(f"verlangt sehr gutes Deutsch: „{_hit(DE_HIGH_RE, text, 30)}“")
    elif DE_LOW_RE.search(text):
        score += 3
        snip = _hit(DE_LOW_RE, text, 30)
        plus.append(("kein Deutsch verlangt" if re.search(r"keine\s+deutsch", snip, re.I)
                     else "gute Deutschkenntnisse reichen") + f": „{snip}“")

    # 5. driving licence
    benefit = FS_BENEFIT_RE.search(text)
    if benefit:
        score += 2
        plus.append(f"hilft beim Führerschein: „{_hit(FS_BENEFIT_RE, text, 30)}“")
    if FS_RE.search(FS_BENEFIT_RE.sub(" ", text)):
        text_fs = FS_BENEFIT_RE.sub(" ", text)
        soft = FS_SOFT_RE.search(text_fs)
        need = FS_NEED_RE.search(text_fs)
        hard = bool(need) and not soft
        what = "Führerschein " + ((need.group(1) if need and need.group(1) else "B").upper())
        if me.fuehrerschein == "ja":
            score += 2
            plus.append(f"{what} verlangt, hast du")
        elif me.fuehrerschein == "nein":
            if hard:
                score -= 15
                minus.append(f"verlangt {what}")
            else:
                score -= 4
                check.append(f"{what} gewünscht (nicht Pflicht)")
        else:
            check.append(f"{what} {'verlangt' if hard else 'gewünscht'}: hast du ihn? (Einstellungen)")

    # 6. can they employ someone from abroad?
    ae = detail.get("istArbeitnehmerUeberlassung")
    pv = detail.get("istPrivateArbeitsvermittlung")
    if ae:
        if me.visum and job:
            score -= 20
            blocked = True
            minus.append("Zeitarbeit: mit Arbeitsvisum meist nicht erlaubt (Aufenthaltsgesetz § 40)")
        else:
            score -= 8
            minus.append("Zeitarbeit (Leiharbeit), nicht der Betrieb selbst")
    if pv:
        score -= 5
        check.append("Personalvermittlung: frag, wer der eigentliche Arbeitgeber ist")
    if NO_FOREIGN_RE.search(text):
        if me.visum:
            score -= 30
            blocked = True
        minus.append(f"keine Bewerbungen aus dem Ausland: „{_hit(NO_FOREIGN_RE, text, 40)}“")
    elif me.visum and ANERKENNUNG_RE.search(text):
        score += 10
        plus.append(f"offen für Bewerber aus dem Ausland: „{_hit(ANERKENNUNG_RE, text, 40)}“")
    if HOUSING_RE.search(text):
        score += 3
        plus.append(f"Hilfe bei der Wohnung: „{_hit(HOUSING_RE, text, 30)}“")
    if TARIF_RE.search(text):
        score += 2
        plus.append("Tarifvertrag")

    # 7. contract
    if detail.get("istGeringfuegigeBeschaeftigung"):
        score -= 20
        minus.append("Minijob")
    if detail.get("arbeitszeitVollzeit") is False and job:
        check.append("keine Vollzeit")
    if (detail.get("vertragsdauer") or "") == "BEFRISTET":
        check.append("befristet")
    if SCHICHT_RE.search(text):
        check.append(f"Schicht/Bereitschaft: „{_hit(SCHICHT_RE, text, 25)}“")
    if MONTAGE_RE.search(text):
        check.append(f"viel unterwegs: „{_hit(MONTAGE_RE, text, 25)}“")

    # 8. how fresh the ad is
    pub = item.get("datumErsteVeroeffentlichung") or detail.get("datumErsteVeroeffentlichung") or ""
    try:
        age = (today - date.fromisoformat(pub[:10])).days
    except ValueError:
        age = None
    if age is not None:
        if age <= 14:
            score += 3
            plus.append(f"neue Anzeige ({age} Tage)")
        elif age > 90:
            score -= 5 if age <= 180 else 8
            check.append(f"Anzeige ist {age} Tage alt: kurz anrufen, ob die Stelle noch frei ist")

    if not text:
        check.append("Anzeigentext nicht gelesen: Anforderungen selbst prüfen")
    score = max(0, min(100, score))
    if job and k == "other":
        score = min(score, 50)        # not Elektro work: at most "möglich"
    lvl = level_of(score, blocked)
    m = APPLY_URL_RE.search(text)
    return {
        "fit": score, "level": lvl, "plus": plus, "minus": minus, "check": check, "fachrichtung": fr,
        "kind": k, "zeitarbeit": bool(ae), "quereinstieg": querein or bool(q_snip),
        "beruf": item.get("hauptberuf") or detail.get("hauptberuf") or "",
        "gehalt": salary(detail), "arbeitszeit": ("Vollzeit" if detail.get("arbeitszeitVollzeit") else
                                                  "Teilzeit" if detail.get("arbeitszeitVollzeit") is False else ""),
        "vertrag": {"UNBEFRISTET": "unbefristet", "BEFRISTET": "befristet"}.get(detail.get("vertragsdauer") or "", ""),
        "published": pub[:10], "entfernung": item.get("entfernung", ""),
        "apply_url": (m.group(1) or m.group(2)).rstrip(".,;") if m else "",
        "ref": reference(text, detail.get("chiffrenummer") or ""),
    }


def salary(d: dict) -> str:
    lo, hi = d.get("gehaltsspanneVon"), d.get("gehaltsspanneBis")
    if not lo and not hi:
        return ""
    unit = {"STUNDENLOHN": " €/Std.", "MONATSGEHALT": " €/Monat", "JAHRESGEHALT": " €/Jahr"}.get(
        d.get("verguetungsangabe") or "", " €")
    f = lambda x: f"{x:,.2f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", ".") \
        if x and x < 1000 else f"{x:,.0f}".replace(",", ".") if x else ""
    return (f"{f(lo)}–{f(hi)}" if lo and hi and lo != hi else f(lo or hi)) + unit


def assess_title(title: str, kind: str, me: Me) -> dict:
    """A job found only on the company's website: just its title is known."""
    res = assess({"stellenangebotsTitel": title}, {}, kind, me)
    res["check"] = [c for c in res["check"] if not c.startswith("Anzeigentext")] + \
        ["nur auf der Website: Anforderungen dort lesen"]
    return res
