# pflege_finder

Finds possible employers for an **Ausbildung als Pflegefachmann/Pflegefachfrau**
around a German city, for Initiativbewerbungen.

```bash
pip install -r requirements.txt
python3 pflege_finder.py            # asks for city and radius
python3 pflege_finder.py --city Göttingen --radius 10
```

## What it does

1. Geocodes the city with Nominatim (max. 1 request/s).
2. One Overpass query (with mirror fallback, backoff on 429/504) for
   `amenity=hospital`, `amenity=nursing_home`, `social_facility=nursing_home`,
   `social_facility=assisted_living`, and for ambulante Pflegedienste:
   `social_facility=ambulatory_care`, `social_facility=outreach` (only when the
   name is care-related), `healthcare=nurse|home_care|nursing`, and objects
   named *Pflegedienst, Sozialstation, Diakoniestation, Krankenpflege, …*.
3. Removes duplicates (same name nearby, same website within 300 m, near-identical
   names within 80 m, same address with similar name). Employers that share one
   application e-mail are flagged in `notes`.
4. Visits the employer's own website only (link from OSM; same domain), up to
   10 pages: start page, Ausbildung, Karriere, Impressum, Kontakt. Honors
   robots.txt and waits 1.5 s between requests to the same host.
   * **email**: copied from the site (mailto links, `(at)`-style text,
     Cloudflare-protected addresses). Never guessed. Application addresses
     (bewerbung@, karriere@, personal@ …) are preferred.
   * **contact**: a person named next to a role (Ausbildungsleitung,
     Praxisanleitung, PDL, Personal, Einrichtungsleitung, Ansprechpartner,
     Geschäftsführung as last resort).
   * **trains**: `yes` only if a page mentions Pflegefachmann/-frau/-leute or
     generalistische Pflegeausbildung in a training context; else `unknown`.
   * Each value has its source URL (`email_source`, `contact_source`,
     `trains_source` + `trains_evidence` snippet).
5. Writes `pflege_<city>_<radius>km.csv`.

## CSV

`name, type, address, website, email, contact, trains, status`, then
`email_source, contact_source, trains_source, trains_evidence, other_emails,
phone, notes, osm_ids, lat, lon`.

The `status` column is yours: edit it freely. On a later run into the same file
it is kept (matched by OSM id, else by name + address), and rows that no longer
appear are kept too (noted "not in latest run").

## Caching

API answers (7 days) and web pages (14 days) are cached in `.cache/`.
`--refresh` ignores the cache. Other options: `--delimiter ';'` for German Excel,
`--no-crawl`, `--max-sites N`, `--workers N`, `--no-include-assisted-living`.

## Limits

Results depend on OSM: facilities without a website tag get no e-mail (check
`notes`). Contact names are found by pattern matching and should be checked on
the source page before writing to someone.
