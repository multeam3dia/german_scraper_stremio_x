"""Regression coverage for AniWorld's December 2026 markup redesign."""
import unittest
from unittest.mock import patch

from aniworld.config import aniworld_page_url, normalize_aniworld_url
from aniworld.models.aniworld_to import AniworldEpisode, AniworldSeason, AniworldSeries


SERIES_URL = "https://aniworld.to/anime/stream/example"
SERIES_HTML = """
<h1 class="series-hero__title fw-bold"
    data-alternativetitles="例, Example Original">Example &amp; Friends</h1>
<div class="series-hero__poster">
  <img src="/placeholder.gif" data-src="/media/channel/example.jpg">
</div>
<p class="series-hero__meta">
  <a href="/jahr/2021">2021</a> – <a href="/jahr/2025">2025</a>
  FSK 12 <a href="https://www.imdb.com/title/tt1234567/">IMDb</a>
  <a href="/genre/action">Action</a>
  <span title="94 % von 10 Bewertungen mögen die Serie">94 %</span>
</p>
<p class="series-desc"><span data-desc-body>A description &amp; synopsis.</span></p>
<div class="series-desc__extra">
  <a href="/regisseur/a">Director A</a>
  <a href="/schauspieler/b">Actor B</a>
  <a href="/produzent/c">Studio C</a>
  <a href="/land/japan">Japan</a>
</div>
<nav id="season-nav">
  <a href="/anime/example/staffel-0">Filme</a>
  <a href="/anime/example/staffel-1">1</a>
  <a href="/anime/example/staffel-2">2</a>
  <a href="/anime/another-title/staffel-5">Different title</a>
</nav>
"""
SEASON_HTML = """
<tr class="episode-row" onclick="window.location='/anime/example/staffel-1/episode-1'">
  <strong class="episode-title-ger">Der Anfang &amp; das Ende</strong>
  <span class="episode-title-eng">The Beginning &amp; the End</span>
  <span class="lang-chip lang-chip--dub"><svg><use href="#icon-flag-german"></use></svg></span>
  <span class="lang-chip lang-chip--sub"><svg><use href="#icon-flag-english"></use></svg></span>
</tr>
<tr class="episode-row" onclick="window.location='/anime/example/staffel-1/episode-2'">
  <strong class="episode-title-ger">Zweiter Schritt</strong>
  <span class="episode-title-eng">Second Step</span>
  <span class="lang-chip lang-chip--sub"><svg><use href="#icon-flag-german"></use></svg></span>
</tr>
"""
EPISODE_HTML = """
<h1 class="episode-title">
  <span class="episode-title__main">Folge 1</span>
  <span class="episode-title__alt">Episode 1</span>
</h1>
"""


class FakeResponse:
    def __init__(self, html):
        self.text = html
        self.status_code = 200

    def raise_for_status(self):
        return None


class FakeSession:
    def __init__(self, mapping):
        self.mapping = mapping
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.mapping[url])


class AniWorldRedesignTests(unittest.TestCase):
    def test_public_and_internal_routes_normalize_without_changing_db_identity(self):
        public = "https://aniworld.to/anime/example/staffel-0/episode-4"
        canonical = "https://aniworld.to/anime/stream/example/filme/film-4"
        self.assertEqual(normalize_aniworld_url(public), canonical)
        self.assertEqual(aniworld_page_url(canonical), public)

    def test_series_metadata_aliases_and_season_links_parse_from_redesigned_markup(self):
        session = FakeSession({"https://aniworld.to/anime/example": SERIES_HTML})
        series = AniworldSeries("https://aniworld.to/anime/example", session=session)

        self.assertEqual(series.url, SERIES_URL)
        self.assertEqual(series.title, "Example & Friends")
        self.assertEqual(series.alternative_titles, ["例", "Example Original"])
        self.assertEqual(series.description, "A description & synopsis.")
        self.assertEqual(series.poster_url, "https://aniworld.to/media/channel/example.jpg")
        self.assertEqual(series.genres, ["Action"])
        self.assertEqual(series.release_year, "2021-2025")
        self.assertEqual(series.imdb, "tt1234567")
        self.assertEqual(series.age_rating, "12")
        self.assertEqual(series.rating, "94%")
        self.assertEqual(series.directors, ["Director A"])
        self.assertEqual(series.actors, ["Actor B"])
        self.assertEqual(series.producer, "Studio C")
        self.assertEqual(series.country, "Japan")
        self.assertEqual([s.season_number for s in series.seasons], [1, 2, 0])
        self.assertEqual(session.urls, ["https://aniworld.to/anime/example"])

    def test_new_season_rows_produce_episode_cache_and_language_badges(self):
        session = FakeSession({"https://aniworld.to/anime/example/staffel-1": SEASON_HTML})
        season = AniworldSeason(
            "https://aniworld.to/anime/stream/example/staffel-1",
            session=session,
        )
        self.assertEqual(season.episode_count, 2)
        episodes = season.episodes
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0].url, SERIES_URL + "/staffel-1/episode-1")
        self.assertEqual(episodes[0]._AniworldEpisode__title_de, "Der Anfang & das Ende")
        self.assertEqual(episodes[0]._AniworldEpisode__title_en, "The Beginning & the End")
        self.assertEqual(
            season.episode_languages[episodes[0].url],
            ("German Dub", "English Sub"),
        )
        self.assertEqual(
            season.episode_languages[episodes[1].url],
            ("German Sub",),
        )
        from providers.aniworld import AniWorldProvider
        from providers.base import ProviderTitle
        title = ProviderTitle(provider="aniworld", media_type="series", title="Example & Friends", url=SERIES_URL)
        class SeriesStub:
            def __init__(self, url):
                self.seasons = [season]
        with patch("providers.aniworld.AniworldSeries", SeriesStub):
            normalized = AniWorldProvider().get_seasons(title)
        self.assertEqual(normalized[0].episodes[0].available_languages, ["German Dub", "English Sub"])
        # Parsing the season index must not fetch each episode page.
        self.assertEqual(session.urls, ["https://aniworld.to/anime/example/staffel-1"])

    def test_episode_page_titles_use_new_classes_and_public_route(self):
        session = FakeSession({
            "https://aniworld.to/anime/example/staffel-1/episode-1": EPISODE_HTML
        })
        episode = AniworldEpisode(
            "https://aniworld.to/anime/stream/example/staffel-1/episode-1"
        )
        with patch("aniworld.models.aniworld_to.episode.GLOBAL_SESSION", session):
            self.assertEqual(episode.title_de, "Folge 1")
            self.assertEqual(episode.title_en, "Episode 1")
        self.assertEqual(
            session.urls,
            ["https://aniworld.to/anime/example/staffel-1/episode-1"],
        )

    def test_episode_accepts_public_route_but_keeps_canonical_url(self):
        episode = AniworldEpisode(
            "https://aniworld.to/anime/example/staffel-1/episode-2"
        )
        self.assertEqual(
            episode.url,
            "https://aniworld.to/anime/stream/example/staffel-1/episode-2",
        )


if __name__ == "__main__":
    unittest.main()
