import re
from html import unescape
from urllib.parse import urljoin

from ...config import (
    ANIWORLD_SERIES_PATTERN,
    ANIWORLD_SEASON_PATTERN,
    GLOBAL_SESSION,
    aniworld_page_url,
    normalize_aniworld_url,
    logger,
)
from ..common import clean_title
from .markup import attributes, class_content, text
from .season import AniworldSeason


class AniworldSeries:
    """AniWorld series metadata parsed from the current and legacy page layouts."""

    def __init__(self, url: str, session=None):
        if not self.is_valid_aniworld_series_url(url):
            raise ValueError(f"Invalid AniWorld series URL: {url}")
        self.url = normalize_aniworld_url(url)
        self.__session = session
        self.__title = None
        self.__alternative_titles = None
        self.__title_cleaned = None
        self.__description = None
        self.__genres = None
        self.__release_year = None
        self.__poster_url = None
        self.__directors = None
        self.__actors = None
        self.__producer = None
        self.__country = None
        self.__age_rating = None
        self.__rating = None
        self.__imdb = None
        self.__mal_id = None
        self.__has_movies = None
        self.__seasons = None
        self.__season_count = None
        self.__html = None

    @staticmethod
    def is_valid_aniworld_series_url(url):
        return isinstance(url, str) and bool(ANIWORLD_SERIES_PATTERN.fullmatch(url.strip()))

    @property
    def _html(self):
        if self.__html is None:
            url = aniworld_page_url(self.url)
            logger.debug("Fetching AniWorld series page: %s", url)
            if self.__session is None:
                from ..common.http import get_html
                self.__html = get_html(url)
            else:
                response = self.__session.get(url)
                response.raise_for_status()
                self.__html = response.text
        return self.__html

    @property
    def _series_meta(self):
        return class_content(self._html, "p", "series-hero__meta")

    @property
    def _series_details(self):
        details = class_content(self._html, "div", "series-desc__extra")
        result = {"regisseur": [], "schauspieler": [], "produzent": [], "land": []}
        for href, label in re.findall(
            r'<a\b[^>]*href="/(regisseur|schauspieler|produzent|land)/[^"]+"[^>]*>(.*?)</a>',
            details,
            re.DOTALL,
        ):
            key = {
                "regisseur": "regisseur",
                "schauspieler": "schauspieler",
                "produzent": "produzent",
                "land": "land",
            }[href]
            value = text(label)
            if value and value not in result[key]:
                result[key].append(value)
        # Legacy metadata fallback keeps older fixtures and cached test pages useful.
        if not any(result.values()):
            for key, block_marker in (
                ("regisseur", 'class="seriesDirector"'),
                ("schauspieler", 'class="seriesActor"'),
                ("produzent", 'class="seriesProducer"'),
                ("land", 'class="seriesCountry"'),
            ):
                pos = self._html.find(block_marker)
                if pos < 0:
                    continue
                end = self._html.find("</ul>", pos)
                if end < 0:
                    continue
                block = self._html[pos:end]
                result[key] = [
                    unescape(value).strip()
                    for value in re.findall(r'itemprop="name"[^>]*>(.*?)</span>', block)
                    if value.strip()
                ]
        return result

    @property
    def _season_urls(self):
        nav = re.search(r'<nav\b[^>]*id=["\']season-nav["\'][^>]*>(.*?)</nav>', self._html, re.DOTALL)
        source = nav[1] if nav else self._html
        urls = []
        seen = set()
        for href in re.findall(r'href=["\']([^"\']+)["\']', source):
            absolute = urljoin(self.url, href)
            if not ANIWORLD_SEASON_PATTERN.fullmatch(absolute):
                continue
            # Ignore links to a different anime that happen to be nearby in the page.
            if urlsplit_path_slug(absolute) != urlsplit_path_slug(self.url):
                continue
            canonical = normalize_aniworld_url(absolute)
            if canonical not in seen:
                seen.add(canonical)
                urls.append(canonical)
        # Old markup may expose only the separate Filme link.
        if not nav and not urls and 'title="Alle Filme">Filme</a>' in self._html:
            urls.append(f"{self.url}/filme")
        return urls

    @property
    def title(self):
        if self.__title is None:
            value = text(class_content(self._html, "h1", "series-hero__title"))
            if not value:
                start = self._html.find('<div class="series-title">')
                if start >= 0:
                    span_start = self._html.find("<span>", start)
                    span_end = self._html.find("</span>", span_start)
                    if span_start >= 0 and span_end >= 0:
                        value = unescape(self._html[span_start + 6:span_end]).strip()
            self.__title = value or None
        return self.__title

    @property
    def alternative_titles(self):
        if self.__alternative_titles is None:
            heading = class_content(self._html, "h1", "series-hero__title")
            if not heading:
                start = self._html.find('<div class="series-title">')
                end = self._html.find("</h1>", start) if start >= 0 else -1
                heading = self._html[start:end] if start >= 0 and end >= 0 else ""
            match = re.search(r'data-alternativetitles=["\']([^"\']*)["\']', heading)
            if not match:
                match = re.search(
                    r"""data-alternativetitles=["']([^"']*)["']""",
                    self._html,
                )
            values, seen = [], set()
            if match:
                for raw in unescape(match[1]).split(","):
                    value = raw.strip()
                    key = value.casefold()
                    if value and key not in seen and key != (self.title or "").casefold():
                        seen.add(key)
                        values.append(value)
            self.__alternative_titles = values
        return self.__alternative_titles

    @property
    def title_cleaned(self):
        if self.__title_cleaned is None:
            self.__title_cleaned = clean_title(self.title)
        return self.__title_cleaned

    @property
    def description(self):
        if self.__description is None:
            match = re.search(r'<span\b[^>]*\bdata-desc-body\b[^>]*>(.*?)</span>', self._html, re.DOTALL)
            if match:
                self.__description = text(match[1]) or None
            else:
                legacy = re.search(r'class="seri_des"[^>]*data-full-description=["\']([^"\']*)', self._html)
                self.__description = unescape(legacy[1]).strip() if legacy else None
        return self.__description

    @property
    def genres(self):
        if self.__genres is None:
            values = re.findall(r'<a\b[^>]*href="/genre/[^"]+"[^>]*>(.*?)</a>', self._series_meta, re.DOTALL)
            if not values:
                values = re.findall(r'<a[^>]*itemprop="genre"[^>]*>(.*?)</a>', self._html, re.DOTALL)
            self.__genres = list(dict.fromkeys(text(value) for value in values if text(value)))
        return self.__genres

    @property
    def release_year(self):
        if self.__release_year is None:
            years = re.findall(r'href=["\']/jahr/(\d{4})["\']', self._series_meta)
            if not years:
                years = re.findall(r'href=["\'][^"\']*/(\d{4})["\'][^>]*>(?:\s*)\d{4}', self._html)
            years = list(dict.fromkeys(years))
            self.__release_year = "-".join(years) or None
        return self.__release_year

    @property
    def poster_url(self):
        if self.__poster_url is None:
            poster_block = class_content(self._html, "div", "series-hero__poster")
            image = re.search(r"<img\b[^>]*>", poster_block)
            if image:
                attrs = attributes(image[0])
                source = attrs.get("data-src") or attrs.get("src")
                self.__poster_url = urljoin(self.url, source) if source else None
            else:
                legacy_start = self._html.find('<div class="seriesCoverBox">')
                image_start = self._html.find("<img", legacy_start) if legacy_start >= 0 else -1
                if image_start >= 0:
                    tag_end = self._html.find(">", image_start)
                    attrs = attributes(self._html[image_start:tag_end + 1])
                    source = attrs.get("data-src") or attrs.get("src")
                    self.__poster_url = urljoin(self.url, source) if source else None
                else:
                    self.__poster_url = None
        return self.__poster_url

    @property
    def directors(self):
        if self.__directors is None:
            self.__directors = list(self._series_details["regisseur"])
        return self.__directors

    @property
    def actors(self):
        if self.__actors is None:
            self.__actors = list(self._series_details["schauspieler"])
        return self.__actors

    @property
    def producer(self):
        if self.__producer is None:
            self.__producer = ", ".join(self._series_details["produzent"]) or None
        return self.__producer

    @property
    def country(self):
        if self.__country is None:
            self.__country = next(iter(self._series_details["land"]), None)
        return self.__country

    @property
    def age_rating(self):
        if self.__age_rating is None:
            match = re.search(r"\bFSK\s+(\d+)", self._series_meta)
            if not match:
                match = re.search(r'data-fsk=["\'](\d+)["\']', self._html)
            self.__age_rating = match[1] if match else None
        return self.__age_rating

    @property
    def rating(self):
        if self.__rating is None:
            match = re.search(r'title=["\'](\d{1,3})\s*%\s+von\b', self._series_meta)
            if match:
                self.__rating = f"{match[1]}%"
            else:
                value = re.search(r'itemprop="ratingValue"[^>]*>\s*([^<]+)', self._html)
                best = re.search(r'itemprop="bestRating"[^>]*>\s*([^<]+)', self._html)
                self.__rating = f"{value[1].strip()}/{best[1].strip()}" if value and best else (value[1].strip() if value else None)
        return self.__rating

    @property
    def imdb(self):
        if self.__imdb is None:
            match = re.search(r"imdb\.com/title/(tt\d+)", self._series_meta or self._html)
            if not match:
                match = re.search(r'data-imdb=["\'](tt\d+)["\']', self._html)
            self.__imdb = match[1] if match else None
        return self.__imdb

    @property
    def mal_id(self):
        if self.__mal_id is None:
            from ...aniskip import get_all_seasons_by_query
            self.__mal_id = get_all_seasons_by_query(self.title)
        return self.__mal_id

    @property
    def has_movies(self):
        if self.__has_movies is None:
            self.__has_movies = any(url.endswith("/filme") for url in self._season_urls)
        return self.__has_movies

    @property
    def seasons(self):
        if self.__seasons is None:
            self.__seasons = [
                AniworldSeason(url, series=self, session=self.__session)
                for url in self._season_urls
            ]
            self.__seasons.sort(key=lambda season: (season.are_movies, season.season_number))
        return self.__seasons

    @property
    def season_count(self):
        if self.__season_count is None:
            self.__season_count = sum(not season.are_movies for season in self.seasons)
        return self.__season_count

    def download(self):
        for season in self.seasons:
            season.download()

    def watch(self):
        for season in self.seasons:
            season.watch()

    def syncplay(self):
        for season in self.seasons:
            season.syncplay()


def urlsplit_path_slug(url):
    """Return the anime slug for series, season, or episode AniWorld URLs."""
    match = re.search(r"/anime/(?:stream/)?([^/?#]+)", str(url or ""), re.IGNORECASE)
    return match.group(1).casefold() if match else ""
