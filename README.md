# German Scraper Stremio Addon

This Stremio addon provides German streams for movies and series from multiple sources.

## Provider crawler foundation

The `providers/` package defines a shared provider contract and normalized
records for titles, seasons, episodes, language variants, and hosters.

- `AniWorldProvider` discovers series from the provider's genre pages.
- `SerienstreamProvider` discovers titles from the single-page alphabetical `/serien`
  index. The A-Z controls navigate within that page; the parser normalizes and
  deduplicates series URLs. A successful index fetch is considered a complete
  discovery pass, while unresolved IMDb IDs or per-title failures still make
  the overall crawl partial.
- IMDb identity is not guessed. Entries without a valid IMDb ID are skipped
  from the public catalog and counted as unresolved.
- The initial crawl verifies each listed title, reads its provider detail page
  for the IMDb identity, and stores the title/provider URL relationship. It does
  **not** enumerate seasons, episodes, or hosters.
- Season and episode lists are fetched only when Stremio opens a series. This
  reads the series page and season listing pages, but not individual episode
  pages. The result is cached in SQLite for 24 hours by default.
- Live playback is independent of the crawler and SQLite catalog. Every
  series stream request searches the compatible live providers; no prior
  catalog entry is required. AniWorld is queried for animation titles and
  Serienstream is searched live for series playback.
- Provider season/episode structures in SQLite are optional comparison and
  metadata-fallback data. A missing or stale structure never blocks live
  provider lookup. Temporary direct media URLs are never persisted or reused
  as completed stream results; only simultaneous in-flight lookups are shared.
- Provider-side genre labels are retained as raw metadata only. Canonical
  Stremio genres are populated later by the TMDB/IMDb metadata enrichment step,
  so tags such as language flags are not mistakenly exposed as genres.

Run a single bounded crawl manually inside the application container:

```bash
python -m crawl_catalog all
```

To keep processing deferred detail pages in resumable batches until both
provider indexes are complete, use drain mode:

```bash
python -m crawl_catalog all --drain
```

Drain mode processes one provider at a time, with up to 200 detail pages per
batch by default. It waits a random **3–8 minutes between batches**. Adjust the
pause range or limit one invocation to a fixed number of batches when needed:

```bash
python -m crawl_catalog all --drain --pause-minutes 4 9
python -m crawl_catalog all --drain --max-batches 5
```

Transient HTTP 5xx/network failures and HTTP 429 responses use a persisted
cooldown. Drain mode waits for that cooldown and automatically retries up to
two times per provider incident by default; the provider's HTTP 429
`Retry-After` value is respected (with a minimum five-minute cooldown).
HTTP 403, CAPTCHA/anti-bot challenges, and exhausted retry budgets stop the
drain rather than repeatedly contacting the provider. Configure the retry
budget with `--max-transient-retries N`. A manual interrupt also closes the
current run as partial. Titles and unresolved provider URLs processed before a
stop are persisted immediately, so the next invocation skips those URLs and
continues.
The remaining URL set is reconstructed by scanning the provider's current
index; it is not stored as a separate immutable snapshot queue. A deferred URL
therefore needs to remain present in that index to be picked up by a later run.

The structure-cache lifetime can be changed with the container environment
variable `SERIES_STRUCTURE_CACHE_TTL_SECONDS` (default: `86400` seconds).
Completed stream results are not cached: later playback requests perform a new
provider lookup. Concurrent requests for the same Serienstream episode may
share one in-flight lookup.

## Provider identity resolution (TMDB)

Titles without a verified IMDb ID are retained in the SQLite
`unresolved_provider_titles` queue. The optional identity resolver uses TMDB
search results and TMDB external IDs to find an IMDb ID. It compares normalized
titles and release years, and requires both a high confidence score and a clear
margin over the next candidate. Ambiguous matches are left unresolved.

Configure one of the following container environment variables:

- `TMDB_READ_ACCESS_TOKEN` (recommended, TMDB API v4 read access token), or
- `TMDB_API_KEY` (TMDB API v3 key).

The resolver is report-only by default. First inspect candidates:

```bash
python -m identity_resolver --provider serienstream --limit 500
```

Only after reviewing the report, persist high-confidence matches:

```bash
python -m identity_resolver --provider serienstream --limit 500 --apply
```

Omit `--provider` to process both providers. The resolver records the TMDB
candidate and confidence details in title metadata. Search results are compared
locally rather than filtered by year at the API, so remakes and nearby premiere
dates remain visible to the resolver. Release year is a ranking signal, not a
hard exclusion rule: an exact year increases confidence, while a larger
difference lowers the candidate's ranking. This is intentional because provider
years, especially AniWorld years, can be incomplete or unreliable. A high
confidence score and a clear margin over competing candidates are still
required; similarly scored homonyms remain ambiguous for manual review.

For AniWorld, the resolver uses the provider's original/alternative title
labels (including Japanese titles) as additional TMDB search queries. Known
format suffixes such as "SD Theatre" and "Short Animation Series" are also
removed in a separate search variant; the original provider title is retained.
Unicode title comparison preserves Japanese and other non-Latin scripts.

AniWorld season pages provide episode counts and episode names without opening
individual episode pages. When a candidate is uncertain, the resolver compares
season structure and available episode titles against TMDB. The episode-title
comparison tolerates a provider row that combines two consecutive episodes.
Legacy unresolved records are refreshed from the provider before matching when
their cached evidence lacks episode names or alternative titles. Exact year plus
one strong independent actor/director/studio signal can support a candidate
whose title similarity is at least 0.70; the confidence and runner-up margin
checks still apply. Production-company legal suffixes such as "Inc." are
normalized when comparing studios.

For a possible AniWorld series/movie type mismatch, the resolver also probes
TMDB's movie search when the TV search is empty or plausible series candidates
contradict the provider episode structure. Automatic type correction remains
conservative and requires an exact year, a sufficiently similar title, a
high-confidence movie match, a clear margin, and at least two independent
strong metadata signals among actors, director, and studio.

A page containing multiple independent films (for example, a multi-part movie
collection) is not assigned one page-level IMDb identity. It remains ambiguous
until the individual film parts can be represented separately. This avoids
merging multiple films into one catalog title.

## Korrekturen von IMDb-Zuordnungen in Stremio

Auf der Detailseite eines Titels kann German Scraper X einen Link
**„Zuordnung korrigieren“** anzeigen. Dafür muss `PUBLIC_BASE_URL` auf die
öffentlich erreichbare Basis-URL des Addons gesetzt sein, zum Beispiel
`https://addon.example.com`. Der Link öffnet ein kleines Formular außerhalb
von Stremio, da Addons keine eigenen Eingabeformulare in die native Detailseite
einbetten können.

Die Korrektur nimmt eine IMDb-ID entgegen und verschiebt genau den betroffenen
Provider-Eintrag (AniWorld oder SerienStream) auf diese Identität. Die Änderung
wird in SQLite protokolliert und hat für dieselbe Provider-URL Vorrang vor
späteren automatischen Resolver-Ergebnissen. Der Korrektur-Link ist ein
einmalig verwendbares Zugriffstoken. Die Änderung betrifft ausschließlich die
Zuordnung in German Scraper X; sie bearbeitet nicht den öffentlichen IMDb-Datensatz.

## TMDB metadata enrichment

After titles have a verified IMDb ID, enrich their display metadata and
canonical genres using that IMDb ID. This is separate from identity matching:
it never guesses or changes a title's IMDb identity.

```bash
python -m metadata_enricher --limit 500
```

The enrichment stores localized TMDB titles, poster and backdrop URLs,
descriptions, release years, and canonical genre names in SQLite. Provider
labels such as GerDub and GerSub remain separate and are never exposed as
canonical genres. Use `--force` to refresh titles that already have TMDB
metadata.

### MDBList coverage audit for the additional AniWorld anime sample

A second, read-only test fixture contains 210 AniWorld anime series with
user-supplied IMDb identities. To compare MDBList title search and exact-ID
lookup for series only (two requests per title, approximately 420 requests):

```bash
python -m tools.mdblist_identity_audit \
  --fixture tests/fixtures/aniworld_anime_identity_sample.json \
  --media-types show \
  --output /app/data/mdblist_anime_identity_audit.json
```

This is a separate audit from the original 34-title ground-truth fixture. It
does not write to the production catalogue or alter resolver decisions. Run
it only when the MDBList daily request budget has enough headroom.

### MDBList metadata enrichment (supplemental)

MDBList complements TMDB after a title already has a verified IMDb ID. It is
never used to discover or assign identities. Run:

```bash
python -m mdblist_enricher --limit 500
```

The job performs one exact IMDb-ID lookup per verified catalog title (using
`show` for series and `movie` for films). It stores MDBList ratings, score,
streaming-provider information, language/country, runtime, certification,
trailer, artwork and available season/latest/next-episode summaries under the
separate `mdblist` metadata key. It does not overwrite TMDB data, canonical
genres, or the IMDb identity. Results are stored persistently in SQLite:
successful lookups and explicit no-match results are not queried again by
default, even after a container restart. Use `--force` when you deliberately
want to refresh stored results. The optional `--cache-days N` flag re-enables
a time-limited cache for a particular run; it is not enabled by default.

Stremio metadata requests prefer TMDB/Cinemeta. If core display metadata
(poster, description or release year) is missing, the request checks the
verified IMDb title in SQLite and performs one exact-ID MDBList lookup only if
no prior result exists. Both successful lookups and no-match results are stored
permanently. Later requests use SQLite and do not spend another MDBList API hit.
MDBList fills missing artwork, descriptions, years, genres and IMDb ratings
only; it never replaces existing metadata or episode lists. Its season
summaries are not a replacement for TMDB or Cinemeta's complete episode
metadata. This on-demand fallback reuses `MDBLIST_API_KEY`; without the key it
is skipped without affecting the catalog or playback.

The manual `mdblist_enricher` command remains available for deliberate bulk
backfills, but it is not required for normal operation and should not be run
routinely. Use `--force` only when you intentionally want to spend API requests
refreshing already stored results.

The crawler and enrichment commands are currently run manually inside the
application container. A scheduled crawl, availability reconciliation, and
automatic outbox delivery are not enabled yet.

## Features
- **Movies**: Scrapes **Filmpalast.to**, **MegaKino**, and **Kinox.to**, with AniWorld anime film collections as an additional source.
- **Series**: Scrapes **Serienstream.to**, **Kinox.to**, **MegaKino**, and **AniWorld**.
- **Robust Matching**: Uses title and year matching to find candidate streams.
- **Auto-Correction**: Retries searches with simplified titles where supported.
- **Captcha Handling**: Includes provider-specific handling from the underlying scraper projects.

## Installation (local development)
1. Install Python 3.10 or higher.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   patchright install chromium
   ```
3. Run the addon:
   ```bash
   PORT=10000 python main.py
   ```
4. In Stremio, add the manifest URL:
   `http://localhost:10000/manifest.json`

## AniWorld integration

AniWorld is queried alongside the existing providers for series and movies.
Series requests resolve the requested season and episode. Movie requests search
AniWorld anime film collections and match the film's German or English title.
The provider offers German Dub and Japanese audio with German subtitles when
available. Hoster links are resolved by the AniWorld episode models.

Movie discovery is limited to films listed in a matching AniWorld anime's
`/filme` collection. Since Stremio movie metadata and AniWorld franchise
collections do not always use identical titles, some movies may require
additional aliases or matching rules.

The AniWorld-derived models are based on
[AniWorld-Downloader](https://github.com/phoenixthrush/AniWorld-Downloader).
The upstream MIT license notice is retained in `LICENSE.AniWorld-Downloader`.

## Kinox integration (currently disabled)

Kinox is currently **not working**: its search/base-URL configuration is broken,
so searches can fail before a series or movie can be resolved. The integration
code is retained for future repair, but Kinox is disabled by default and is not
queried for movies or series.

To explicitly re-enable it for debugging, set this container environment variable:

\`KINOX_ENABLED=true\`

Only the values \"1\", \"true\", \"yes\" and \"on\" (case-insensitive) enable it.
Re-enabling does not fix the integration; expect lookup failures until the
Kinox search configuration and provider code have been repaired.

## Optional AniWorld account login

The addon can sign in to AniWorld automatically before an AniWorld stream
lookup. Configure these container environment variables:

- `ANIWORLD_EMAIL`: the e-mail address used for the AniWorld account.
- `ANIWORLD_PASSWORD`: the account password.

For compatibility, `ANIWORLD_USERNAME` is also accepted as an alias for
`ANIWORLD_EMAIL`. The login is attempted only when both values are set.
Successful session cookies are kept in the running process, refreshed
periodically, and shared with HTTP requests and browser contexts. Credentials
and cookies are never written to the repository or logged. If login fails or
the variables are absent, the existing provider/CAPTCHA flow continues.

Treat the password as a secret. Prefer Dockhand's secret/environment facilities
where available, and do not publish it in a compose file or logs. Automatic
login does not guarantee that AniWorld will stop presenting CAPTCHA challenges.

## Optional SerienStream account login

The addon can optionally sign in to SerienStream automatically before a
SerienStream lookup. Configure these container environment variables:

- `SERIENSTREAM_EMAIL`: the e-mail address used for the SerienStream account.
- `SERIENSTREAM_PASSWORD`: the account password.

For compatibility, `SERIENSTREAM_USERNAME` is also accepted as an alias for
`SERIENSTREAM_EMAIL`. The login is attempted only when both values are set.
The resulting session cookies are kept in the running process and refreshed
periodically; they are not written to the repository or a cookie file. If login
fails or the variables are absent, the existing provider/CAPTCHA flow continues.

Treat the password as a secret. Prefer Dockhand's secret/environment facilities
where available, and do not publish it in a compose file or logs. Automatic
login does not guarantee that SerienStream will stop presenting CAPTCHA
challenges.

## Docker / Dockhand / Pangolin

The container listens on port `10000` and runs FastAPI with one Uvicorn worker.
The Compose file is prepared for Dockhand stacks:

- It builds from the public GitHub branch `feature/aniworld-integration`.
- It joins the existing external Docker network `pangolin_frontend`.
- It uses `expose`, not `ports`; no host port is published.
- Pangolin should target container `german-scraper-stremio` on port `10000`.

In Pangolin, create a Public Resource for that container. Stremio must be able
to retrieve the manifest, catalogs, and stream responses without an
interactive login. The relevant application paths are `/manifest.json`,
`/catalog/*`, and `/stream/*`. Configure narrowly scoped bypass rules for
those paths, and keep other paths protected or denied. Check Pangolin's HTTP
request logs for any additional blocked requests before adding rules.

The stack expects that the Docker network `pangolin_frontend` already exists,
as described in the self-hosting guide. Do not create a second network with the
same purpose or publish port `10000` directly to the internet.

The health check requests `/manifest.json`. The container restarts unless
stopped manually.

## SQLite catalogs and optional MDBList export

The optional Stremio series catalog is served directly from the persistent
SQLite provider index. Set `ENABLE_LOCAL_CATALOG=false` to omit the catalog
from the Stremio manifest and skip SQLite catalog initialization. This does
not disable metadata or live stream lookup:

- **German Scraper X - Shows** (series)

Only titles with a verified IMDb ID and at least one enabled catalog provider
marked as available are returned. At present, AniWorld and SerienStream are
the only enabled catalog providers, both for series. Catalog requests support
title search, canonical genre filtering, and Stremio pagination. Genre options
in the manifest are generated from the canonical genres currently stored in
SQLite.

No movie catalog is advertised yet. Filmo is a planned future film-catalog
source; until it is integrated and validated, MegaKino and Filmpalast remain
playback-only sources. Existing movie stream lookup is unchanged.

MDBList is no longer the source of truth for Stremio catalog contents. The
existing optional exporter can still add a title to a configured MDBList static
list after a stream lookup returns at least one usable stream. This is useful
for external lists, but it does not control whether a title appears in the
SQLite-backed Stremio catalogs.

To enable that optional export, configure:

- `MDBLIST_API_KEY`
- `MDBLIST_MOVIE_LIST_NAME=German Scraper Stremio X - Movies`
- `MDBLIST_SHOW_LIST_NAME=German Scraper Stremio X - Shows`

The configured list names must match exactly. Numeric
`MDBLIST_MOVIE_LIST_ID` and `MDBLIST_SHOW_LIST_ID` settings can be used
instead. If these settings are absent, MDBList export is skipped.

## MDBList export behavior

The addon adds a movie or series to the corresponding MDBList static list
**only after a stream lookup has returned at least one usable stream**. MDBList
API writes run asynchronously and do not delay Stremio stream responses.
If the MDBList settings are absent or invalid, export is skipped. The exporter
uses the MDBList API to submit IMDb IDs under movies or shows.

The API key must remain a secret: do not commit it to Git or paste it into logs.
See the MDBList API documentation: https://api.mdblist.com/docs/.


## Persistent provider catalog index

The addon initializes a local SQLite database at `/app/data/catalog.sqlite3`
(or the path configured by `CATALOG_DB_PATH`). Docker Compose mounts
`./data` to `/app/data`, so the database survives container recreation.
Keep this directory on persistent storage and include it in backups.

SQLite is the source of truth for the optional local provider catalog and its
cached season/episode structures. It is not the source of truth for live stream
availability: every playback request checks compatible providers independently.
The main tables are:

- `titles`: canonical media identity (IMDb ID), title, year and metadata.
- `provider_entries`: which provider exposes each title, its provider URL,
  last-seen/last-checked timestamps and availability state.
- `crawl_runs`: scan history, progress and errors per provider.
- `sync_outbox`: durable add/remove operations reserved for MDBList delivery.
- `unresolved_provider_titles`: provider titles without a verified IMDb ID,
  retained with title, URL, year, poster and metadata. These are not exposed in
  Stremio catalogs until identity has been resolved.
- `genres` and `title_genres`: normalized many-to-many canonical genre
  assignments.

The Stremio catalog endpoints read directly from SQLite. They return only
verified titles with at least one provider marked as available, and support
search, genre filtering, and pagination. The manifest's genre options are
generated from the canonical genres currently assigned to active titles.
Provider-specific labels such as GerDub and GerSub remain raw metadata and
are never treated as canonical genres.

The provider crawler stores titles without a valid IMDb ID in
`unresolved_provider_titles`. Repeated scans update the same provider URL
record and increment its attempt count. The TMDB identity resolver can report
high-confidence candidates and, with `--apply`, persist only matches that pass
its confidence and margin thresholds. Ambiguous records remain outside the
public catalog.

The provider crawler and TMDB metadata enrichment are implemented as manual
CLI jobs, not as a scheduled service. After a fully completed provider scan,
availability reconciliation increments misses only for entries not seen in
that scan. One missed scan is tolerated; after two consecutive completed scans
the provider entry is marked missing. A title remains visible while any other
provider still confirms it. Partial or failed scans never remove titles.
Automatic scheduling and the MDBList sync-outbox worker are still future work.
A title is admitted to the public catalog only after its provider detail page
has been resolved to a sufficiently certain IMDb identity.
## MDBList playback tracking (optional)

MDBList can now receive Stremio playback events alongside Simkl and return saved paused progress. Setup and test instructions are in [MDBLIST_SCROBBLING.md](MDBLIST_SCROBBLING.md). The integration reuses `MDBLIST_API_KEY`; no separate OAuth setup is required.

## Simkl scrobbling (optional)

German Scraper X can receive Stremio player events and send them to Simkl. This is
separate from the SQLite catalog and provider availability: it does not change
which titles appear in Stremio or which provider is used for playback.

### Configuration

1. Create an AUTH V2 app in [Simkl Developer Settings](https://simkl.com/settings/developer/).
   Choose **TV, devices & command line**. This is the device/PIN flow intended
   for consoles and headless services; it does not require a client secret.
2. Add these variables to the stack's `.env` file (or Dockhand environment):

   ```dotenv
   SIMKL_CLIENT_ID=your_simkl_v2_client_id
   PLAYER_EVENT_PATH_TOKEN=replace_with_a_long_random_hex_secret
   ```

   Generate the path secret with `openssl rand -hex 32`. Do not reuse a password
   or publish this value.
3. Recreate the container so the new environment variables are loaded.
4. Install the tokenized manifest URL in Stremio:

   `https://your-public-host/PLAYER_EVENT_PATH_TOKEN/manifest.json`

   Replace the final path segment with the exact value configured above. The
   ordinary `/manifest.json` intentionally does **not** advertise player events.
   The secret path prevents arbitrary visitors from sending fake watch events
   to the connected Simkl account.
5. Open the matching setup page:

   `https://your-public-host/PLAYER_EVENT_PATH_TOKEN/simkl/connect`

   Press **Mit Simkl verbinden**, open the Simkl approval link and authorize the
   app. The page polls until the device flow completes.

### Behaviour and storage

- Stremio `start`, `pause` and `stop` events are forwarded to the matching
  Simkl scrobble endpoint. IMDb IDs and canonical season/episode numbers are used.
- Playback position and duration arrive in milliseconds and are converted to a
  percentage. Simkl's default stop threshold is 80%: a stop at or above it marks
  the item watched; an earlier stop saves a resumable playback.
- No periodic heartbeat is sent. Repeated consecutive start/pause states are
  coalesced because Stremio also emits those states when the user seeks.
- Access and refresh tokens are encrypted at rest. The encryption key is kept
  in `./data/simkl_tokens.key`; the encrypted credentials and event state are
  in `./data/simkl_tracking.sqlite3`. Back up both files together. The key file
  is created with owner-only permissions. An optional stable Fernet key can be
  supplied through `SIMKL_TOKEN_ENCRYPTION_KEY`.
- Keep the tokenized manifest URL private. Anyone who obtains it can submit
  player events to this one connected Simkl account.

The Stremio addon protocol defines `player` events for Stremio core 0.64 and
newer. Enable Stremio's **Share playback events** option where the client exposes
it, then reinstall the tokenized addon. Client support still needs to be verified
on each target build.
### Client-neutral playback event contract

Stremio's native player route is only an adapter. It converts Stremio's event
format into a shared \`PlaybackEvent\` contract; Simkl tracking does not parse
Stremio IDs or depend on a particular client.

The same contract is available to future clients through the protected endpoint:

\`POST /PLAYER_EVENT_PATH_TOKEN/playback/event\`

Example request body:

\`\`\`json
{
  "source": "gmca",
  "action": "start",
  "media_type": "series",
  "ids": {
    "imdb": "tt1234567",
    "tmdb": "98765"
  },
  "season": 1,
  "episode": 2,
  "progress": 14.5,
  "title": "Example series",
  "year": 2024
}
\`\`\`

The event contract accepts \`start\`, \`pause\` and \`stop\`; \`media_type\` is
\`movie\` or \`series\`; identifiers can include IMDb, TMDB, TVDB, Trakt, Simkl
and supported anime IDs; and \`progress\` is a percentage from 0 to 100.
Series events also include canonical season and episode numbers. The
\`source\` field identifies the client for diagnostics, while deduplication
uses the media identity and playback state across clients.

This endpoint is the planned integration point for GMCA. The upstream
[GMCA project](https://github.com/thcolin/gamepad-media-center-aggregator)
still needs a client-side change to dispatch actual Switch playback state
transitions to it; that work is deliberately deferred. The server-side event
contract and Simkl tracking layer are now independent of Stremio.
