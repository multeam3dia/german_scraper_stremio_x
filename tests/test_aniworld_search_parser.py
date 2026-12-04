"""Regression tests for AniWorld's redesigned search, poster and release feeds."""

import unittest
from unittest.mock import patch

from aniworld import search


NEW_CARD = """
<a href="/anime/example-show" class="v2-poster">
  <img src="/placeholder.gif" data-src="/media/example.jpg" alt="">
  <span class="v2-poster__title" title="Example &amp; Friends">Example &amp; Friends</span>
  <span class="v2-poster__sub">Action</span>
</a>
"""


class FakeResponse:
    def __init__(self, html):
        self.text = html

    def raise_for_status(self):
        return None


class FakeSession:
    def __init__(self, html):
        self.html = html
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.html)


class AniWorldSearchRedesignTests(unittest.TestCase):
    def test_v2_poster_card_is_parsed_and_url_is_canonicalized(self):
        result = search._parse_aniworld_cards(NEW_CARD)
        self.assertEqual(len(result), 1)
        self.assertEqual(
            result[0],
            {
                "title": "Example & Friends",
                "url": "https://aniworld.to/anime/stream/example-show",
                "genre": "Action",
                "poster_url": "https://aniworld.to/media/example.jpg",
            },
        )

    def test_new_anime_shelf_uses_current_section_id(self):
        page = (
            '<section aria-labelledby="v2-new-title">'
            + NEW_CARD
            + "</section>"
        )
        with patch.object(search, "_fetch_homepage", return_value=page):
            self.assertEqual(
                search.fetch_new_animes(),
                [{
                    "title": "Example & Friends",
                    "url": "https://aniworld.to/anime/stream/example-show",
                    "genre": "Action",
                    "poster_url": "https://aniworld.to/media/example.jpg",
                }],
            )

    def test_search_uses_new_get_endpoint_and_returns_legacy_adapter_shape(self):
        session = FakeSession(NEW_CARD)
        with patch.object(search, "GLOBAL_SESSION", session):
            result = search.query("Example")

        self.assertEqual(
            session.calls,
            [(
                "https://aniworld.to/ajax/search",
                {"params": {"term": "Example"}, "timeout": 15},
            )],
        )
        self.assertEqual(result[0]["link"], "/anime/stream/example-show")
        self.assertEqual(result[0]["title"], "Example & Friends")

    def test_latest_feed_merges_duplicate_language_rows_by_canonical_episode_url(self):
        row_de = """
        <tr>
          <td><span>01.12.2026 15:42</span></td>
          <td>Tuesday</td>
          <td><a href="/anime/example-show/staffel-1/episode-4">Example &amp; Friends</a></td>
          <td><span aria-label="Deutsch · Untertitel"></span></td>
        </tr>
        """
        row_en = row_de.replace("Deutsch · Untertitel", "Englisch · Untertitel")
        result = search._parse_aniworld_feed(
            '<table class="new-episodes-table">' + row_de + row_en + "</table>"
        )
        self.assertEqual(
            result,
            [{
                "title": "Example & Friends",
                "url": "https://aniworld.to/anime/stream/example-show/staffel-1/episode-4",
                "season": 1,
                "episode": 4,
                "date": "01.12.2026 15:42",
                "languages": ["japanese-german", "japanese-english"],
            }],
        )


if __name__ == "__main__":
    unittest.main()
