"""
Search profiles ("Bereiche"): what to look for in OpenStreetMap, which words on
a website count as evidence (training / hiring), and what to ask the
Arbeitsagentur job search for.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

# --------------------------------------------------------------------------
# shared helpers
# --------------------------------------------------------------------------

_NOT_A_PLACE = ("highway", "railway", "public_transport", "route", "boundary", "landuse", "natural",
                "waterway", "place")
_BUSINESS_KEYS = ("amenity", "office", "healthcare", "social_facility", "addr:street", "website",
                  "contact:website", "building", "phone", "contact:phone", "craft", "shop", "tourism")


def _base_reject(tags: dict) -> bool:
    if any(k in tags for k in _NOT_A_PLACE):
        return True
    return tags.get("disused") == "yes" or tags.get("abandoned") == "yes" or "disused:amenity" in tags


def _name(tags: dict) -> str:
    return tags.get("name", "") or tags.get("operator", "")


# ==========================================================================
# Pflege (Ausbildung Pflegefachmann/-frau)
# ==========================================================================

AMBULANT_NAME_RE = (
    "Pflegedienst|Sozialstation|Diakoniestation|Krankenpflege|ambulante Pflege|"
    "Ambulanter Dienst|Pflegeteam|Hauskrankenpflege|Pflegestation|Seniorenpflege|"
    "Intensivpflege|Heimbeatmung|Pflege daheim|Pflege zu Hause|Pflegeservice"
)
PFLEGE_BROAD_NAME_RE = (
    "Altenheim|Altenpflege|Altenzentrum|Altersheim|Seniorenheim|Seniorenzentrum|Seniorenresidenz|"
    "Seniorenstift|Seniorenwohn|Seniorenhaus|Seniorendomizil|Seniorenpark|Pflegeheim|Pflegezentrum|"
    "Pflegeeinrichtung|Pflegewohn|Pflegehaus|Pflegestift|Wohnstift|Hospiz|Tagespflege|Kurzzeitpflege|"
    "Klinik|Krankenhaus|Spital|Rehazentrum|Reha-Zentrum|Rehabilitationszentrum|Wohnpflege|Pflegeheimat"
)
PFLEGE_EXCLUDE_RE = re.compile(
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
_NOT_ELDERLY = {"child", "children", "juvenile", "youth", "orphan", "family", "migrant", "refugee",
                "homeless", "drug_addicted", "victim"}
_IRRELEVANT_HC = {"pharmacy", "doctor", "dentist", "physiotherapist", "optometrist", "psychotherapist",
                  "laboratory", "blood_donation", "sample_collection", "speech_therapist",
                  "occupational_therapist", "podiatrist", "alternative", "audiologist"}
_CARE_AMENITY = {"hospital", "clinic", "nursing_home", "social_facility", "hospice", "social_centre"}
_NOT_CARE_SF = {"workshop", "food_bank", "soup_kitchen", "shelter", "clothing_bank", "dairy_kitchen"}
_SENIOR_CARE_NAME = re.compile(r"senior|alten|pflege|demenz|betreut|wohngemeinschaft|\bwg\b", re.I)
_SCHOOL_NAME = re.compile(r"schule|akademie|bildungszentrum|bildungsinstitut|campus", re.I)
_AMB_RE = re.compile(AMBULANT_NAME_RE, re.I)
_PFLEGE_BROAD_RE = re.compile(PFLEGE_BROAD_NAME_RE, re.I)


def classify_pflege(tags: dict, broad: bool = True) -> tuple[str, str] | None:
    if _base_reject(tags):
        return None
    name = _name(tags)
    if PFLEGE_EXCLUDE_RE.search(name):
        return None
    am, sf, hc = tags.get("amenity", ""), tags.get("social_facility", ""), tags.get("healthcare", "")
    sf_for = set(re.split(r"[;, ]+", tags.get("social_facility:for", "").lower())) - {""}
    if hc in _IRRELEVANT_HC or am in ("pharmacy", "doctors", "dentist", "parking", "school", "kindergarten"):
        return None
    if sf in _NOT_CARE_SF:
        return None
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
    if _SCHOOL_NAME.search(name):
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
    if sf_for & _NOT_ELDERLY and not (sf_for & {"senior", "disabled", "ill", "mental_health"}):
        return None
    senior = "senior" in sf_for or bool(_SENIOR_CARE_NAME.search(name))
    if sf == "day_care":
        return ("Tagespflege", "broad: social_facility=day_care") if (senior or not sf_for) else None
    if sf == "group_home":
        if senior or sf_for & {"ill"}:
            return "Pflege-Wohngemeinschaft", "broad: social_facility=group_home (senior/care)"
        return None
    if "senior" in sf_for and (am == "social_facility" or sf):
        return "Senioreneinrichtung", "broad: social_facility:for=senior"
    m = _PFLEGE_BROAD_RE.search(name)
    care_tagged = am in _CARE_AMENITY or (hc and hc not in _IRRELEVANT_HC) or sf or \
        tags.get("office") in ("association", "ngo", "company", "charity", "healthcare") or \
        tags.get("building") in ("hospital", "nursing_home", "retirement_home")
    if m and care_tagged and not tags.get("building:part"):
        word = m.group(0).lower()
        typ = ("Hospiz" if "hospiz" in word else "Tagespflege" if "tagespflege" in word
               else "Klinik" if re.search(r"klinik|krankenhaus|spital", word)
               else "Rehaklinik" if "reha" in word else "Pflegeheim")
        return typ, f"broad: name~{m.group(0)}"
    return None


# ==========================================================================
# Elektro (Ausbildung Elektroniker/in, Stelle als Elektroniker/in)
# ==========================================================================

ELEKTRO_NAME_RE = (
    "Elektro|Elektrotechnik|Elektroanlagen|Elektroinstallation|Elektromeister|Elektrobau|"
    "Elektrodienst|Elektroservice|Gebäudetechnik|Haustechnik|Energietechnik|Elektronik"
)
ELEKTRO_BROAD_NAME_RE = (
    "Automatisierung|Automation|Schaltanlagen|Schaltschrank|Steuerungstechnik|Photovoltaik|Solartechnik|"
    "Antriebstechnik|Sicherheitstechnik|Netzwerktechnik|Kommunikationstechnik|Stadtwerke|Energieversorg|"
    "Anlagenbau|Mess- und Regel|MSR|Blitzschutz|Kältetechnik|Klimatechnik"
)
ELEKTRO_EXCLUDE_RE = re.compile(
    r"media ?markt|saturn|euronics|expert\b|conrad|fahrrad|e-?bike|\bauto|kfz|tankstelle|ladesäule|"
    r"ladestation|charging|zigarette|e-?zigarette|vape|dampf|handy|smartphone|elektroschrott|"
    r"wertstoff|recycling|parkplatz|haltestelle|schule\b|gymnasium|kita\b",
    re.I)
_ELEKTRO_RE = re.compile(ELEKTRO_NAME_RE, re.I)
_ELEKTRO_BROAD_RE = re.compile(ELEKTRO_BROAD_NAME_RE, re.I)
_ELEKTRO_BAD_AMENITY = {"charging_station", "parking", "fuel", "vending_machine", "atm", "post_box",
                        "recycling", "waste_disposal", "school", "kindergarten"}


_INDUSTRY = {"factory", "manufacturing", "electrical", "chemical", "food_industry", "brewery", "sawmill",
             "machine_shop", "refinery", "automotive_industry", "aerospace", "paper_mill", "steelmaking",
             "distributor", "logistics", "warehouse", "printing", "plastic", "metal_processing"}
_NOT_INDUSTRY_RE = re.compile(r"gebiet|gewerbepark|industriepark|\bpark\b|zone|lagerplatz|historisch|museum|"
                              r"ruine|ehemalig|bauhof|deponie|wertstoff|autohaus|kläranlage|wasserwerk\s*alt|"
                              r"hauptgebäude|halle\s*\d|tor\s*\d|parkplatz", re.I)


def classify_elektro(tags: dict, broad: bool = True) -> tuple[str, str] | None:
    industrial = broad and (tags.get("industrial") in _INDUSTRY or tags.get("man_made") == "works") \
        and not any(k in tags for k in ("highway", "railway", "boundary", "natural", "waterway", "place"))
    if _base_reject(tags) and not industrial:
        return None
    name = _name(tags)
    if ELEKTRO_EXCLUDE_RE.search(name) or tags.get("amenity") in _ELEKTRO_BAD_AMENITY:
        return None
    craft, shop, office = tags.get("craft", ""), tags.get("shop", ""), tags.get("office", "")
    if craft == "electrician":
        return "Elektrobetrieb", "core: craft=electrician"
    if office == "energy_supplier":
        return "Energieversorger / Stadtwerke", "core: office=energy_supplier"
    if craft in ("photovoltaic", "solar"):
        return "Photovoltaik / Solar", f"core: craft={craft}"
    m = _ELEKTRO_RE.search(name)
    if m and (craft or office or shop in ("electrical", "trade") or "addr:street" in tags or "website" in tags):
        if shop and shop not in ("electrical", "trade"):
            return None
        return "Elektrobetrieb", f"core: name~{m.group(0)}"
    if not broad:
        return None
    if shop == "electrical":
        return "Elektrofachhandel / -betrieb", "broad: shop=electrical"
    if craft == "electronics_repair":
        return "Elektronik-Reparatur", "broad: craft=electronics_repair"
    if craft == "hvac":
        return "Heizung / Klima / Gebäudetechnik", "broad: craft=hvac"
    m = _ELEKTRO_BROAD_RE.search(name)
    if m and (craft or office or tags.get("man_made") == "works" or "addr:street" in tags or "website" in tags):
        if shop:
            return None
        return "Technik- / Industriebetrieb", f"broad: name~{m.group(0)}"
    if tags.get("man_made") == "works" or tags.get("industrial") in _INDUSTRY:
        # factories need Betriebselektriker and train Elektroniker für Betriebstechnik
        if _NOT_INDUSTRY_RE.search(name):
            return None
        why = "man_made=works" if tags.get("man_made") == "works" else f"industrial={tags['industrial']}"
        return "Industriebetrieb", f"broad: {why}"
    return None


# ==========================================================================
# Gastronomie (Ausbildung Fachkraft für Restaurants und Veranstaltungsgastronomie)
# ==========================================================================

GASTRO_NAME_RE = "Hotel|Gasthof|Gasthaus|Landgasthof|Brauhaus|Wirtshaus|Romantikhotel|Schlosshotel"
GASTRO_EXCLUDE_RE = re.compile(
    r"mcdonald|burger king|kfc|subway|domino|pizza hut|döner|doener|kebab|imbiss|snack|"
    r"bäckerei|baeckerei|backhaus|backstube|starbucks|coffee fellows|tchibo|balzac|espresso house|"
    r"hundehotel|tierhotel|katzenhotel|hotel mama|insektenhotel|bienenhotel|parkplatz|haltestelle",
    re.I)
_GASTRO_RE = re.compile(GASTRO_NAME_RE, re.I)


def classify_gastro(tags: dict, broad: bool = True) -> tuple[str, str] | None:
    if _base_reject(tags):
        return None
    name = _name(tags)
    if GASTRO_EXCLUDE_RE.search(name):
        return None
    am, tour = tags.get("amenity", ""), tags.get("tourism", "")
    if tour == "hotel":
        return "Hotel", "core: tourism=hotel"
    if am == "restaurant":
        if tags.get("cuisine", "") in ("burger", "kebab", "sandwich"):
            return None
        return "Restaurant", "core: amenity=restaurant"
    if not broad:
        return None
    if am == "events_venue" or am == "conference_centre":
        return "Veranstaltungsort", f"broad: amenity={am}"
    if tags.get("craft") == "caterer":
        return "Catering", "broad: craft=caterer"
    if am == "biergarten":
        return "Biergarten", "broad: amenity=biergarten"
    if tour in ("guest_house", "motel"):
        return "Pension / Gasthof", f"broad: tourism={tour}"
    if tour == "hostel":
        return "Jugendherberge / Hostel", "broad: tourism=hostel"
    if tags.get("leisure") == "resort" or tour == "theme_park":
        return "Resort / Freizeitpark", f"broad: {'leisure=resort' if tour != 'theme_park' else 'tourism=theme_park'}"
    if am == "exhibition_centre":
        return "Veranstaltungsort", "broad: amenity=exhibition_centre"
    if am == "cafe" and not tags.get("shop") and tags.get("cuisine", "") not in ("coffee_shop", "donut", "ice_cream"):
        return "Café", "broad: amenity=cafe"
    m = _GASTRO_RE.search(name)
    if m and any(k in tags for k in ("amenity", "tourism", "addr:street", "website")):
        return ("Hotel" if "hotel" in m.group(0).lower() else "Gasthof"), f"broad: name~{m.group(0)}"
    return None


# ==========================================================================
# evidence on websites / in job ads
# ==========================================================================

AUSBILDUNG_CTX = (r"ausbildung|azubi|auszubildend|ausbildungsplatz|ausbildungsstart|ausbildungsbeginn|"
                  r"lehrstelle|lehrling|berufsschule|berufsfachschule|pflegeschule|duales? studium")
JOB_CTX = (r"\((?:m|w|d|x)\s*/\s*(?:m|w|d|x)\s*/\s*(?:m|w|d|x)\)|stellenangebot|stellenanzeige|wir suchen|"
           r"gesucht|offene stellen?|jobs?\b|karriere|vollzeit|teilzeit|unbefristet|zur verstärkung|"
           r"festanstellung|jetzt bewerben|ihre aufgaben|deine aufgaben|ihr profil|dein profil")
REQUIREMENT_BEFORE = r"abgeschlossen|voraussetzung|examiniert|qualifikation als|erfolgreich|ausgebildete?r?"


@dataclass
class Evidence:
    term: str                         # regex for the profession
    context: str                      # regex that must appear near the term
    strong: str = ""                  # regex that counts without context
    reject_before: str = REQUIREMENT_BEFORE   # text right before the term that cancels it
    reject_before_window: int = 60


@dataclass
class Profile:
    key: str
    label: str                 # tab label in the app
    title: str                 # what is searched, used in the sentence
    kind: str                  # "ausbildung" | "job"
    file_prefix: str
    evidence_label: str        # short tag, e.g. "bildet aus"
    evidence_long: str
    classify: Callable[[dict, bool], tuple[str, str] | None]
    tag_filters: list[str]
    broad_tag_filters: list[str]
    name_re: str
    broad_name_re: str
    evidence: Evidence
    ba_terms: list[str]        # Arbeitsagentur search words
    ba_angebotsart: int        # 1 = Arbeit, 4 = Ausbildung
    ba_title_re: str           # keep only ads whose title matches this
    mail_subject: str
    mail_body: str
    type_rank: dict = field(default_factory=dict)
    priority_types: tuple = ()  # crawled first on big searches
    domain_generic: set = field(default_factory=set)
    ba_title_exclude: str = r"duales?\s+studium|bachelor|studiengang|praktikum|werkstudent|minijob|ingenieur"
    ba_beruf_exclude: str = ""   # Arbeitsagentur Beruf of the ad that is never yours
    rate_fit: bool = False       # score every ad against your profile (fit.py)
    always_agencies: bool = False   # keep temp agencies (ranked down) instead of dropping them
    beruf_keep: str = ""        # if set: keep only ads whose Arbeitsagentur Beruf matches (empty Beruf: title)
    beruf_default: str = ""     # the job title in the letter when nothing more exact is known


MAIL_BODY_AUSBILDUNG = """{anrede}

gerne möchte ich mich um einen Ausbildungsplatz als {beruf} {bei_firma} bewerben. {firmensatz_kurz}

Im Anhang finden Sie meine vollständigen Bewerbungsunterlagen als PDF-Datei.

Ich freue mich auf die Möglichkeit, mich Ihnen in einem Online-Vorstellungsgespräch persönlich vorzustellen.

Mit freundlichen Grüßen
{name}"""

MAIL_BODY_JOB = """{anrede}

hiermit bewerbe ich mich {bei_firma} um eine Stelle als {beruf}. {firmensatz_kurz}

Im Anhang finden Sie meine vollständigen Bewerbungsunterlagen als PDF-Datei.

Ich freue mich auf die Möglichkeit, mich Ihnen in einem Online-Vorstellungsgespräch persönlich vorzustellen.

Mit freundlichen Grüßen
{name}"""

PFLEGE_EVIDENCE = Evidence(
    term=(r"pflegefach\s*-?\s*(?:mann|frau|leute|person|männer|frauen)"
          r"|generalistisch\w*\s+(?:pflege)?ausbildung|generalistik"
          r"|ausbildung\w*[^.]{0,40}?\bpflegefachkraft\b(?!\w*\s*(?:m/w|w/m))"),
    context=AUSBILDUNG_CTX,
    strong=r"^ausbildung|generalist",
)
ELEKTRO_AUSB_EVIDENCE = Evidence(
    term=(r"elektroniker\w*(?:\s*/\s*-?\s*in)?|elektriker\w*|elektroanlagenmonteur\w*"
          r"|ausbildung\w*[^.]{0,40}?\belektro\w*"),
    context=AUSBILDUNG_CTX,
    strong=r"^ausbildung",
)
ELEKTRO_JOB_EVIDENCE = Evidence(
    term=(r"elektroniker\w*(?:\s*/\s*-?\s*in)?|elektriker\w*|elektrofachkr\w*|elektroinstallateur\w*"
          r"|elektromonteur\w*|servicetechniker\w*|elektrotechniker\w*|elektromeister\w*"),
    context=JOB_CTX,
    reject_before=r"ausbildung\s+(?:zum|zur|als)|azubi|auszubildende|lehrstelle|abgeschlossene",
    reject_before_window=40,
)
GASTRO_EVIDENCE = Evidence(
    term=(r"fachkraft\s+für\s+restaurants|veranstaltungsgastronomie|restaurantfach\w*|hotelfach\w*"
          r"|fach(?:mann|frau|kraft)\s+für\s+restaurants|fachkraft\s+(?:im\s+)?gastgewerbe"
          r"|fachkraft\s+(?:für\s+)?gastronomie|hotelmanagement|hotelkauf\w*"
          r"|ausbildung\w*[^.]{0,50}?\b(?:gastronomie|restaurant|hotel|service)\w*"),
    context=AUSBILDUNG_CTX,
    strong=r"^ausbildung",
)

INTERNATIONAL_RE = re.compile(
    r"internationale?n?\s+(?:bewerb|fachkr|pflegekr|mitarbeit|azubi|auszubild|kolleg|team)|"
    r"aus dem ausland|ausländische\w*\s+(?:bewerb|fachkr|pflegekr|azubi|mitarbeit)|visum|einreise|"
    r"anerkennung\w*\s+(?:ihres|deines|ausländ|des abschlus|der berufs)|anerkennungsverfahren|"
    r"aufenthaltstitel|make-it-in-germany|work in germany|international (?:applicants|nurses|staff|recruiting)|"
    r"(?:deutsch|sprach)kurs\w*|sprachförderung|integrationsmanage|willkommenskultur|"
    r"fachkräfte(?:einwanderung|gewinnung)\s+(?:aus|international)|triple win",
    re.I)
HOUSING_RE = re.compile(
    r"(?:mitarbeiter|personal|azubi|auszubildenden|schwestern)(?:wohnung|wohnheim|zimmer|unterkunft|"
    r"apartment|appartement|haus)\w*|wohnmöglichkeit\w*|unterkunft\s+(?:wird\s+)?(?:gestellt|möglich|vorhanden|"
    r"kann)|hilfe\s+bei\s+der\s+wohnungssuche|unterstützung\s+bei\s+der\s+wohnungssuche|wohnraum\s+für|"
    r"personalzimmer|kost\s+und\s+logis|freie\s+unterkunft|zimmer\s+(?:im\s+haus|wird\s+gestellt)",
    re.I)


def find_evidence(text: str, ev: Evidence) -> str:
    """Return a short snippet if `text` shows the profession in the right context."""
    term_re = re.compile(ev.term, re.I)
    ctx_re = re.compile(ev.context, re.I)
    strong_re = re.compile(ev.strong, re.I) if ev.strong else None
    rej_re = re.compile(ev.reject_before, re.I) if ev.reject_before else None
    for m in term_re.finditer(text):
        if rej_re and rej_re.search(text[max(0, m.start() - ev.reject_before_window):m.start()]):
            continue
        term = m.group(0).lower()
        lo, hi = max(0, m.start() - 150), min(len(text), m.end() + 150)
        window = text[lo:m.start()] + " | " + text[m.end():hi]
        if (strong_re and strong_re.search(term)) or ctx_re.search(window):
            return snippet(text, m.start(), m.end(), 90, 90)
    return ""


# "Bewerbungen aus dem Ausland können nicht berücksichtigt werden": the opposite of welcome
INTERNATIONAL_NEG_RE = re.compile(
    r"nur\s+bewerbungen\s+aus\s+(?:dem\s+inland|deutschland|der\s+eu)|"
    r"(?:bewerbungen\s+)?aus\s+dem\s+ausland\s+(?:können|werden|sind)\s+(?:leider\s+)?(?:nicht|keine)|"
    r"keine\s+bewerbungen\s+aus\s+dem\s+ausland|kein\s+visum|keine\s+visa|"
    r"(?:gültige|bestehende)\s+arbeitserlaubnis\s+(?:ist\s+)?(?:erforderlich|voraussetzung|zwingend)|"
    r"keine\s+(?:unterstützung|hilfe)\s+bei\s+(?:visum|visa|anerkennung)", re.I)


def snippet(text: str, start: int, end: int, before: int, after: int) -> str:
    """Text around a match, cut at word boundaries."""
    lo, hi = max(0, start - before), min(len(text), end + after)
    while lo > 0 and lo < start and not text[lo - 1].isspace():
        lo += 1
    while hi < len(text) and hi > end and not text[hi].isspace():
        hi -= 1
    return re.sub(r"\s+", " ", text[lo:hi]).strip()


def find_flag(text: str, rx: re.Pattern) -> str:
    m = rx.search(text)
    return snippet(text, m.start(), m.end(), 80, 80) if m else ""


def international_flag(text: str) -> str:
    """'' if nothing is said, a snippet if foreign applicants are welcome,
    'nein: <snippet>' if the employer says they are not."""
    neg = find_flag(text, INTERNATIONAL_NEG_RE)
    if neg:
        return "nein: " + neg
    return find_flag(text, INTERNATIONAL_RE)


# ==========================================================================
# the four profiles
# ==========================================================================

_PFLEGE_TAGS = [
    '["amenity"="hospital"]', '["amenity"="nursing_home"]',
    '["social_facility"="nursing_home"]', '["social_facility"="assisted_living"]',
    '["social_facility"="ambulatory_care"]', '["social_facility"="outreach"]',
    '["healthcare"="nurse"]', '["healthcare"="home_care"]', '["healthcare"="nursing"]',
]
_PFLEGE_BROAD_TAGS = [
    '["healthcare"="hospital"]', '["amenity"="clinic"]', '["healthcare"="clinic"]',
    '["healthcare"="rehabilitation"]', '["healthcare"="hospice"]', '["amenity"="hospice"]',
    '["social_facility"="hospice"]', '["social_facility"="day_care"]',
    '["social_facility"="group_home"]', '["social_facility:for"="senior"]',
]
_ELEKTRO_TAGS = ['["craft"="electrician"]', '["office"="energy_supplier"]', '["craft"="photovoltaic"]',
                 '["craft"="solar"]']
_ELEKTRO_BROAD_TAGS = ['["shop"="electrical"]', '["craft"="electronics_repair"]', '["craft"="hvac"]',
                       '["man_made"="works"]["name"]', '["industrial"]["name"]']
_GASTRO_TAGS = ['["tourism"="hotel"]', '["amenity"="restaurant"]']
_GASTRO_BROAD_TAGS = ['["amenity"="events_venue"]', '["amenity"="conference_centre"]',
                      '["craft"="caterer"]', '["amenity"="biergarten"]', '["tourism"="guest_house"]',
                      '["tourism"="hostel"]', '["leisure"="resort"]', '["tourism"="theme_park"]',
                      '["amenity"="exhibition_centre"]', '["amenity"="cafe"]']

# the Gastro Ausbildungen you apply for (no kitchen, no Systemgastronomie), in order of preference:
# (pattern in an ad / on a website, the name used in "Bewerbung um einen Ausbildungsplatz als …")
GASTRO_BERUFE = [
    (r"restaurants?\s+und\s+veranstaltungsgastronomie|restaurantfach\w*",
     "Fachkraft für Restaurants und Veranstaltungsgastronomie (m/w/d)"),
    (r"hotelfach(?:mann|frau|leute|kraft)\w*", "Hotelfachmann (m/w/d)"),
    (r"fachkraft\s*(?:-\s*|für\s+|im\s+)?(?:gastronomie|gastgewerbe)\b(?!\s*\(?\s*(?:schwerpunkt\s+)?system)",
     "Fachkraft Gastronomie (m/w/d)"),
    (r"(?:kauf(?:mann|frau|leute)\w*\s*(?:/-?\s*\w+\s*)?(?:-\s*|für\s+|im\s+)?)?hotelmanagement"
     r"|hotelkauf(?:mann|frau|leute)\w*", "Kaufmann für Hotelmanagement (m/w/d)"),
]
GASTRO_BERUF_KEEP = (r"restaurants und veranstaltungsgastronomie|hotelfach|hotelmanagement"
                     r"|^fachkraft - gastronomie$")


def gastro_berufe(text: str, need_context: bool = False) -> list[str]:
    """The Gastro Ausbildungen named in a text, in order of preference. need_context: only where
    "Ausbildung"/"Azubi" is near (on websites, where the words can also mean a finished job)."""
    out = []
    for pat, label in GASTRO_BERUFE:
        for m in re.finditer(pat, text or "", re.I):
            if need_context:
                near = text[max(0, m.start() - 150):m.end() + 150]
                if not re.search(r"ausbild|azubi|auszubild|lehrstelle", near, re.I):
                    continue
            out.append(label)
            break
    return out

# every search word that finds Elektro jobs at the Arbeitsagentur (tested: each adds ads the others miss)
ELEKTRO_JOB_TERMS = ["Elektroniker", "Elektriker", "Elektroinstallateur", "Elektrofachkraft", "Elektromonteur",
                     "Betriebselektriker", "Industrieelektriker", "Elektrohelfer", "Helfer Elektro",
                     "Elektrotechnik", "Elektroanlagenmonteur", "Energieelektroniker", "Mechatroniker",
                     "Instandhalter", "Servicetechniker", "Inbetriebnahme", "Gebäudetechnik", "Haustechniker",
                     "Steuerungstechnik", "SPS", "Schaltanlagen", "Photovoltaik", "Aufzug", "Netzmonteur",
                     "Kabelmonteur", "Sicherheitstechnik", "Kältetechnik", "Prüftechniker"]
# with a Bachelor in Elektrotechnik, engineering jobs are open too (searched only when set in "Mein Profil")
ELEKTRO_DEGREE_TERMS = ["Elektroingenieur", "Ingenieur Elektrotechnik", "Junior Elektrotechnik",
                        "Projektingenieur Elektrotechnik", "Inbetriebnahmeingenieur", "Ingenieur Energietechnik",
                        "Ingenieur Automatisierungstechnik", "Netzplanung", "Schutztechnik"]
# an ad counts when its title or its Arbeitsagentur Beruf has one of these
ELEKTRO_RELATED_RE = (r"elektr|mechatroni|automatisier|steuerung|\bsps\b|schaltanlag|schaltschrank|photovoltaik|"
                      r"\bpv\b|solar|aufzug|netzmonteur|kabel|instandhalt|betriebstechni|servicetechni|wartung|"
                      r"prüftechni|messtechni|energietechni|gebäudetechni|haustechni|anlagentechni|inbetriebn|"
                      r"blitzschutz|sicherheitstechni|brandmelde|kommunikationstechni|antriebstechni|kältetechni|"
                      r"klimatechni|kälteanlagen|helfer/in - elektro")

_ELEKTRO_GENERIC = {"elektro", "elektrotechnik", "elektroanlagen", "elektroinstallation", "elektromeister",
                    "elektrobau", "elektrodienst", "elektroservice", "gebaeudetechnik", "haustechnik",
                    "energietechnik", "elektronik", "technik", "service", "meisterbetrieb", "installation"}
_GASTRO_GENERIC = {"hotel", "restaurant", "gasthof", "gasthaus", "landgasthof", "brauhaus", "wirtshaus",
                   "pension", "romantikhotel", "schlosshotel", "zum", "zur", "garni", "ristorante", "trattoria",
                   "pizzeria", "bistro", "cafe", "bar", "kueche", "stube"}

PROFILES: dict[str, Profile] = {
    "pflege": Profile(
        key="pflege", label="Pflege · Ausbildung", title="Ausbildungsbetriebe für Pflegefachleute",
        kind="ausbildung", file_prefix="pflege", evidence_label="bildet aus",
        evidence_long="Bildet nachweislich Pflegefachleute aus",
        classify=classify_pflege, tag_filters=_PFLEGE_TAGS, broad_tag_filters=_PFLEGE_BROAD_TAGS,
        name_re=AMBULANT_NAME_RE, broad_name_re=PFLEGE_BROAD_NAME_RE, evidence=PFLEGE_EVIDENCE,
        ba_terms=["Pflegefachmann"], ba_angebotsart=4, ba_title_re=r"pflegefach|generalist|pflege",
        mail_subject="Bewerbung um einen Ausbildungsplatz zum Pflegefachmann (m/w/d)",
        mail_body=MAIL_BODY_AUSBILDUNG.replace("{beruf}", "Pflegefachmann (m/w/d)"),
        type_rank={"Krankenhaus": 0, "Pflegeheim": 1, "Ambulanter Pflegedienst": 2, "Klinik": 3,
                   "Rehaklinik": 4, "Hospiz": 5, "Tagespflege": 6, "Pflege-Wohngemeinschaft": 7,
                   "Betreutes Wohnen": 8, "Senioreneinrichtung": 9},
        priority_types=("Krankenhaus", "Pflegeheim", "Ambulanter Pflegedienst"),
        domain_generic=set(),
    ),
    "elektro-ausbildung": Profile(
        key="elektro-ausbildung", label="Elektroniker · Ausbildung",
        title="Ausbildungsbetriebe für Elektroniker/innen (alle Fachrichtungen)",
        kind="ausbildung", file_prefix="elektro-ausbildung", evidence_label="bildet aus",
        evidence_long="Bildet nachweislich Elektroniker/innen aus",
        classify=classify_elektro, tag_filters=_ELEKTRO_TAGS, broad_tag_filters=_ELEKTRO_BROAD_TAGS,
        name_re=ELEKTRO_NAME_RE, broad_name_re=ELEKTRO_BROAD_NAME_RE, evidence=ELEKTRO_AUSB_EVIDENCE,
        ba_terms=["Elektroniker", "Elektroniker Betriebstechnik", "Elektroniker Automatisierungstechnik",
                  "Elektroniker Energie- und Gebäudetechnik", "Elektroniker Geräte und Systeme",
                  "Elektroanlagenmonteur"],
        ba_angebotsart=4, ba_title_re=r"elektroni|elektriker|elektroanlagen|mechatroni",
        ba_beruf_exclude=r"kraftfahrzeug|kfz|zweirad|land- und baumaschinen|karosserie",
        rate_fit=True,
        mail_subject="Bewerbung um einen Ausbildungsplatz als Elektroniker (m/w/d)",
        mail_body=MAIL_BODY_AUSBILDUNG.replace("{beruf}", "Elektroniker (m/w/d)"),
        type_rank={"Elektrobetrieb": 0, "Energieversorger / Stadtwerke": 1, "Industriebetrieb": 2,
                   "Technik- / Industriebetrieb": 3, "Photovoltaik / Solar": 4},
        priority_types=("Elektrobetrieb", "Energieversorger / Stadtwerke"),
        domain_generic=_ELEKTRO_GENERIC,
    ),
    "elektro-job": Profile(
        key="elektro-job", label="Elektroniker · Job", title="Arbeitgeber für Elektroniker/innen",
        kind="job", file_prefix="elektro-job", evidence_label="sucht Elektroniker",
        evidence_long="Sucht nachweislich Elektroniker/innen oder Elektriker/innen",
        classify=classify_elektro, tag_filters=_ELEKTRO_TAGS, broad_tag_filters=_ELEKTRO_BROAD_TAGS,
        name_re=ELEKTRO_NAME_RE, broad_name_re=ELEKTRO_BROAD_NAME_RE, evidence=ELEKTRO_JOB_EVIDENCE,
        ba_terms=ELEKTRO_JOB_TERMS, ba_angebotsart=1, ba_title_re=ELEKTRO_RELATED_RE,
        ba_title_exclude=r"duales?\s+studium|bachelor|master\b|studiengang|praktikum|werkstudent|minijob|"
                         r"ingenieur|\bkfz\b|kraftfahrzeug|fahrzeugtechni|zweirad|karosserie|landmaschin|"
                         r"baumaschin|nutzfahrzeug|\blkw\b|verkäufer|vertrieb|kaufm|kauffrau|disponent|"
                         r"einkäufer|sachbearbeit|auszubildende|ausbildung\s+(?:zum|zur|als)|verkaufs|\bengineer\b|"
                         r"\bsales\b|key\s*account|account\s*manager",
        ba_beruf_exclude=r"ingenieur|kraftfahrzeug|kfz|zweirad|land- und baumaschinen|karosserie|feinoptik|"
                         r"informatik|servicetechniker/in - it|kaufm|verkäufer",
        rate_fit=True, always_agencies=True,
        mail_subject="Bewerbung als Elektroniker (m/w/d)",
        mail_body=MAIL_BODY_JOB.replace("{beruf}", "Elektroniker (m/w/d)"),
        type_rank={"Elektrobetrieb": 0, "Energieversorger / Stadtwerke": 1, "Industriebetrieb": 2,
                   "Technik- / Industriebetrieb": 3, "Photovoltaik / Solar": 4},
        priority_types=("Elektrobetrieb", "Energieversorger / Stadtwerke"),
        domain_generic=_ELEKTRO_GENERIC,
    ),
    "gastro": Profile(
        key="gastro", label="Gastronomie · Ausbildung",
        title="Ausbildungsbetriebe in Restaurant, Service und Hotel",
        kind="ausbildung", file_prefix="gastro", evidence_label="bildet aus",
        evidence_long="Bildet nachweislich in Restaurant/Service/Hotel aus (Fachkraft für Restaurants und "
                      "Veranstaltungsgastronomie, Hotelfachmann, Fachkraft Gastronomie, Kaufmann für Hotelmanagement)",
        classify=classify_gastro, tag_filters=_GASTRO_TAGS, broad_tag_filters=_GASTRO_BROAD_TAGS,
        name_re=GASTRO_NAME_RE, broad_name_re="", evidence=GASTRO_EVIDENCE,
        ba_terms=["Fachkraft für Restaurants und Veranstaltungsgastronomie", "Restaurantfachmann", "Hotelfachmann",
                  "Hotelmanagement", "Kaufmann für Hotelmanagement", "Fachkraft Gastronomie", "Hotel",
                  "Gastronomie", "Restaurant", "Gastgewerbe"],
        ba_angebotsart=4, ba_title_re=r"restaurant|gastronom|hotelfach|hotelmanagement|hotelkauf|gastgewerbe",
        ba_title_exclude=(r"duales?\s+studium|bachelor|studiengang|praktikum|werkstudent|minijob|systemgastronom"),
        beruf_keep=GASTRO_BERUF_KEEP,
        beruf_default="Fachkraft für Restaurants und Veranstaltungsgastronomie (m/w/d)",
        mail_subject="Bewerbung um einen Ausbildungsplatz als Fachkraft für Restaurants und "
                     "Veranstaltungsgastronomie (m/w/d)",
        mail_body=MAIL_BODY_AUSBILDUNG,     # {beruf}: the row's stellenbezeichnung (Hotelfachmann, …)
        type_rank={"Hotel": 0, "Restaurant": 1, "Resort / Freizeitpark": 2, "Veranstaltungsort": 3,
                   "Catering": 4, "Gasthof": 5, "Pension / Gasthof": 6, "Jugendherberge / Hostel": 7,
                   "Biergarten": 8, "Café": 9},
        priority_types=("Hotel",),
        domain_generic=_GASTRO_GENERIC,
    ),
}

STATES = {  # ISO 3166-2 code -> (name, Arbeitsagentur region value)
    "DE-BW": ("Baden-Württemberg", "BADEN_WUERTTEMBERG"), "DE-BY": ("Bayern", "BAYERN"),
    "DE-BE": ("Berlin", "BERLIN"), "DE-BB": ("Brandenburg", "BRANDENBURG"),
    "DE-HB": ("Bremen", "BREMEN"), "DE-HH": ("Hamburg", "HAMBURG"), "DE-HE": ("Hessen", "HESSEN"),
    "DE-MV": ("Mecklenburg-Vorpommern", "MECKLENBURG_VORPOMMERN"),
    "DE-NI": ("Niedersachsen", "NIEDERSACHSEN"), "DE-NW": ("Nordrhein-Westfalen", "NORDRHEIN_WESTFALEN"),
    "DE-RP": ("Rheinland-Pfalz", "RHEINLAND_PFALZ"), "DE-SL": ("Saarland", "SAARLAND"),
    "DE-SN": ("Sachsen", "SACHSEN"), "DE-ST": ("Sachsen-Anhalt", "SACHSEN_ANHALT"),
    "DE-SH": ("Schleswig-Holstein", "SCHLESWIG_HOLSTEIN"), "DE-TH": ("Thüringen", "THUERINGEN"),
}
