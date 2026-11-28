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
uv run reinvent-viz        # data/sessions.json -> data/sessions.html (self-contained, works offline)
open data/sessions.html
```

Filters (domain, level, day, type, search) plus three linked views: day × venue
("where to base yourself"), venue × start-hour grids per day, and topic × level bars.
Click any cell/bar to focus the session table. Star sessions and export them as CSV.

**Plan my day**: sessions grouped by start time, one day at a time. Pick **1st** (go) and
optionally **2nd** (backup) per time slot; 1st picks never overlap each other, nor do 2nd picks
(a conflicting 1st auto-demotes the old one to backup). The side itinerary shows each transition:
gap, from-room → to-room, estimated walk time and whether you'll make it. Walk times are rough
estimates in the `TRAVEL` table in `viz_template.html`. Picks persist in localStorage; export as CSV.

- `sessions.json` – raw session objects as returned by the catalog API.
- `sessions.csv` – one row per session: code, title, type, level, date/time, room,
  speakers, abstract, plus one column per catalog attribute (topic, area of interest, ...).

## How it works

The catalog page embeds a RainFocus widget that posts form data
(`type=session&from=N&size=M`) to `https://catalog.awsevents.com/api/sessions`
with the public `rfApiProfileId` / `rfWidgetId` headers the page itself sends.
The response is `{"responseCode": "0", "totalSearchItems": N, "sectionList": [{"items": [...]}]}`.
The crawler pages through it (50 per request, 0.5s apart) and flattens each item.

If the crawl breaks next year, open the catalog in a browser, watch the network tab for
`api/sessions`, and update `SESSIONS_URL` / `RF_API_PROFILE_ID` / `RF_WIDGET_ID`.

TLS uses the OS trust store (`truststore`), so it works behind corporate TLS proxies.
