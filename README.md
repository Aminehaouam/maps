# JobFinder

Finds employers to write to, for an Ausbildung or a job, anywhere in Germany.
Four sections:

| Section | What it finds |
|---|---|
| **Pflege · Ausbildung** | Ausbildungsbetriebe für Pflegefachmann/-frau: Krankenhäuser, Pflegeheime, ambulante Pflegedienste (plus Rehakliniken, Hospize, Tagespflege in the broad search) |
| **Elektroniker · Ausbildung** | Betriebe for every Elektroniker specialty: Elektrohandwerk (Energie- und Gebäudetechnik), Industrie (Betriebstechnik, Automatisierung, Geräte und Systeme), Stadtwerke/Netzbetreiber, Gebäudetechnik, Solar, Informations- und Systemtechnik |
| **Elektroniker · Job** | The same employers, checked for open Elektroniker/Elektriker positions instead of Ausbildung |
| **Gastronomie · Ausbildung** | Hotels, restaurants, resorts, event venues, caterers, hostels and cafés for the service and hotel Ausbildungen: Fachkraft für Restaurants und Veranstaltungsgastronomie, Hotelfachmann/-frau, Fachkraft Gastronomie (Restaurantservice), Kaufmann/-frau für Hotelmanagement. No kitchen (Koch, Fachkraft Küche) and no Systemgastronomie. |

### Windows app (easiest)

1. Download **JobFinder.exe**:
   https://github.com/aminehaouam/maps/releases/download/app-latest/JobFinder.exe
2. Double-click it. No installation. On the first start Windows may show
   "Windows hat den PC geschützt": click **Weitere Informationen → Trotzdem
   ausführen** (the app is not code-signed).
3. Pick a section, then where: **im Umkreis von** N km um a city, **in einem
   Bundesland**, or **in ganz Deutschland**. Click **Suchen**.

Your results, statuses and settings from the old PflegeFinder app are taken over.

On the first start JobFinder copies itself to `%LOCALAPPDATA%\Programs\JobFinder`
and puts a **JobFinder icon on the desktop** and in the Start menu; the
downloaded file can then be deleted. Starting a newer download replaces the
installed copy.

The light at the top right says whether everything works: **Bereit**,
**Sucht …**, **Server langsam**, **Problem** or **Keine Verbindung zur App**.
During a search you see the steps, how long it runs, when it was last active,
and how each online service (Ortssuche, Kartenserver, Arbeitsagentur,
Websites) is doing. If nothing moves for a while, it says so and what to do.

What the app helps you with:

* **Best first.** Employers with a current Arbeitsagentur ad, proof that they
  train/hire, an application e-mail and a named contact are at the top.
* **Arbeitsagentur ads.** Live Ausbildung and job ads from the Bundesagentur
  für Arbeit are merged in. The ad often names the contact person and an
  application e-mail. Temp agencies and recruiters are left out unless you
  switch them on in Einstellungen (better for a direct contract).
* **Resume.** The list is saved while the search runs. Stop at any time; start
  the same search again and it continues where it stopped (maps, ads and every
  website already read are remembered).
* **Write the application.** "Bewerbung schreiben" opens your mail program
  with subject and text (anrede from the contact person, your name from
  Einstellungen). Attach your PDF and set the status to *Beworben*.
* **Follow up.** Each status gets a date. After 10 days without answer the
  employer appears under **Nachfassen**.
* **No double applications.** A company you already gave a status in another
  section's list is marked "schon kontaktiert".
* **Notes** per employer, **filters** (E-Mail, bildet aus / sucht
  Elektroniker, Stellenanzeige, International, Noch offen, Nachfassen),
  sorting, **Export** of the current view to Excel, and **E-Mails kopieren**.
* Hints found on the website or ad: **international** applicants welcome
  (Anerkennung, Sprachkurs, Visum) and **Unterkunft** (Wohnung, Personalzimmer).

Whole Germany is tens of thousands of employers and runs for hours; a
Bundesland takes from 20 minutes to a few hours. You can use the list while it
grows.

### Command line

```bash
pip install -r requirements.txt
python3 jobfinder.py                                    # Pflege, asks for city and radius
python3 jobfinder.py --profile elektro-ausbildung --city Göttingen --radius 20
python3 jobfinder.py --profile elektro-job --state DE-NI
python3 jobfinder.py --profile gastro --germany
python3 app.py                                          # the app, in your browser
```

Profiles: `pflege`, `elektro-ausbildung`, `elektro-job`, `gastro`. Options:
`--no-ads`, `--zeitarbeit`, `--narrow`, `--no-find-websites`, `--no-crawl`,
`--max-sites N`, `--workers N`, `--refresh`, `--delimiter`.

## How it works

1. **Place.** A radius around a city (Nominatim, max. 1 request/s), or one
   Bundesland / all 16 queried one by one.
2. **OpenStreetMap** (Overpass, mirror fallback, backoff). Each section has its
   own tags and name patterns; the broad search (default) adds related
   employers. The `match` column says why each row is there.
   * Pflege: `amenity=hospital|nursing_home`, `social_facility=nursing_home|assisted_living|ambulatory_care`,
     `healthcare=nurse|home_care`, care names (Pflegedienst, Sozialstation …).
     Never banks/bus stops named "Klinikum", doctors, MVZ, car "Pflege".
   * Elektroniker: `craft=electrician|photovoltaic|solar`,
     `office=energy_supplier`, names with Elektro/Elektrotechnik/Gebäudetechnik …;
     broad adds `shop=electrical`, `craft=electronics_repair|hvac`, industrial
     works with a website and names with Automation/Schaltanlagen/Stadtwerke …
   * Gastronomie: `tourism=hotel`, `amenity=restaurant`; broad adds
     `amenity=events_venue|conference_centre|biergarten`, `craft=caterer`,
     `tourism=guest_house|hostel|theme_park`, `leisure=resort`, `amenity=exhibition_centre|cafe`
     and Gasthof/Brauhaus names. Fast food, burger and kebab places, bakery and coffee
     chains are left out. In Bundesland/Germany mode only restaurants with a
     website are kept (there are over 100,000).
     The Arbeitsagentur search keeps only ads whose Beruf is one of the four
     Ausbildungen above (Koch/Köchin and Systemgastronomie ads are dropped).
     Each row gets `ausbildungen` (all of the four the company offers, from its
     ads first, then from its website) and `stellenbezeichnung` (the one used in
     the letter: from the ad, else from the website, else Fachkraft für
     Restaurants und Veranstaltungsgastronomie (m/w/d)). Betreff and letter use it:
     „Bewerbung um einen Ausbildungsplatz als Hotelfachmann (m/w/d)“.
3. **Arbeitsagentur** job search (public API): ads for the section's job,
   grouped per employer and matched to the OSM employer nearby, or added as
   their own row. Ad texts are read for e-mail, contact, temp-agency flag.
4. **Duplicates** removed (same or similar name nearby, same website, same
   address); only nearby places are compared, so it scales to all of Germany.
5. **Websites**: first from the Arbeitsagentur ad itself (a link in the ad
   text, the ad's company link or application link, or the domain of the ad's
   e-mail; only if the domain carries the company's name or matches the ad's
   e-mail, never a job board, applicant system or benefit site). If a website
   does not load, the next website the ads name is tried. Missing ones are
   looked up (operator website, Wikidata, the
   domain of the employer's own e-mail in OSM or its ad, or a `.de` domain that
   shows the employer's postcode + street or phone (guessed domains are first
   checked in DNS, so ones that do not exist cost no time); entries mapped without an
   address get postcode and street from their map position first). Optional:
   **Google Places** with your own API key (see below). Then the employer's own
   site is read, up to 10 pages (start, Ausbildung, Karriere, Jobs, Impressum,
   Kontakt). If that gives no usable e-mail or no contact person, a second round
   reads up to 6 more pages found in the sitemap or at the usual addresses
   (`/impressum`, `/kontakt.html`, `/datenschutz` …). robots.txt respected,
   1.5 s between requests per host.
   * **email**: copied from the site, ad or OSM entry, never guessed;
     application addresses (bewerbung@, karriere@ …) preferred. Hidden
     addresses are decoded: `info (at) … (punkt) de`, `info at … dot de` (own
     domain only), Cloudflare and TYPO3 encryption, Joomla cloaking,
     JavaScript and page-builder JSON. Each address's domain is checked for a
     mail server (DNS only, nothing is sent); an address that would bounce is
     replaced by another one from the site, or marked.
   * **contact form**: when a site has no e-mail but a contact form, its link
     is shown.
   * **contact**: a person named next to a role (Ausbildungsleitung, Personal,
     Betriebsleitung, Geschäftsführung …), also in team layouts with the name
     above the role. Without Herr/Frau a name counts only if it starts with a
     real first name, so page text like "Alle Beiträge" is never a contact. A
     feminine role word („Ansprechpartnerin“, „Personalreferentin“) adds "Frau".
   * An Arbeitsagentur address in an ad (zav@arbeitsagentur.de) is never the
     company's e-mail; it becomes a note (the ZAV also helps applicants from
     abroad). An application address from the ad (bewerbung@) is kept over a
     general one from the website (info@).
   * Sites that refuse automated reading (HTTP 403/405/429 …) are marked
     "blocks automatic reading": open them yourself; they are tried again on
     the next run. If the internet drops while a site is read, that site is
     read again as soon as the connection is back.
   * **evidence**: `yes` only if a page or ad says they train (or hire, for
     the job section) for this job, with the sentence and page as proof.
6. **CSV** `<section>_<place>.csv`, saved every few minutes while running.

## CSV

`name, type, address, website, email, ad_email, contact, anrede, stellenbezeichnung, evidence, status,
status_date, my_notes, score, ad_title, ad_url, ad_start, ad_count, referenznummer, ba_referenznummer, prioritaet, passung, passt,
spricht_dagegen, pruefen, fachrichtung, anforderungen, alle_stellen, website_stellen, international, housing,
match, …sources…, other_emails, osm_email, contact_form, phone, notes, osm_ids, lat, lon`.

`status`, `status_date` and `my_notes` are yours. On every later run they are
kept (matched by OSM id / ad number, else by name + address). Rows you gave a
status or a note are kept even if a later run no longer finds them.

## Elektroniker: every opening, sorted by how well it fits you

For **Elektroniker · Job** (and Ausbildung) JobFinder grabs every related
listing and rates each one against your profile, because every company asks
for something different.

* **All listings**: 28 Arbeitsagentur search words (Elektroniker, Elektriker,
  Elektroinstallateur, Betriebselektriker, Industrieelektriker, Helfer Elektro,
  Mechatroniker, Instandhalter, Servicetechniker, Inbetriebnahme,
  Gebäudetechnik, SPS, Photovoltaik, Aufzug …). An ad counts when its title
  *or* its Arbeitsagentur Beruf is Elektro-related. Kfz, engineering,
  sales and Ausbildung ads are left out of the job list. Zeitarbeit ads are kept
  but ranked down.
* **Also on company websites**: job titles like "Elektroniker (m/w/d)" on
  Karriere pages, even if they never reach the Arbeitsagentur.
* **More companies to write to**: the broad search adds named factories
  (`man_made=works`, `industrial=factory` …). They need Betriebselektriker and
  train Elektroniker für Betriebstechnik.
* **Fit score 0–100 and priority A–D for every ad**, with the reasons quoted
  from the ad. The score checks:
  * the kind of job: Elektro, helper, related, or Meister/Techniker
  * Quereinstieg (the ad text or the Arbeitsagentur flag)
  * whether a finished Ausbildung is required, or "vergleichbar" also counts
  * Meister/Techniker/Studium, or years of experience asked for
  * German level vs. yours
  * driving licence vs. yours
  * your experience (SPS, Schutztechnik, Schaltpläne, Fehlersuche, Sensoren,
    Motoren, Installation)
  * Fachrichtung
  * openness to applicants from abroad, help with housing, Tarifvertrag
  * Zeitarbeit: with a work visa usually not allowed (AufenthG § 40)
  * Minijob, contract type, salary
  * the ad's age
* **Reference numbers**: `referenznummer` is the company's own number for the
  opening (Kennziffer, Job-ID, Chiffre, found in the ad text or on a single-job
  page of the website), `ba_referenznummer` is the Arbeitsagentur's number. The
  app puts the number into the mail subject and has a copy button.
* Settings → **Mein Profil für die Passung**: German level, driving licence,
  qualification (Bachelor / recognised / from abroad / none), "I need a visa".
  With **Bachelor**, the search also covers junior engineer openings in
  Elektrotechnik/Energietechnik/Automatisierung/TGA (Elektroingenieur,
  Inbetriebnahmeingenieur, Netzplanung, Schutztechnik …). For those, a required
  Studium counts as a plus, "Ausbildung required" becomes a note to ask about a
  ZAB Zeugnisbewertung, and engineer jobs outside the electrical field
  (Sustainability, Lean, Bau …) are rated low.
* Results:
  * In the main list, columns `prioritaet, passung, passt, spricht_dagegen,
    pruefen, fachrichtung, anforderungen, alle_stellen, website_stellen`. The
    list is sorted A → D.
  * `<list>_stellen.csv` has **one row per opening**, best fit first, with
    salary, contract, the online application link, e-mail and contact person.
    It uses the main list's column names (`name`, `email`, `contact`, `anrede`,
    `ad_title`, `ad_url`, `status` …) plus the company's letter columns, so a
    sender reads it too. `beste_stelle = ja` marks one opening per company:
    send only those rows, or a company gets several mails.
  * Companies without any opening get C (write an initiative application),
    or B when their website says they hire or train. A company with only an
    address (no website, e-mail or phone) stays C, with a note to apply by post.

## Firmensätze: "why this company" (optional)

With your own Anthropic API key (app settings, or `--claude-key` / `ANTHROPIC_API_KEY`
on the command line), JobFinder also reads each company's "Über uns",
"Leistungen", "Referenzen", "Karriere", "Pflegekonzept" … pages and Claude
writes, from those pages only:

* `firmensatz` (Anschreiben, 1–2 sentences, ≤ 35 words) and `firmensatz_kurz`
  (e-mail, 1 sentence, ≤ 18 words), from the applicant's view, B2 German;
* `firma_offiziell`, `firma_im_satz` ("bei der … GmbH", "beim …"),
  `ansprechpartner`, `email_bewerbung`, `bildet_aus`, `berufe_ausbildung`,
  `fakt_original`, `quelle_url`, `sicherheit`, `satz_status` (ok / überspringen: reason).
* Elektroniker sections, for the Anschreiben sentence
  „… da Sie nicht nur hochwertige Technik anbieten, sondern auch {konkreter_aspekt}.“:
  `konkreter_aspekt` (the end of that clause, verb last, no full stop, e.g.
  „Schaltanlagen für Stadtwerke in ganz Niedersachsen planen und bauen“),
  `aspekt_fakt` (the fact, to check) and `aspekt_quelle` (the page). Sources are
  the website and the company's own Arbeitsagentur ad texts; a fact tied to
  energy distribution, grids, protection, switchgear, industrial plants or
  onboarding/training is preferred. Technical terms and customer names may be
  taken over; whole phrases may not.
* Without a key, beyond the per-search limit, or where Claude finds nothing,
  the app writes `konkreter_aspekt` itself from the same texts, as soon as a
  company's ad or website has been read (so it is in the list while the search
  runs). It looks for the electrical fields a company's pages name at least twice
  for grid and energy work, three times for anything else (Bahnstrom,
  Schaltanlagen, Umspannwerke, Photovoltaik, Steuerungen …), each with a fitting
  verb, plus named customers (Deutsche Bahn, BVG, Stadtwerke …) or
  "deutschlandweit", e.g. „für die Deutsche Bahn und die BVG Bahnstromanlagen
  errichten“. `aspekt_fakt` then starts with "automatisch aus den Texten" and
  lists what was counted. From a job ad only the part about the company counts,
  not the tasks of the job. Customers are named only with a fitting field (rail
  customers with rail work, Stadtwerke with grid work). Temp agencies get none,
  because their pages describe the agency, not the company you would work for.
* Claude writes for the best-fitting companies first (priority A, then B …).
  Companies over the limit get `satz_status` "später: nächste Suche …".

Always filled, without a key: `stellenbezeichnung` (the job title for
„Bewerbung als …“, cleaned of place, salary and slogans; a focus after (m/w/d)
is kept: „Monteur (m/w/d) Mess- und Zählertechnik“ → „Monteur Mess- und
Zählertechnik (m/w/d)“) and `anrede` („Sehr geehrte Frau X,“ / „Sehr geehrter
Herr X,“ when the page says Frau/Herr, „Guten Tag Vorname Nachname,“ for a named
person whose title is not known — never guessed from the first name — and
„Sehr geehrte Damen und Herren,“ when no contact person is known). The app shows all three under
**Für dein Anschreiben** with copy buttons.

Every answer is checked in code: word counts, forbidden phrases and marketing
words, no run of 6 words copied from the website, no type numbers or norms,
first person, and an opening different from the previous three companies.
A failing answer is rewritten once, otherwise the company is skipped with the
reason (if only `konkreter_aspekt` fails, the sentences are kept and the aspect
is left empty). Priority D companies are skipped in the Elektroniker sections. Skipped too: no e-mail, no website or no readable text, and companies
you already gave a status (same e-mail, domain or name, in any of your lists).
The columns are in the normal CSV (which the sender reads) and also in
`<list>_firmensaetze.csv` with exactly these columns. Sentences once written
are kept and not paid for again; at most N companies per search (default 50).
The "Über mich" text in the settings is what the sentences are fitted to.

## Google Places (optional)

In the app's settings you can paste a Google API key with the **Places API
(New)** enabled. JobFinder then asks Google only for employers that still
have no website after all free sources, accepts a result only if it is within
300 m and has the same name, and also fills in the phone number and marks
businesses Google lists as permanently closed. Requests are counted per month
(`places_usage.json` in the cache folder) and stop at your limit (default
900); answers are kept for 30 days. Google requires a billing account; check
the current free monthly allowance and prices in the Google Cloud Console.
Command line: `--google-key KEY --google-limit 900` (or `JOBFINDER_GOOGLE_KEY`).

## Caching / resume

Map and Nominatim answers (7 days), ads (1 day), ad texts (14 days), web pages
(14 days) and what was found on each website (30 days) are cached in `.cache/`
(the app: `%LOCALAPPDATA%\JobFinder\cache`). That is what makes a repeated or
stopped search continue instead of starting over. `--refresh` ignores it.

## Limits

Results depend on OSM and on the ads: an employer that is neither mapped nor
advertising is not found. Contact names are found by pattern matching; check
them on the source page before writing. The app shows where every value comes
from.
