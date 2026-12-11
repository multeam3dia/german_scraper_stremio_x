"""Persistent catalog index for provider discovery and availability tracking.

SQLite is the source of truth for what our providers have actually exposed.
MDBList is only a downstream catalog/metadata integration.
"""
from __future__ import annotations

import json
import os
import sqlite3
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

IMDB_ID_RE = __import__("re").compile(r"^tt\d{7,10}$")
GSX_ID_RE = __import__("re").compile(r"^gsx:(movie|series):[0-9a-f]{32}$")
MEDIA_TYPES = {"movie", "series"}

# Only these providers are allowed to establish public catalog availability.
# Movie catalog sources will be added when Filmo is integrated.
CATALOG_PROVIDERS_BY_MEDIA_TYPE = {
    "movie": frozenset(),
    "series": frozenset({"aniworld", "serienstream"}),
}


def get_catalog_providers(media_type: str) -> tuple[str, ...]:
    """Return the explicitly enabled catalog providers for one media type."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    return tuple(sorted(CATALOG_PROVIDERS_BY_MEDIA_TYPE.get(media_type, ())))


def get_catalog_media_types() -> tuple[str, ...]:
    """Return media types that currently have at least one catalog source."""
    return tuple(
        media_type
        for media_type, providers in CATALOG_PROVIDERS_BY_MEDIA_TYPE.items()
        if providers
    )


def _catalog_provider_condition(
    media_type: Optional[str], provider_alias: str = "pe"
) -> tuple[str, list[Any]]:
    """Build a parameterized SQL predicate for configured catalog providers."""
    if media_type is not None:
        providers = get_catalog_providers(media_type)
        if not providers:
            return "0", []
        placeholders = ",".join("?" for _ in providers)
        return f"{provider_alias}.provider IN ({placeholders})", list(providers)

    clauses: list[str] = []
    params: list[Any] = []
    for allowed_type, providers in CATALOG_PROVIDERS_BY_MEDIA_TYPE.items():
        if not providers:
            continue
        ordered_providers = sorted(providers)
        placeholders = ",".join("?" for _ in ordered_providers)
        clauses.append(
            f"({provider_alias}.media_type = ? "
            f"AND {provider_alias}.provider IN ({placeholders}))"
        )
        params.extend([allowed_type, *ordered_providers])
    return (f"({' OR '.join(clauses)})", params) if clauses else ("0", [])


def _utc_now() -> str:
    # Microsecond precision lets a completed scan distinguish entries seen
    # during that scan from records left over from an earlier run.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _db_path() -> Path:
    return Path(os.getenv("CATALOG_DB_PATH", "/app/data/catalog.sqlite3"))


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    """Create or migrate the small, versioned catalog schema."""
    with _connect() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS titles (
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                title TEXT NOT NULL,
                year INTEGER,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                last_verified_at TEXT,
                catalog_active INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (media_type, imdb_id)
            );

            CREATE TABLE IF NOT EXISTS provider_entries (
                media_type TEXT NOT NULL,
                imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                provider_title TEXT,
                provider_url TEXT,
                availability_status TEXT NOT NULL DEFAULT 'available'
                    CHECK(availability_status IN ('available', 'missing', 'unknown')),
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                last_checked_at TEXT,
                consecutive_misses INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                PRIMARY KEY (media_type, imdb_id, provider),
                FOREIGN KEY (media_type, imdb_id)
                    REFERENCES titles(media_type, imdb_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_provider_entries_status
                ON provider_entries(provider, availability_status, last_checked_at);

            CREATE TABLE IF NOT EXISTS unresolved_provider_titles (
                provider TEXT NOT NULL,
                provider_url TEXT NOT NULL,
                provider_title TEXT NOT NULL,
                normalized_title TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                year INTEGER,
                poster_url TEXT,
                description TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT,
                last_error TEXT,
                resolver_attempts INTEGER NOT NULL DEFAULT 0,
                resolver_last_attempt_at TEXT,
                resolver_last_error TEXT,
                resolved_imdb_id TEXT,
                resolved_title_id TEXT,
                resolved_at TEXT,
                PRIMARY KEY (provider, provider_url)
            );

            CREATE INDEX IF NOT EXISTS idx_unresolved_titles_pending
                ON unresolved_provider_titles(resolved_imdb_id, provider, last_seen_at);

            CREATE TABLE IF NOT EXISTS genres (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS title_genres (
                media_type TEXT NOT NULL,
                imdb_id TEXT NOT NULL,
                genre_id INTEGER NOT NULL,
                PRIMARY KEY (media_type, imdb_id, genre_id),
                FOREIGN KEY (media_type, imdb_id)
                    REFERENCES titles(media_type, imdb_id) ON DELETE CASCADE,
                FOREIGN KEY (genre_id)
                    REFERENCES genres(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_title_genres_genre
                ON title_genres(genre_id, media_type, imdb_id);

            CREATE TABLE IF NOT EXISTS provider_seasons (
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                season_number INTEGER NOT NULL,
                provider_url TEXT NOT NULL,
                is_movie_collection INTEGER NOT NULL DEFAULT 0,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (media_type, imdb_id, provider, season_number),
                FOREIGN KEY (media_type, imdb_id, provider)
                    REFERENCES provider_entries(media_type, imdb_id, provider) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS provider_episodes (
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                season_number INTEGER NOT NULL,
                episode_number INTEGER NOT NULL,
                provider_url TEXT NOT NULL,
                title TEXT,
                title_original TEXT,
                is_movie INTEGER NOT NULL DEFAULT 0,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (media_type, imdb_id, provider, season_number, episode_number),
                FOREIGN KEY (media_type, imdb_id, provider, season_number)
                    REFERENCES provider_seasons(media_type, imdb_id, provider, season_number)
                    ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS provider_structure_cache (
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (media_type, imdb_id, provider),
                FOREIGN KEY (media_type, imdb_id, provider)
                    REFERENCES provider_entries(media_type, imdb_id, provider) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS episode_sources (
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                season_number INTEGER NOT NULL,
                episode_number INTEGER NOT NULL,
                audio_language TEXT NOT NULL,
                subtitle_language TEXT NOT NULL DEFAULT '',
                hoster TEXT NOT NULL DEFAULT '',
                source_url TEXT,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (
                    media_type, imdb_id, provider, season_number, episode_number,
                    audio_language, subtitle_language, hoster
                ),
                FOREIGN KEY (media_type, imdb_id, provider, season_number, episode_number)
                    REFERENCES provider_episodes(
                        media_type, imdb_id, provider, season_number, episode_number
                    ) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_provider_episodes_lookup
                ON provider_episodes(media_type, imdb_id, provider, season_number);

            CREATE TABLE IF NOT EXISTS crawl_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL DEFAULT 'running'
                    CHECK(status IN ('running', 'completed', 'partial', 'failed')),
                pages_scanned INTEGER NOT NULL DEFAULT 0,
                titles_found INTEGER NOT NULL DEFAULT 0,
                error TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_crawl_runs_provider_started
                ON crawl_runs(provider, started_at DESC);

            CREATE TABLE IF NOT EXISTS tmdb_response_cache (
                cache_key TEXT PRIMARY KEY,
                response_json TEXT NOT NULL,
                cached_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tmdb_response_cache_cached_at
                ON tmdb_response_cache(cached_at);

            CREATE TABLE IF NOT EXISTS tmdb_cache_usage (
                cache_key TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0,
                avoided_http_requests INTEGER NOT NULL DEFAULT 0,
                first_used_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tmdb_cache_usage_requests
                ON tmdb_cache_usage(request_count DESC);

            CREATE TABLE IF NOT EXISTS sync_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                imdb_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('add', 'remove')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'processing', 'done', 'retry')),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(media_type, imdb_id, action, status)
            );

            CREATE INDEX IF NOT EXISTS idx_sync_outbox_pending
                ON sync_outbox(status, next_attempt_at, id);
            
            CREATE TABLE IF NOT EXISTS identity_correction_tokens (
                token TEXT PRIMARY KEY,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                source_imdb_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                provider_url TEXT NOT NULL,
                created_at TEXT NOT NULL,
                used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS identity_corrections (
                provider TEXT NOT NULL,
                provider_url TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'series')),
                source_imdb_id TEXT NOT NULL,
                target_imdb_id TEXT NOT NULL,
                target_title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (provider, provider_url)
            );
"""
        )
        unresolved_columns = {
            row["name"] for row in db.execute(
                "PRAGMA table_info(unresolved_provider_titles)"
            ).fetchall()
        }
        if "resolved_title_id" not in unresolved_columns:
            db.execute(
                "ALTER TABLE unresolved_provider_titles ADD COLUMN resolved_title_id TEXT"
            )
        for column, declaration in (
            ("resolver_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("resolver_last_attempt_at", "TEXT"),
            ("resolver_last_error", "TEXT"),
        ):
            if column not in unresolved_columns:
                db.execute(f"ALTER TABLE unresolved_provider_titles ADD COLUMN {column} {declaration}")
        row = db.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        if row is None:
            db.execute("INSERT INTO schema_version(version) VALUES (9)")
        elif row["version"] < 9:
            db.execute("UPDATE schema_version SET version = 9")
        elif row["version"] > 9:
            raise RuntimeError("Catalog database schema is newer than this application")


def record_discovery(
    media_type: str,
    imdb_id: str,
    provider: str,
    title: str,
    *,
    provider_title: Optional[str] = None,
    provider_url: Optional[str] = None,
    year: Optional[int] = None,
    metadata: Optional[dict[str, Any]] = None,
    genres: Optional[list[str]] = None,
) -> None:
    """Record a positively discovered title/provider pair.

    Call this only after a provider detail page has been resolved and the IMDb
    identity is sufficiently certain. Only configured catalog providers activate a
    public catalog entry and queue an MDBList add; other providers remain available
    for provider-specific playback/availability tracking.
    """
    if media_type not in MEDIA_TYPES:
        raise ValueError("media_type must be 'movie' or 'series'")
    imdb_id = str(imdb_id or "").strip()
    if not IMDB_ID_RE.fullmatch(imdb_id):
        raise ValueError("A valid IMDb ID is required")
    provider = str(provider or "").strip().lower()
    title = str(title or "").strip()
    if not provider or not title:
        raise ValueError("provider and title are required")
    is_catalog_source = provider in get_catalog_providers(media_type)

    now = _utc_now()
    with _connect() as db:
        merged_metadata = {}
        if is_catalog_source:
            existing = db.execute(
                "SELECT metadata_json FROM titles WHERE media_type=? AND imdb_id=?",
                (media_type, imdb_id),
            ).fetchone()
            if existing:
                try:
                    stored = json.loads(existing["metadata_json"] or "{}")
                    if isinstance(stored, dict):
                        merged_metadata.update(stored)
                except (TypeError, json.JSONDecodeError):
                    pass
            for key, value in (metadata or {}).items():
                if value is not None:
                    merged_metadata[key] = value
        # A user-confirmed correction is authoritative for this exact provider URL.
        # Ignore stale automatic identity metadata and keep the canonical override.
        if provider_url:
            correction = db.execute(
                """
                SELECT target_imdb_id, target_title FROM identity_corrections
                WHERE provider=? AND provider_url=?
                """,
                (provider, provider_url),
            ).fetchone()
            if correction:
                imdb_id = correction["target_imdb_id"]
                title = correction["target_title"]
                merged_metadata = {}
                metadata = None
                genres = None
                is_catalog_source = provider in get_catalog_providers(media_type)
        metadata_json = json.dumps(merged_metadata, ensure_ascii=False)
        db.execute(
            """
            INSERT INTO titles(
                media_type, imdb_id, title, year, metadata_json,
                first_seen_at, last_seen_at, last_verified_at, catalog_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(media_type, imdb_id) DO UPDATE SET
                title=CASE WHEN excluded.catalog_active=1
                    THEN excluded.title ELSE titles.title END,
                year=CASE WHEN excluded.catalog_active=1
                    THEN COALESCE(excluded.year, titles.year) ELSE titles.year END,
                metadata_json=CASE
                    WHEN excluded.catalog_active=1 AND excluded.metadata_json!='{}'
                    THEN excluded.metadata_json ELSE titles.metadata_json END,
                last_seen_at=excluded.last_seen_at,
                last_verified_at=CASE WHEN excluded.catalog_active=1
                    THEN excluded.last_verified_at ELSE titles.last_verified_at END,
                catalog_active=CASE WHEN excluded.catalog_active=1
                    THEN 1 ELSE titles.catalog_active END
            """,
            (
                media_type, imdb_id, title, year, metadata_json,
                now, now, now if is_catalog_source else None,
                int(is_catalog_source),
            ),
        )
        db.execute(
            """
            INSERT INTO provider_entries(
                media_type, imdb_id, provider, provider_title, provider_url,
                availability_status, first_seen_at, last_seen_at,
                last_checked_at, consecutive_misses, last_error
            ) VALUES (?, ?, ?, ?, ?, 'available', ?, ?, ?, 0, NULL)
            ON CONFLICT(media_type, imdb_id, provider) DO UPDATE SET
                provider_title=COALESCE(excluded.provider_title, provider_entries.provider_title),
                provider_url=COALESCE(provider_entries.provider_url, excluded.provider_url),
                availability_status='available',
                last_seen_at=excluded.last_seen_at,
                last_checked_at=excluded.last_checked_at,
                consecutive_misses=0,
                last_error=NULL
            """,
            (media_type, imdb_id, provider, provider_title or title,
             provider_url, now, now, now),
        )
        # Provider-specific metadata and genres from playback-only sources must
        # never overwrite the canonical public catalog metadata.
        if is_catalog_source:
            if genres is not None:
                db.execute(
                    "DELETE FROM title_genres WHERE media_type = ? AND imdb_id = ?",
                    (media_type, imdb_id),
                )
            for genre in genres or []:
                name = str(genre or "").strip()
                if not name:
                    continue
                slug = __import__("re").sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
                if not slug:
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO genres(slug, name) VALUES (?, ?)",
                    (slug, name),
                )
                genre_row = db.execute(
                    "SELECT id FROM genres WHERE slug = ?", (slug,)
                ).fetchone()
                db.execute(
                    """
                    INSERT OR IGNORE INTO title_genres(media_type, imdb_id, genre_id)
                    VALUES (?, ?, ?)
                    """,
                    (media_type, imdb_id, int(genre_row["id"])),
                )

        if is_catalog_source:
            db.execute(
                """
                INSERT OR IGNORE INTO sync_outbox(
                    media_type, imdb_id, action, status, created_at, updated_at
                ) VALUES (?, ?, 'add', 'pending', ?, ?)
                """,
                (media_type, imdb_id, now, now),
            )



def record_unresolved_title(
    provider: str,
    provider_url: str,
    title: str,
    media_type: str = "series",
    *,
    year: Optional[int] = None,
    poster_url: Optional[str] = None,
    description: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
) -> None:
    """Persist a provider title that could not yet be matched to an IMDb ID.

    This is deliberately separate from the public catalog: unresolved titles
    are retained for review/retry but are never exposed as verified entries.
    """
    if media_type not in MEDIA_TYPES:
        raise ValueError("media_type must be 'movie' or 'series'")
    provider = str(provider or "").strip().lower()
    provider_url = str(provider_url or "").strip()
    title = str(title or "").strip()
    if not provider or not provider_url or not title:
        raise ValueError("provider, provider_url and title are required")

    normalized = __import__("re").sub(
        r"[^\w]+", " ", title.casefold()
    ).strip()
    now = _utc_now()
    with _connect() as db:
        db.execute(
            """
            INSERT INTO unresolved_provider_titles(
                provider, provider_url, provider_title, normalized_title,
                media_type, year, poster_url, description, metadata_json,
                first_seen_at, last_seen_at, attempts, last_attempt_at, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(provider, provider_url) DO UPDATE SET
                provider_title=excluded.provider_title,
                normalized_title=excluded.normalized_title,
                media_type=excluded.media_type,
                year=COALESCE(excluded.year, unresolved_provider_titles.year),
                poster_url=COALESCE(excluded.poster_url, unresolved_provider_titles.poster_url),
                description=COALESCE(excluded.description, unresolved_provider_titles.description),
                metadata_json=CASE WHEN excluded.metadata_json='{}'
                    THEN unresolved_provider_titles.metadata_json
                    ELSE excluded.metadata_json END,
                last_seen_at=excluded.last_seen_at,
                attempts=unresolved_provider_titles.attempts + 1,
                last_attempt_at=excluded.last_attempt_at,
                last_error=excluded.last_error
            """,
            (provider, provider_url, title, normalized, media_type, year,
             poster_url, description, json.dumps(metadata or {}, ensure_ascii=False),
             now, now, now, (error or "")[:1000] or None),
        )
        correction = db.execute(
            """
            SELECT target_imdb_id, created_at
            FROM identity_corrections WHERE provider=? AND provider_url=?
            """,
            (provider, provider_url),
        ).fetchone()
        if correction:
            db.execute(
                """
                UPDATE unresolved_provider_titles
                SET resolved_imdb_id=?, resolved_title_id=NULL,
                    resolved_at=?, last_error=NULL, resolver_last_error=NULL
                WHERE provider=? AND provider_url=?
                """,
                (correction["target_imdb_id"], correction["created_at"], provider, provider_url),
            )



def record_unresolved_attempt(
    provider: str, provider_url: str, *, error: Optional[str] = None
) -> None:
    """Record one actual identity-resolver evaluation of a queued provider title."""
    with _connect() as db:
        db.execute(
            """
            UPDATE unresolved_provider_titles
            SET resolver_attempts=resolver_attempts + 1, resolver_last_attempt_at=?, resolver_last_error=?
            WHERE provider=? AND provider_url=?
              AND resolved_imdb_id IS NULL AND resolved_title_id IS NULL
            """,
            (_utc_now(), (error or "")[:1000] or None,
             provider.strip().lower(), provider_url.strip()),
        )

def get_unresolved_titles(
    provider: Optional[str] = None, limit: int = 500
) -> list[dict[str, Any]]:
    """Return unresolved provider records for matching/review tooling."""
    limit = max(1, min(int(limit), 5000))
    with _connect() as db:
        if provider:
            rows = db.execute(
                """
                SELECT * FROM unresolved_provider_titles
                WHERE resolved_imdb_id IS NULL AND resolved_title_id IS NULL AND provider = ?
                ORDER BY last_seen_at DESC LIMIT ?
                """,
                (provider.strip().lower(), limit),
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT * FROM unresolved_provider_titles
                WHERE resolved_imdb_id IS NULL AND resolved_title_id IS NULL
                ORDER BY last_seen_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [
        {**dict(row), "metadata": json.loads(row["metadata_json"] or "{}")}
        for row in rows
    ]


def mark_unresolved_title_resolved(
    provider: str, provider_url: str, imdb_id: str
) -> None:
    """Mark a queued record as resolved after a separate confidence check."""
    imdb_id = str(imdb_id or "").strip()
    if not IMDB_ID_RE.fullmatch(imdb_id):
        raise ValueError("A valid IMDb ID is required")
    with _connect() as db:
        db.execute(
            """
            UPDATE unresolved_provider_titles
            SET resolved_imdb_id=?, resolved_at=?, last_error=NULL
            WHERE provider=? AND provider_url=?
              AND resolved_imdb_id IS NULL AND resolved_title_id IS NULL
            """,
            (imdb_id, _utc_now(), provider.strip().lower(), provider_url.strip()),
        )


def mark_unresolved_title_identified(
    provider: str, provider_url: str, title_id: str
) -> None:
    """Mark a provider record resolved to a canonical GSX identity without IMDb."""
    title_id = str(title_id or "").strip()
    if not GSX_ID_RE.fullmatch(title_id):
        raise ValueError("A valid GSX title ID is required")
    with _connect() as db:
        db.execute(
            """
            UPDATE unresolved_provider_titles
            SET resolved_title_id=?, resolved_at=?, last_error=NULL
            WHERE provider=? AND provider_url=?
              AND resolved_imdb_id IS NULL AND resolved_title_id IS NULL
            """,
            (title_id, _utc_now(), provider.strip().lower(), provider_url.strip()),
        )


def get_resolved_imdb_id(provider: str, provider_url: str) -> Optional[str]:
    """Return a manually or automatically verified IMDb mapping for a provider URL."""
    with _connect() as db:
        row = db.execute(
            """
            SELECT resolved_imdb_id
            FROM unresolved_provider_titles
            WHERE provider = ? AND provider_url = ?
              AND resolved_imdb_id IS NOT NULL
            """,
            (provider.strip().lower(), provider_url.strip()),
        ).fetchone()
    return str(row["resolved_imdb_id"]) if row else None


def start_crawl_run(provider: str, media_type: str) -> int:
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    with _connect() as db:
        cursor = db.execute(
            "INSERT INTO crawl_runs(provider, media_type, started_at) VALUES (?, ?, ?)",
            (provider.strip().lower(), media_type, _utc_now()),
        )
        return int(cursor.lastrowid)


def finish_crawl_run(
    run_id: int,
    *,
    status: str,
    pages_scanned: int = 0,
    titles_found: int = 0,
    error: Optional[str] = None,
) -> None:
    if status not in {"completed", "partial", "failed"}:
        raise ValueError("Invalid crawl status")
    with _connect() as db:
        db.execute(
            """
            UPDATE crawl_runs
            SET finished_at=?, status=?, pages_scanned=?, titles_found=?, error=?
            WHERE id=?
            """,
            (_utc_now(), status, max(0, pages_scanned), max(0, titles_found),
             (error or "")[:1000] or None, run_id),
        )


def reconcile_provider_availability(
    provider: str,
    media_type: str,
    run_id: int,
    *,
    miss_threshold: int = 2,
) -> dict[str, Any]:
    """Age out provider entries only after a fully completed catalog scan.

    One missed complete scan is tolerated. After the configured number of
    consecutive complete scans, that provider is marked missing. A title is
    removed from the public catalog only when no provider remains available.
    Partial and failed runs are never used as evidence of disappearance.
    """
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    provider = str(provider or "").strip().lower()
    if not provider:
        raise ValueError("provider is required")
    if provider not in get_catalog_providers(media_type):
        raise ValueError(
            f"Provider {provider!r} is not configured as a catalog source for {media_type}"
        )
    try:
        threshold = max(2, int(miss_threshold))
    except (TypeError, ValueError):
        threshold = 2

    now = _utc_now()
    with _connect() as db:
        run = db.execute(
            "SELECT provider, media_type, started_at, status FROM crawl_runs WHERE id=?",
            (int(run_id),),
        ).fetchone()
        if run is None:
            raise ValueError("Unknown crawl run")
        if run["provider"] != provider or run["media_type"] != media_type:
            raise ValueError("Crawl run does not match provider and media type")
        if run["status"] != "completed":
            return {
                "skipped": True,
                "reason": "crawl_not_complete",
                "provider_entries_checked": 0,
                "provider_entries_marked_missing": 0,
                "titles_deactivated": 0,
            }

        missed = db.execute(
            """
            UPDATE provider_entries
            SET consecutive_misses = consecutive_misses + 1,
                last_checked_at = ?,
                availability_status = CASE
                    WHEN consecutive_misses + 1 >= ? THEN 'missing'
                    ELSE availability_status
                END
            WHERE provider = ?
              AND media_type = ?
              AND last_seen_at < ?
              AND availability_status != 'missing'
            """,
            (now, threshold, provider, media_type, run["started_at"]),
        )
        checked = int(missed.rowcount or 0)

        provider_condition, provider_params = _catalog_provider_condition(media_type)
        deactivated_rows = db.execute(
            f"""
            SELECT t.imdb_id
            FROM titles t
            WHERE t.media_type = ?
              AND t.catalog_active = 1
              AND NOT EXISTS (
                  SELECT 1 FROM provider_entries pe
                  WHERE pe.media_type = t.media_type
                    AND pe.imdb_id = t.imdb_id
                    AND pe.availability_status = 'available'
                    AND {provider_condition}
              )
            """,
            (media_type, *provider_params),
        ).fetchall()
        for title_row in deactivated_rows:
            imdb_id = str(title_row["imdb_id"])
            db.execute(
                "UPDATE titles SET catalog_active=0 WHERE media_type=? AND imdb_id=?",
                (media_type, imdb_id),
            )
            db.execute(
                """
                INSERT OR IGNORE INTO sync_outbox(
                    media_type, imdb_id, action, status, created_at, updated_at
                ) VALUES (?, ?, 'remove', 'pending', ?, ?)
                """,
                (media_type, imdb_id, now, now),
            )

        marked_missing = db.execute(
            """
            SELECT COUNT(*) FROM provider_entries
            WHERE provider=? AND media_type=?
              AND availability_status='missing'
              AND last_checked_at=?
            """,
            (provider, media_type, now),
        ).fetchone()[0]

    return {
        "skipped": False,
        "provider_entries_checked": checked,
        "provider_entries_marked_missing": int(marked_missing),
        "titles_deactivated": len(deactivated_rows),
    }


def get_catalog_stats() -> dict[str, int]:
    """Small operational summary of the currently eligible public catalog."""
    provider_condition, provider_params = _catalog_provider_condition(None)
    with _connect() as db:
        titles = db.execute(
            f"""
            SELECT COUNT(*) FROM titles t
            WHERE t.catalog_active=1
              AND EXISTS (
                  SELECT 1 FROM provider_entries pe
                  WHERE pe.media_type=t.media_type
                    AND pe.imdb_id=t.imdb_id
                    AND pe.availability_status='available'
                    AND {provider_condition}
              )
            """,
            provider_params,
        ).fetchone()[0]
        providers = db.execute(
            f"""
            SELECT COUNT(DISTINCT pe.provider) FROM provider_entries pe
            WHERE pe.availability_status='available'
              AND {provider_condition}
            """,
            provider_params,
        ).fetchone()[0]
        pending = db.execute(
            "SELECT COUNT(*) FROM sync_outbox WHERE status IN ('pending', 'retry')"
        ).fetchone()[0]
        unresolved = db.execute(
            "SELECT COUNT(*) FROM unresolved_provider_titles WHERE resolved_imdb_id IS NULL"
        ).fetchone()[0]
    return {
        "active_titles": int(titles),
        "active_providers": int(providers),
        "pending_mdb_sync": int(pending),
        "unresolved_titles": int(unresolved),
    }


def get_title_genres(media_type: str, imdb_id: str) -> list[str]:
    """Return canonical genre names assigned to a title."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    with _connect() as db:
        rows = db.execute(
            """
            SELECT g.name
            FROM genres g
            JOIN title_genres tg ON tg.genre_id = g.id
            WHERE tg.media_type = ? AND tg.imdb_id = ?
            ORDER BY g.name COLLATE NOCASE
            """,
            (media_type, imdb_id),
        ).fetchall()
    return [str(row["name"]) for row in rows]


def get_catalog_titles(
    media_type: str,
    *,
    skip: int = 0,
    limit: int = 100,
    search: str = "",
    genre: str = "",
) -> list[dict[str, Any]]:
    """Return one Stremio catalog page from verified, currently available titles."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    try:
        offset = max(0, int(skip))
    except (TypeError, ValueError):
        offset = 0
    try:
        page_size = max(1, min(100, int(limit)))
    except (TypeError, ValueError):
        page_size = 100

    provider_condition, provider_params = _catalog_provider_condition(media_type)
    if provider_condition == "0":
        return []

    clauses = [
        "t.media_type = ?",
        "t.catalog_active = 1",
        f"""EXISTS (
            SELECT 1 FROM provider_entries pe
            WHERE pe.media_type = t.media_type
              AND pe.imdb_id = t.imdb_id
              AND pe.availability_status = 'available'
              AND {provider_condition}
        )""",
    ]
    params: list[Any] = [media_type, *provider_params]
    query = str(search or "").strip()
    if query:
        # Include broad metadata matches, but rank them below title matches.
        # This keeps useful description/cast matches discoverable without letting
        # them outrank titles that actually contain the search term.
        clauses.append(
            "("
            "instr(lower(t.title), lower(?)) > 0 "
            "OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.tmdb.title'), '')), lower(?)) > 0 "
            "OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.tmdb.original_title'), '')), lower(?)) > 0 "
            "OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.display_title'), '')), lower(?)) > 0 "
            "OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.original_title'), '')), lower(?)) > 0 "
            "OR EXISTS ("
            "SELECT 1 FROM provider_entries search_pe "
            "WHERE search_pe.media_type=t.media_type AND search_pe.imdb_id=t.imdb_id "
            "AND instr(lower(COALESCE(search_pe.provider_title, '')), lower(?)) > 0"
            ") "
            "OR instr(lower(t.metadata_json), lower(?)) > 0"
            ")"
        )
        params.extend([query[:200]] * 7)
    selected_genre = str(genre or "").strip()
    if selected_genre:
        clauses.append(
            """EXISTS (
                SELECT 1
                FROM title_genres tg
                JOIN genres g ON g.id = tg.genre_id
                WHERE tg.media_type = t.media_type
                  AND tg.imdb_id = t.imdb_id
                  AND (g.slug = ? OR g.name = ? COLLATE NOCASE)
            )"""
        )
        params.extend([selected_genre, selected_genre])

    order_by = (
        """
        CASE
            WHEN instr(lower(t.title), lower(?)) > 0 THEN 0
            WHEN instr(lower(COALESCE(json_extract(t.metadata_json, '$.tmdb.title'), '')), lower(?)) > 0
              OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.tmdb.original_title'), '')), lower(?)) > 0
              OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.display_title'), '')), lower(?)) > 0
              OR instr(lower(COALESCE(json_extract(t.metadata_json, '$.original_title'), '')), lower(?)) > 0
              OR EXISTS (
                  SELECT 1 FROM provider_entries rank_pe
                  WHERE rank_pe.media_type=t.media_type AND rank_pe.imdb_id=t.imdb_id
                    AND instr(lower(COALESCE(rank_pe.provider_title, '')), lower(?)) > 0
              ) THEN 1
            ELSE 2
        END,
        """
        if query else ""
    )
    with _connect() as db:
        rows = db.execute(
            f"""
            SELECT t.media_type, t.imdb_id, t.title, t.year, t.metadata_json
            FROM titles t
            WHERE {" AND ".join(clauses)}
            ORDER BY {order_by} t.last_verified_at DESC, t.title COLLATE NOCASE
            LIMIT ? OFFSET ?
            """,
            (*params, *([query[:200]] * 6 if query else []), page_size, offset),
        ).fetchall()

        imdb_ids = [str(row["imdb_id"]) for row in rows]
        genres_by_id: dict[str, list[str]] = {imdb_id: [] for imdb_id in imdb_ids}
        if imdb_ids:
            placeholders = ",".join("?" for _ in imdb_ids)
            genre_rows = db.execute(
                f"""
                SELECT tg.imdb_id, g.name
                FROM title_genres tg
                JOIN genres g ON g.id = tg.genre_id
                WHERE tg.media_type = ? AND tg.imdb_id IN ({placeholders})
                ORDER BY g.name COLLATE NOCASE
                """,
                (media_type, *imdb_ids),
            ).fetchall()
            for genre_row in genre_rows:
                genres_by_id[str(genre_row["imdb_id"])].append(str(genre_row["name"]))

    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        imdb_id = str(row["imdb_id"])
        result.append({
            "media_type": str(row["media_type"]),
            "imdb_id": imdb_id,
            "title": str(row["title"]),
            "year": row["year"],
            "metadata": metadata,
            "genres": genres_by_id.get(imdb_id, []),
        })
    return result


def get_metadata_candidates(*, limit: int = 500, force: bool = False) -> list[dict[str, Any]]:
    """Return active titles that still need TMDB metadata enrichment."""
    try:
        max_items = max(1, min(50000, int(limit)))
    except (TypeError, ValueError):
        max_items = 500
    provider_condition, provider_params = _catalog_provider_condition(None)
    if provider_condition == "0":
        return []
    with _connect() as db:
        rows = db.execute(
            f"""
            SELECT t.media_type, t.imdb_id, t.title, t.year, t.metadata_json
            FROM titles t
            WHERE t.catalog_active = 1
              AND EXISTS (
                  SELECT 1 FROM provider_entries pe
                  WHERE pe.media_type = t.media_type
                    AND pe.imdb_id = t.imdb_id
                    AND pe.availability_status = 'available'
                    AND {provider_condition}
              )
            ORDER BY t.last_verified_at DESC, t.title COLLATE NOCASE
            """,
            provider_params,
        ).fetchall()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        if not force and isinstance(metadata.get("tmdb"), dict):
            continue
        candidates.append({
            "media_type": str(row["media_type"]),
            "imdb_id": str(row["imdb_id"]),
            "title": str(row["title"]),
            "year": row["year"],
            "metadata": metadata,
        })
        if len(candidates) >= max_items:
            break
    return candidates


def update_title_metadata(
    media_type: str,
    imdb_id: str,
    metadata: dict[str, Any],
    *,
    genres: Optional[list[str]] = None,
) -> bool:
    """Merge enriched metadata into a verified title and optionally replace genres."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    imdb_id = str(imdb_id or "").strip()
    if not IMDB_ID_RE.fullmatch(imdb_id):
        raise ValueError("A valid IMDb ID is required")

    with _connect() as db:
        row = db.execute(
            "SELECT metadata_json FROM titles WHERE media_type=? AND imdb_id=?",
            (media_type, imdb_id),
        ).fetchone()
        if row is None:
            return False
        try:
            merged = json.loads(row["metadata_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            merged = {}
        if not isinstance(merged, dict):
            merged = {}
        for key, value in (metadata or {}).items():
            if value is not None:
                merged[key] = value
        db.execute(
            "UPDATE titles SET metadata_json=? WHERE media_type=? AND imdb_id=?",
            (json.dumps(merged, ensure_ascii=False), media_type, imdb_id),
        )

        if genres is not None:
            db.execute(
                "DELETE FROM title_genres WHERE media_type=? AND imdb_id=?",
                (media_type, imdb_id),
            )
            for genre in genres:
                name = str(genre or "").strip()
                if not name:
                    continue
                slug = __import__("re").sub(
                    r"[^a-z0-9]+", "-", name.casefold()
                ).strip("-")
                if not slug:
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO genres(slug, name) VALUES (?, ?)",
                    (slug, name),
                )
                genre_row = db.execute(
                    "SELECT id FROM genres WHERE slug=?", (slug,)
                ).fetchone()
                db.execute(
                    """
                    INSERT OR IGNORE INTO title_genres(media_type, imdb_id, genre_id)
                    VALUES (?, ?, ?)
                    """,
                    (media_type, imdb_id, int(genre_row["id"])),
                )
    return True



def get_title_metadata(media_type: str, imdb_id: str) -> dict[str, Any] | None:
    """Read cached metadata for one already-verified IMDb title."""
    if media_type not in MEDIA_TYPES:
        return None
    imdb_id = str(imdb_id or "").strip()
    if not IMDB_ID_RE.fullmatch(imdb_id):
        return None
    with _connect() as db:
        row = db.execute(
            "SELECT title, year, metadata_json FROM titles WHERE media_type=? AND imdb_id=?",
            (media_type, imdb_id),
        ).fetchone()
    if row is None:
        return None
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    return {
        "media_type": media_type,
        "imdb_id": imdb_id,
        "title": row["title"],
        "year": row["year"],
        "metadata": metadata if isinstance(metadata, dict) else {},
    }


def get_genre_catalog(media_type: str, genre_slug: str) -> list[dict[str, Any]]:
    """Return active titles for one genre, ready for Stremio catalog mapping."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    provider_condition, provider_params = _catalog_provider_condition(media_type)
    if provider_condition == "0":
        return []
    with _connect() as db:
        rows = db.execute(
            f"""
            SELECT t.media_type, t.imdb_id, t.title, t.year, t.metadata_json
            FROM titles t
            JOIN title_genres tg
              ON tg.media_type = t.media_type AND tg.imdb_id = t.imdb_id
            JOIN genres g ON g.id = tg.genre_id
            WHERE t.media_type = ? AND t.catalog_active = 1 AND g.slug = ?
              AND EXISTS (
                  SELECT 1 FROM provider_entries pe
                  WHERE pe.media_type = t.media_type
                    AND pe.imdb_id = t.imdb_id
                    AND pe.availability_status = 'available'
                    AND {provider_condition}
              )
            ORDER BY t.title COLLATE NOCASE
            """,
            (media_type, genre_slug, *provider_params),
        ).fetchall()
    return [
        {
            "media_type": row["media_type"],
            "imdb_id": row["imdb_id"],
            "title": row["title"],
            "year": row["year"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }
        for row in rows
    ]


def list_genres(media_type: Optional[str] = None) -> list[dict[str, str]]:
    """List genres assigned to active titles from configured catalog providers."""
    if media_type is not None and media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    provider_condition, provider_params = _catalog_provider_condition(media_type)
    if provider_condition == "0":
        return []

    with _connect() as db:
        if media_type:
            rows = db.execute(
                f"""
                SELECT DISTINCT g.slug, g.name
                FROM genres g
                JOIN title_genres tg ON tg.genre_id = g.id
                JOIN titles t
                  ON t.media_type = tg.media_type AND t.imdb_id = tg.imdb_id
                WHERE tg.media_type = ? AND t.catalog_active = 1
                  AND EXISTS (
                      SELECT 1 FROM provider_entries pe
                      WHERE pe.media_type = t.media_type
                        AND pe.imdb_id = t.imdb_id
                        AND pe.availability_status = 'available'
                        AND {provider_condition}
                  )
                ORDER BY g.name COLLATE NOCASE
                """,
                (media_type, *provider_params),
            ).fetchall()
        else:
            rows = db.execute(
                f"""
                SELECT DISTINCT g.slug, g.name
                FROM genres g
                JOIN title_genres tg ON tg.genre_id = g.id
                JOIN titles t
                  ON t.media_type = tg.media_type AND t.imdb_id = tg.imdb_id
                WHERE t.catalog_active = 1
                  AND EXISTS (
                      SELECT 1 FROM provider_entries pe
                      WHERE pe.media_type = t.media_type
                        AND pe.imdb_id = t.imdb_id
                        AND pe.availability_status = 'available'
                        AND {provider_condition}
                  )
                ORDER BY g.name COLLATE NOCASE
                """,
                provider_params,
            ).fetchall()
    return [{"slug": row["slug"], "name": row["name"]} for row in rows]

def record_series_structure(
    media_type: str,
    imdb_id: str,
    provider: str,
    seasons: list[dict[str, Any]],
) -> None:
    """Persist seasons, episodes and available language/hoster source variants.

    Source URLs are provider redirect/embed URLs, not resolved temporary media
    URLs. This keeps expiring playback tokens out of the catalog database.
    """
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    if not IMDB_ID_RE.fullmatch(str(imdb_id or "")):
        raise ValueError("A valid IMDb ID is required")
    provider = str(provider or "").strip().lower()
    if not provider:
        raise ValueError("provider is required")

    now = _utc_now()
    with _connect() as db:
        # Replace the previous snapshot atomically. Foreign-key cascades remove
        # obsolete episodes and source variants for this provider/title pair.
        db.execute(
            "DELETE FROM provider_seasons WHERE media_type=? AND imdb_id=? AND provider=?",
            (media_type, imdb_id, provider),
        )
        for season in seasons or []:
            season_number = int(season.get("season_number", 0))
            season_url = str(season.get("url") or "").strip()
            if not season_url:
                continue
            db.execute(
                """
                INSERT INTO provider_seasons(
                    media_type, imdb_id, provider, season_number,
                    provider_url, is_movie_collection, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(media_type, imdb_id, provider, season_number)
                DO UPDATE SET provider_url=excluded.provider_url,
                    is_movie_collection=excluded.is_movie_collection,
                    last_seen_at=excluded.last_seen_at
                """,
                (media_type, imdb_id, provider, season_number, season_url,
                 int(bool(season.get("is_movie_collection"))), now),
            )
            for episode in season.get("episodes") or []:
                episode_number = int(episode.get("episode_number", 0))
                episode_url = str(episode.get("url") or "").strip()
                if not episode_url:
                    continue
                db.execute(
                    """
                    INSERT INTO provider_episodes(
                        media_type, imdb_id, provider, season_number,
                        episode_number, provider_url, title, title_original,
                        is_movie, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(
                        media_type, imdb_id, provider, season_number, episode_number
                    ) DO UPDATE SET provider_url=excluded.provider_url,
                        title=COALESCE(excluded.title, provider_episodes.title),
                        title_original=COALESCE(excluded.title_original, provider_episodes.title_original),
                        is_movie=excluded.is_movie,
                        last_seen_at=excluded.last_seen_at
                    """,
                    (media_type, imdb_id, provider, season_number, episode_number,
                     episode_url, episode.get("title"), episode.get("title_original"),
                     int(bool(episode.get("is_movie"))), now),
                )
                for variant in episode.get("variants") or []:
                    audio = str(variant.get("audio_language") or "Unknown").strip()
                    subtitles = str(variant.get("subtitle_language") or "").strip()
                    hoster = str(variant.get("hoster") or "").strip()
                    db.execute(
                        """
                        INSERT INTO episode_sources(
                            media_type, imdb_id, provider, season_number, episode_number,
                            audio_language, subtitle_language, hoster, source_url, last_seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(
                            media_type, imdb_id, provider, season_number, episode_number,
                            audio_language, subtitle_language, hoster
                        ) DO UPDATE SET source_url=excluded.source_url,
                            last_seen_at=excluded.last_seen_at
                        """,
                        (media_type, imdb_id, provider, season_number, episode_number,
                         audio, subtitles, hoster, variant.get("source_url"), now),
                    )


def get_series_structure(media_type: str, imdb_id: str) -> list[dict[str, Any]]:
    """Read the stored provider season/episode/source tree for one IMDb title."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    with _connect() as db:
        seasons = db.execute(
            """
            SELECT provider, season_number, provider_url, is_movie_collection
            FROM provider_seasons
            WHERE media_type=? AND imdb_id=?
            ORDER BY provider, season_number
            """,
            (media_type, imdb_id),
        ).fetchall()
        result = []
        for season in seasons:
            episodes = db.execute(
                """
                SELECT provider, season_number, episode_number, provider_url,
                       title, title_original, is_movie
                FROM provider_episodes
                WHERE media_type=? AND imdb_id=? AND provider=? AND season_number=?
                ORDER BY episode_number
                """,
                (media_type, imdb_id, season["provider"], season["season_number"]),
            ).fetchall()
            episode_items = []
            for episode in episodes:
                sources = db.execute(
                    """
                    SELECT audio_language, subtitle_language, hoster, source_url
                    FROM episode_sources
                    WHERE media_type=? AND imdb_id=? AND provider=?
                      AND season_number=? AND episode_number=?
                    ORDER BY audio_language, hoster
                    """,
                    (media_type, imdb_id, episode["provider"],
                     episode["season_number"], episode["episode_number"]),
                ).fetchall()
                episode_items.append({
                    "episode_number": episode["episode_number"],
                    "url": episode["provider_url"],
                    "title": episode["title"],
                    "title_original": episode["title_original"],
                    "is_movie": bool(episode["is_movie"]),
                    "variants": [dict(source) for source in sources],
                })
            result.append({
                "provider": season["provider"],
                "season_number": season["season_number"],
                "url": season["provider_url"],
                "is_movie_collection": bool(season["is_movie_collection"]),
                "episodes": episode_items,
            })
    return result




def get_available_provider_entries(media_type: str, imdb_id: str) -> list[dict[str, Any]]:
    """Return only provider URLs that currently confirm title availability."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    with _connect() as db:
        rows = db.execute(
            """
            SELECT provider, provider_title, provider_url
            FROM provider_entries
            WHERE media_type=? AND imdb_id=?
              AND availability_status='available'
              AND provider_url IS NOT NULL AND provider_url != ''
            ORDER BY provider
            """,
            (media_type, imdb_id),
        ).fetchall()
    return [dict(row) for row in rows]


def is_provider_structure_fresh(
    media_type: str,
    imdb_id: str,
    provider: str,
    *,
    ttl_seconds: int = 86400,
) -> bool:
    """Check whether a provider's cached season/episode structure is still fresh."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    try:
        ttl = max(60, int(ttl_seconds))
    except (TypeError, ValueError):
        ttl = 86400
    with _connect() as db:
        row = db.execute(
            """
            SELECT fetched_at FROM provider_structure_cache
            WHERE media_type=? AND imdb_id=? AND provider=?
            """,
            (media_type, imdb_id, provider.strip().lower()),
        ).fetchone()
    if row is None:
        return False
    try:
        fetched_at = datetime.fromisoformat(str(row["fetched_at"]))
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - fetched_at).total_seconds() < ttl
    except (TypeError, ValueError):
        return False


def mark_provider_structure_fetched(
    media_type: str,
    imdb_id: str,
    provider: str,
) -> None:
    """Persist the successful refresh time for one provider's series structure."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    now = _utc_now()
    with _connect() as db:
        db.execute(
            """
            INSERT INTO provider_structure_cache(media_type, imdb_id, provider, fetched_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(media_type, imdb_id, provider)
            DO UPDATE SET fetched_at=excluded.fetched_at
            """,
            (media_type, imdb_id, provider.strip().lower(), now),
        )


def get_tmdb_cached_response(
    cache_key: str, *, ttl_seconds: int = 604800, now: Optional[datetime] = None
) -> Optional[dict[str, Any]]:
    """Return a still-fresh cached TMDB JSON response, if present."""
    try:
        ttl = max(60, int(ttl_seconds))
    except (TypeError, ValueError):
        ttl = 604800
    with _connect() as db:
        row = db.execute(
            "SELECT response_json, cached_at FROM tmdb_response_cache WHERE cache_key=?",
            (str(cache_key),),
        ).fetchone()
    if row is None:
        return None
    try:
        cached_at = datetime.fromisoformat(row["cached_at"])
        if cached_at.tzinfo is None:
            cached_at = cached_at.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if (current - cached_at).total_seconds() >= ttl:
            return None
        payload = json.loads(row["response_json"])
        return payload if isinstance(payload, dict) else None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def purge_expired_tmdb_cache(
    *, ttl_seconds: int = 604800, now: Optional[datetime] = None
) -> int:
    """Remove expired TMDB cache rows and return the number deleted."""
    try:
        ttl = max(60, int(ttl_seconds))
    except (TypeError, ValueError):
        ttl = 604800
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = (current - timedelta(seconds=ttl)).isoformat()
    with _connect() as db:
        cursor = db.execute(
            "DELETE FROM tmdb_response_cache WHERE cached_at < ?", (cutoff,)
        )
        return max(0, int(cursor.rowcount or 0))


def record_tmdb_cache_usage(
    cache_key: str,
    *,
    endpoint: str,
    avoided_http_request: bool,
    used_at: Optional[datetime] = None,
) -> None:
    """Persist aggregate use of a cache key without storing query payloads separately."""
    timestamp = used_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    timestamp_text = timestamp.isoformat()
    with _connect() as db:
        db.execute(
            """
            INSERT INTO tmdb_cache_usage(
                cache_key, endpoint, request_count, avoided_http_requests,
                first_used_at, last_used_at
            ) VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                endpoint=excluded.endpoint,
                request_count=tmdb_cache_usage.request_count + 1,
                avoided_http_requests=tmdb_cache_usage.avoided_http_requests
                    + excluded.avoided_http_requests,
                last_used_at=excluded.last_used_at
            """,
            (
                str(cache_key), str(endpoint),
                int(bool(avoided_http_request)), timestamp_text, timestamp_text,
            ),
        )


def get_tmdb_cache_usage(*, limit: int = 20) -> list[dict[str, Any]]:
    """Return most frequently reused TMDB cache keys, ranked by avoided requests."""
    safe_limit = max(1, min(500, int(limit)))
    with _connect() as db:
        rows = db.execute(
            """
            SELECT cache_key, endpoint, request_count, avoided_http_requests,
                   first_used_at, last_used_at
            FROM tmdb_cache_usage
            ORDER BY avoided_http_requests DESC, request_count DESC, last_used_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_tmdb_cache_usage_totals() -> dict[str, int]:
    """Return aggregate persistent cache usage counters."""
    with _connect() as db:
        row = db.execute(
            """
            SELECT COALESCE(SUM(request_count), 0) AS cache_uses,
                   COALESCE(SUM(avoided_http_requests), 0) AS avoided_http_requests,
                   COUNT(*) AS unique_cache_keys
            FROM tmdb_cache_usage
            """
        ).fetchone()
    return {key: int(row[key] or 0) for key in row.keys()}


def set_tmdb_cached_response(
    cache_key: str, response: dict[str, Any], *, cached_at: Optional[datetime] = None
) -> None:
    """Persist a successful TMDB JSON response for reuse across resolver runs."""
    if not isinstance(response, dict):
        raise ValueError("TMDB response must be a JSON object")
    timestamp = cached_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    with _connect() as db:
        db.execute(
            """
            INSERT INTO tmdb_response_cache(cache_key, response_json, cached_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                response_json=excluded.response_json,
                cached_at=excluded.cached_at
            """,
            (str(cache_key), json.dumps(response, ensure_ascii=False), timestamp.isoformat()),
        )

def get_title_for_tracking(media_type: str, imdb_id: str) -> Optional[dict[str, Any]]:
    """Return canonical title/year for a Simkl scrobble without a network lookup."""
    if media_type not in MEDIA_TYPES:
        raise ValueError("Unsupported media type")
    with _connect() as db:
        row = db.execute(
            """
            SELECT title, year, metadata_json
            FROM titles
            WHERE media_type = ? AND imdb_id = ?
            """,
            (media_type, imdb_id),
        ).fetchone()
    if row is None:
        return None
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    tmdb = metadata.get("tmdb") if isinstance(metadata.get("tmdb"), dict) else {}
    title = tmdb.get("title") or tmdb.get("name") or row["title"]
    year = tmdb.get("year") or row["year"]
    try:
        year = int(str(year)[:4]) if year else None
    except (TypeError, ValueError):
        year = None
    return {"title": str(title or "").strip(), "year": year}


def get_provider_entries_for_title(media_type: str, imdb_id: str) -> list[dict[str, Any]]:
    """Return provider sources attached to one canonical IMDb title."""
    if media_type not in MEDIA_TYPES or not IMDB_ID_RE.fullmatch(str(imdb_id or "")):
        return []
    with _connect() as db:
        rows = db.execute(
            """
            SELECT provider, provider_title, provider_url, availability_status
            FROM provider_entries
            WHERE media_type=? AND imdb_id=?
            ORDER BY provider
            """,
            (media_type, imdb_id),
        ).fetchall()
    return [dict(row) for row in rows if row["provider_url"]]


def create_identity_correction_token(
    media_type: str, imdb_id: str, provider: str, provider_url: str
) -> str:
    """Create a one-use capability token for correcting a provider mapping."""
    if media_type not in MEDIA_TYPES or not IMDB_ID_RE.fullmatch(str(imdb_id or "")):
        raise ValueError("Invalid source identity")
    provider = str(provider or "").strip().lower()
    provider_url = str(provider_url or "").strip()
    if not provider or not provider_url:
        raise ValueError("Provider source is required")
    token = secrets.token_urlsafe(32)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    with _connect() as db:
        db.execute(
            "DELETE FROM identity_correction_tokens WHERE created_at < ? OR used_at IS NOT NULL",
            (cutoff,),
        )
        exists = db.execute(
            """
            SELECT 1 FROM provider_entries
            WHERE media_type=? AND imdb_id=? AND provider=? AND provider_url=?
            """,
            (media_type, imdb_id, provider, provider_url),
        ).fetchone()
        if not exists:
            raise ValueError("Provider entry no longer exists")
        db.execute(
            """
            INSERT INTO identity_correction_tokens(
                token, media_type, source_imdb_id, provider, provider_url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (token, media_type, imdb_id, provider, provider_url, _utc_now()),
        )
    return token


def get_identity_correction_request(token: str) -> Optional[dict[str, Any]]:
    """Return the source context for a still-valid correction token."""
    with _connect() as db:
        row = db.execute(
            """
            SELECT t.token, t.media_type, t.source_imdb_id, t.provider,
                   t.provider_url, t.created_at, t.used_at,
                   COALESCE(pe.provider_title, t.source_imdb_id) AS provider_title,
                   COALESCE(src.title, t.source_imdb_id) AS current_title
            FROM identity_correction_tokens t
            LEFT JOIN provider_entries pe
              ON pe.media_type=t.media_type AND pe.imdb_id=t.source_imdb_id
             AND pe.provider=t.provider AND pe.provider_url=t.provider_url
            LEFT JOIN titles src
              ON src.media_type=t.media_type AND src.imdb_id=t.source_imdb_id
            WHERE t.token=? AND t.created_at >= ?
            """,
            (
                str(token or ""),
                (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
            ),
        ).fetchone()
    return dict(row) if row else None


def apply_identity_correction(
    token: str, target_imdb_id: str, target_title: str = ""
) -> dict[str, str]:
    """Move one provider source to a user-confirmed IMDb identity and audit it."""
    target_imdb_id = str(target_imdb_id or "").strip()
    target_title = str(target_title or "").strip()
    if not IMDB_ID_RE.fullmatch(target_imdb_id):
        raise ValueError("Bitte eine gültige IMDb-ID im Format tt1234567 angeben")
    now = _utc_now()
    with _connect() as db:
        request = db.execute(
            """
            SELECT * FROM identity_correction_tokens
            WHERE token=? AND used_at IS NULL AND created_at >= ?
            """,
            (
                str(token or ""),
                (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
            ),
        ).fetchone()
        if request is None:
            raise ValueError("Dieser Korrektur-Link ist ungültig oder wurde bereits verwendet")
        media_type = request["media_type"]
        source_imdb_id = request["source_imdb_id"]
        provider = request["provider"]
        provider_url = request["provider_url"]
        if source_imdb_id == target_imdb_id:
            raise ValueError("Die neue IMDb-ID entspricht bereits der aktuellen Zuordnung")
        source = db.execute(
            """
            SELECT * FROM provider_entries
            WHERE media_type=? AND imdb_id=? AND provider=? AND provider_url=?
            """,
            (media_type, source_imdb_id, provider, provider_url),
        ).fetchone()
        if source is None:
            raise ValueError("Der Provider-Eintrag existiert nicht mehr")
        existing_target = db.execute(
            "SELECT title FROM titles WHERE media_type=? AND imdb_id=?",
            (media_type, target_imdb_id),
        ).fetchone()
        final_title = (
            existing_target["title"] if existing_target
            else (target_title or target_imdb_id)
        )
        if not existing_target:
            db.execute(
                """
                INSERT INTO titles(
                    media_type, imdb_id, title, first_seen_at, last_seen_at,
                    last_verified_at, catalog_active
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (media_type, target_imdb_id, final_title, now, now, now),
            )
        db.execute(
            """
            INSERT INTO provider_entries(
                media_type, imdb_id, provider, provider_title, provider_url,
                availability_status, first_seen_at, last_seen_at, last_checked_at,
                consecutive_misses, last_error
            ) VALUES (?, ?, ?, ?, ?, 'available', ?, ?, ?, 0, NULL)
            ON CONFLICT(media_type, imdb_id, provider) DO UPDATE SET
                provider_title=excluded.provider_title,
                provider_url=excluded.provider_url,
                availability_status='available',
                last_seen_at=excluded.last_seen_at,
                last_checked_at=excluded.last_checked_at,
                consecutive_misses=0,
                last_error=NULL
            """,
            (
                media_type, target_imdb_id, provider, source["provider_title"],
                provider_url, source["first_seen_at"], now, now,
            ),
        )
        db.execute(
            """
            DELETE FROM provider_entries
            WHERE media_type=? AND imdb_id=? AND provider=? AND provider_url=?
            """,
            (media_type, source_imdb_id, provider, provider_url),
        )
        providers = get_catalog_providers(media_type)
        placeholders = ",".join("?" for _ in providers) or "NULL"
        db.execute(
            f"""
            UPDATE titles SET catalog_active=CASE WHEN EXISTS (
                SELECT 1 FROM provider_entries
                WHERE media_type=? AND imdb_id=? AND availability_status='available'
                  AND provider IN ({placeholders})
            ) THEN 1 ELSE 0 END
            WHERE media_type=? AND imdb_id=?
            """,
            (media_type, target_imdb_id, *providers, media_type, target_imdb_id),
        )
        db.execute(
            f"""
            UPDATE titles SET catalog_active=CASE WHEN EXISTS (
                SELECT 1 FROM provider_entries
                WHERE media_type=? AND imdb_id=? AND availability_status='available'
                  AND provider IN ({placeholders})
            ) THEN 1 ELSE 0 END
            WHERE media_type=? AND imdb_id=?
            """,
            (media_type, source_imdb_id, *providers, media_type, source_imdb_id),
        )
        db.execute(
            """
            INSERT INTO identity_corrections(
                provider, provider_url, media_type, source_imdb_id,
                target_imdb_id, target_title, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, provider_url) DO UPDATE SET
                media_type=excluded.media_type,
                source_imdb_id=excluded.source_imdb_id,
                target_imdb_id=excluded.target_imdb_id,
                target_title=excluded.target_title,
                created_at=excluded.created_at
            """,
            (provider, provider_url, media_type, source_imdb_id, target_imdb_id, final_title, now),
        )
        db.execute(
            """
            UPDATE unresolved_provider_titles
            SET resolved_imdb_id=?, resolved_title_id=NULL, resolved_at=?,
                last_error=NULL, resolver_last_error=NULL
            WHERE provider=? AND provider_url=?
            """,
            (target_imdb_id, now, provider, provider_url),
        )
        db.execute(
            "UPDATE identity_correction_tokens SET used_at=? WHERE token=?",
            (now, token),
        )
    return {
        "media_type": media_type, "provider": provider, "provider_url": provider_url,
        "source_imdb_id": source_imdb_id, "target_imdb_id": target_imdb_id,
        "target_title": final_title,
    }
