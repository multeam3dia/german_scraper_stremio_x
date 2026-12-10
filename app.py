import os
import html
import uvicorn
from urllib.parse import parse_qs, urlparse
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from datetime import datetime, timezone
from threading import Lock
from scraper import get_movie_streams, get_metadata
from providers.lazy import (
    get_series_meta, get_series_streams_for_episode,
    get_gsx_series_meta, get_gsx_series_streams_for_episode,
    get_gsx_movie_streams,
)
from catalog_identity import (
    get_title as get_canonical_title,
    get_title_by_external_id as get_gsx_title_by_external_id,
    get_provider_links as get_gsx_provider_links,
    create_gsx_identity_correction_token,
    get_gsx_identity_correction_request,
    apply_gsx_identity_correction,
    get_unmatched_catalog_media_types,
    get_unmatched_catalog_titles,
)
from aniworld.config import logger
from mdblist import queue_verified_title
from mdblist_enricher import (
    MDBListEnrichmentError,
    MDBListNotFound,
    find_mdblist_metadata,
)
from mdblist_tracking import (
    get_mdblist_playback,
    get_mdblist_status,
    init_db as init_mdblist_tracking_db,
    scrobble_event as mdblist_scrobble_event,
)
from catalog_db import (
    get_catalog_media_types, get_catalog_titles, get_title_metadata,
    init_db, list_genres, update_title_metadata,
    get_provider_entries_for_title, create_identity_correction_token,
    get_identity_correction_request, apply_identity_correction,
)
from playback_events import PlaybackEventError, playback_event_from_payload, stremio_player_event
from simkl_tracking import (
    SimklError,
    get_simkl_status,
    init_db as init_simkl_db,
    poll_device_authorization,
    scrobble_event,
    start_device_authorization,
)

ADDON_ID = "org.stremio.german.scraper"
VERSION = "1.5.0"

MANIFEST = {
    "id": ADDON_ID,
    "version": VERSION,
    "name": "German Scraper",
    "description": "German streams from AniWorld, SerienStream, Filmpalast, and MegaKino; verified series availability catalog from AniWorld and SerienStream.",
    "logo": "https://www.stremio.com/static/images/stremio-logo.png",
    "resources": ["stream", "catalog", "meta"],
    "types": ["movie", "series"],
    "catalogs": [
        {"type": "series", "id": "german_scraper_shows", "name": "German Scraper X - Shows"},
    ],
    "idPrefixes": ["tt", "gsx:series:", "gsx:movie:"],
}

app = FastAPI(title="German Scraper Stremio Addon", version=VERSION)


def _local_catalog_enabled() -> bool:
    """Whether the optional SQLite-backed Stremio catalogs are advertised."""
    return os.getenv("ENABLE_LOCAL_CATALOG", "true").strip().lower() in {
        "1", "true", "yes", "on"
    }


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def tokenized_addon_paths(request: Request, call_next):
    """Expose event resources only through a private, tokenized addon URL."""
    token = os.getenv("PLAYER_EVENT_PATH_TOKEN", "").strip().strip("/")
    request.state.tokenized_addon = False
    if token:
        prefix = f"/{token}"
        path = request.scope.get("path", "")
        if path == prefix or path.startswith(prefix + "/"):
            request.scope["path"] = path[len(prefix):] or "/"
            raw_path = request.scope.get("raw_path")
            if raw_path:
                request.scope["raw_path"] = raw_path[len(prefix.encode("utf-8")):] or b"/"
            request.state.tokenized_addon = True
    return await call_next(request)

@app.on_event("startup")
async def initialize_catalog_database():
    """Initialize the optional local catalog without making it an app dependency."""
    if not _local_catalog_enabled():
        logger.info("Local SQLite catalog disabled; live provider playback remains enabled")
        return
    try:
        init_db()
        logger.info("Persistent catalog database initialized")
    except Exception as exc:
        logger.warning(
            "Local SQLite catalog could not be initialized; continuing without it: %s",
            type(exc).__name__,
        )


@app.on_event("startup")
async def initialize_simkl_tracking_database():
    """Initialize encrypted token storage and playback-event state."""
    init_simkl_db()


@app.on_event("startup")
async def initialize_mdblist_tracking_database():
    """Initialize MDBList playback event deduplication state."""
    init_mdblist_tracking_db()


@app.on_event("startup")
async def log_serienstream_login_configuration():
    """Report whether login credentials are configured, without exposing them."""
    import os

    email_set = bool(
        os.getenv("SERIENSTREAM_EMAIL") or os.getenv("SERIENSTREAM_USERNAME")
    )
    password_set = bool(os.getenv("SERIENSTREAM_PASSWORD"))
    print(
        "SERIENSTREAM-AUTH-DIAGNOSTIC-V3 | email={} password={}".format(
            "set" if email_set else "MISSING",
            "set" if password_set else "MISSING",
        ),
        flush=True,
    )

def _catalog_manifest_entry(media_type: str, catalog_id: str, name: str) -> dict:
    try:
        genres = [item["name"] for item in list_genres(media_type)]
    except Exception as exc:
        logger.warning(
            "Could not load optional catalog genres for %s: %s",
            media_type,
            type(exc).__name__,
        )
        genres = []
    extra = [
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]
    if genres:
        extra.insert(1, {"name": "genre", "isRequired": False})
    entry = {
        "type": media_type,
        "id": catalog_id,
        "name": name,
        "extra": extra,
    }
    if genres:
        entry["genres"] = genres
    return entry


def _catalog_meta(record: dict) -> dict:
    """Convert one verified SQLite title into a Stremio Meta Preview Object."""
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    tmdb = metadata.get("tmdb") if isinstance(metadata.get("tmdb"), dict) else {}
    mdblist = metadata.get("mdblist") if isinstance(metadata.get("mdblist"), dict) else {}
    mdblist_found = mdblist.get("status") == "found"

    meta = {
        "id": record["imdb_id"],
        "type": record["media_type"],
        "name": str(tmdb.get("title") or record.get("title") or record["imdb_id"]),
        "posterShape": "poster",
    }
    # TMDB remains authoritative. MDBList is a fallback/enrichment source only.
    poster = (
        tmdb.get("poster_url") or metadata.get("poster_url") or metadata.get("poster")
        or (mdblist.get("poster_url") if mdblist_found else None)
    )
    background = (
        tmdb.get("backdrop_url")
        or metadata.get("backdrop_url")
        or metadata.get("background")
        or (mdblist.get("backdrop_url") if mdblist_found else None)
    )
    description = (
        tmdb.get("overview") or metadata.get("description")
        or (mdblist.get("description") if mdblist_found else None)
    )
    year = (
        record.get("year") or tmdb.get("year") or metadata.get("release_year")
        or (mdblist.get("year") if mdblist_found else None)
    )
    genres = (
        record.get("genres") or tmdb.get("genres")
        or (mdblist.get("genres") if mdblist_found else []) or []
    )

    if poster:
        meta["poster"] = poster
    if background:
        meta["background"] = background
    if description:
        meta["description"] = str(description)
    if year:
        meta["releaseInfo"] = str(year)[:4]
    if isinstance(genres, list) and genres:
        meta["genres"] = [
            str(value.get("name") if isinstance(value, dict) else value)
            for value in genres if value
        ]
    imdb_rating = (
        tmdb.get("imdb_rating") or metadata.get("imdb_rating")
        or (mdblist.get("imdb_rating") if mdblist_found else None)
    )
    try:
        if imdb_rating is not None:
            meta["imdbRating"] = str(round(float(imdb_rating), 1))
    except (TypeError, ValueError):
        pass
    return meta


def _catalog_response(
    media_type: str,
    catalog_id: str,
    *,
    skip: object = 0,
    search: str = "",
    genre: str = "",
) -> dict:
    catalog_types = {
        ("movie", "german_scraper_movies"): "movie",
        ("series", "german_scraper_shows"): "series",
        ("movie", "german_scraper_gsx_movies"): "gsx_movie",
        ("series", "german_scraper_gsx_shows"): "gsx_series",
    }
    expected_type = catalog_types.get((media_type, catalog_id))
    if not expected_type or not _local_catalog_enabled():
        return {"metas": []}
    try:
        if expected_type in {"gsx_movie", "gsx_series"}:
            media_type = "movie" if expected_type == "gsx_movie" else "series"
            records = get_unmatched_catalog_titles(
                media_type, skip=skip, limit=100, search=search
            )
            metas = []
            for record in records:
                metadata = record.get("metadata") or {}
                meta = {
                    "id": record["title_id"],
                    "type": record["media_type"],
                    "name": str(metadata.get("display_title") or record.get("title") or record["title_id"]),
                    "posterShape": "poster",
                }
                poster = metadata.get("poster_url") or metadata.get("poster")
                background = metadata.get("backdrop_url") or metadata.get("background")
                description = metadata.get("description") or metadata.get("overview")
                if poster:
                    meta["poster"] = poster
                if background:
                    meta["background"] = background
                if description:
                    meta["description"] = str(description)
                if record.get("year"):
                    meta["releaseInfo"] = str(record["year"])
                metas.append(meta)
            return {"metas": metas}
        records = get_catalog_titles(
            expected_type,
            skip=skip,
            limit=100,
            search=search,
            genre=genre,
        )
        return {"metas": [_catalog_meta(record) for record in records]}
    except Exception as exc:
        logger.error(
            "SQLite catalog request failed for %s: %s: %s",
            catalog_id, exc.__class__.__name__, str(exc),
        )
        return {"metas": []}


def _manifest_response(enable_player_events: bool = False) -> dict:
    manifest = dict(MANIFEST)
    manifest["resources"] = list(MANIFEST["resources"])
    if enable_player_events:
        manifest["resources"].append({
            "name": "player",
            "types": ["movie", "series"],
            "idPrefixes": ["tt"],
        })
    catalog_definitions = {
        "movie": ("german_scraper_movies", "German Scraper X - Movies"),
        "series": ("german_scraper_shows", "German Scraper X - Shows"),
    }
    manifest["catalogs"] = (
        [
            _catalog_manifest_entry(media_type, catalog_id, name)
            for media_type, (catalog_id, name) in catalog_definitions.items()
            if media_type in get_catalog_media_types()
        ]
        if _local_catalog_enabled()
        else []
    )
    if _local_catalog_enabled():
        try:
            canonical_types = set(get_unmatched_catalog_media_types())
            for media_type, catalog_id, name in (
                ("movie", "german_scraper_gsx_movies", "German Scraper X - Movies (ohne IMDb)"),
                ("series", "german_scraper_gsx_shows", "German Scraper X - Shows (ohne IMDb)"),
            ):
                if media_type in canonical_types:
                    manifest["catalogs"].append({
                        "type": media_type, "id": catalog_id, "name": name,
                        "extra": [
                            {"name": "search", "isRequired": False},
                            {"name": "skip", "isRequired": False},
                        ],
                    })
        except Exception as exc:
            logger.warning(
                "Could not load canonical GSX catalog definitions: %s",
                exc.__class__.__name__,
            )
    return manifest


@app.get("/manifest.json")
async def get_manifest(request: Request):
    token_configured = bool(os.getenv("PLAYER_EVENT_PATH_TOKEN", "").strip())
    tracking_configured = bool(
        os.getenv("SIMKL_CLIENT_ID", "").strip()
        or os.getenv("MDBLIST_API_KEY", "").strip()
    )
    enable_player_events = (
        token_configured
        and tracking_configured
        and getattr(request.state, "tokenized_addon", False)
    )
    return _manifest_response(enable_player_events=enable_player_events)


@app.get("/catalog/{type}/{catalog_id}.json")
def get_catalog(
    type: str,
    catalog_id: str,
    skip: int = 0,
    search: str = "",
    genre: str = "",
):
    """Serve verified catalog entries directly from the persistent SQLite index."""
    return _catalog_response(
        type, catalog_id, skip=skip, search=search, genre=genre
    )


@app.get("/catalog/{type}/{catalog_id}/{extra}.json")
def get_catalog_with_extra(type: str, catalog_id: str, extra: str):
    """Handle Stremio's path-encoded search, genre and pagination arguments."""
    values = parse_qs(extra, keep_blank_values=True)
    return _catalog_response(
        type,
        catalog_id,
        skip=values.get("skip", ["0"])[-1],
        search=values.get("search", [""])[-1],
        genre=values.get("genre", [""])[-1],
    )


_MDBLIST_ON_DEMAND_LOCK = Lock()


def _ensure_mdblist_metadata_on_demand(
    response: dict, media_type: str, imdb_id: str
) -> dict:
    """Fetch MDBList once, and only when core metadata is missing.

    The title must already exist in the verified SQLite catalogue. Both found
    and no-match responses are persisted, so subsequent metadata requests are
    database-only and never repeat the same MDBList lookup.
    """
    meta = response.get("meta") if isinstance(response, dict) else None
    if not isinstance(meta, dict) or media_type not in {"movie", "series"}:
        return response
    # Ratings, artwork backgrounds and optional genre details are nice-to-have.
    # Avoid spending API calls unless core display metadata is actually missing.
    if all(meta.get(field) for field in ("poster", "description", "releaseInfo")):
        return response
    if not os.getenv("MDBLIST_API_KEY", "").strip():
        return response

    try:
        record = get_title_metadata(media_type, imdb_id)
    except Exception as exc:
        logger.debug(
            "Could not inspect MDBList cache for %s %s: %s",
            media_type, imdb_id, type(exc).__name__,
        )
        return response
    if not isinstance(record, dict):
        # No verified local identity: never query MDBList by a guessed title.
        return response

    cached = (record.get("metadata") or {}).get("mdblist")
    if isinstance(cached, dict) and cached.get("status") in {"found", "no_match"}:
        return response

    # Serialize first-time lookups and re-read after acquiring the lock. This
    # prevents parallel Stremio requests from spending multiple API hits.
    with _MDBLIST_ON_DEMAND_LOCK:
        try:
            record = get_title_metadata(media_type, imdb_id)
            cached = (record.get("metadata") or {}).get("mdblist") if record else None
            if isinstance(cached, dict) and cached.get("status") in {"found", "no_match"}:
                return _merge_cached_mdblist_metadata(response, media_type, imdb_id)

            result = find_mdblist_metadata(record)
            result["fetched_at"] = datetime.now(timezone.utc).isoformat()
        except MDBListNotFound:
            result = {
                "status": "no_match",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
        except MDBListEnrichmentError as exc:
            logger.warning(
                "On-demand MDBList lookup failed for %s %s: %s",
                media_type, imdb_id, str(exc),
            )
            return response
        except Exception as exc:
            logger.warning(
                "Unexpected on-demand MDBList error for %s %s: %s",
                media_type, imdb_id, type(exc).__name__,
            )
            return response

        if result.get("status") in {"found", "no_match"}:
            try:
                update_title_metadata(media_type, imdb_id, {"mdblist": result})
            except Exception as exc:
                logger.warning(
                    "Could not persist MDBList result for %s %s: %s",
                    media_type, imdb_id, type(exc).__name__,
                )
    return _merge_cached_mdblist_metadata(response, media_type, imdb_id)


def _merge_cached_mdblist_metadata(
    response: dict, media_type: str, imdb_id: str
) -> dict:
    """Fill missing Stremio metadata fields from the local MDBList cache.

    This merges the persistent MDBList fallback into Stremio metadata.
    Existing TMDB/Cinemeta fields and episode lists always win.
    """
    meta = response.get("meta") if isinstance(response, dict) else None
    if not isinstance(meta, dict) or not _local_catalog_enabled():
        return response
    try:
        record = get_title_metadata(media_type, imdb_id)
    except Exception as exc:
        logger.debug(
            "Cached MDBList metadata unavailable for %s %s: %s",
            media_type, imdb_id, type(exc).__name__,
        )
        return response
    metadata = record.get("metadata") if isinstance(record, dict) else {}
    mdblist = metadata.get("mdblist") if isinstance(metadata, dict) else None
    if not isinstance(mdblist, dict) or mdblist.get("status") != "found":
        return response

    for target, source in (
        ("poster", "poster_url"),
        ("background", "backdrop_url"),
        ("description", "description"),
        ("releaseInfo", "year"),
        ("imdbRating", "imdb_rating"),
        ("genres", "genres"),
    ):
        value = mdblist.get(source)
        if not meta.get(target) and value:
            if target == "imdbRating":
                try:
                    value = str(round(float(value), 1))
                except (TypeError, ValueError):
                    continue
            elif target == "releaseInfo":
                value = str(value)[:4]
            elif target == "genres" and isinstance(value, list):
                value = [
                    str(item.get("name") if isinstance(item, dict) else item)
                    for item in value if item
                ]
            meta[target] = value
    return response


def _attach_gsx_identity_correction_links(
    response: dict, title_id: str, base_url: str
) -> dict:
    """Attach correction links for provider pages attached to a canonical GSX title."""
    meta = response.get("meta") if isinstance(response, dict) else None
    if not isinstance(meta, dict) or not base_url:
        return response
    try:
        links = list(meta.get("links") or [])
        for entry in get_gsx_provider_links(title_id):
            token = create_gsx_identity_correction_token(
                title_id, entry["provider"], entry["provider_url"]
            )
            provider_label = str(entry["provider"]).replace("_", " ").title()
            links.append({
                "name": f"Zuordnung korrigieren ({provider_label})",
                "category": f"gsx-correction-{entry['provider']}",
                "url": f"{base_url.rstrip('/')}/correction/{token}",
            })
        if links:
            meta["links"] = links
    except Exception as exc:
        logger.warning(
            "Could not attach GSX identity correction link for %s: %s",
            title_id, type(exc).__name__,
        )
    return response


def _attach_identity_correction_links(
    response: dict, media_type: str, imdb_id: str, base_url: str
) -> dict:
    """Attach one-use correction links for provider sources behind a catalog title."""
    meta = response.get("meta") if isinstance(response, dict) else None
    if not isinstance(meta, dict) or not base_url or media_type not in {"movie", "series"}:
        return response
    try:
        entries = get_provider_entries_for_title(media_type, imdb_id)
        links = list(meta.get("links") or [])
        # A title may be served through the legacy IMDb route while its
        # provider URLs live in the canonical GSX identity store.
        canonical = get_gsx_title_by_external_id(media_type, "imdb", imdb_id)
        if canonical:
            existing_urls = {
                str(link.get("url") or "") for link in links
                if isinstance(link, dict)
            }
            for entry in get_gsx_provider_links(canonical["title_id"]):
                if entry.get("provider_url") in existing_urls:
                    continue
                token = create_gsx_identity_correction_token(
                    canonical["title_id"], entry["provider"], entry["provider_url"]
                )
                provider_label = str(entry["provider"]).replace("_", " ").title()
                links.append({
                    "name": f"Zuordnung korrigieren ({provider_label})",
                    "category": f"gsx-correction-{entry['provider']}",
                    "url": f"{base_url.rstrip('/')}/correction/{token}",
                })
        for entry in entries:
            if entry.get("availability_status") != "available":
                continue
            token = create_identity_correction_token(
                media_type, imdb_id, entry["provider"], entry["provider_url"]
            )
            provider_label = str(entry["provider"]).replace("_", " ").title()
            links.append({
                "name": f"Zuordnung korrigieren ({provider_label})",
                "category": f"gsx-correction-{entry['provider']}",
                "url": f"{base_url.rstrip('/')}/correction/{token}",
            })
        if links:
            meta["links"] = links
    except Exception as exc:
        logger.warning(
            "Could not attach identity correction link for %s %s: %s",
            media_type, imdb_id, type(exc).__name__,
        )
    return response


@app.get("/correction/{token}", response_class=HTMLResponse)
def correction_form(token: str):
    """Show the one-use correction form opened from a Stremio Meta Link."""
    record = get_gsx_identity_correction_request(token)
    if record is None:
        record = get_identity_correction_request(token)
    if not record or record.get("used_at"):
        return HTMLResponse(
            "<h1>Korrektur-Link ungültig</h1><p>Bitte öffne den Titel in Stremio erneut.</p>",
            status_code=404,
        )
    provider_title = html.escape(str(record.get("provider_title") or ""))
    current_title = html.escape(str(record.get("current_title") or ""))
    provider = html.escape(str(record.get("provider") or ""))
    current_id = html.escape(str(record.get("source_imdb_id") or ""))
    token_value = html.escape(token, quote=True)
    page = f"""<!doctype html>
<html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zuordnung korrigieren – German Scraper</title>
<style>
body{{font:16px system-ui,sans-serif;max-width:620px;margin:48px auto;padding:0 20px;color:#222}}
label{{display:block;margin:18px 0 6px;font-weight:600}}input{{box-sizing:border-box;width:100%;padding:12px;border:1px solid #aaa;border-radius:8px;font:inherit}}
button{{margin-top:20px;padding:12px 18px;border:0;border-radius:8px;background:#2458a6;color:white;font:inherit;cursor:pointer}}
small{{color:#555}}.current{{background:#f3f4f6;padding:14px;border-radius:8px}}
</style>
<h1>Falsche Zuordnung melden</h1>
<p>Diese Korrektur ändert die Zuordnung in German Scraper X, nicht den öffentlichen IMDb-Datensatz.</p>
<div class="current"><b>Quelle:</b> {provider}<br><b>Provider-Titel:</b> {provider_title}<br><b>Aktuelle Zuordnung:</b> {current_title} ({current_id})</div>
<form method="post" action="/correction/{token_value}">
<label for="imdb_id">Richtige IMDb-ID</label>
<input id="imdb_id" name="imdb_id" required pattern="tt[0-9]{{7,10}}" placeholder="tt1234567" autocomplete="off">
<small>Die IMDb-ID findest du in der URL des richtigen Titels auf IMDb.</small>
<label for="title">Titel (optional)</label>
<input id="title" name="title" maxlength="250" placeholder="Korrekte Titelbezeichnung">
<button type="submit">Zuordnung speichern</button>
</form></html>"""
    return HTMLResponse(page)


@app.post("/correction/{token}", response_class=HTMLResponse)
async def submit_identity_correction(token: str, request: Request):
    """Validate and persist a user-confirmed IMDb mapping correction."""
    payload = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    imdb_id = (payload.get("imdb_id") or [""])[-1].strip()
    title = (payload.get("title") or [""])[-1].strip()
    try:
        if get_gsx_identity_correction_request(token) is not None:
            result = apply_gsx_identity_correction(token, imdb_id, title)
        else:
            result = apply_identity_correction(token, imdb_id, title)
    except ValueError as exc:
        message = html.escape(str(exc))
        return HTMLResponse(
            f"<h1>Korrektur nicht gespeichert</h1><p>{message}</p><p><a href='/correction/{html.escape(token, quote=True)}'>Zurück zum Formular</a></p>",
            status_code=400,
        )
    title_text = html.escape(result["target_title"])
    imdb_text = html.escape(result["target_imdb_id"])
    provider_text = html.escape(result["provider"])
    return HTMLResponse(
        f"<h1>Zuordnung gespeichert</h1><p>{provider_text} ist jetzt {title_text} ({imdb_text}) zugeordnet.</p><p>Die Korrektur wird bei künftigen Resolver-Läufen beibehalten.</p>"
    )


@app.get("/meta/{type}/{id}.json")
def get_meta(type: str, id: str):
    """Return metadata for legacy IMDb IDs and canonical GSX IDs."""
    base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if id.startswith("gsx:"):
        title_id = ":".join(id.split(":")[:3])
        canonical = get_canonical_title(title_id)
        if not canonical or canonical.get("media_type") != type:
            return {"meta": None}
        if type == "series":
            try:
                response = get_gsx_series_meta(title_id)
                return _attach_gsx_identity_correction_links(response, title_id, base_url)
            except Exception as exc:
                logger.error(
                    "GSX series metadata request failed for %s: %s",
                    title_id, exc.__class__.__name__,
                )
                return {"meta": None}
        metadata = canonical.get("metadata") or {}
        meta = {
            "id": title_id,
            "type": type,
            "name": canonical.get("title") or title_id,
            "posterShape": "poster",
        }
        for key, source in (
            ("poster", "poster_url"), ("background", "backdrop_url"),
            ("description", "description"),
        ):
            if metadata.get(source):
                meta[key] = metadata[source]
        if canonical.get("year"):
            meta["releaseInfo"] = str(canonical["year"])
        response = {"meta": meta}
        return _attach_gsx_identity_correction_links(response, title_id, base_url)

    imdb_id = id.split(":", 1)[0]
    if type == "series":
        try:
            # When a canonical GSX identity exists, its provider-link table may
            # contain several same-provider franchise pages. Prefer that merged
            # episode list over the legacy one-URL-per-provider structure.
            canonical = get_gsx_title_by_external_id("series", "imdb", imdb_id)
            if canonical and get_gsx_provider_links(canonical["title_id"]):
                response = get_gsx_series_meta(canonical["title_id"])
                return _attach_gsx_identity_correction_links(
                    response, canonical["title_id"], base_url
                )
            response = get_series_meta(imdb_id)
            response = _ensure_mdblist_metadata_on_demand(response, "series", imdb_id)
            response = _merge_cached_mdblist_metadata(response, "series", imdb_id)
            return _attach_identity_correction_links(response, "series", imdb_id, base_url)
        except Exception as exc:
            logger.error(
                "Series metadata request failed for %s: %s: %s",
                imdb_id, exc.__class__.__name__, str(exc),
            )
            fallback = get_metadata("series", imdb_id)
            if isinstance(fallback, dict):
                # Preserve Cinemeta's canonical episodes. A provider catalog or
                # structure-cache failure must not hide the series episode list.
                response = {"meta": dict(fallback)}
                response = _ensure_mdblist_metadata_on_demand(response, "series", imdb_id)
                response = _merge_cached_mdblist_metadata(response, "series", imdb_id)
                return _attach_identity_correction_links(response, "series", imdb_id, base_url)
            return {"meta": None}

    if type == "movie":
        meta = get_metadata("movie", imdb_id)
        response = {"meta": meta} if isinstance(meta, dict) else {"meta": None}
        response = _ensure_mdblist_metadata_on_demand(response, "movie", imdb_id)
        response = _merge_cached_mdblist_metadata(response, "movie", imdb_id)
        return _attach_identity_correction_links(response, "movie", imdb_id, base_url)

    return {"meta": None}


@app.get("/stream/{type}/{id}.json")
def get_stream(type: str, id: str):
    logger.info(f"Stream request: Type={type}, ID={id}")
    streams = []
    try:
        if type == "movie":
            if id.startswith("gsx:movie:"):
                streams = get_gsx_movie_streams(id)
            else:
                streams = get_movie_streams(id)
        elif type == "series":
            parts = id.split(":")
            if parts[0] == "gsx" and len(parts) == 5:
                title_id = ":".join(parts[:3])
                season = int(parts[3])
                episode = int(parts[4])
                streams = get_gsx_series_streams_for_episode(title_id, season, episode)
            elif len(parts) >= 3:
                imdb_id = parts[0]
                season = int(parts[1])
                episode = int(parts[2])
                streams = get_series_streams_for_episode(imdb_id, season, episode)
    except Exception as e:
        logger.error(f"Error handling stream request for {id}: {e}")

    unique_streams = []
    seen_stream_keys = set()
    for s in streams:
        stream_url = s.get("url")
        if not stream_url:
            continue

        # The same media URL may intentionally be offered with and without
        # proxyHeaders (for example, VOE and VOE Direct). Keep both variants,
        # while still removing duplicates that use the same request headers.
        behavior_hints = s.get("behaviorHints") or {}
        proxy_request = (behavior_hints.get("proxyHeaders") or {}).get("request") or {}
        request_headers_key = tuple(sorted(
            (str(key).lower(), str(value)) for key, value in proxy_request.items()
        ))
        dedup_key = (stream_url, request_headers_key)
        if dedup_key in seen_stream_keys:
            continue

        # Signed media URLs contain temporary access tokens; never write them to logs.
        stream_host = urlparse(stream_url).netloc or "unknown-host"
        logger.info(
            "Adding stream for %s: %s (host=%s)",
            id,
            s.get("name"),
            stream_host,
        )
        unique_streams.append(s)
        seen_stream_keys.add(dedup_key)

    if unique_streams:
        # Export only after at least one source has yielded a usable stream.
        media_id = id.split(":", 1)[0] if type == "series" else id
        if not media_id.startswith("gsx"):
            queue_verified_title(type, media_id)

    # Keep correction actions after all playable streams. They use externalUrl,
    # so they must not pass through the direct-media URL deduplication above.
    unique_streams.extend(_episode_identity_correction_streams(type, id))
    return {"streams": unique_streams}



def _episode_identity_correction_streams(media_type: str, video_id: str) -> list:
    """Build browser-opening correction entries only for a series' first episode."""
    if media_type != "series":
        return []
    base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base_url or not _local_catalog_enabled():
        return []

    parts = str(video_id).split(":")
    title_id = None
    entries = []
    try:
        if len(parts) == 5 and parts[0] == "gsx":
            title_id = ":".join(parts[:3])
            season, episode = int(parts[3]), int(parts[4])
            if season != 1 or episode != 1:
                return []
            entries = get_gsx_provider_links(title_id)
            token_factory = create_gsx_identity_correction_token
            token_args = lambda entry: (
                title_id, entry["provider"], entry["provider_url"]
            )
        elif len(parts) >= 3:
            imdb_id = parts[0]
            season, episode = int(parts[1]), int(parts[2])
            if season != 1 or episode != 1:
                return []
            seen_urls = set()
            entries = []
            for entry in get_provider_entries_for_title("series", imdb_id):
                if entry.get("availability_status") != "available":
                    continue
                if entry.get("provider_url") and entry["provider_url"] not in seen_urls:
                    entries.append(entry)
                    seen_urls.add(entry["provider_url"])

            canonical = get_gsx_title_by_external_id("series", "imdb", imdb_id)
            if canonical:
                for entry in get_gsx_provider_links(canonical["title_id"]):
                    if entry.get("provider_url") and entry["provider_url"] not in seen_urls:
                        entries.append(entry)
                        seen_urls.add(entry["provider_url"])

            def token_factory(entry):
                if canonical and entry in get_gsx_provider_links(canonical["title_id"]):
                    return create_gsx_identity_correction_token(
                        canonical["title_id"], entry["provider"], entry["provider_url"]
                    )
                return create_identity_correction_token(
                    "series", imdb_id, entry["provider"], entry["provider_url"]
                )

            token_args = lambda entry: ()
        else:
            return []

        correction_streams = []
        for entry in entries:
            if not entry.get("provider_url"):
                continue
            token = (
                token_factory(*token_args(entry))
                if token_args(entry)
                else token_factory(entry)
            )
            provider_label = str(entry["provider"]).replace("_", " ").title()
            correction_streams.append({
                "name": "Zuordnung korrigieren",
                "title": f"Falscher Titel? Richtige Zuordnung für {provider_label} melden",
                "externalUrl": f"{base_url}/correction/{token}",
            })
        return correction_streams
    except Exception as exc:
        logger.warning(
            "Could not create episode identity correction entry for %s: %s",
            video_id, type(exc).__name__,
        )
        return []

def _require_tokenized_addon(request: Request) -> None:
    token_configured = bool(os.getenv("PLAYER_EVENT_PATH_TOKEN", "").strip())
    if not token_configured or not getattr(request.state, "tokenized_addon", False):
        raise HTTPException(status_code=404, detail="Not found")


def _dispatch_tracking_event(event):
    """Send events only to trackers with a currently valid connection."""
    simkl_status = get_simkl_status()
    if simkl_status.get("connected"):
        try:
            simkl_result = scrobble_event(event)
        except SimklError:
            simkl_result = {"status": "error", "reason": "simkl_error"}
        except Exception as exc:
            logger.warning("Unexpected Simkl tracking error: %s", exc.__class__.__name__)
            simkl_result = {"status": "error", "reason": "unexpected_error"}
    else:
        simkl_result = {
            "status": simkl_status.get("status") or "not_connected",
            "reason": simkl_status.get("reason"),
        }

    # MDBList performs a cached connection check (60 seconds), so this does not
    # generate an API validation request for every player event.
    mdblist_status = get_mdblist_status()
    if mdblist_status.get("connected"):
        try:
            mdblist_result = mdblist_scrobble_event(event)
        except Exception as exc:
            logger.warning("Unexpected MDBList tracking error: %s", exc.__class__.__name__)
            mdblist_result = {"status": "error", "reason": "unexpected_error"}
    else:
        mdblist_result = {
            "status": mdblist_status.get("status") or "not_connected",
            "reason": mdblist_status.get("reason"),
        }

    providers = {"simkl": simkl_result, "mdblist": mdblist_result}
    statuses = [str(result.get("status") or "unknown") for result in providers.values()]
    successful = [
        name for name, result in providers.items()
        if result.get("status") in {"sent", "duplicate_watch"}
    ]
    if any(providers[name].get("status") == "sent" for name in successful):
        overall_status = "sent"
    elif successful:
        overall_status = "duplicate_watch"
    elif "rate_limited" in statuses:
        overall_status = "rate_limited"
    elif "error" in statuses:
        overall_status = "error"
    elif "ignored" in statuses:
        overall_status = "ignored"
    else:
        overall_status = "not_connected"

    primary_name = successful[0] if successful else "simkl"
    primary = dict(providers[primary_name])
    primary["status"] = overall_status
    primary["providers"] = providers
    return primary


@app.get("/player/{type}/{video_id}/{extra}.json")
def get_player_event(request: Request, type: str, video_id: str, extra: str):
    """Adapt Stremio player events to the shared playback contract."""
    _require_tokenized_addon(request)
    action = ""
    try:
        values = parse_qs(extra, keep_blank_values=True)
        action = values.get("action", [""])[-1].strip().lower()
        try:
            current_time_ms = max(0, int(values.get("currentTime", ["0"])[-1] or 0))
        except (TypeError, ValueError):
            current_time_ms = 0
        try:
            duration_ms = max(0, int(values.get("duration", ["0"])[-1] or 0))
        except (TypeError, ValueError):
            duration_ms = 0

        event = stremio_player_event(
            type, video_id, action, current_time_ms, duration_ms
        )
        logger.info(
            "PLAYBACK-TRACKING-DIAGNOSTIC received: media=%s action=%s "
            "current_time_ms=%s duration_ms=%s progress=%s",
            event.media_key,
            event.action,
            current_time_ms,
            duration_ms,
            event.progress,
        )

        result = _dispatch_tracking_event(event)
        result_status = (
            str(result.get("status") or "unknown")
            if isinstance(result, dict)
            else "invalid_response"
        )
        result_action = (
            result.get("action") if isinstance(result, dict) else None
        )
        result_reason = (
            result.get("reason") if isinstance(result, dict) else None
        )
        http_status = (
            result.get("http_status") if isinstance(result, dict) else None
        )
        provider_results = result.get("providers", {}) if isinstance(result, dict) else {}
        simkl_status = provider_results.get("simkl", {}).get("status")
        mdblist_status = provider_results.get("mdblist", {}).get("status")
        mdblist_http_status = provider_results.get("mdblist", {}).get("http_status")
        log_message = (
            "PLAYBACK-TRACKING-DIAGNOSTIC result: media=%s action=%s "
            "status=%s simkl=%s mdblist=%s mdblist_http=%s "
            "tracker_action=%s reason=%s http_status=%s progress=%s"
        )
        log_args = (
            event.media_key,
            event.action,
            result_status,
            simkl_status,
            mdblist_status,
            mdblist_http_status,
            result_action,
            result_reason,
            http_status,
            event.progress,
        )
        if result_status in {"sent", "duplicate_watch"}:
            logger.info(log_message, *log_args)
        elif result_status == "ignored":
            logger.info(log_message, *log_args)
        else:
            logger.warning(log_message, *log_args)
        return result
    except PlaybackEventError as exc:
        logger.warning(
            "PLAYBACK-TRACKING-DIAGNOSTIC ignored before tracking: "
            "media_type=%s action=%s reason=%s",
            type,
            action or "unknown",
            exc.reason,
        )
        return {"status": "ignored", "reason": exc.reason}
    except SimklError as exc:
        logger.warning(
            "PLAYBACK-TRACKING-DIAGNOSTIC Simkl exception: "
            "media_type=%s action=%s error_type=%s",
            type,
            action or "unknown",
            exc.__class__.__name__,
        )
        return {"status": "error"}
    except Exception as exc:
        logger.error(
            "PLAYBACK-TRACKING-DIAGNOSTIC unexpected error: "
            "media_type=%s action=%s error_type=%s",
            type,
            action or "unknown",
            exc.__class__.__name__,
        )
        return {"status": "error"}


@app.post("/playback/event")
async def ingest_playback_event(request: Request):
    """Receive source-neutral events from clients such as a future GMCA adapter."""
    _require_tokenized_addon(request)
    try:
        payload = await request.json()
        event = playback_event_from_payload(payload)
    except PlaybackEventError as exc:
        return {"status": "ignored", "reason": exc.reason}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON playback event")
    try:
        return _dispatch_tracking_event(event)
    except SimklError as exc:
        logger.warning("Playback event could not be processed: %s", str(exc))
        return {"status": "error"}
    except Exception as exc:
        logger.error(
            "Unexpected normalized playback event error: %s",
            exc.__class__.__name__,
        )
        return {"status": "error"}


@app.get("/simkl/connect")
def simkl_connect_page(request: Request):
    """Small PIN-flow page; the private addon path protects setup actions."""
    _require_tokenized_addon(request)
    return HTMLResponse(
        """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Simkl verbinden – German Scraper X</title>
<style>
body{font:16px system-ui,sans-serif;max-width:620px;margin:3rem auto;padding:0 1rem;line-height:1.5}
button{font:inherit;padding:.7rem 1rem;cursor:pointer}code{font-size:1.3rem;font-weight:700}
#status{margin-top:1.2rem;padding:1rem;background:#f2f2f2;border-radius:8px}
</style>
</head>
<body>
<h1>Simkl verbinden</h1>
<p>Verbinde dein Simkl-Konto einmalig. German Scraper X speichert die Tokens verschlüsselt auf dem Server.</p>
<button id="start">Mit Simkl verbinden</button>
<div id="status" role="status">Noch nicht verbunden.</div>
<script>
const statusBox=document.getElementById("status");
const button=document.getElementById("start");
let pollTimer=null;
function show(text){statusBox.textContent=text;}
async function poll(){
  try{
    const response=await fetch("auth/status",{cache:"no-store"});
    const data=await response.json();
    if(data.status==="connected"){
      show("Simkl ist verbunden. Scrobbling ist aktiviert.");
      button.disabled=false;
      return;
    }
    if(data.status==="connected_readonly"){
      show("Simkl wurde verbunden, aber ohne Schreibberechtigung. Bitte die App mit media:read und media:write autorisieren.");
      button.disabled=false;
      return;
    }
    if(data.status==="pending"){
      show("Warte auf Freigabe bei Simkl …");
      pollTimer=setTimeout(poll,Math.max(5,data.retry_after||5)*1000);
      return;
    }
    if(data.status==="expired"){
      show("Der Code ist abgelaufen. Bitte starte die Verbindung erneut.");
      button.disabled=false;
      return;
    }
    show("Verbindungsstatus: "+(data.message||data.status||"unbekannt"));
    button.disabled=false;
  }catch(error){
    show("Verbindungsprüfung fehlgeschlagen. Bitte erneut versuchen.");
    button.disabled=false;
  }
}
button.addEventListener("click",async()=>{
  if(pollTimer) clearTimeout(pollTimer);
  button.disabled=true;
  show("Fordere einen Simkl-Code an …");
  try{
    const response=await fetch("auth/start",{method:"POST",cache:"no-store"});
    const data=await response.json();
    if(!response.ok) throw new Error(data.detail||"Simkl konnte nicht gestartet werden");
    if(data.status==="connected"){show("Simkl ist bereits verbunden.");button.disabled=false;return;}
    if(data.status==="connected_readonly"){show("Simkl ist verbunden, aber ohne Schreibberechtigung. Bitte die App mit media:read und media:write autorisieren.");button.disabled=false;return;}
    const link=document.createElement("a");
    link.href=data.verification_uri_complete;
    link.target="_blank";
    link.rel="noopener noreferrer";
    link.textContent="Simkl-Freigabe öffnen";
    statusBox.replaceChildren();
    statusBox.append("Öffne ",link," und bestätige die Verbindung. Code: ");
    const code=document.createElement("code");
    code.textContent=data.user_code;
    statusBox.append(code);
    pollTimer=setTimeout(poll,Math.max(5,data.interval||5)*1000);
  }catch(error){
    show(error.message||"Simkl-Verbindung konnte nicht gestartet werden.");
    button.disabled=false;
  }
});
</script>
</body>
</html>"""
    )


@app.post("/simkl/auth/start")
def simkl_auth_start(request: Request):
    _require_tokenized_addon(request)
    try:
        status = get_simkl_status()
        if status.get("connected"):
            if "media:write" not in str(status.get("scope") or ""):
                return {"status": "connected_readonly"}
            return {"status": "connected"}
        return start_device_authorization()
    except SimklError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/simkl/auth/status")
def simkl_auth_status(request: Request):
    _require_tokenized_addon(request)
    try:
        status = get_simkl_status()
        if status.get("connected"):
            if "media:write" not in str(status.get("scope") or ""):
                return {"status": "connected_readonly"}
            return {"status": "connected"}
        return poll_device_authorization()
    except SimklError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/simkl/status")
def simkl_status(request: Request):
    _require_tokenized_addon(request)
    return get_simkl_status()


@app.get("/mdblist/status")
def mdblist_status(request: Request):
    """Check the MDBList API key and show current quota headers."""
    _require_tokenized_addon(request)
    return get_mdblist_status()


@app.get("/mdblist/playback")
def mdblist_playback(request: Request):
    """Return paused MDBList sessions for cross-device Continue Watching."""
    _require_tokenized_addon(request)
    return get_mdblist_playback()


@app.get("/")
async def root():
    return RedirectResponse(url="/manifest.json")

if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
