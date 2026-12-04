import re
from functools import cached_property
from urllib.parse import urljoin

from ...config import (
    ANIWORLD_EPISODE_PATTERN,
    ANIWORLD_SEASON_PATTERN,
    GLOBAL_SESSION,
    aniworld_page_url,
    normalize_aniworld_url,
    logger,
)
from ..common import run_each
from ..common.http import get_html
from .episode import AniworldEpisode
from .markup import class_content, language_flags, text

FLAG_LABELS = (
    ("german", "German Dub"),
    ("japanese-german", "German Sub"),
    ("english", "English Dub"),
    ("japanese-english", "English Sub"),
)


class AniworldSeason:
    """One AniWorld season or film collection, parsed from the redesigned markup."""

    def __init__(self, url, series=None, session=None):
        if not self.is_valid_aniworld_season_url(url):
            raise ValueError(f"Invalid AniWorld season URL: {url}")
        self.url = normalize_aniworld_url(url)
        self._series = series
        self._session = session
        self.__are_movies = None
        self.__season_number = None
        self.__episode_count = None
        self.__episodes = None
        self.__episode_languages = None
        self.__html = None

    @staticmethod
    def is_valid_aniworld_season_url(url):
        return isinstance(url, str) and bool(ANIWORLD_SEASON_PATTERN.fullmatch(url.strip()))

    @property
    def series(self):
        if self._series is None:
            series_url = self.url.rsplit("/", 1)[0]
            from .series import AniworldSeries
            self._series = AniworldSeries(series_url, session=self._session)
        return self._series

    @property
    def _html(self):
        if self.__html is None:
            request_url = aniworld_page_url(self.url)
            logger.debug("Fetching AniWorld season page: %s", request_url)
            if self._session is None:
                self.__html = get_html(request_url)
            else:
                response = self._session.get(request_url)
                response.raise_for_status()
                self.__html = response.text
        return self.__html

    @property
    def are_movies(self):
        if self.__are_movies is None:
            self.__are_movies = self.url.endswith("/filme")
        return self.__are_movies

    @property
    def season_number(self):
        if self.__season_number is None:
            if self.are_movies:
                self.__season_number = 0
            else:
                match = re.fullmatch(r"staffel-(\\d+)", self.url.rsplit("/", 1)[-1])
                if not match:
                    raise ValueError(f"Could not extract season number from URL: {self.url}")
                self.__season_number = int(match[1])
        return self.__season_number

    @cached_property
    def _episode_rows(self):
        rows = {}
        for row in re.findall(r"<tr\\b[^>]*>.*?</tr>", self._html, re.DOTALL):
            match = re.search(r"""window\\.location\\s*=\\s*['"]([^'"]+)['"]""", row)
            if not match:
                continue
            absolute_url = urljoin(self.url, match[1])
            if not ANIWORLD_EPISODE_PATTERN.fullmatch(absolute_url):
                continue
            url = normalize_aniworld_url(absolute_url)
            if url.rsplit("/", 1)[0] == self.url:
                rows[url] = row
        # Older AniWorld layouts used schema.org Episode rows and hrefs.
        if not rows:
            for row in re.findall(r"<tr\\b[^>]*>.*?</tr>", self._html, re.DOTALL):
                match = re.search(r"""href=['"]([^'"]+(?:episode-\\d+|film-\\d+))['"]""", row)
                if not match:
                    continue
                absolute_url = urljoin(self.url, match[1])
                if not ANIWORLD_EPISODE_PATTERN.fullmatch(absolute_url):
                    continue
                url = normalize_aniworld_url(absolute_url)
                if url.rsplit("/", 1)[0] == self.url:
                    rows[url] = row
        return rows

    @property
    def episode_languages(self):
        if self.__episode_languages is None:
            languages = {}
            for url, row in self._episode_rows.items():
                flags = set(language_flags(row))
                languages[url] = tuple(label for flag, label in FLAG_LABELS if flag in flags)
            self.__episode_languages = languages
        return self.__episode_languages

    @property
    def episodes(self):
        if self.__episodes is None:
            episodes = []
            for url, row in self._episode_rows.items():
                title_de = text(class_content(row, "strong", "episode-title-ger")) or None
                title_en = text(class_content(row, "span", "episode-title-eng")) or None
                if title_de is None and title_en is None:
                    # Fallback for the old season-row classes.
                    title_block = class_content(row, "td", "seasonEpisodeTitle")
                    strong = re.search(r"<strong[^>]*>(.*?)</strong>", title_block, re.DOTALL)
                    span = re.search(r"<span[^>]*>(.*?)</span>", title_block, re.DOTALL)
                    title_de = text(strong[1]) if strong else None
                    title_en = text(span[1]) if span else None
                number_match = re.search(r"(?:episode|film)-(\\d+)$", url)
                number = int(number_match[1]) if number_match else None
                episodes.append(
                    AniworldEpisode(
                        url=url,
                        series=self.series,
                        season=self,
                        episode_number=number,
                        title_de=title_de,
                        title_en=title_en,
                    )
                )
            self.__episodes = episodes
        return self.__episodes

    @property
    def episode_count(self):
        if self.__episode_count is None:
            self.__episode_count = len(self._episode_rows)
        return self.__episode_count

    def download(self):
        run_each(self.episodes, "download")

    def watch(self):
        run_each(self.episodes, "watch")

    def syncplay(self):
        run_each(self.episodes, "syncplay")
