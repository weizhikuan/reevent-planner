# reinvent-sessions

Small crawler that dumps the AWS re:Invent 2026 session catalog
(<https://registration.awsevents.com/flow/awsevents/reinvent2026/eventcatalog/page/eventcatalog>)
to JSON and CSV, so you can filter/sort sessions in a spreadsheet.

## Usage

```sh
uv run reinvent-sessions            # writes data/sessions.json + data/sessions.csv
uv run reinvent-sessions -o out --page-size 100 --delay 1
uv run reinvent-sessions --from-json data/sessions.json   # re-build CSV, no network
```

### Explorer

```sh
uv run reinvent-viz        # data/sessions.json -> data/sessions.html
uv run reinvent-serve      # serves it at http://127.0.0.1:8765 and saves picks to data/plan.json
```

Use `reinvent-serve` for planning: stars and 1st/2nd picks are written to `data/plan.json`
(atomic writes, localhost-only server, no dependencies). Opening `data/sessions.html` directly
still works, but then picks live only in that browser's localStorage (a warning is shown).
Picks already in the browser are moved to disk the first time you open the served page.

Filters (domain, level, day, type, search) plus three linked views: day × venue
("where to base yourself"), venue × start-hour grids per day, and topic × level bars.
Click any cell/bar to focus the session table. Star sessions and export them as CSV.

**Plan my day**: sessions grouped by start time, one day at a time. Pick **1st** (go) and
optionally **2nd** (backup) per time slot; 1st picks never overlap each other, nor do 2nd picks
(a conflicting 1st auto-demotes the old one to backup). The side itinerary shows each transition:
gap, from-room → to-room, estimated walk time and whether you'll make it. Walk times are rough
estimates in the `TRAVEL` table in `viz_template.html`. Picks persist to `data/plan.json` when served; export as CSV.

- `sessions.json` – raw session objects as returned by the catalog API.
- `sessions.csv` – one row per session: code, title, type, level, date/time, room,
  speakers, abstract, plus one column per catalog attribute (topic, area of interest, ...).

## Encrypted data snapshot

The crawled catalog is committed only as a passphrase-encrypted, gzipped
[age](https://age-encryption.org) file: `snapshots/sessions.json.gz.age` (~3 MB).
Everything under `data/` (plaintext catalog, CSV, HTML, your `plan.json`) is gitignored.

```sh
uv run reinvent-data unlock   # snapshot -> data/sessions.json, then rebuilds CSV + HTML
uv run reinvent-data lock     # data/sessions.json -> snapshot (after a fresh crawl)
```

- You are prompted for the passphrase (never echoed); or set `REINVENT_DATA_PASSPHRASE`.
- `lock` asks twice the first time, refuses a passphrase that doesn't open the existing snapshot
  (use `--force` to change it), and skips writing if the data is unchanged.
- Lost the passphrase? Re-crawl with `uv run reinvent-sessions` and `lock` with a new one (`--force`).
- Standard age format: `age -d snapshots/sessions.json.gz.age | gunzip > sessions.json` also works.

### Commit guard

A pre-commit hook blocks `data/`, any `plan.json`, non-`.age` files in `snapshots/`, age secret keys,
and anything that looks like the plaintext catalog. Enable it once per clone:

```sh
git config core.hooksPath .githooks
```

## How it works

The catalog page embeds a RainFocus widget that posts form data
(`type=session&from=N&size=M`) to `https://catalog.awsevents.com/api/sessions`
with the public `rfApiProfileId` / `rfWidgetId` headers the page itself sends.
The response is `{"responseCode": "0", "totalSearchItems": N, "sectionList": [{"items": [...]}]}`.
The crawler pages through it (50 per request, 0.5s apart) and flattens each item.

If the crawl breaks next year, open the catalog in a browser, watch the network tab for
`api/sessions`, and update `SESSIONS_URL` / `RF_API_PROFILE_ID` / `RF_WIDGET_ID`.

TLS uses the OS trust store (`truststore`), so it works behind corporate TLS proxies.
