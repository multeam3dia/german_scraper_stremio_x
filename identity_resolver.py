"""Confidence-aware provider-title identity resolution via TMDB.

The resolver is intentionally conservative: it never promotes a title based on
fuzzy title similarity alone. A candidate must have strong title/metadata evidence
and a clear margin over the runner-up. IMDb is attached when available, but is not
required for a confident canonical TMDB identity.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import difflib
from functools import lru_cache
import json
import logging
import os
import re
import unicodedata
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

WIKIDATA_ENTITY_BASE = "https://www.wikidata.org/wiki/Special:EntityData"

from catalog_db import (
    init_db,
    get_unresolved_titles,
    mark_unresolved_title_resolved,
    record_discovery,
    record_unresolved_attempt,
    get_tmdb_cached_response,
    set_tmdb_cached_response,
    purge_expired_tmdb_cache,
    record_tmdb_cache_usage,
    get_tmdb_cache_usage,
    get_tmdb_cache_usage_totals,
    mark_unresolved_title_identified,
)

from catalog_identity import (
    add_external_id,
    create_title,
    get_title_by_external_id,
    get_title_by_provider_url,
    get_provider_links,
    link_provider_title,
    set_provider_season_mapping,
)

logger = logging.getLogger(__name__)
TMDB_API_BASE = "https://api.themoviedb.org/3"
IMDB_ID_RE = re.compile(r"^tt\d{7,10}$")
MIN_CONFIDENCE = 0.94
MIN_MARGIN = 0.08
MIN_TITLE_SCORE_WITH_YEAR = 0.94
RESCUE_YEAR_TOLERANCE = 1

# Persistent resolver retry delays, indexed by the number of prior resolver attempts.
# A new item (zero attempts) is always eligible; failures back off up to 90 days.
RESOLVER_RETRY_DAYS = (1, 3, 7, 14, 30, 60, 90)

# Verified AniWorld identity aliases are discovery/evidence hints, not forced IDs.
# Exact provider-title keys only; normal TMDB candidate safeguards still apply.
VERIFIED_ANIWORLD_TITLE_ALIASES = {
    "yuri is my job": ["Cafe Liebe"],
    "with a dog and a cat every day is fun": ["Inu to Neko Docchi mo Katteru to Mainichi Tanoshii"],
    "the disappearance of nagato yuki chan": ["Das Verschwinden der Yuki Nagato"],
    "outburst dreamer boys": ["Chuubyou Gekihatsu Boy"],
    "he is my master": ["He is my Master: Stets zu Ihren Diensten"],
    "detektei layton": ["Detektei Layton: Katrielles rätselhafte Fälle"],
    "the witch and the beast": ["Die Hexe und das Biest"],
    "reikenzan hoshikuzu tachi no utage": ["Reikenzan"],
    "the legend of heroes trails in the sky": ["eiyu densetsu sora no kiseki the animation"],
    "fool night": ["フールナイト"],
    "demon spirit seed manual": ["Fairy Planting Manual", "Planting Manual"],
    "flavors of youth love in shanghai": ["Flavors of Youth"],
    "hula fulla dance": ["Hula Fulla Dance"],
    "loveless sd theatre": ["Loveless"],
    "cardcaptors": ["Cardcaptor Sakura"],
    "bagel girl": ["When I Woke Up I Became a Bagel Girl"],
    "adventures of maya the honeybee": ["Maya the Honey Bee"],
    # The full AniWorld listing title is long; the user-verified identity was
    # found through this distinctive short title.
    "ane log big sister moyako s never ending monologue": ["Ane Log"],
    "mirai": ["Mirai"],
}




def resolver_retry_due(record: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Return whether an unresolved record is eligible for another resolver pass."""
    raw_attempts = record.get("resolver_attempts")
    if isinstance(raw_attempts, bool):
        attempts = 0
    else:
        try:
            parsed_attempts = int(raw_attempts or 0)
            # Non-string numeric types must be integral, not merely int()-coercible.
            if not isinstance(raw_attempts, str) and raw_attempts != parsed_attempts:
                attempts = 0
            else:
                attempts = max(0, parsed_attempts)
        except (TypeError, ValueError, OverflowError):
            attempts = 0
    if attempts == 0:
        return True
    last_attempt = record.get("resolver_last_attempt_at")
    if not last_attempt:
        return True
    try:
        timestamp = datetime.fromisoformat(str(last_attempt))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return True
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    delay_days = RESOLVER_RETRY_DAYS[min(attempts - 1, len(RESOLVER_RETRY_DAYS) - 1)]
    try:
        due_at = timestamp + timedelta(days=delay_days)
    except OverflowError:
        # A timestamp at the representable datetime ceiling cannot have a
        # retry boundary within the supported datetime range.
        return False
    return current >= due_at

GENRE_ALIASES = {
    "abenteuer": "adventure", "komodie": "comedy", "krimi": "crime",
    "kriminalfilm": "crime", "dokumentation": "documentary", "doku": "documentary",
    "familie": "family", "geschichte": "history", "musik": "music",
    "liebe": "romance", "romantik": "romance", "sci fi": "science fiction",
    "science fiction": "science fiction", "krieg": "war",
    "action abenteuer": "action", "action adventure": "action",
    "action and adventure": "action", "action and abenteuer": "action",
    "sci fi fantasy": "fantasy", "zeichentrick": "animation",
    "alltagsleben": "slice of life", "slice of life": "slice of life",
}

# AniWorld mixes audio/subtitle availability labels into its genre list.
# These are not genres and must not distort the TMDB genre comparison.
IGNORED_PROVIDER_GENRES = {
    "ger", "gersub", "eng", "engsub", "dub", "sub", "deutsch",
    "deutsch sub", "deutsche synchro", "omu", "originalton",
}

COUNTRY_ALIASES = {
    "japan": "jp", "deutschland": "de", "germany": "de",
    "vereinigte staaten": "us", "united states": "us", "usa": "us",
    "grossbritannien": "gb", "great britain": "gb", "united kingdom": "gb",
    "frankreich": "fr", "france": "fr", "sudkorea": "kr",
    "south korea": "kr", "china": "cn", "kanada": "ca", "canada": "ca",
}


class TMDBConfigurationError(RuntimeError):
    """TMDB credentials are not configured."""


class TMDBAPIError(RuntimeError):
    """TMDB could not return a valid response."""


@lru_cache(maxsize=16384)
def _normalize_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    # NFKD does not expand several common Latin letters used in title variants.
    # Fold them before tokenization so German/European spelling variants compare
    # consistently without changing non-Latin script handling.
    decomposed = decomposed.translate(str.maketrans({
        "ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "ł": "l",
        "đ": "d", "ð": "d", "þ": "th",
    }))
    folded = []
    latin_base = False
    for char in decomposed:
        if unicodedata.category(char).startswith("M"):
            # Latin accents are folded for search, but combining marks in
            # other scripts (e.g. Japanese dakuten) can change the character.
            if not latin_base:
                folded.append(char)
            continue
        folded.append(char)
        latin_base = char.isalpha() and unicodedata.name(char, "").startswith("LATIN")
    value = "".join(folded).replace("&", " and ")
    tokens = []
    current = []
    for char in value:
        if char.isalnum() or unicodedata.category(char).startswith("M"):
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return " ".join(tokens)


@lru_cache(maxsize=32768)
def _similarity_ratio(left: str, right: str) -> float:
    """Cache repeated directional SequenceMatcher comparisons."""
    return difflib.SequenceMatcher(None, left, right).ratio()


def _normalize(value: Any) -> str:
    return _normalize_text(str(value or ""))


def _tmdb_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call TMDB using either a v4 read token or a v3 API key."""
    token = os.getenv("TMDB_READ_ACCESS_TOKEN", "").strip()
    api_key = os.getenv("TMDB_API_KEY", "").strip()
    if not token and not api_key:
        raise TMDBConfigurationError(
            "Set TMDB_READ_ACCESS_TOKEN or TMDB_API_KEY to enable identity matching"
        )

    query = dict(params or {})
    headers = {"Accept": "application/json", "User-Agent": "GermanScraperStremioX/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    else:
        query["api_key"] = api_key
    url = f"{TMDB_API_BASE}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"

    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise TMDBAPIError(f"TMDB returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TMDBAPIError("Could not reach TMDB") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TMDBAPIError("TMDB returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise TMDBAPIError("TMDB returned an unexpected response")
    return payload


def _coerce_year(value: Any) -> int | None:
    # Only provider year strings or integer years are meaningful. Stringifying
    # malformed containers (e.g. {"year": 2018}) or fractional numbers can
    # accidentally turn unrelated metadata into corroborating year evidence.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    match = re.search(r"\b(?:19|20)\d{2}\b(?![.,]\d)", str(value or ""))
    return int(match.group(0)) if match else None


def _year_from_result(item: dict[str, Any], media_type: str) -> int | None:
    date_key = "first_air_date" if media_type == "series" else "release_date"
    return _coerce_year(item.get(date_key))


def _title_variants(item: dict[str, Any], media_type: str) -> list[str]:
    keys = ("name", "original_name") if media_type == "series" else ("title", "original_title")
    values: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        if not isinstance(value, str):
            return
        value = value.strip()
        normalized = _normalize(value)
        if value and normalized and normalized not in seen:
            values.append(value)
            seen.add(normalized)

    for key in keys:
        add(item.get(key))
    search_titles = item.get("_search_title_variants")
    if isinstance(search_titles, list):
        for value in search_titles:
            add(value)
    aliases = item.get("_alternative_titles")
    if isinstance(aliases, list):
        for value in aliases:
            add(value)
    return values


def _merge_search_candidate(
    candidates: dict[int, dict[str, Any]], item: dict[str, Any],
    query: str, media_type: str,
) -> None:
    """Merge localized search titles for one TMDB identity without losing evidence."""
    tmdb_id = item.get("id")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        return
    title_keys = (("name", "original_name") if media_type == "series"
                  else ("title", "original_title"))
    incoming_titles = [
        item.get(key).strip() for key in title_keys
        if isinstance(item.get(key), str) and item.get(key).strip()
    ]
    existing = candidates.get(tmdb_id)
    if existing is None:
        existing = dict(item)
        existing["_matched_queries"] = []
        existing["_search_title_variants"] = []
        candidates[tmdb_id] = existing
    known = {_normalize(value) for value in existing.get("_search_title_variants", [])}
    for value in incoming_titles:
        normalized = _normalize(value)
        if normalized and normalized not in known:
            existing["_search_title_variants"].append(value)
            known.add(normalized)
    existing.setdefault("_matched_queries", []).append(query)


def _best_title_match(
    provider_title: str, item: dict[str, Any], media_type: str
) -> tuple[float, str | None]:
    source = _normalize(provider_title)
    variants = [(value, _normalize(value)) for value in _title_variants(item, media_type)]
    variants = [(raw, value) for raw, value in variants if value]
    if not source or not variants:
        return 0.0, None
    raw, normalized = max(
        variants,
        key=lambda pair: 1.0 if source == pair[1] else _similarity_ratio(source, pair[1]),
    )
    # Ignore spacing differences as well: AniWorld occasionally concatenates
    # words (for example "TwoCar" vs. TMDB's "Two Car").
    compact_source = source.replace(" ", "")
    compact_variant = normalized.replace(" ", "")
    score = (
        1.0 if source == normalized or compact_source == compact_variant
        else _similarity_ratio(source, normalized)
    )
    return round(score, 4), raw


def _strip_format_suffix(value: str) -> tuple[str, str | None]:
    """Remove a trailing format label while preserving what was removed.

    Labels such as 'Shorts', 'OVA' and 'Special' can describe a related
    release rather than a different work. They are therefore a weaker title
    signal and always need independent corroboration before auto-matching.
    """
    normalized = " ".join(str(value or "").strip().split())
    match = re.search(r"(?i)(?:\s*[-:–—]\s*|\s+)(shorts?|ova|specials?|movie|film)$", normalized)
    if not match:
        return normalized, None
    core = normalized[:match.start()].strip(" -:–—")
    return (core, match.group(1).casefold()) if core else (normalized, None)


def _format_suffix_match(
    provider_title: str, item: dict[str, Any], media_type: str
) -> tuple[float, str | None, str | None]:
    """Return a deliberately sub-threshold match after removing a format suffix."""
    source_core, source_suffix = _strip_format_suffix(provider_title)
    best: tuple[float, str | None, str | None] = (0.0, None, None)
    for raw in _title_variants(item, media_type):
        candidate_core, candidate_suffix = _strip_format_suffix(raw)
        if not candidate_suffix:
            continue
        score = _title_similarity(source_core, {"name": candidate_core,
            "original_name": candidate_core} if media_type == "series" else
            {"title": candidate_core, "original_title": candidate_core}, media_type)
        if score > best[0]:
            best = (score, raw, candidate_suffix)
    return best


def _title_similarity(
    provider_title: str, item: dict[str, Any], media_type: str
) -> float:
    return _best_title_match(provider_title, item, media_type)[0]


def _search_query_variants(
    provider_title: str, alternative_titles: list[str] | None = None,
) -> list[str]:
    """Build a bounded search set prioritizing primary, meaningful reduction, then aliases."""
    valid_primary = bool(_normalize(provider_title))

    def unique(values):
        result, seen_local = [], set()
        for value in values:
            value = str(value or "").strip()
            norm = _normalize(value)
            if value and norm and norm not in seen_local:
                result.append(value)
                seen_local.add(norm)
        return result

    primary = [provider_title.strip()] if valid_primary else []
    reductions = []
    weak = []
    if valid_primary:
        format_free = re.sub(
            r"\s*(?:[:\-–]\s*)?(?:sd\s+theatre|short\s+animation\s+series|"
            r"short\s+animation|special\s+episode|special|ova)$",
            "", provider_title, flags=re.IGNORECASE,
        ).strip()
        subtitle_free = re.split(r"\s*[:：]\s*", provider_title, maxsplit=1)[0].strip()
        subtitle_tail = re.split(r"\s*[:：]\s*", provider_title, maxsplit=1)
        subtitle_tail = subtitle_tail[1].strip() if len(subtitle_tail) > 1 else ""
        subtitle_tail = re.sub(
            r"\s*[（(](?:19|20)\d{2}[）)]\s*$", "", subtitle_tail
        ).strip()
        year_free = re.sub(
            r"\s*[（(](?:19|20)\d{2}[）)]\s*$", "", provider_title
        ).strip()
        punctuation_light = " ".join(
            re.sub(r"[^\w\s]", " ", provider_title, flags=re.UNICODE).split()
        )
        parenthetical_free = " ".join(
            re.sub(r"\s*[（(][^）)]*[）)]\s*", " ", provider_title).split()
        )
        reductions = unique([format_free, subtitle_free, year_free])
        reductions = [v for v in reductions if _normalize(v) != _normalize(provider_title)]
        weak = unique([subtitle_tail, punctuation_light, parenthetical_free])

    selected = primary[:]
    # Keep one useful derived title early; aliases have greater discovery value
    # than multiple near-identical reductions for alias-heavy provider metadata.
    selected_norm = {_normalize(v) for v in selected}
    for reduction in reductions[:1]:
        norm = _normalize(reduction)
        if norm and norm not in selected_norm and len(selected) < 7:
            selected.append(reduction)
            selected_norm.add(norm)

    # Numeric franchise prefixes (e.g. "86: Eighty Six") make the
    # subtitle tail a high-value search. Reserve it before alias metadata can
    # consume the bounded query budget.
    numeric_prefix = bool(valid_primary and re.match(r"^\s*\d+\s*[:：]", provider_title))
    if numeric_prefix and weak:
        subtitle_tail_query = weak[0]
        norm = _normalize(subtitle_tail_query)
        if norm and norm not in selected_norm and len(selected) < 7:
            selected.append(subtitle_tail_query)
            selected_norm.add(norm)

    aliases = []
    if not isinstance(alternative_titles, (list, tuple)):
        alternative_titles = []
    for alias in alternative_titles:
        if not isinstance(alias, str):
            continue
        alias = alias.strip()
        norm = _normalize(alias)
        if not alias or not norm or norm in selected_norm:
            continue
        script_bonus = sum(
            1 for char in alias
            if char.isalpha() and not unicodedata.name(char, "").startswith("LATIN")
        )
        aliases.append((alias, norm, script_bonus))
        selected_norm.add(norm)
    # Keep source order within each script family: TMDB/provider alias lists
    # can already be relevance-ranked, while string length is not evidence that
    # a title is a better search query. Prefer original-script aliases first,
    # but reserve the first Latin spelling when one is available.
    aliases.sort(key=lambda item: item[2] > 0, reverse=True)

    # A long list of original-script aliases must not crowd every romanized
    # spelling out of the bounded search budget. Keep the first alias from each
    # script family when both are available, then preserve source order.
    prioritized_aliases = []
    non_latin_alias = next((item for item in aliases if item[2] > 0), None)
    latin_alias = next((item for item in aliases if item[2] == 0), None)
    for item in (non_latin_alias, latin_alias):
        if item is not None:
            prioritized_aliases.append(item)
    prioritized_norms = {item[1] for item in prioritized_aliases}
    prioritized_aliases.extend(
        item for item in aliases if item[1] not in prioritized_norms
    )

    for alias, _, _ in prioritized_aliases:
        if len(selected) >= 7:
            break
        selected.append(alias)

    # Weak punctuation/parenthetical/subtitle-tail forms are last, and are
    # deduplicated against the primary, reductions, and aliases.
    for variant in weak:
        norm = _normalize(variant)
        if len(selected) >= 7:
            break
        if norm and norm not in selected_norm:
            selected.append(variant)
            selected_norm.add(norm)
    return selected

def _alternative_title_values(payload: Any) -> list[str]:
    """Read valid, deduplicated title aliases from TMDB alternative-title responses."""
    if not isinstance(payload, dict):
        return []
    values: list[str] = []
    seen: set[str] = set()
    for key in ("results", "titles"):
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in ("title", "name"):
                value = row.get(field)
                if not isinstance(value, str):
                    continue
                value = value.strip()
                normalized = _normalize(value)
                if not value or not normalized or normalized in seen:
                    continue
                values.append(value)
                seen.add(normalized)
                break
    return values


def _best_provider_title_match(
    provider_title: str, alternative_titles: list[str], item: dict[str, Any],
    media_type: str,
) -> tuple[float, str | None]:
    """Compare titles while treating a trailing parenthesized year as metadata."""
    # AniWorld commonly embeds the release year in the display title
    # (e.g. "Kanon (2006)"). TMDB stores that year separately. Comparing the
    # raw strings penalizes an otherwise exact title match, so remove only a
    # terminal four-digit year in parentheses before title scoring.
    title_for_match = re.sub(
        r"\s*[（(](?:19|20)\d{2}[）)]\s*$", "", provider_title
    ).strip()
    titles = [title_for_match or provider_title]
    # Provider aliases must be plain strings. Coercing arbitrary metadata (dicts,
    # lists, numbers) into strings can turn malformed input into fake title
    # evidence and, in the worst case, an exact match against a serialized value.
    if isinstance(alternative_titles, (list, tuple)):
        titles.extend(
            value.strip() for value in alternative_titles
            if isinstance(value, str) and value.strip()
        )
    matches = [_best_title_match(title, item, media_type) for title in titles]
    # On equal scores, prefer provider-supplied aliases over the cleaned display
    # title so the diagnostic records the strongest exact variant (e.g. Japanese).
    return max(
        enumerate(matches),
        key=lambda pair: (pair[1][0], pair[0] > 0),
        default=(0, (0.0, None)),
    )[1]


def _provider_title_similarity(
    provider_title: str, alternative_titles: list[str], item: dict[str, Any],
    media_type: str,
) -> float:
    return _best_provider_title_match(
        provider_title, alternative_titles, item, media_type
    )[0]


def _normalize_genre(value: Any) -> str:
    normalized = _normalize(value)
    return GENRE_ALIASES.get(normalized, normalized)


def _genre_similarity(
    provider_genres: list[str],
    item: dict[str, Any],
    genre_map: dict[int, str],
) -> float | None:
    """Compare valid genre metadata, excluding AniWorld audio/subtitle labels."""
    if not isinstance(item, dict) or not isinstance(genre_map, dict):
        return None
    provider_values = provider_genres if isinstance(provider_genres, list) else []
    provider_set = set()
    for value in provider_values:
        if not isinstance(value, str):
            continue
        normalized = _normalize_genre(value)
        if normalized and _normalize(value) not in IGNORED_PROVIDER_GENRES:
            provider_set.add(normalized)

    candidate_set = set()
    raw_ids = item.get("genre_ids")
    if isinstance(raw_ids, list):
        for raw_id in raw_ids:
            if type(raw_id) is int:
                genre_id = raw_id
            elif isinstance(raw_id, str) and raw_id.strip().isascii() and raw_id.strip().isdigit():
                genre_id = int(raw_id.strip())
            else:
                continue
            if genre_id <= 0:
                continue
            name = genre_map.get(genre_id)
            if not isinstance(name, str):
                continue
            normalized = _normalize_genre(name)
            if normalized:
                candidate_set.add(normalized)
    if not provider_set or not candidate_set:
        return None
    return round(len(provider_set & candidate_set) / len(provider_set | candidate_set), 4)


def _person_similarity(provider_people: list[str], candidate_people: list[str]) -> float | None:
    """Compare optional cast names using overlap, tolerating incomplete lists."""
    provider_set = {_normalize(value) for value in provider_people if _normalize(value)}
    candidate_set = {_normalize(value) for value in candidate_people if _normalize(value)}
    if not provider_set or not candidate_set:
        return None
    # Provider cast lists are usually shorter than TMDB's; overlap coefficient
    # avoids penalizing incomplete lists.
    return round(len(provider_set & candidate_set) / min(len(provider_set), len(candidate_set)), 4)


def _candidate_credits(
    item: dict[str, Any], media_type: str,
    search_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any] | None:
    """Fetch one credits payload for a shortlisted candidate."""
    tmdb_id = item.get("id")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        return None
    endpoint_type = "tv" if media_type == "series" else "movie"
    try:
        payload = search_fn(f"/{endpoint_type}/{tmdb_id}/credits", {})
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _candidate_details(
    item: dict[str, Any], media_type: str,
    search_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any] | None:
    """Fetch production-company metadata for a shortlisted candidate."""
    tmdb_id = item.get("id")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        return None
    endpoint_type = "tv" if media_type == "series" else "movie"
    try:
        payload = search_fn(f"/{endpoint_type}/{tmdb_id}", {"language": "de-DE"})
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None



def _candidate_season_episode_titles(
    item: dict[str, Any], provider_structure: dict[str, Any],
    search_fn: Callable[..., dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Fetch a small number of TMDB season pages for episode-title corroboration."""
    tmdb_id = item.get("id")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        return {}
    seasons = provider_structure.get("seasons")
    if not isinstance(seasons, list):
        return {}
    season_numbers = []
    for season in seasons:
        if not isinstance(season, dict):
            continue
        raw_number = season.get("season_number")
        if isinstance(raw_number, bool):
            continue
        try:
            number = int(raw_number)
            # Reject fractional numeric types beyond float (e.g. Decimal) too.
            if not isinstance(raw_number, str) and raw_number != number:
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        if number > 0 and isinstance(season.get("episodes"), list):
            season_numbers.append(number)
    # The first and last numbered seasons give useful coverage without
    # turning identity resolution into a full-series metadata crawl.
    season_numbers = sorted(set(season_numbers))
    if len(season_numbers) > 2:
        season_numbers = [season_numbers[0], season_numbers[-1]]
    result: dict[str, list[dict[str, Any]]] = {}
    for number in season_numbers:
        try:
            payload = search_fn(
                f"/tv/{tmdb_id}/season/{number}", {"language": "en-US"}
            )
        except Exception:
            continue
        rows = payload.get("episodes") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            result[str(number)] = [row for row in rows if isinstance(row, dict)]
    return result


def _episode_title_similarity(
    provider_structure: dict[str, Any],
    candidate_episode_titles: dict[str, list[dict[str, Any]]] | None,
) -> float | None:
    """Compare episode titles season-by-season, tolerating merged source episodes."""
    if not isinstance(candidate_episode_titles, dict):
        return None

    generic_title = re.compile(
        r"^(?:episode|episod|ep|folge|part|chapter|kapitel|chap|ova|special|season|staffel|"
        r"series|s)\s*\d*$|^\d+$"
        r"|^(?:第\s*)?(?:\d+|[〇零一二三四五六七八九十百千万两廿卅卌壱弐参拾]+)\s*(?:話|话|回|集|期|章|部|巻|卷)$"
        r"|^(?:제\s*)?\d+\s*(?:화|편|회)$"
        r"|^(?:제\s*)?\d+\s*(?:화|편|회)$"
    )

    numbered_title_prefix = re.compile(
        r"^(?:episode|episod|ep|folge|part|chapter|kapitel|chap|season|staffel|series|s)\s*\d+\s+"
        r"|^第\s*(?:\d+|[〇零一二三四五六七八九十百千万两廿卅卌壱弐参拾]+)\s*(?:話|话|回|集|期|章|部|巻|卷)\s+"
        r"|^(?:제\s*)?\d+\s*(?:화|편|회)\s+"
    )

    def clean_rows(rows: Any, provider_side: bool) -> list[list[str]]:
        result = []
        for episode in rows or []:
            if not isinstance(episode, dict):
                continue
            keys = ("title", "title_original") if provider_side else ("name", "original_name")
            names = []
            for key in keys:
                raw_name = episode.get(key)
                if not isinstance(raw_name, str):
                    continue
                normalized_name = _normalize(raw_name)
                if normalized_name:
                    names.append(normalized_name)
            cleaned_names = []
            for name in names:
                if generic_title.fullmatch(re.sub(r"\s+", "", name)):
                    continue
                had_numbered_prefix = bool(numbered_title_prefix.match(name))
                name = numbered_title_prefix.sub("", name).strip()
                # Numbered headings can leave meaningless short words (e.g.
                # "Episode 1: A", "Episode 2: The", "Episode 3: Yes").
                # Do not treat these residues as identity evidence.
                residue = "".join(char for char in name.casefold() if char.isalnum())
                if had_numbered_prefix and len(residue) < 4:
                    continue
                if name and not generic_title.fullmatch(re.sub(r"\s+", "", name)):
                    cleaned_names.append(name)
            if cleaned_names:
                result.append(cleaned_names)
        return result

    def similarity(left: str, right: str) -> float:
        if left == right:
            return 1.0
        return difflib.SequenceMatcher(None, left, right).ratio()

    total_provider = 0
    total_candidate = 0
    total_matched_provider = 0
    total_matched_candidate = 0

    raw_seasons = provider_structure.get("seasons")
    if not isinstance(raw_seasons, list):
        return None
    seasons_by_number: dict[str, dict[str, Any]] = {}
    duplicate_seasons: set[str] = set()
    for season in raw_seasons:
        if not isinstance(season, dict):
            continue
        season_number = season.get("season_number")
        if isinstance(season_number, bool):
            continue
        try:
            parsed_season_number = int(season_number)
            if not isinstance(season_number, str) and season_number != parsed_season_number:
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        if parsed_season_number <= 0:
            continue
        season_key = str(parsed_season_number)
        if season_key in seasons_by_number:
            duplicate_seasons.add(season_key)
        else:
            seasons_by_number[season_key] = season
    # Duplicate season records are ambiguous: exclude the whole season instead
    # of allowing repeated rows to overweight its episode-title evidence.
    for season_key in duplicate_seasons:
        seasons_by_number.pop(season_key, None)

    for season_key, season in sorted(
        seasons_by_number.items(), key=lambda item: int(item[0])
    ):
        provider_rows = clean_rows(season.get("episodes"), True)
        candidate_rows = clean_rows(candidate_episode_titles.get(season_key), False)
        if not provider_rows or not candidate_rows:
            continue
        total_provider += len(provider_rows)
        total_candidate += len(candidate_rows)

        edges = []
        for p_index, p_names in enumerate(provider_rows):
            for c_index, c_names in enumerate(candidate_rows):
                score = max(
                    (similarity(left, right) for left in p_names for right in c_names),
                    default=0.0,
                )
                edges.append((score, p_index, (c_index,)))
                if c_index + 1 < len(candidate_rows):
                    joined_variants = [
                        " ".join((left, right))
                        for left in c_names
                        for right in candidate_rows[c_index + 1]
                    ]
                    merged_score = max(
                        (similarity(provider_name, joined)
                         for provider_name in p_names for joined in joined_variants),
                        default=0.0,
                    )
                    edges.append((merged_score, p_index, (c_index, c_index + 1)))

        used_provider: set[int] = set()
        used_candidate: set[int] = set()
        selected_merged_edges: list[tuple[int, tuple[int, ...]]] = []
        for score, p_index, c_indices in sorted(edges, reverse=True):
            if score < 0.78 or p_index in used_provider or any(
                index in used_candidate for index in c_indices
            ):
                continue
            used_provider.add(p_index)
            used_candidate.update(c_indices)
            if len(c_indices) > 1:
                selected_merged_edges.append((p_index, c_indices))

        def build_direct_matching(
            adjacency: dict[int, list[tuple[float, int]]],
        ) -> dict[int, int]:
            matching: dict[int, int] = {}

            def assign(provider_index: int, seen_candidates: set[int]) -> bool:
                for _, candidate_index in adjacency.get(provider_index, []):
                    if candidate_index in seen_candidates:
                        continue
                    seen_candidates.add(candidate_index)
                    previous_provider = matching.get(candidate_index)
                    if previous_provider is None or assign(
                        previous_provider, seen_candidates
                    ):
                        matching[candidate_index] = provider_index
                        return True
                return False

            provider_order = sorted(
                adjacency,
                key=lambda provider_index: max(
                    score for score, _ in adjacency[provider_index]
                ),
                reverse=True,
            )
            for provider_index in provider_order:
                assign(provider_index, set())
            return matching

        # Greedy merged matches can block two stronger one-to-one matches.
        # Evaluate both merge-first and direct-first strategies and retain the
        # one with the higher balanced coverage score.
        merged_provider_indices = {
            provider_index for provider_index, _ in selected_merged_edges
        }
        merged_candidate_indices = {
            candidate_index
            for _, candidate_indices in selected_merged_edges
            for candidate_index in candidate_indices
        }
        direct_adjacency: dict[int, list[tuple[float, int]]] = {}
        all_direct_adjacency: dict[int, list[tuple[float, int]]] = {}
        all_merged_edges: list[tuple[float, int, tuple[int, ...]]] = []
        for score, provider_index, candidate_indices in edges:
            if score < 0.78:
                continue
            if len(candidate_indices) == 1:
                all_direct_adjacency.setdefault(provider_index, []).append(
                    (score, candidate_indices[0])
                )
                if (
                    provider_index not in merged_provider_indices
                    and candidate_indices[0] not in merged_candidate_indices
                ):
                    direct_adjacency.setdefault(provider_index, []).append(
                        (score, candidate_indices[0])
                    )
            else:
                all_merged_edges.append((score, provider_index, candidate_indices))
        for adjacency in (direct_adjacency, all_direct_adjacency):
            for matches in adjacency.values():
                matches.sort(reverse=True)

        direct_matching = build_direct_matching(direct_adjacency)
        direct_first_matching = build_direct_matching(all_direct_adjacency)
        direct_first_provider_used = set(direct_first_matching.values())
        direct_first_candidate_used = set(direct_first_matching)
        direct_first_merged_edges: list[tuple[int, tuple[int, ...]]] = []
        for score, provider_index, candidate_indices in sorted(
            all_merged_edges, reverse=True
        ):
            if (
                provider_index not in direct_first_provider_used
                and not any(
                    index in direct_first_candidate_used for index in candidate_indices
                )
            ):
                direct_first_provider_used.add(provider_index)
                direct_first_candidate_used.update(candidate_indices)
                direct_first_merged_edges.append((provider_index, candidate_indices))

        merge_first_provider_matches = (
            len(selected_merged_edges) + len(direct_matching)
        )
        merge_first_candidate_matches = (
            sum(
                len(candidate_indices)
                for _, candidate_indices in selected_merged_edges
            ) + len(direct_matching)
        )
        direct_first_provider_matches = (
            len(direct_first_matching) + len(direct_first_merged_edges)
        )
        direct_first_candidate_matches = (
            len(direct_first_matching) + sum(
                len(candidate_indices)
                for _, candidate_indices in direct_first_merged_edges
            )
        )
        merge_first_score = min(
            merge_first_provider_matches / total_provider,
            merge_first_candidate_matches / total_candidate,
        )
        direct_first_score = min(
            direct_first_provider_matches / total_provider,
            direct_first_candidate_matches / total_candidate,
        )
        if direct_first_score > merge_first_score:
            matched_provider = direct_first_provider_matches
            matched_candidate = direct_first_candidate_matches
        else:
            matched_provider = merge_first_provider_matches
            matched_candidate = merge_first_candidate_matches
        total_matched_provider += matched_provider
        total_matched_candidate += matched_candidate

    if min(total_provider, total_candidate) < 3:
        return None
    return round(min(
        total_matched_provider / total_provider,
        total_matched_candidate / total_candidate,
    ), 4)


def _names_from_people(rows: Any, key: str = "name") -> list[str]:
    if not isinstance(rows, list):
        return []
    names = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get(key)
        if not isinstance(value, str):
            continue
        name = value.strip()
        if name:
            names.append(name)
    return names


def _normalize_company(value: Any) -> str:
    """Normalize legal suffixes without weakening company-name matching."""
    tokens = _normalize(value).split()
    legal_suffixes = {
        "inc", "incorporated", "ltd", "limited", "llc", "plc",
        "corp", "corporation", "co", "company", "gmbh",
    }
    while tokens and tokens[-1] in legal_suffixes:
        tokens.pop()
    return " ".join(tokens)


def _company_similarity(
    provider_companies: list[str], candidate_companies: list[str],
) -> float | None:
    """Compare studio names while ignoring common legal-entity suffixes."""
    provider_set = {
        _normalize_company(value) for value in provider_companies
        if _normalize_company(value)
    }
    candidate_set = {
        _normalize_company(value) for value in candidate_companies
        if _normalize_company(value)
    }
    if not provider_set or not candidate_set:
        return None
    return round(len(provider_set & candidate_set) / min(
        len(provider_set), len(candidate_set)
    ), 4)


def _country_similarity(provider_country: Any, candidate_details: dict[str, Any] | None) -> float | None:
    """Compare a provider country with TMDB production-country metadata."""
    if not isinstance(provider_country, str) or not isinstance(candidate_details, dict):
        return None
    source = _normalize(provider_country)
    if not source:
        return None
    source_code = COUNTRY_ALIASES.get(source, source)
    rows = candidate_details.get("production_countries")
    if not isinstance(rows, list):
        return None
    candidate_values: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_name = row.get("name")
        raw_code = row.get("iso_3166_1")
        name = _normalize(raw_name) if isinstance(raw_name, str) else ""
        code = _normalize(raw_code) if isinstance(raw_code, str) else ""
        if name:
            candidate_values.add(COUNTRY_ALIASES.get(name, name))
        if code:
            candidate_values.add(code)
    if not candidate_values:
        return None
    return 1.0 if source_code in candidate_values else 0.0


def _metadata_signal_scores(
    item: dict[str, Any], media_type: str, metadata: dict[str, Any],
    provider: str, search_fn: Callable[..., dict[str, Any]],
) -> dict[str, float | None]:
    """Compare optional provider credits/studio against TMDB, without penalizing gaps."""
    def valid_names(values: Any) -> list[str]:
        if not isinstance(values, list):
            return []
        return [value.strip() for value in values if isinstance(value, str) and value.strip()]

    directors = valid_names(metadata.get("directors"))
    actors = valid_names(metadata.get("actors"))

    # AniWorld sometimes mislabels production companies as actors (e.g. the
    # studio name is copied into the actor list). Remove exact company duplicates
    # from actor evidence; the studio signal is evaluated separately.
    studio = metadata.get("producer") if provider == "aniworld" else None
    if isinstance(studio, str) and studio.strip():
        actors = [
            actor for actor in actors
            if _normalize_company(actor) != _normalize_company(studio)
        ]
    country = metadata.get("country")
    # AniWorld metadata can contain a country (e.g. "Japan") in the actor
    # list. Such labels are not cast evidence and must not create a false
    # independent signal during movie/series type correction.
    if isinstance(country, str) and country.strip():
        country_norm = _normalize(country)
        country_code = COUNTRY_ALIASES.get(country_norm, country_norm)
        country_labels = {
            country_norm, country_code,
            *COUNTRY_ALIASES.keys(), *COUNTRY_ALIASES.values(),
        }
        actors = [
            actor for actor in actors
            if _normalize(actor) not in country_labels
        ]
    # AniWorld occasionally puts a country label into the studio field.
    # Treat an exact country/studio duplicate as missing studio metadata so it
    # cannot create a false corroboration mismatch.
    if (
        isinstance(studio, str) and isinstance(country, str)
        and _normalize_company(studio) == _normalize_company(country)
    ):
        studio = None
    studios = [studio] if isinstance(studio, str) and studio.strip() else []

    scores: dict[str, float | None] = {
        "actor_score": None, "director_score": None,
        "studio_score": None, "country_score": None,
    }
    if (actors or directors) and type(item.get("id")) is int:
        credits = _candidate_credits(item, media_type, search_fn)
        if credits is not None:
            scores["actor_score"] = _person_similarity(
                actors, _names_from_people(credits.get("cast"))
            ) if actors else None
            crew = credits.get("crew")
            director_rows = [
                person for person in crew
                if isinstance(person, dict) and person.get("job") == "Director"
            ] if isinstance(crew, list) else []
            director_names = _names_from_people(director_rows)
            scores["director_score"] = _person_similarity(
                directors, director_names
            ) if directors else None

    country = metadata.get("country")
    if studios or country:
        details = _candidate_details(item, media_type, search_fn)
        if studios:
            companies = _names_from_people(details.get("production_companies")) if details else []
            scores["studio_score"] = _company_similarity(studios, companies)
        if country:
            scores["country_score"] = _country_similarity(country, details)
    return scores


def _independent_corroboration_values(
    signals: dict[str, float | None], provider_metadata: dict[str, Any],
) -> list[float]:
    """Return corroboration scores without counting one person twice across roles."""
    values = []
    actor_score = signals.get("actor_score")
    director_score = signals.get("director_score")
    actors = provider_metadata.get("actors")
    directors = provider_metadata.get("directors")
    actors = actors if isinstance(actors, list) else []
    directors = directors if isinstance(directors, list) else []
    actor_names = {
        _normalize(name) for name in actors
        if isinstance(name, str) and _normalize(name)
    }
    director_names = {
        _normalize(name) for name in directors
        if isinstance(name, str) and _normalize(name)
    }
    shared_people = actor_names & director_names

    if actor_score is not None:
        values.append(actor_score)
    if director_score is not None:
        # Actor/director evidence is not independent when a person appears
        # in both provider lists; retain only the stronger role score.
        if shared_people:
            if actor_score is None:
                values.append(director_score)
            elif director_score > actor_score:
                values[values.index(actor_score)] = director_score
        else:
            values.append(director_score)

    studio_score = signals.get("studio_score")
    if studio_score is not None:
        values.append(studio_score)
    return values


def _description_similarity(provider_text: str, candidate_text: str) -> float | None:
    """Weak same-language synopsis overlap; never used to reject a candidate."""
    stop = {
        "aber", "alle", "auch", "auf", "aus", "bei", "das", "dass", "der", "die",
        "ein", "eine", "einer", "eines", "er", "es", "für", "hat", "im", "in",
        "ist", "mit", "nach", "nicht", "oder", "sich", "sie", "und", "von", "zu",
        "the", "and", "for", "from", "with", "this", "that", "into", "their", "they",
    }
    left = {word for word in _normalize(provider_text).split() if len(word) > 3 and word not in stop}
    right = {word for word in _normalize(candidate_text).split() if len(word) > 3 and word not in stop}
    if len(left) < 4 or len(right) < 4:
        return None
    return round(len(left & right) / min(len(left), len(right)), 4)


def _structure_comparison(
    provider_structure: dict[str, Any], candidate_details: dict[str, Any] | None,
    candidate_episode_titles: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Compare provider season/episode counts with TMDB; missing data stays neutral."""
    if not isinstance(provider_structure, dict) or not provider_structure.get("complete"):
        return {"status": "not_available", "score": None, "mismatch": False}
    if not isinstance(candidate_details, dict):
        return {"status": "not_available", "score": None, "mismatch": False}

    raw_counts = [
        provider_structure.get("episode_count"),
        provider_structure.get("season_count"),
        candidate_details.get("number_of_episodes"),
        candidate_details.get("number_of_seasons"),
    ]
    def integral_count(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        # Numeric objects must be exactly integral; int() alone truncates
        # Decimal/Fraction inputs even though JSON floats are checked elsewhere.
        if not isinstance(value, str) and value != parsed:
            return None
        return parsed

    parsed_counts = [integral_count(value) for value in raw_counts]
    if any(value is None for value in parsed_counts):
        return {"status": "not_available", "score": None, "mismatch": False}
    provider_episodes, provider_seasons, tmdb_episodes, tmdb_seasons = parsed_counts
    if min(provider_episodes, provider_seasons, tmdb_episodes, tmdb_seasons) < 1:
        return {"status": "not_available", "score": None, "mismatch": False}

    episode_delta = abs(provider_episodes - tmdb_episodes)
    episode_ratio = episode_delta / max(provider_episodes, tmdb_episodes)
    season_delta = abs(provider_seasons - tmdb_seasons)
    # A large episode-count contradiction is strong negative evidence. A small
    # discrepancy is common for specials, split cours and provider numbering.
    episode_mismatch = episode_delta >= max(5, int(max(provider_episodes, tmdb_episodes) * 0.25))
    season_mismatch = season_delta >= 2 and min(provider_seasons, tmdb_seasons) >= 2
    mismatch = episode_mismatch or season_mismatch

    provider_by_season = {}
    duplicate_provider_seasons = set()
    for season in provider_structure.get("seasons", []):
        if not isinstance(season, dict):
            continue
        raw_season_number = season.get("season_number")
        raw_episode_count = season.get("episode_count", 0)
        season_number = integral_count(raw_season_number)
        episode_count = integral_count(raw_episode_count)
        if season_number is None or episode_count is None:
            continue
        if season_number > 0 and episode_count >= 0:
            key = str(season_number)
            if key in provider_by_season:
                duplicate_provider_seasons.add(key)
                provider_by_season.pop(key, None)
            elif key not in duplicate_provider_seasons:
                provider_by_season[key] = episode_count
    tmdb_by_season = candidate_details.get("seasons")
    season_comparable = isinstance(tmdb_by_season, list) and bool(provider_by_season)
    season_detail_mismatch = False
    tmdb_map = {}
    duplicate_tmdb_seasons = set()
    if season_comparable:
        for season in tmdb_by_season:
            if not isinstance(season, dict):
                continue
            raw_season_number = season.get("season_number")
            raw_episode_count = season.get("episode_count", 0)
            season_number = integral_count(raw_season_number)
            episode_count = integral_count(raw_episode_count)
            if season_number is None or episode_count is None:
                continue
            if season_number > 0 and episode_count >= 0:
                key = str(season_number)
                if key in tmdb_map:
                    duplicate_tmdb_seasons.add(key)
                    tmdb_map.pop(key, None)
                elif key not in duplicate_tmdb_seasons:
                    tmdb_map[key] = episode_count
        shared = set(provider_by_season) & set(tmdb_map)
        if shared:
            season_detail_mismatch = any(
                abs(provider_by_season[key] - tmdb_map[key]) >= max(
                    5, int(max(provider_by_season[key], tmdb_map[key]) * 0.35)
                )
                for key in shared
            )
            mismatch = mismatch or season_detail_mismatch

    episode_title_score = _episode_title_similarity(
        provider_structure, candidate_episode_titles
    )
    count_score = round(max(0.0, 1.0 - episode_ratio * 0.5 - season_delta * 0.05), 4)
    structure_score = max(
        count_score,
        episode_title_score or 0.0,
    )
    return {
        "status": "mismatch" if mismatch else "match",
        "score": 0.0 if mismatch else structure_score,
        "episode_title_score": episode_title_score,
        "mismatch": mismatch,
        "provider": {"season_count": provider_seasons, "episode_count": provider_episodes,
                     "seasons": provider_by_season},
        "tmdb": {"season_count": tmdb_seasons, "episode_count": tmdb_episodes,
                 "seasons": tmdb_map},
        "episode_delta": episode_delta,
        "season_delta": season_delta,
        "season_detail_mismatch": season_detail_mismatch,
    }



def _infer_provider_season_mapping(
    provider_title: str,
    provider_structure: dict[str, Any] | None,
    tmdb_details: dict[str, Any] | None,
) -> dict[str, int]:
    """Infer local -> canonical season numbers only from a clear season-name match.

    This deliberately does not infer a mapping from season counts or numbering
    alone: those signals cannot distinguish separate franchise installments.
    """
    if not isinstance(provider_structure, dict) or not provider_structure.get("complete"):
        return {}
    if not isinstance(tmdb_details, dict):
        return {}
    provider_seasons = provider_structure.get("seasons")
    tmdb_seasons = tmdb_details.get("seasons")
    if not isinstance(provider_seasons, list) or not isinstance(tmdb_seasons, list):
        return {}

    targets = []
    for season in tmdb_seasons:
        if not isinstance(season, dict):
            continue
        number = season.get("season_number")
        name = season.get("name")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            continue
        normalized = _normalize(name)
        if normalized:
            targets.append((number, normalized, season.get("episode_count")))

    mapping: dict[int, int] = {}
    used_targets: set[int] = set()
    seen_local_numbers: set[int] = set()
    duplicate_local_numbers: set[int] = set()
    for season in provider_seasons:
        if not isinstance(season, dict):
            continue
        local_number = season.get("season_number")
        if isinstance(local_number, bool) or not isinstance(local_number, int) or local_number < 1:
            continue
        if local_number in seen_local_numbers:
            duplicate_local_numbers.add(local_number)
            continue
        seen_local_numbers.add(local_number)
        # A season-specific provider label takes precedence; otherwise a
        # single-season page's title can identify its corresponding TMDB season.
        label = season.get("name") or season.get("title")
        if not isinstance(label, str) or not label.strip():
            if len(provider_seasons) != 1:
                continue
            label = provider_title
        normalized_label = _normalize(label)
        if not normalized_label:
            continue

        scored = []
        for number, normalized_name, tmdb_count in targets:
            score = 1.0 if normalized_label == normalized_name else _similarity_ratio(
                normalized_label, normalized_name
            )
            raw_count = season.get("episode_count")
            if (isinstance(raw_count, int) and not isinstance(raw_count, bool)
                    and isinstance(tmdb_count, int) and not isinstance(tmdb_count, bool)
                    and raw_count > 0 and tmdb_count > 0):
                delta = abs(raw_count - tmdb_count)
                if delta > max(3, int(max(raw_count, tmdb_count) * 0.35)):
                    score -= 0.15
            scored.append((score, number))
        scored.sort(reverse=True)
        if not scored:
            continue
        best_score, best_number = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        if best_score < 0.94 or best_score - runner_up < 0.10:
            continue
        if best_number in used_targets:
            continue
        # Reserve identity mappings too. Otherwise a second local season
        # could incorrectly claim the same canonical season.
        used_targets.add(best_number)
        if local_number != best_number:
            mapping[local_number] = best_number

    # Duplicate local season numbers make the provider structure ambiguous;
    # never persist a partial mapping that could hide the collision.
    if duplicate_local_numbers:
        return {}
    return mapping

def _is_short_ambiguous_title(value: str) -> bool:
    normalized = _normalize(value)
    words = normalized.split()
    # Short, single-word titles are common collisions; even exact matches
    # need year plus independent metadata before automatic identity assignment.
    return len(words) == 1 and len(normalized) <= 6


def _year_within_rescue_tolerance(provider_year: int | None, candidate_year: int | None) -> bool:
    """Treat small release-year discrepancies as compatible rescue evidence."""
    return (
        provider_year is not None and candidate_year is not None
        and abs(provider_year - candidate_year) <= RESCUE_YEAR_TOLERANCE
    )


def _structure_and_metadata_rescue(
    *, title_score: float, exact_year: bool,
    actor_score: float | None, structure: dict[str, Any] | None,
) -> bool:
    """Allow strong year + cast + episode structure to rescue a fuzzy title."""
    return (
        title_score >= 0.50
        and exact_year
        and actor_score is not None
        and actor_score >= 0.85
        and isinstance(structure, dict)
        and structure.get("status") == "match"
        and not structure.get("mismatch")
    )


def _candidate_score(
    provider_title: str, provider_year: int | None,
    item: dict[str, Any], media_type: str,
    provider_genres: list[str] | None = None,
    genre_map: dict[int, str] | None = None,
) -> float:
    title_score = _title_similarity(provider_title, item, media_type)
    if title_score <= 0:
        return 0.0
    # Year is applied only during ranking below, not to the candidate's
    # confidence score. Provider years can be unreliable (especially AniWorld).
    score = title_score
    genre_score = (
        _genre_similarity(provider_genres or [], item, genre_map or {})
        if provider_genres and genre_map else None
    )
    # Genre can only be a weak positive tie-breaker. A mismatch is neutral:
    # provider genre taxonomies are incomplete and often not comparable.
    if genre_score is not None:
        score += max(0.0, genre_score - 0.5) * 0.01
    return round(max(0.0, min(1.0, score)), 4)


def _wikidata_imdb_id(
    wikidata_id: str,
    *,
    fetch_fn: Callable[[str], dict[str, Any]] | None = None,
) -> str | None:
    """Resolve a Wikidata item to IMDb via its P345 identifier, when available."""
    identifier = str(wikidata_id or "").strip()
    if not re.fullmatch(r"Q[1-9]\d*", identifier):
        return None
    try:
        if fetch_fn is not None:
            payload = fetch_fn(identifier)
        else:
            request = Request(
                f"{WIKIDATA_ENTITY_BASE}/{identifier}.json",
                headers={"Accept": "application/json",
                         "User-Agent": "GermanScraperStremioX/1.0 (identity resolution)"},
            )
            with urlopen(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
        entity = payload.get("entities", {}).get(identifier, {})
        claims = entity.get("claims", {}).get("P345", [])
        for claim in claims:
            value = (
                claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                if isinstance(claim, dict) else None
            )
            if isinstance(value, str) and IMDB_ID_RE.fullmatch(value):
                return value
    except Exception:
        logger.debug("Wikidata IMDb lookup failed for %s", identifier, exc_info=True)
    return None


def _coverage_decision(
    *, score: float, margin: float, title_score: float,
    metadata_score: float | None, exact_or_near_year: bool,
) -> dict[str, Any]:
    """Classify a candidate for opt-in coverage-first assignment."""
    independent_metadata = metadata_score is not None and metadata_score >= 0.45
    meaningful_evidence = independent_metadata or (
        exact_or_near_year and title_score >= 0.78
    )
    if score >= 0.94 and margin >= 0.08:
        band, decision = "high", "assign"
    elif score >= 0.82 and margin >= 0.04 and (
        title_score >= 0.78 or independent_metadata
    ):
        band, decision = "medium", "assign"
    elif score >= 0.72 and margin >= 0.02 and meaningful_evidence:
        band, decision = "low", "assign"
    else:
        band = "low" if score < 0.82 else "medium"
        decision = "review"
    return {
        "confidence_band": band,
        "decision": decision,
        "uncertain": band != "high",
        "evidence": {
            "independent_metadata": independent_metadata,
            "exact_or_near_year": bool(exact_or_near_year),
            "meaningful_evidence": meaningful_evidence,
        },
    }


def find_tmdb_match(
    record: dict[str, Any],
    *,
    search_fn: Callable[..., dict[str, Any]] = _tmdb_get,
    genre_map: dict[int, str] | None = None,
    wikidata_lookup_fn: Callable[[str], dict[str, Any]] | None = None,
    decision_mode: str = "legacy",
) -> dict[str, Any]:
    """Return a TMDB candidate under the selected decision policy; does not write."""
    if decision_mode not in {"legacy", "coverage"}:
        return {"status": "invalid", "reason": f"Unsupported decision mode: {decision_mode}"}
    media_type = record.get("media_type")
    if media_type not in {"movie", "series"}:
        return {"status": "invalid", "reason": "Unsupported media type"}

    raw_provider_title = record.get("provider_title")
    if raw_provider_title is None:
        return {"status": "no_match", "reason": "Provider title is empty"}
    if not isinstance(raw_provider_title, str):
        return {"status": "no_match", "reason": "Provider title is not a string"}
    provider_title = raw_provider_title.strip()
    if not provider_title:
        return {"status": "no_match", "reason": "Provider title is empty"}

    # Memoize identical TMDB requests for this one title resolution. Some
    # candidates need details both for metadata corroboration and structure
    # checks; keep the cache local to avoid stale cross-title evidence.
    single_request_cache: dict[str, dict[str, Any]] = {}
    raw_search_fn = search_fn

    def cached_search(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        key = json.dumps([path, params or {}], sort_keys=True, ensure_ascii=False, default=str)
        if key not in single_request_cache:
            single_request_cache[key] = raw_search_fn(path, params)
        return copy.deepcopy(single_request_cache[key])

    search_fn = cached_search
    provider_year = _coerce_year(record.get("year"))
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    provider_aliases = metadata.get("alternative_titles")
    provider_aliases = (
        [value.strip() for value in provider_aliases if isinstance(value, str) and value.strip()]
        if isinstance(provider_aliases, list) else []
    )
    if str(record.get("provider") or "").strip().lower() == "aniworld":
        curated_aliases = VERIFIED_ANIWORLD_TITLE_ALIASES.get(_normalize(provider_title), [])
        provider_aliases.extend(value for value in curated_aliases if value not in provider_aliases)
    provider_genres = metadata.get("provider_genres")
    if not isinstance(provider_genres, list):
        provider_genres = []
    provider = str(record.get("provider") or "")
    if provider == "aniworld" and metadata.get("multi_movie_collection"):
        return {
            "status": "ambiguous",
            "reason": (
                "The AniWorld page contains multiple independent film parts; "
                "one page-level IMDb identity would incorrectly merge them"
            ),
            "multi_movie_collection": True,
            "diagnostics": {
                "provider_title": provider_title,
                "provider_year": provider_year,
                "provider_structure": metadata.get("provider_structure"),
                "movie_collection_count": metadata.get("movie_collection_count"),
            },
        }
    if provider_genres and genre_map is None:
        genre_endpoint = "/genre/tv/list" if media_type == "series" else "/genre/movie/list"
        try:
            genre_payload = search_fn(genre_endpoint, {"language": "de-DE"})
            genre_map = {}
            genre_rows = genre_payload.get("genres")
            if isinstance(genre_rows, list):
                for item in genre_rows:
                    if not isinstance(item, dict):
                        continue
                    genre_id = item.get("id")
                    name = item.get("name")
                    if type(genre_id) is int and genre_id > 0 and isinstance(name, str) and name.strip():
                        genre_map[genre_id] = name.strip()
        except Exception:
            # Genre metadata is supplemental; matching can still use title and year.
            genre_map = {}

    endpoint_type = "tv" if media_type == "series" else "movie"
    search_path = f"/search/{endpoint_type}"
    search_attempts: list[dict[str, Any]] = []
    raw_candidates: dict[int, dict[str, Any]] = {}
    anonymous_candidates: list[dict[str, Any]] = []

    # Search the bounded primary/alias/cleanup query set in German first.
    # If those results do not contain a strong title match, repeat the same
    # bounded set in English; unrelated German candidates are not sufficient
    # reason to suppress the fallback.
    query_variants = _search_query_variants(provider_title, provider_aliases)
    languages = ["de-DE"]
    try:
        for query in query_variants:
            response = search_fn(search_path, {
                "query": query, "include_adult": "false", "language": "de-DE",
            })
            results = response.get("results")
            results = results if isinstance(results, list) else []
            search_attempts.append({
                "query": query, "language": "de-DE", "result_count": len(results),
            })
            for item in results:
                if not isinstance(item, dict):
                    continue
                tmdb_id = item.get("id")
                if type(tmdb_id) is int and tmdb_id > 0:
                    _merge_search_candidate(raw_candidates, item, query, media_type)
                else:
                    anonymous_candidates.append(dict(item))
        # German search results can exist but still be unrelated. In that case
        # also search in English instead of treating any result as a successful
        # search. This is especially important for international anime titles.
        best_german_score = max(
            (_provider_title_similarity(provider_title, provider_aliases, item, media_type)
             for item in list(raw_candidates.values()) + anonymous_candidates),
            default=0.0,
        )
        # Search one additional page for the primary title when page one is
        # weak. This bounded discovery step helps recover buried exact matches
        # without multiplying requests across every query variant.
        if best_german_score < MIN_TITLE_SCORE_WITH_YEAR and query_variants:
            # Page two is useful when TMDB buries an exact title among noisy
            # results. Expand the primary and one distinct cleanup/alias query,
            # but keep discovery bounded to at most two extra requests.
            primary_query = query_variants[0]
            normalized_aliases = {_normalize(alias) for alias in provider_aliases if _normalize(alias)}
            alias_queries = [
                query for query in query_variants[1:]
                if _normalize(query) in normalized_aliases
            ]
            # Alias spellings often carry the crucial romanization/translation.
            # For the German-language page-two retry, prefer a Latin spelling
            # when available; the original-script alias was already searched on
            # page one and remains available to the later English/year searches.
            page_two_alias = next(
                (query for query in alias_queries
                 if any(
                     char.isalpha()
                     and unicodedata.name(char, "").startswith("LATIN")
                     for char in query
                 )),
                alias_queries[0] if alias_queries else None,
            )
            page_two_queries = list(dict.fromkeys(
                [primary_query] + (
                    [page_two_alias] if page_two_alias else query_variants[1:2]
                )
            ))
            for query in page_two_queries:
                response = search_fn(search_path, {
                    "query": query, "include_adult": "false",
                    "language": "de-DE", "page": 2,
                })
                results = response.get("results")
                results = results if isinstance(results, list) else []
                search_attempts.append({
                    "query": query, "language": "de-DE", "page": 2,
                    "result_count": len(results),
                })
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    tmdb_id = item.get("id")
                    if type(tmdb_id) is int and tmdb_id > 0:
                        _merge_search_candidate(raw_candidates, item, query, media_type)
                    else:
                        anonymous_candidates.append(dict(item))
        # Re-evaluate after page two: it may have supplied a strong exact
        # match, making the English fallback unnecessary.
        best_german_score = max(
            (_provider_title_similarity(provider_title, provider_aliases, item, media_type)
             for item in list(raw_candidates.values()) + anonymous_candidates),
            default=0.0,
        )
        if best_german_score < MIN_TITLE_SCORE_WITH_YEAR:
            languages.append("en-US")
            for query in query_variants:
                response = search_fn(search_path, {
                    "query": query, "include_adult": "false", "language": "en-US",
                })
                results = response.get("results")
                results = results if isinstance(results, list) else []
                search_attempts.append({
                    "query": query, "language": "en-US", "result_count": len(results),
                })
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    tmdb_id = item.get("id")
                    if type(tmdb_id) is int and tmdb_id > 0:
                        _merge_search_candidate(raw_candidates, item, query, media_type)
                    else:
                        anonymous_candidates.append(dict(item))
            # The English first page can also bury an exact title. Retry only
            # the primary query on page two when all English page-one results
            # remain weak; this adds at most one request and keeps the fallback
            # bounded independently of the alias list.
            best_english_score = max(
                (_provider_title_similarity(provider_title, provider_aliases, item, media_type)
                 for item in list(raw_candidates.values()) + anonymous_candidates),
                default=0.0,
            )
            if best_english_score < MIN_TITLE_SCORE_WITH_YEAR and query_variants:
                primary_query = query_variants[0]
                response = search_fn(search_path, {
                    "query": primary_query, "include_adult": "false",
                    "language": "en-US", "page": 2,
                })
                results = response.get("results")
                results = results if isinstance(results, list) else []
                search_attempts.append({
                    "query": primary_query, "language": "en-US",
                    "page": 2, "result_count": len(results),
                })
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    tmdb_id = item.get("id")
                    if type(tmdb_id) is int and tmdb_id > 0:
                        _merge_search_candidate(raw_candidates, item, primary_query, media_type)
                    else:
                        anonymous_candidates.append(dict(item))
        # If ordinary title searches miss the candidate (or return only weak
        # title matches), use TMDB's year filter as a discovery aid. Search a
        # small +/-2-year window rather than treating AniWorld's year as exact:
        # provider dates can be off by a year or two. The year remains a ranking
        # signal later; it never hard-excludes candidates.
        best_discovered_title = max(
            (_provider_title_similarity(provider_title, provider_aliases, item, media_type)
             for item in list(raw_candidates.values()) + anonymous_candidates),
            default=0.0,
        )
        if provider_year is not None and best_discovered_title < MIN_TITLE_SCORE_WITH_YEAR:
            year_key = "first_air_date_year" if media_type == "series" else "year"
            discovery_queries = list(dict.fromkeys(
                query for query in query_variants
                if _normalize(query) != _normalize(provider_title)
            ))[:2]
            if not discovery_queries:
                discovery_queries = [provider_title]
            # Search the primary title across nearby years, then spend the final
            # bounded request on an exact-year provider alias when one exists.
            # This replaces the least useful outer year offset, preserving the
            # previous five-request budget while improving romanized/translated hits.
            primary_query = query_variants[0] if query_variants else provider_title
            normalized_aliases = {_normalize(alias) for alias in provider_aliases if _normalize(alias)}
            # Spend the bounded year-search budget on distinct title identities:
            # three nearby-year searches for the primary label, then exact-year
            # searches for up to two provider aliases. Alias spellings (often
            # romanized, translated, or official Japanese titles) can discover a
            # candidate that fuzzy scoring cannot see in ordinary search results.
            year_discovery_plan = [(primary_query, offset) for offset in (0, -1, 1)]
            alias_year_queries = [
                query for query in query_variants
                if _normalize(query) in normalized_aliases
                and _normalize(query) != _normalize(primary_query)
            ]
            for query in alias_year_queries[:2]:
                year_discovery_plan.append((query, 0))
            # If no distinct aliases are available, retain the wider year
            # coverage rather than wasting the final slots on duplicate queries.
            if not alias_year_queries:
                year_discovery_plan.extend(
                    (primary_query, offset) for offset in (-2, 2)
            )
            for query, year_offset in year_discovery_plan:
                search_year = provider_year + year_offset
                response = search_fn(search_path, {
                    "query": query, year_key: search_year,
                    "include_adult": "false", "language": "en-US",
                })
                results = response.get("results")
                results = results if isinstance(results, list) else []
                search_attempts.append({
                    "query": query, "language": "en-US",
                    "year_filter": search_year, "result_count": len(results),
                })
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    tmdb_id = item.get("id")
                    if type(tmdb_id) is int and tmdb_id > 0:
                        _merge_search_candidate(raw_candidates, item, query, media_type)
                    else:
                        anonymous_candidates.append(dict(item))
    except (TMDBAPIError, TMDBConfigurationError) as exc:
        return {"status": "error", "reason": str(exc)}
    except Exception as exc:
        return {"status": "error", "reason": f"Search failed: {type(exc).__name__}"}

    all_candidates = list(raw_candidates.values()) + anonymous_candidates
    # Keep the empty-result case flowing into the conservative fallback below:
    # AniWorld sometimes labels standalone films as series, so an empty TV
    # search must not prevent a movie lookup. Other providers retain the normal
    # no-candidate result without probing the movie endpoint.

    # TMDB's main/original title may not match the provider label. Check
    # alternative titles for a bounded shortlist before rejecting candidates.
    # Title scoring repeatedly normalizes the same candidate variants. Cache per
    # candidate object for this resolution only; alternative titles are complete
    # before this point and candidates are not mutated during scoring.
    title_match_cache: dict[int, tuple[float, str | None]] = {}

    def cached_title_match(item: dict[str, Any]) -> tuple[float, str | None]:
        key = id(item)
        if key not in title_match_cache:
            title_match_cache[key] = _best_provider_title_match(
                provider_title, provider_aliases, item, media_type
            )
        return title_match_cache[key]


    def cached_title_similarity(item: dict[str, Any]) -> float:
        return cached_title_match(item)[0]


    # Evaluate each candidate title once while ordering the initial shortlist.
    # Reuse these scores below instead of running the same cached lookup again.
    scored_candidates = [
        (item, cached_title_similarity(item))
        for item in all_candidates
    ]
    scored_candidates.sort(key=lambda pair: pair[1], reverse=True)
    preliminary = [item for item, _score in scored_candidates]
    initial_title_scores = [score for _item, score in scored_candidates]
    initial_best = initial_title_scores[0] if initial_title_scores else 0.0
    initial_second = initial_title_scores[1] if len(initial_title_scores) > 1 else 0.0
    exact_leader_year = _year_from_result(preliminary[0], media_type) if preliminary else None
    requested_year = _coerce_year(record.get("year"))
    exact_leader_year_compatible = (
        requested_year is None
        or exact_leader_year is None
        or abs(exact_leader_year - requested_year) <= 1
    )
    clear_exact_leader = (
        initial_best >= 0.99
        and exact_leader_year_compatible
        and (len(initial_title_scores) == 1 or initial_best - initial_second >= 0.08)
    )
    # When a unique exact title already leads, alternative-title calls for
    # weaker candidates cannot improve the decision and only add API traffic.
    if not clear_exact_leader:
        alias_query_set = {_normalize(alias) for alias in provider_aliases if _normalize(alias)}
        alias_discovered = [
            item for item in preliminary
            if alias_query_set.intersection(
                {_normalize(query) for query in item.get("_matched_queries", [])}
            )
        ]
        alias_extra = [
            item for item in alias_discovered if item not in preliminary[:20]
        ][:5]
        alternative_title_shortlist = preliminary[:20] + alias_extra
        for item in alternative_title_shortlist:
            tmdb_id = item.get("id")
            if type(tmdb_id) is not int or tmdb_id <= 0:
                continue
            # The initial ranking already computed this title score.
            if cached_title_similarity(item) >= MIN_TITLE_SCORE_WITH_YEAR:
                continue
            try:
                aliases_payload = search_fn(
                    f"/{endpoint_type}/{tmdb_id}/alternative_titles", {}
                )
                item["_alternative_titles"] = _alternative_title_values(aliases_payload)
            except Exception as exc:
                item["_alternative_titles_error"] = type(exc).__name__

    # Alternative titles may have changed candidate relevance. Re-rank before
    # bounded metadata/structure checks so alias-rescued candidates are not
    # excluded by their initial title position.
    title_match_cache.clear()
    preliminary.sort(key=cached_title_similarity, reverse=True)
    best_preliminary_title = cached_title_similarity(preliminary[0]) if preliminary else 0.0
    second_preliminary_title = cached_title_similarity(preliminary[1]) if len(preliminary) > 1 else 0.0
    uncertain_shortlist = (
        best_preliminary_title < 0.99
        or (len(preliminary) > 1 and best_preliminary_title - second_preliminary_title < 0.08)
    )

    # Fetch corroborating metadata only when the title evidence is uncertain.
    # A unique near-exact title can be resolved without credits/company API
    # calls, while weak or close candidates still get the bounded shortlist.
    metadata_scores: dict[int, dict[str, float | None]] = {}
    if uncertain_shortlist or media_type == "movie":
        for item in preliminary[:10]:
            tmdb_id = item.get("id")
            if type(tmdb_id) is int and tmdb_id > 0:
                metadata_scores[tmdb_id] = _metadata_signal_scores(
                    item, media_type, metadata, provider, search_fn
                )

    provider_structure = metadata.get("provider_structure")
    provider_description = str(record.get("description") or metadata.get("description") or "").strip()
    structure_scores: dict[int, dict[str, Any]] = {}
    description_scores: dict[int, float | None] = {}
    if uncertain_shortlist and (
        (media_type == "series" and isinstance(provider_structure, dict) and provider_structure.get("complete"))
        or provider_description
    ):
        for item in preliminary[:5]:
            tmdb_id = item.get("id")
            if type(tmdb_id) is not int or tmdb_id <= 0:
                continue
            details = _candidate_details(item, media_type, search_fn)
            if media_type == "series" and isinstance(provider_structure, dict) and provider_structure.get("complete"):
                season_titles = {}
                provider_seasons = provider_structure.get("seasons") or []
                has_episode_names = any(
                    isinstance(season, dict) and any(
                        isinstance(episode, dict) and (
                            episode.get("title") or episode.get("title_original")
                        )
                        for episode in season.get("episodes", []) or []
                    )
                    for season in provider_seasons
                )
                # Episode titles are independent evidence. A failed TMDB
                # details request must not suppress the season-page lookup;
                # only a confirmed aggregate structure mismatch makes that
                # extra request unnecessary.
                confirmed_structure_mismatch = bool(
                    details and _structure_comparison(provider_structure, details).get("mismatch")
                )
                if has_episode_names and not confirmed_structure_mismatch:
                    season_titles = _candidate_season_episode_titles(
                        item, provider_structure, search_fn
                    )
                structure_scores[tmdb_id] = _structure_comparison(
                    provider_structure, details, season_titles
                )
            overview = str((details or {}).get("overview") or "").strip()
            description_scores[tmdb_id] = _description_similarity(provider_description, overview)
    def scores_for(item: dict[str, Any]) -> dict[str, float | None]:
        tmdb_id = item.get("id")
        return metadata_scores.get(tmdb_id, {}) if type(tmdb_id) is int else {}

    corroboration_cache: dict[int, tuple[list[float], float | None]] = {}

    def corroboration_values(item: dict[str, Any]) -> list[float]:
        tmdb_id = item.get("id")
        if type(tmdb_id) is int and tmdb_id in corroboration_cache:
            return corroboration_cache[tmdb_id][0]
        signals = scores_for(item)
        # Genres are useful for ranking, but not strong enough to independently
        # rescue a weak title match. Actor/director overlaps are deduplicated.
        values = _independent_corroboration_values(signals, metadata)
        average = round(sum(values) / len(values), 4) if values else None
        if type(tmdb_id) is int:
            corroboration_cache[tmdb_id] = (values, average)
        return values

    def corroboration_score(item: dict[str, Any]) -> float | None:
        values = corroboration_values(item)
        tmdb_id = item.get("id")
        if type(tmdb_id) is int and tmdb_id in corroboration_cache:
            return corroboration_cache[tmdb_id][1]
        return round(sum(values) / len(values), 4) if values else None

    candidates: list[tuple[float, dict[str, Any], float, int | None, float | None]] = []
    rejected_diagnostics = []
    for item in preliminary[:20]:
        title_score, matched_title = cached_title_match(item)
        independent_signals = corroboration_values(item)
        strong_signal_count = sum(value >= 0.85 for value in independent_signals)
        independent_average = corroboration_score(item)
        strong_metadata = (
            strong_signal_count >= 2
            and independent_average is not None
            and independent_average >= 0.85
        )
        suffix_score, suffix_title, suffix_kind = _format_suffix_match(
            provider_title, item, media_type
        )
        suffix_variant = suffix_score >= 0.99
        candidate_year = _year_from_result(item, media_type)
        exact_year = provider_year is not None and candidate_year == provider_year
        # A reliable exact year plus one strong independent credit/company
        # match may rescue a translated or slightly different title. This is
        # deliberately stricter than year-only matching and still requires
        # the global runner-up margin below.
        structure = structure_scores.get(item.get("id"), {
            "status": "not_available", "score": None, "mismatch": False,
        })
        year_supported = (
            exact_year and title_score >= 0.70
            and any(value >= 0.85 for value in independent_signals)
        )
        structure_metadata_supported = _structure_and_metadata_rescue(
            title_score=title_score,
            exact_year=_year_within_rescue_tolerance(provider_year, candidate_year),
            actor_score=scores_for(item).get("actor_score"),
            structure=structure,
        )
        # A trailing format label is weaker evidence than a title match. Accept
        # it only when the year agrees and at least one independent metadata
        # signal corroborates it, or when two independent metadata signals do.
        suffix_supported = suffix_variant and (
            strong_metadata or (exact_year and strong_signal_count >= 1
                                and (independent_average or 0) >= 0.85)
        )
        structure_review_candidate = False
        if structure.get("mismatch"):
            structural_row = {
                "tmdb_id": item.get("id"),
                "title": (item.get("name") if media_type == "series" else item.get("title")) or "",
                "title_score": title_score,
                "candidate_year": candidate_year,
                "structure": structure,
                "review_eligible": (
                    title_score >= 0.70
                    and (exact_year or strong_metadata or suffix_supported or year_supported)
                ),
                "rejection": "provider_tmdb_episode_structure_mismatch",
            }
            rejected_diagnostics.append(structural_row)
            # Episode counts can be incomplete or differently grouped across
            # providers. Keep candidates with a strong title plus year or
            # independent corroboration in the ranking; the mismatch receives
            # a confidence penalty later instead of an unconditional review-only cap.
            structure_review_candidate = (
                title_score >= 0.70
                and (
                    exact_year or strong_metadata or suffix_supported or year_supported
                    # Coverage-first treats structure as ranking evidence, not
                    # an automatic gate: a strong title match may proceed to
                    # the confidence-band policy and receive the mismatch penalty.
                    or (decision_mode == "coverage" and title_score >= 0.78)
                )
            )
            if not structure_review_candidate:
                continue
        if (
            title_score < MIN_TITLE_SCORE_WITH_YEAR
            and not strong_metadata and not suffix_supported and not year_supported
            and not structure_review_candidate
            and not structure_metadata_supported
        ):
            rejected_diagnostics.append({
                "tmdb_id": item.get("id"),
                "title": (item.get("name") if media_type == "series" else item.get("title")) or "",
                "original_title": (
                    item.get("original_name") if media_type == "series"
                    else item.get("original_title")
                ),
                "alternative_titles": item.get("_alternative_titles") or [],
                "title_score": title_score,
                "candidate_year": candidate_year,
                "closest_title": matched_title,
                "matched_queries": item.get("_matched_queries") or [],
                "metadata_signals": scores_for(item),
                "rejection": (
                    "insufficient_title_or_independent_metadata_evidence"
                    if (
                        metadata.get("actors")
                        or metadata.get("directors")
                        or (provider == "aniworld" and metadata.get("producer"))
                    )
                    else "below_title_similarity_threshold"
                ),
            })
            continue

        base_score = max(
            _candidate_score(
                provider_title, provider_year, item, media_type, provider_genres, genre_map
            ),
            title_score,
        )
        if (strong_metadata or suffix_supported or year_supported or structure_metadata_supported) and (
            title_score < MIN_TITLE_SCORE_WITH_YEAR or suffix_supported
        ):
            # Metadata-rescued and format-suffix candidates must clear a high
            # evidence floor; the separate margin check protects against ties.
            evidence = corroboration_score(item) or 0.85
            base_score = max(base_score, min(0.97, 0.94 + (evidence - 0.85) * 0.2))
        genre_score = (
            _genre_similarity(provider_genres, item, genre_map or {})
            if provider_genres and genre_map else None
        )
        candidates.append((base_score, item, title_score, candidate_year, genre_score))

    # Provider year (especially AniWorld's) remains diagnostic only: it never
    # excludes a candidate. Strong metadata corroboration is provider-neutral.
    structural_rejection = any(
        isinstance(row, dict)
        and row.get("rejection") == "provider_tmdb_episode_structure_mismatch"
        and row.get("review_eligible")
        for row in rejected_diagnostics
    )
    # A complete AniWorld structure with exactly one episode is a strong format
    # hint, but not a movie identity by itself (specials/OVAs can also be one
    # episode). Probe TMDB movies even when a plausible TV candidate exists.
    single_episode_aniworld_series = (
        provider == "aniworld"
        and media_type == "series"
        and isinstance(provider_structure, dict)
        # Even partial provider structure can reveal a single listed episode.
        # This is only a discovery trigger for movie probing; it is not enough
        # evidence to change the media type.
        and type(provider_structure.get("episode_count")) is int
        and provider_structure.get("episode_count") == 1
    )
    # A rejected structural candidate must not trigger the movie/type-correction
    # path when another TV candidate already passed the normal identity checks.
    # Structure mismatches only trigger fallback probing when no TV candidate survived.
    if not candidates or single_episode_aniworld_series:
        diagnostics = {
            "provider_title": provider_title, "provider_year": provider_year,
            "provider_genres": provider_genres,
            "search_attempts": search_attempts,
            "tmdb_result_count": len(all_candidates),
            "title_compatible_candidates": 0,
            "candidates": rejected_diagnostics,
        }
        # A series candidate rejected by episode structure can actually be a
        # feature film incorrectly exposed as a one-episode season. Probe the
        # movie endpoint only in this specific case. A type correction requires
        # exact year, a high-confidence movie match and multiple metadata signals.
        empty_aniworld_series_search = provider == "aniworld" and not all_candidates
        if media_type == "series" and provider == "aniworld":
            # AniWorld sometimes returns a TV search result that is unrelated or
            # too weak to pass the conservative series checks, while the entry
            # itself is actually a film. Probe the movie endpoint whenever the
            # series candidates all fail verification—not only when TV search is
            # empty or episode structure explicitly mismatches. The result is
            # still gated by the exact-year + independent-signal checks below;
            # weak movie evidence becomes a type-conflict review, never a match.
            alternate_record = dict(record)
            alternate_record["media_type"] = "movie"
            alternate = find_tmdb_match(
                alternate_record, search_fn=search_fn, genre_map=None,
                wikidata_lookup_fn=wikidata_lookup_fn,
                decision_mode=decision_mode,
            )
            alternate_diagnostics = (
                alternate.get("diagnostics")
                if isinstance(alternate.get("diagnostics"), dict) else {}
            )
            alternate_rows = alternate_diagnostics.get("candidates")
            alternate_rows = alternate_rows if isinstance(alternate_rows, list) else []
            plausible_rejected_movie = next((
                row for row in alternate_rows
                if isinstance(row, dict)
                and float(row.get("title_score") or 0) >= 0.70
                and (
                    provider_year is None
                    or row.get("candidate_year") == provider_year
                )
            ), None)
            if alternate.get("status") in {"matched", "identified", "ambiguous"} or plausible_rejected_movie:
                diagnostics["alternate_movie_candidate"] = {
                    "status": alternate.get("status"),
                    "tmdb_id": alternate.get("tmdb_id") or (
                        plausible_rejected_movie.get("tmdb_id") if plausible_rejected_movie else None
                    ),
                    "title": alternate.get("candidate_title") or (
                        plausible_rejected_movie.get("title") if plausible_rejected_movie else None
                    ),
                    "year": alternate.get("candidate_year") or (
                        plausible_rejected_movie.get("candidate_year") if plausible_rejected_movie else None
                    ),
                    "score": alternate.get("score"),
                    "margin": alternate.get("margin"),
                    "rejection": plausible_rejected_movie.get("rejection") if plausible_rejected_movie else None,
                    "diagnostics": alternate_diagnostics,
                }

                # Correct a mistaken AniWorld series classification only when
                # the alternate movie is independently and strongly verified.
                # Exact year plus at least two independent metadata signals
                # prevents title-only/franchise-level guesses from changing type.
                movie_rows = alternate_diagnostics.get("candidates")
                movie_rows = movie_rows if isinstance(movie_rows, list) else []
                best_movie_row = movie_rows[0] if movie_rows and isinstance(movie_rows[0], dict) else {}
                signal_scores = [
                    best_movie_row.get(key, {}).get("score")
                    for key in ("actors", "directors", "studio")
                    if isinstance(best_movie_row.get(key), dict)
                ]
                strong_signal_count = sum(
                    isinstance(value, (int, float)) and value >= 0.85
                    for value in signal_scores
                )
                legacy_movie_correction = (
                    provider == "aniworld"
                    and alternate.get("status") in {"matched", "identified"}
                    and provider_year is not None
                    and alternate.get("candidate_year") == provider_year
                    and float(alternate.get("title_score") or 0) >= 0.70
                    and float(alternate.get("score") or 0) >= MIN_CONFIDENCE
                    and float(alternate.get("margin") or 0) >= MIN_MARGIN
                    and strong_signal_count >= 2
                )
                coverage_evidence = (
                    alternate.get("decision_evidence")
                    if isinstance(alternate.get("decision_evidence"), dict) else {}
                )
                coverage_structure_allows_movie = (
                    not isinstance(provider_structure, dict)
                    or provider_structure.get("episode_count") is None
                    or (
                        type(provider_structure.get("episode_count")) is int
                        and provider_structure.get("episode_count") == 1
                    )
                )
                coverage_movie_correction = (
                    decision_mode == "coverage"
                    and provider == "aniworld"
                    and alternate.get("status") in {"matched", "identified"}
                    and alternate.get("coverage_decision") == "assign"
                    and alternate.get("confidence_band") in {"high", "medium", "low"}
                    and float(alternate.get("title_score") or 0) >= 0.78
                    and bool(coverage_evidence.get("meaningful_evidence"))
                    and (
                        bool(coverage_evidence.get("exact_or_near_year"))
                        or bool(coverage_evidence.get("independent_metadata"))
                    )
                    and coverage_structure_allows_movie
                    # If a TV identity already survived verification, a title/year-only
                    # movie hit must not override it. Require independent movie metadata.
                    and (
                        not candidates
                        or bool(coverage_evidence.get("independent_metadata"))
                    )
                )
                safe_movie_correction = legacy_movie_correction or coverage_movie_correction
                if safe_movie_correction:
                    correction = {
                        "from": "series",
                        "to": "movie",
                        "reason": (
                            "coverage_evidence_and_single_episode_structure"
                            if coverage_movie_correction
                            else "exact_year_and_multiple_independent_metadata_signals"
                        ),
                        "strong_metadata_signals": strong_signal_count,
                    }
                    return {
                        **alternate,
                        "media_type_correction": correction,
                        "diagnostics": {
                            **alternate_diagnostics,
                            "provider_media_type": "series",
                            "media_type_correction": correction,
                            "rejected_series_candidates": rejected_diagnostics,
                        },
                    }

                # If a one-episode AniWorld series has a strong, independently
                # verified TV candidate, an unverified movie hit must not downgrade
                # that result to manual review. The probe is only an extra signal;
                # it cannot override the primary series evidence without passing
                # the strict correction gate above.
                if single_episode_aniworld_series and candidates:
                    diagnostics["alternate_movie_candidate"]["ignored_for_type_correction"] = True
                else:
                    return {
                        "status": "ambiguous",
                        "reason": (
                            "A possible TMDB movie exists, but the provider entry is "
                            "classified as a series; manual media-type review is required"
                        ),
                        "media_type_conflict": True,
                        "diagnostics": diagnostics,
                    }
        if structural_rejection:
            diagnostics["structural_rejection"] = True
            return {
                "status": "ambiguous",
                "reason": "A plausible title candidate conflicts with the provider episode structure",
                "media_type_conflict": bool(
                    provider == "aniworld" and media_type == "series"
                    and single_episode_aniworld_series
                ),
                "diagnostics": diagnostics,
            }
        return {"status": "no_match", "reason": "No TMDB candidate had sufficient title or independent metadata evidence",
                "diagnostics": diagnostics}

    def adjusted_score(pair: tuple[float, dict[str, Any], float, int | None, float | None]) -> float:
        corroboration = corroboration_score(pair[1])
        # Metadata can rank candidates, but does not override a strong title
        # match. Rescue eligibility itself requires two strong independent signals.
        score = pair[0] + (
            max(0.0, corroboration - 0.5) * 0.20
            if corroboration is not None else 0.0
        )
        structure = structure_scores.get(pair[1].get("id"))
        if structure and structure.get("status") == "match":
            score += 0.04
        # Exact year + strong cast agreement + matching episode structure are
        # three independent identity signals. Give this combination a bounded
        # confidence boost so a fuzzy translated title can reach auto-match.
        if _structure_and_metadata_rescue(
            title_score=pair[2],
            exact_year=_year_within_rescue_tolerance(provider_year, pair[3]),
            actor_score=scores_for(pair[1]).get("actor_score"),
            structure=structure,
        ):
            score += 0.10
        description_score = description_scores.get(pair[1].get("id"))
        if description_score is not None:
            score += min(0.03, max(0.0, description_score - 0.25) * 0.04)
        # A positive genre overlap is a separate, weak ranking signal. A
        # mismatch remains neutral, but a full match must be strong enough to
        # distinguish otherwise identical title/year candidates.
        genre_score = pair[4]
        if genre_score is not None:
            score += genre_score * 0.10
        # Country is a low-weight corroborating hint: production countries can
        # be incomplete or multi-national, so a mismatch never rejects a title.
        country_score = scores_for(pair[1]).get("country_score")
        if country_score is not None:
            score += country_score * 0.04
        # Year is a strong, fault-tolerant ranking signal. Exact matches
        # receive the largest bonus; +/-1-2 years remain plausible for AniWorld,
        # while larger gaps progressively lose ground. It is never a hard filter.
        item_year = pair[3]
        if provider_year is not None and item_year is not None:
            delta = abs(provider_year - item_year)
            year_bonus = {
                0: 0.20,
                1: 0.16,
                2: 0.12,
                3: 0.05,
                4: 0.00,
            }.get(delta, 0.0)
            score += year_bonus
        # A structure mismatch is useful negative evidence, but not an absolute
        # veto: provider episode listings can be incomplete or grouped differently.
        # Keep a bounded penalty so a clearly superior title/year/metadata match
        # can still be assigned automatically.
        if structure and structure.get("mismatch"):
            # Exact title/year evidence can outweigh an imperfect provider listing;
            # partial or suffix-only titles need a stronger structure penalty.
            score -= 0.05 if pair[2] >= 0.94 else 0.10
        # Keep the unbounded ranking score for candidate margins; clamp only
        # the final confidence exposed to callers. Clamping here collapses
        # year/metadata differences once multiple candidates exceed 1.0.
        return score

    def confidence_score(
        pair: tuple[float, dict[str, Any], float, int | None, float | None]
    ) -> float:
        # Keep raw scores for ranking/margins, but normalize confidence before
        # applying the structure penalty so a score bonus cannot erase it.
        score = adjusted_score(pair)
        structure = structure_scores.get(pair[1].get("id"))
        if structure and structure.get("mismatch"):
            penalty = 0.05 if pair[2] >= 0.94 else 0.10
            score = min(1.0, score + penalty) - penalty
        else:
            score = min(1.0, score)
        return max(0.0, score)

    candidates.sort(key=adjusted_score, reverse=True)
    _base_score, best, title_score, candidate_year, best_genre_score = candidates[0]
    best_score = confidence_score(candidates[0])
    runner_up = candidates[1][0] if len(candidates) > 1 else 0.0
    margin = adjusted_score(candidates[0]) - (
        adjusted_score(candidates[1]) if len(candidates) > 1 else 0.0
    )
    # adjusted_score already includes the bounded metadata tie-breaker.
    # Do not add metadata or genre a second time to the candidate margin.
    best_metadata_score = corroboration_score(best)
    margin = round(margin, 4)
    candidate_diagnostics = []
    for _, item, item_title_score, item_year, item_genre_score in candidates[:10]:
        signals = scores_for(item)
        candidate_diagnostics.append({
            "tmdb_id": item.get("id"),
            "title": {"provider": provider_title,
                      "tmdb": (item.get("name") if media_type == "series" else item.get("title")) or "",
                      "status": "match" if item_title_score == 1.0 else "partial_match",
                      "score": item_title_score,
                      "matched_variant": cached_title_match(item)[1]},
            "original_title": (item.get("original_name") if media_type == "series" else item.get("original_title")),
            "alternative_titles": item.get("_alternative_titles") or [],
            "matched_queries": item.get("_matched_queries") or [],
            "year": {"provider": provider_year, "tmdb": item_year,
                     "status": "missing" if provider_year is None or item_year is None else
                               ("match" if provider_year == item_year else "mismatch"),
                     "delta": abs(item_year-provider_year) if item_year is not None and provider_year is not None else None,
                     "used_for_exclusion": False},
            "genres": {"provider": provider_genres, "score": item_genre_score,
                       "status": "not_comparable" if item_genre_score is None else
                                 ("match" if item_genre_score >= 0.5 else "mismatch")},
            "actors": {"provider": metadata.get("actors") or [], "score": signals.get("actor_score"),
                       "status": "not_available" if signals.get("actor_score") is None else                                 ("match" if signals["actor_score"] >= 0.5 else "mismatch")},
            "directors": {"provider": metadata.get("directors") or [], "score": signals.get("director_score"),
                          "status": "not_available" if signals.get("director_score") is None else                                    ("match" if signals["director_score"] >= 0.5 else "mismatch")},
            "studio": {"provider": metadata.get("producer") if provider == "aniworld" else None,                       "score": signals.get("studio_score"),
                       "status": "not_available" if signals.get("studio_score") is None else
                                 ("match" if signals["studio_score"] >= 0.5 else "mismatch")},
            "country": {"provider": metadata.get("country"),
                        "score": signals.get("country_score"),
                        "status": "not_available" if signals.get("country_score") is None else
                                  ("match" if signals["country_score"] >= 0.5 else "mismatch")},
            "structure": structure_scores.get(item.get("id"), {
                "status": "not_available", "score": None, "mismatch": False,
            }),
            "description": {"provider_available": bool(provider_description),
                           "similarity": description_scores.get(item.get("id")),
                           "status": "not_available" if description_scores.get(item.get("id")) is None else "weak_support"},
        })
    diagnostics = {
        "search": {"query": provider_title, "languages": languages,
                   "attempts": search_attempts,
                   "tmdb_result_count": len(all_candidates),
                   "title_compatible_candidates": len(candidates)},
        "provider_data": {"title": provider_title, "year": provider_year,
                          "genres": provider_genres, "actors": metadata.get("actors") or [],
                          "directors": metadata.get("directors") or [],
                          "studio": metadata.get("producer") if provider == "aniworld" else None,
                          "country": metadata.get("country")},
        "candidates": candidate_diagnostics,
    }
    candidate = {
        "tmdb_id": best.get("id"),
        "candidate_title": (best.get("name") if media_type == "series" else best.get("title")) or "",
        "candidate_original_title": (
            best.get("original_name") if media_type == "series" else best.get("original_title")
        ) or "",
        "candidate_year": candidate_year,
        "candidate_year_delta": (
            abs(candidate_year - provider_year)
            if candidate_year is not None and provider_year is not None else None
        ),
        "title_score": title_score,
        "score": best_score,
        "margin": margin,
        "genre_score": best_genre_score,
        "actor_score": scores_for(best).get("actor_score"),
        "director_score": scores_for(best).get("director_score"),
        "studio_score": scores_for(best).get("studio_score"),
        "metadata_score": best_metadata_score,
    }
    if _is_short_ambiguous_title(matched_title or provider_title) and len(candidates) > 1:
        # For colliding short titles, an exact year is sufficient to distinguish
        # editions; without it, keep the result manual. Independent credits are
        # helpful but should not be mandatory when the year resolves the collision.
        short_title_supported = provider_year is not None and candidate_year == provider_year
        candidate["short_title_safeguard"] = {
            "applied": True,
            "supported": short_title_supported,
            "requires": "exact year when short-title candidates collide",
        }
        if not short_title_supported:
            return {
                "status": "ambiguous",
                "reason": "Short single-word title collision requires exact year",
                "diagnostics": diagnostics,
                **candidate,
            }
    # Coverage-first is deliberately opt-in. Keep the legacy thresholds as
    # the default while exposing three auditable confidence bands. The low band
    # requires corroboration beyond title similarity and every band still obeys
    # short-title and provider-structure collision safeguards above.
    if decision_mode == "coverage":
        exact_or_near_year = (
            provider_year is not None and candidate_year is not None
            and abs(provider_year - candidate_year) <= 2
        )
        coverage = _coverage_decision(
            score=best_score, margin=margin, title_score=title_score,
            metadata_score=best_metadata_score,
            exact_or_near_year=exact_or_near_year,
        )
        candidate["confidence_band"] = coverage["confidence_band"]
        candidate["decision_mode"] = decision_mode
        candidate["coverage_decision"] = coverage["decision"]
        candidate["uncertain"] = coverage["uncertain"]
        candidate["decision_evidence"] = coverage["evidence"]
        if coverage["decision"] == "review":
            reason = (
                "Coverage policy: insufficient identity evidence or candidate margin"
            )
            return {"status": "ambiguous", "reason": reason,
                    "diagnostics": diagnostics, **candidate}
    else:
        candidate["confidence_band"] = "high" if best_score >= MIN_CONFIDENCE and margin >= MIN_MARGIN else "low"
        candidate["decision_mode"] = decision_mode
        candidate["coverage_decision"] = "assign" if best_score >= MIN_CONFIDENCE and margin >= MIN_MARGIN else "review"
        candidate["uncertain"] = False
        if best_score < MIN_CONFIDENCE:
            return {"status": "ambiguous", "reason": "Best candidate is below confidence threshold",
                    "diagnostics": diagnostics, **candidate}
        if margin < MIN_MARGIN:
            return {"status": "ambiguous", "reason": "Multiple candidates have similar scores",
                    "diagnostics": diagnostics, **candidate}
    if type(best.get("id")) is not int or best["id"] <= 0:
        return {"status": "ambiguous", "reason": "TMDB candidate has no numeric ID",
                "diagnostics": diagnostics, **candidate}

    try:
        external = search_fn(f"/{endpoint_type}/{best['id']}/external_ids", {})
    except Exception as exc:
        return {"status": "error", "reason": f"External ID lookup failed: {type(exc).__name__}",
                "diagnostics": diagnostics, **candidate}
    imdb_id = str(external.get("imdb_id") or "").strip()
    imdb_id_source = "tmdb_external_ids"
    if not IMDB_ID_RE.fullmatch(imdb_id):
        wikidata_id = str(external.get("wikidata_id") or "").strip()
        if wikidata_id:
            imdb_id = _wikidata_imdb_id(wikidata_id, fetch_fn=wikidata_lookup_fn) or ""
            if IMDB_ID_RE.fullmatch(imdb_id):
                imdb_id_source = "wikidata_p345"
    if not IMDB_ID_RE.fullmatch(imdb_id):
        return {"status": "identified", "reason": "TMDB identity is confident; no IMDb ID is available",
                "diagnostics": diagnostics, "external_ids": external, **candidate}
    return {"status": "matched", "imdb_id": imdb_id,
            "imdb_id_source": imdb_id_source,
            "diagnostics": diagnostics, "external_ids": external, **candidate}


def _refresh_provider_evidence(record: dict[str, Any]) -> dict[str, Any]:
    """Fetch one provider detail page and retain a compact outcome diagnostic."""
    provider_id = str(record.get("provider") or "").strip().lower()
    provider_url = str(record.get("provider_url") or "").strip()
    refreshed = dict(record)
    diagnostic: dict[str, Any] = {"status": "not_attempted"}
    if not provider_id or not provider_url:
        diagnostic["status"] = "missing_provider_reference"
        refreshed["_provider_refresh_diagnostics"] = diagnostic
        return refreshed
    try:
        from providers import PROVIDERS
        provider_class = PROVIDERS.get(provider_id)
        if provider_class is None:
            diagnostic["status"] = "provider_not_registered"
            refreshed["_provider_refresh_diagnostics"] = diagnostic
            return refreshed
        detail = provider_class().get_title(provider_url)
    except Exception as exc:
        diagnostic.update({
            "status": "fetch_error",
            "error_type": type(exc).__name__,
        })
        logger.debug("Provider evidence refresh failed for %s: %s", provider_url, type(exc).__name__)
        refreshed["_provider_refresh_diagnostics"] = diagnostic
        return refreshed
    if detail is None:
        diagnostic["status"] = "empty_detail"
        refreshed["_provider_refresh_diagnostics"] = diagnostic
        return refreshed

    metadata = dict(record.get("metadata") or {})
    detail_metadata = getattr(detail, "metadata", None)
    if isinstance(detail_metadata, dict):
        metadata.update(detail_metadata)
    if getattr(detail, "provider_genres", None):
        metadata["provider_genres"] = list(detail.provider_genres)
    if getattr(detail, "year", None):
        refreshed["year"] = detail.year
    if getattr(detail, "title", None):
        refreshed["provider_title"] = detail.title
    if getattr(detail, "media_type", None) in {"movie", "series"}:
        # Preserve the source classification for diagnostics while using the
        # refreshed page structure to choose the correct TMDB endpoint.
        refreshed.setdefault("provider_media_type", record.get("media_type"))
        refreshed["media_type"] = detail.media_type
    if getattr(detail, "description", None):
        metadata["description"] = detail.description
        if not refreshed.get("description"):
            refreshed["description"] = detail.description
    refreshed["metadata"] = metadata

    structure = metadata.get("provider_structure")
    if not isinstance(structure, dict):
        diagnostic["status"] = "structure_missing"
    elif not structure.get("complete"):
        diagnostic["status"] = "structure_incomplete"
        seasons = structure.get("seasons")
        diagnostic["season_count"] = len(seasons) if isinstance(seasons, list) else 0
    else:
        seasons = structure.get("seasons")
        seasons = seasons if isinstance(seasons, list) else []
        diagnostic.update({
            "status": "structure_complete",
            "season_count": len(seasons),
            "season_labels_present": sum(
                1 for season in seasons
                if isinstance(season, dict)
                and str(season.get("name") or season.get("title") or "").strip()
            ),
        })
    refreshed["_provider_refresh_diagnostics"] = diagnostic
    return refreshed


def resolve_unresolved_titles(
    *,
    provider: str | None = None,
    limit: int = 500,
    apply: bool = False,
    force_retry: bool = False,
    search_fn: Callable[..., dict[str, Any]] = _tmdb_get,
    decision_mode: str = "legacy",
) -> dict[str, Any]:
    """Evaluate queued titles under a selectable policy and optionally persist matches."""
    init_db()
    # Purge stale cache rows once per resolver run; the index keeps this bounded.
    TMDB_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
    tmdb_cache_purged = purge_expired_tmdb_cache(
        ttl_seconds=TMDB_CACHE_TTL_SECONDS
    )
    # Fetch a broad candidate window before applying cooldown and limit so recently
    # refreshed items cannot starve older records that are already retry-due.
    candidates = get_unresolved_titles(provider=provider, limit=5000)
    due_records = [record for record in candidates if resolver_retry_due(record)]
    selected_pool = candidates if force_retry else due_records
    records = selected_pool[:max(1, int(limit))]
    cooldown_bypassed = sum(1 for record in records if not resolver_retry_due(record)) if force_retry else 0
    summary: dict[str, Any] = {
        # Selection diagnostics make it clear whether a requested batch limit was
        # constrained by the database candidate window or retry cooldown.
        "requested_limit": max(1, int(limit)),
        "candidate_fetch_limit": 5000,
        "candidate_count": len(candidates),
        "retry_due_count": len(due_records),
        "selected_pool_count": len(selected_pool),
        "force_retry": bool(force_retry),
        "decision_mode": decision_mode,
        "confidence_bands": {"high": 0, "medium": 0, "low": 0},
        "coverage_assigned": 0,
        "coverage_uncertain_assigned": 0,
        "candidate_window_exhausted": len(candidates) >= 5000,
        "selection_shortfall": max(0, max(1, int(limit)) - len(records)),
        "selection_limited_by_retry_cooldown": (
            not force_retry and len(records) < max(1, int(limit))
            and len(due_records) < len(candidates)
        ),
        "scanned": len(records),
        "deferred_by_retry_cooldown": 0 if force_retry else len(candidates) - len(due_records),
        "cooldown_bypassed": cooldown_bypassed,
        "matched": 0,
        "applied": 0,
        "ambiguous": 0,
        "identified_without_imdb": 0,
        "no_match": 0,
        "errors": 0,
        "dry_run": not apply,
        "tmdb_cache_hits": 0,
        "tmdb_cache_misses": 0,
        "tmdb_cache_memory_hits": 0,
        "tmdb_cache_persistent_hits": 0,
        "tmdb_cache_avoided_http_requests": 0,
        "tmdb_http_requests": 0,
        "tmdb_cache_purged": tmdb_cache_purged,
        "results": [],
    }
    # Resolve the complete batch before writing anything. This preflight catches
    # multiple distinct pages from one provider that collapse onto one TMDB ID
    # (for example sequel/season pages sharing a franchise-level external ID).
    evaluated: list[tuple[dict[str, Any], dict[str, Any]]] = []
    genre_maps: dict[str, dict[int, str]] = {}
    # Cache identical TMDB requests in memory during the batch and persist successful
    # responses for seven days to avoid repeated API traffic across resolver runs.
    request_cache: dict[str, dict[str, Any]] = {}

    def cached_search(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cache_key = json.dumps(
            [path, params or {}], sort_keys=True, ensure_ascii=False, default=str
        )
        endpoint = str(path).split("?", 1)[0]
        if cache_key in request_cache:
            summary["tmdb_cache_hits"] += 1
            summary["tmdb_cache_memory_hits"] += 1
            summary["tmdb_cache_avoided_http_requests"] += 1
            return copy.deepcopy(request_cache[cache_key])

        persistent = get_tmdb_cached_response(
            cache_key, ttl_seconds=TMDB_CACHE_TTL_SECONDS
        )
        if persistent is not None:
            request_cache[cache_key] = persistent
            summary["tmdb_cache_hits"] += 1
            summary["tmdb_cache_persistent_hits"] += 1
            summary["tmdb_cache_avoided_http_requests"] += 1
            record_tmdb_cache_usage(
                cache_key, endpoint=endpoint, avoided_http_request=True
            )
            return copy.deepcopy(persistent)

        summary["tmdb_cache_misses"] += 1
        summary["tmdb_http_requests"] += 1
        response = search_fn(path, params)
        request_cache[cache_key] = response
        # The request returned successfully; persist its JSON response for reuse.
        set_tmdb_cached_response(cache_key, response)
        record_tmdb_cache_usage(
            cache_key, endpoint=endpoint, avoided_http_request=False
        )
        return copy.deepcopy(response)

    for record in records:
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        has_provider_genres = (
            isinstance(metadata.get("provider_genres"), list)
            and bool(metadata.get("provider_genres"))
        )
        genre_map = None
        if has_provider_genres:
            media_type = record["media_type"]
            if media_type not in genre_maps:
                endpoint = "/genre/tv/list" if media_type == "series" else "/genre/movie/list"
                try:
                    payload = cached_search(endpoint, {"language": "de-DE"})
                    genre_maps[media_type] = {
                        int(item["id"]): str(item["name"])
                        for item in payload.get("genres", [])
                        if isinstance(item, dict) and item.get("id") is not None and item.get("name")
                    }
                except Exception:
                    genre_maps[media_type] = {}
            genre_map = genre_maps[media_type]
        result = find_tmdb_match(
            record, search_fn=cached_search, genre_map=genre_map,
            decision_mode=decision_mode,
        )
        provider_structure = metadata.get("provider_structure")
        has_structure = (
            isinstance(provider_structure, dict)
            and bool(provider_structure.get("complete"))
        )
        has_episode_titles = bool(
            isinstance(provider_structure, dict)
            and any(
                isinstance(season, dict) and any(
                    isinstance(episode, dict) and (
                        episode.get("title") or episode.get("title_original")
                    )
                    for episode in season.get("episodes", []) or []
                )
                for season in provider_structure.get("seasons", []) or []
            )
        )
        has_alternative_titles = bool(metadata.get("alternative_titles"))
        # A no-match may result from incomplete provider evidence, not only
        # weak TMDB title candidates. Refresh incomplete evidence for no-match
        # records before accepting that classification.
        uncertain = result.get("status") in {"ambiguous", "no_match"}
        if uncertain and (not has_structure or not has_episode_titles or not has_alternative_titles):
            enriched = _refresh_provider_evidence(record)
            enriched_metadata = enriched.get("metadata") if isinstance(enriched.get("metadata"), dict) else {}
            if (enriched_metadata.get("provider_structure") or enriched_metadata.get("alternative_titles") or enriched.get("description")):
                record = enriched
                result = find_tmdb_match(
                    record, search_fn=cached_search, genre_map=genre_map,
                    decision_mode=decision_mode,
                )
        correction = result.get("media_type_correction")
        if isinstance(correction, dict) and correction.get("to") in {"movie", "series"}:
            record = dict(record)
            record["provider_media_type"] = record.get("media_type")
            record["media_type"] = correction["to"]
            corrected_metadata = dict(record.get("metadata") or {})
            corrected_metadata["media_type_correction"] = correction
            record["metadata"] = corrected_metadata
        # Precompute a proposed season map during dry-run as well as apply;
        # collision preflight may only merge pages with disjoint mapped seasons.
        if result.get("status") in {"matched", "identified"} and record.get("media_type") == "series":
            structure = (record.get("metadata") or {}).get("provider_structure")
            tmdb_id = result.get("tmdb_id")
            if isinstance(structure, dict) and structure.get("complete") and tmdb_id:
                try:
                    details = cached_search(f"/tv/{int(tmdb_id)}", {"language": "de-DE"})
                    mapping = _infer_provider_season_mapping(
                        str(record.get("provider_title") or ""), structure, details
                    )
                    if mapping:
                        result["season_mapping"] = {
                            str(key): value for key, value in mapping.items()
                        }
                except Exception as exc:
                    logger.debug(
                        "Season-map preflight failed for %s: %s",
                        record.get("provider_url"), type(exc).__name__,
                    )
        evaluated.append((record, result))

    # A TMDB series/movie identity can be shared by several provider pages.
    # Until provider-page identity is modelled separately, do not merge distinct
    # same-provider titles into one GSX identity or resolve their queue entries.
    collision_groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for record, result in evaluated:
        if result.get("status") not in {"matched", "identified"}:
            continue
        tmdb_id = str(result.get("tmdb_id") or "")
        if not tmdb_id:
            continue
        key = (
            str(record.get("media_type") or ""),
            str(record.get("provider") or "").strip().lower(),
            tmdb_id,
        )
        collision_groups.setdefault(key, []).append((record, result))

    for (media_type, provider, tmdb_id), group in collision_groups.items():
        # Legacy queue rows often lack provider season structure. Refresh only
        # pages in an actual same-provider collision group, not every series
        # candidate, then infer maps from the newly fetched detail pages.
        if len({
            str(record.get("provider_url") or "").strip()
            for record, _ in group
            if str(record.get("provider_url") or "").strip()
        }) > 1:
            tmdb_details = None
            try:
                tmdb_details = cached_search(
                    f"/tv/{int(tmdb_id)}", {"language": "de-DE"}
                )
            except Exception as exc:
                logger.debug(
                    "TMDB season details unavailable for collision %s: %s",
                    tmdb_id, type(exc).__name__,
                )
            for index, (record, result) in enumerate(group):
                current_structure = (record.get("metadata") or {}).get(
                    "provider_structure"
                )
                if (
                    result.get("season_mapping")
                    or (
                        isinstance(current_structure, dict)
                        and current_structure.get("complete")
                    )
                ):
                    continue
                refreshed = _refresh_provider_evidence(record)
                refresh_diagnostic = refreshed.get("_provider_refresh_diagnostics")
                if isinstance(refresh_diagnostic, dict):
                    result["provider_evidence_refresh"] = dict(refresh_diagnostic)
                refreshed_metadata = (
                    refreshed.get("metadata")
                    if isinstance(refreshed.get("metadata"), dict) else {}
                )
                refreshed_structure = refreshed_metadata.get("provider_structure")
                if not (
                    isinstance(refreshed_structure, dict)
                    and refreshed_structure.get("complete")
                ):
                    group[index] = (refreshed, result)
                    continue
                record = refreshed
                if isinstance(tmdb_details, dict):
                    mapping = _infer_provider_season_mapping(
                        str(record.get("provider_title") or ""),
                        refreshed_structure,
                        tmdb_details,
                    )
                    if mapping:
                        result["season_mapping"] = {
                            str(key): value for key, value in mapping.items()
                        }
                    refresh_diagnostic = result.get("provider_evidence_refresh")
                    if isinstance(refresh_diagnostic, dict):
                        refresh_diagnostic["season_mapping_status"] = (
                            "inferred" if mapping else "no_confident_match"
                        )
                        refresh_diagnostic["mapped_season_count"] = len(mapping)
                group[index] = (record, result)
            # Keep the refreshed records in the main evaluated list so apply
            # persists the same provider evidence used by collision preflight.
            refreshed_by_url = {
                str(record.get("provider_url") or "").strip(): record
                for record, _ in group
            }
            evaluated = [
                (refreshed_by_url.get(str(record.get("provider_url") or "").strip(), record), result)
                for record, result in evaluated
            ]

        distinct_titles = {
            _normalize(record.get("provider_title"))
            for record, _ in group
            if _normalize(record.get("provider_title"))
        }
        distinct_urls = {
            str(record.get("provider_url") or "").strip()
            for record, _ in group
            if str(record.get("provider_url") or "").strip()
        }
        canonical = get_title_by_external_id(media_type, "tmdb", tmdb_id)
        existing_links = []
        if canonical:
            existing_links = [
                link for link in get_provider_links(canonical["title_id"])
                if str(link.get("provider") or "").lower() == provider
                and str(link.get("provider_url") or "").strip() not in distinct_urls
            ]
        if len(distinct_urls) <= 1 and not existing_links:
            continue
        # Multiple pages may represent separate installments of one canonical
        # series only when every page (including previously linked pages from
        # earlier resolver runs) has a clear map to disjoint canonical seasons.
        mapped_seasons = []
        mappings_complete = True
        for record, result in group:
            raw_mapping = result.get("season_mapping")
            if not isinstance(raw_mapping, dict) or not raw_mapping:
                mappings_complete = False
                break
            try:
                targets = {int(value) for value in raw_mapping.values()}
            except (TypeError, ValueError, OverflowError):
                mappings_complete = False
                break
            if not targets or len(targets) != len(raw_mapping):
                mappings_complete = False
                break
            mapped_seasons.append(targets)
        if mappings_complete:
            for link in existing_links:
                raw_mapping = link.get("season_mapping")
                if not isinstance(raw_mapping, dict) or not raw_mapping:
                    mappings_complete = False
                    break
                try:
                    targets = {int(value) for value in raw_mapping.values()}
                except (TypeError, ValueError, OverflowError):
                    mappings_complete = False
                    break
                if not targets or len(targets) != len(raw_mapping):
                    mappings_complete = False
                    break
                mapped_seasons.append(targets)
        disjoint_mappings = (
            mappings_complete
            and all(
                not (mapped_seasons[i] & mapped_seasons[j])
                for i in range(len(mapped_seasons))
                for j in range(i + 1, len(mapped_seasons))
            )
        )
        if disjoint_mappings:
            for _, result in group:
                result["provider_page_group"] = "distinct_mapped_seasons"
            continue
        collision = {
            "media_type": media_type,
            "provider": provider,
            "tmdb_id": tmdb_id,
            "provider_entries": [
                {
                    "title": record.get("provider_title"),
                    "url": record.get("provider_url"),
                }
                for record, _ in group
            ],
        }
        for _, result in group:
            result["status"] = "ambiguous"
            result["reason"] = (
                "Distinct provider entries from the same provider resolve to "
                "the same TMDB identity; manual provider-page identity review is required"
            )
            result["identity_collision"] = collision

    for record, result in evaluated:
        # A forced dry-run is diagnostic only: do not consume another retry
        # attempt or extend the cooldown merely because the user inspected it.
        if not force_retry or apply:
            record_unresolved_attempt(record["provider"], record["provider_url"])
        result_row = {
            "provider": record["provider"],
            "title": record["provider_title"],
            "url": record["provider_url"],
            "provider_media_type": record.get("provider_media_type", record["media_type"]),
            "resolved_media_type": record["media_type"],
            **result,
        }
        summary["results"].append(result_row)
        status = result["status"]
        band = result.get("confidence_band")
        if band in summary["confidence_bands"]:
            summary["confidence_bands"][band] += 1
        if status in {"matched", "identified"} and decision_mode == "coverage":
            summary["coverage_assigned"] += 1
            if result.get("uncertain"):
                summary["coverage_uncertain_assigned"] += 1
        if status in {"matched", "identified"}:
            if status == "matched":
                summary["matched"] += 1
            else:
                summary["identified_without_imdb"] += 1
            if apply:
                # Keep a canonical identity for every confident TMDB match,
                # including titles that have no IMDb listing.
                media_type = record["media_type"]
                tmdb_id = str(result["tmdb_id"])
                canonical = get_title_by_external_id(media_type, "tmdb", tmdb_id)
                if canonical is None:
                    canonical = get_title_by_provider_url(
                        record["provider"], record["provider_url"]
                    )
                if canonical is None:
                    title_id = create_title(
                        media_type,
                        result.get("candidate_title") or record["provider_title"],
                        year=result.get("candidate_year") or record.get("year"),
                        metadata={
                            "identity_resolution": "tmdb",
                            "provider_title": record["provider_title"],
                            "provider": record["provider"],
                            "score": result.get("score"),
                            "margin": result.get("margin"),
                        },
                    )
                else:
                    title_id = canonical["title_id"]
                add_external_id(
                    title_id, "tmdb", tmdb_id, source="tmdb_identity_resolver",
                    confidence=result.get("score"), verified=True,
                )
                external_ids = result.get("external_ids") or {}
                for source_key, namespace in (
                    ("tvdb_id", "tvdb"), ("wikidata_id", "wikidata")
                ):
                    external_value = external_ids.get(source_key)
                    if external_value:
                        add_external_id(
                            title_id, namespace, str(external_value),
                            source="tmdb_external_ids", verified=True,
                        )
                if result.get("imdb_id"):
                    add_external_id(
                        title_id, "imdb", result["imdb_id"],
                        source=result.get("imdb_id_source", "tmdb_external_ids"),
                        confidence=result.get("score"), verified=True,
                    )
                link_provider_title(
                    title_id, record["provider"], record["provider_url"],
                    provider_title=record["provider_title"],
                )
                if media_type == "series":
                    provider_structure = (record.get("metadata") or {}).get("provider_structure")
                    if isinstance(provider_structure, dict) and provider_structure.get("complete"):
                        try:
                            tmdb_details = cached_search(
                                f"/tv/{int(tmdb_id)}", {"language": "de-DE"}
                            )
                            season_mapping = {
                                int(key): int(value)
                                for key, value in (result.get("season_mapping") or {}).items()
                            } or _infer_provider_season_mapping(
                                str(record.get("provider_title") or ""),
                                provider_structure,
                                tmdb_details,
                            )
                            if season_mapping:
                                set_provider_season_mapping(
                                    record["provider"], record["provider_url"],
                                    season_mapping,
                                )
                                result["season_mapping"] = {
                                    str(key): value for key, value in season_mapping.items()
                                }
                        except Exception as exc:
                            logger.debug(
                                "Could not infer season mapping for %s: %s",
                                record.get("provider_url"), type(exc).__name__,
                            )
            if status == "matched" and apply:
                metadata = dict(record.get("metadata") or {})
                metadata["identity_resolution"] = {
                    "source": "tmdb",
                    "imdb_id_source": result.get("imdb_id_source", "tmdb_external_ids"),
                    "tmdb_id": result["tmdb_id"],
                    "score": result["score"],
                    "margin": result["margin"],
                    "candidate_title": result["candidate_title"],
                    "candidate_year": result.get("candidate_year"),
                    "candidate_year_delta": result.get("candidate_year_delta"),
                    "title_score": result.get("title_score"),
                    "genre_score": result.get("genre_score"),
                    "actor_score": result.get("actor_score"),
                    "director_score": result.get("director_score"),
                    "studio_score": result.get("studio_score"),
                    "metadata_score": result.get("metadata_score"),
                }
                record_discovery(
                    record["media_type"],
                    result["imdb_id"],
                    record["provider"],
                    record["provider_title"],
                    provider_title=record["provider_title"],
                    provider_url=record["provider_url"],
                    year=record.get("year") or result.get("candidate_year"),
                    metadata=metadata,
                )
                mark_unresolved_title_resolved(
                    record["provider"], record["provider_url"], result["imdb_id"]
                )
            elif status == "identified" and apply:
                mark_unresolved_title_identified(
                    record["provider"], record["provider_url"], title_id
                )
            if apply:
                summary["applied"] += 1
        elif status == "ambiguous":
            summary["ambiguous"] += 1
        elif status == "no_match":
            summary["no_match"] += 1
        else:
            summary["errors"] += 1
    cache_totals = get_tmdb_cache_usage_totals()
    summary["tmdb_cache_usage_totals"] = cache_totals
    summary["tmdb_cache_top_keys"] = get_tmdb_cache_usage(limit=10)
    total_cache_requests = summary["tmdb_cache_hits"] + summary["tmdb_cache_misses"]
    summary["tmdb_cache_hit_rate"] = round(
        summary["tmdb_cache_hits"] / total_cache_requests, 4
    ) if total_cache_requests else 0.0
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Resolve provider titles to canonical TMDB identities (IMDb optional)")
    parser.add_argument("--provider", choices=("aniworld", "serienstream"))
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument(
        "--decision-mode", choices=("legacy", "coverage"), default="legacy",
        help="Use legacy conservative thresholds or opt-in three-band coverage policy",
    )
    parser.add_argument(
        "--force-retry", action="store_true",
        help="Ignore retry cooldown and re-evaluate unresolved titles",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Persist high-confidence matches (default: report only)",
    )
    args = parser.parse_args()
    summary = resolve_unresolved_titles(
        provider=args.provider, limit=args.limit, apply=args.apply,
        force_retry=args.force_retry, decision_mode=args.decision_mode,
    )
    rendered = json.dumps(summary, ensure_ascii=False, indent=2)
    report_path = "/app/data/identity-resolver-report.json"
    with open(report_path, "w", encoding="utf-8") as report_file:
        report_file.write(rendered + "\n")
    compact = {key: value for key, value in summary.items() if key != "results"}
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    print(f"Full diagnostic report: {report_path}")


if __name__ == "__main__":
    main()