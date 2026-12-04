# pflege_finder

Finds possible employers for an **Ausbildung als Pflegefachmann/Pflegefachfrau**
around a German city, for Initiativbewerbungen.

### Windows app (easiest)

1. Download **PflegeFinder.exe**:
   https://github.com/aminehaouam/maps/releases/download/app-latest/PflegeFinder.exe
2. Double-click it. No installation, no Python needed. On the first start
   Windows may show "Windows hat den PC geschützt": click **Weitere
   Informationen → Trotzdem ausführen** (the app is not code-signed).
3. Enter a city and radius, click **Suche starten**.

The app opens in its own window (Microsoft Edge app mode, built into
Windows 10/11; without Edge it opens in the default browser) and ends when you
close that window. You type the search as a sentence ("Ausbildungsbetriebe im
Umkreis von 10 km um Göttingen"), watch the websites being read, then go
through the list: filter (mit E-Mail, bilden aus, noch offen, mit Status),
see each employer's e-mail, Ausbildung evidence and contact person with the
page they come from, copy the e-mail or start a mail with the subject filled
in, and set **Mein Stand** (Beworben, Antwort erhalten, Vorstellungsgespräch,
Zusage, Absage, Nicht passend, or your own). It is saved straight into the
CSV. Results go to `Dokumente\PflegeFinder` (changeable in Einstellungen);
earlier searches are listed on the start screen. The .exe is rebuilt by GitHub
Actions on every change (`.github/workflows/build-windows.yml`).

### Command line

Linux/macOS:

```bash
pip install -r requirements.txt
python3 pflege_finder.py            # asks for city and radius
python3 pflege_finder.py --city Göttingen --radius 10
```

## What it does

1. Geocodes the city with Nominatim (max. 1 request/s). Radius up to 100 km.
2. Searches OpenStreetMap through Overpass (mirror fallback, backoff on 429/504).
   **Broad search is the default**; `--narrow` searches only the core tags.
   The `match` column says why each row is there, `core: …` or `broad: …`,
   so you can filter.
   * **core**: `amenity=hospital`, `amenity=nursing_home`,
     `social_facility=nursing_home`, `social_facility=assisted_living`, and for
     ambulante Pflegedienste `social_facility=ambulatory_care`,
     `healthcare=nurse|home_care|nursing`, `social_facility=outreach` with a
     care name, and objects named *Pflegedienst, Sozialstation,
     Diakoniestation, Krankenpflege, Intensivpflege, …*
   * **broad**: `healthcare=hospital`, clinics (`amenity/healthcare=clinic`),
     Rehakliniken, Hospize, Tagespflege (`social_facility=day_care`), senior or
     care group homes (Pflege-WGs), `social_facility:for=senior`, and
     care-tagged objects named *Altenheim, Seniorenzentrum, Seniorenresidenz,
     Pflegezentrum, Wohnstift, Kurzzeitpflege, Klinik, Krankenhaus, …*.
     Pflegeschulen are listed as `Pflegeschule (kein Arbeitgeber)`: they are
     not employers, but they know which employers train.
   * Never included: banks, ATMs and bus stops named "Klinikum", doctors'
     practices/MVZ, dentists, vets, car/garden/foot "Pflege", sheltered
     workshops, children's and youth facilities. (Under §7 PflBG only hospitals
     and stationäre/teilstationäre/ambulante Pflegeeinrichtungen can be the
     Ausbildungsbetrieb.)
3. Removes duplicates (same name nearby, same website within 300 m, near-identical
   names within 80 m, same leading name within 250 m, same address). Employers
   that share one application e-mail are flagged in `notes`.
4. Finds a website for employers that have none in OSM (`website_source` says
   how): the operator's website in OSM, the official website in Wikidata, or a
   check of obvious `.de` domains built from the name. A domain is only
   accepted if the site shows the employer's postcode + street (or postcode +
   name, or its phone number from OSM). `--no-find-websites` turns this off.
5. Visits the employer's own website only (same domain), up to 10 pages: start
   page, Ausbildung, Karriere, Impressum, Kontakt. Honors robots.txt and waits
   1.5 s between requests to the same host.
   * **email**: copied from the site (mailto links, `(at)`-style text,
     Cloudflare-protected addresses). Never guessed. Application addresses
     (bewerbung@, karriere@, personal@ …) are preferred. An e-mail that only
     OSM lists is shown separately in `osm_email`.
   * **contact**: a person named next to a role (Ausbildungsleitung,
     Praxisanleitung, PDL, Personal, Einrichtungsleitung, Ansprechpartner,
     Geschäftsführung as last resort).
   * **trains**: `yes` only if a page mentions Pflegefachmann/-frau/-leute,
     generalistische Ausbildung or "Ausbildung zur Pflegefachkraft" in a
     training context; else `unknown`.
   * Each value has its source URL (`email_source`, `contact_source`,
     `trains_source` + `trains_evidence` snippet).
6. Writes `pflege_<city>_<radius>km.csv`.

## CSV

`name, type, address, website, email, contact, trains, status`, then
`match, email_source, contact_source, trains_source, trains_evidence,
website_source, other_emails, osm_email, phone, notes, osm_ids, lat, lon`.

The `status` column is yours: edit it freely. On a later run into the same file
it is kept (matched by OSM id, else by name + address). Rows you gave a status
are kept even if a later run no longer finds them (noted "not in latest run").

## Caching

API answers (7 days) and web pages (14 days) are cached in `.cache/`.
`--refresh` ignores the cache. Other options: `--delimiter ';'` for German Excel,
`--narrow`, `--no-find-websites`, `--no-crawl`, `--max-sites N`, `--workers N`,
`--no-include-assisted-living`.

## Limits

Results depend on OSM: a facility that is not mapped is not found, and one
without a website and without postcode/phone in OSM usually gets no e-mail
(check `notes`). Large radii make the name search slow; if it times out the
tool continues with the tag results and says so. Contact names are found by pattern matching and should be checked on
the source page before writing to someone.
