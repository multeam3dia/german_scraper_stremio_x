"""Unit tests for the AniWorld and Serienstream index parsers."""

import unittest

from providers.indexes import _AniWorldIndexParser


class AniWorldIndexParserTests(unittest.TestCase):
    def test_accepts_new_and_legacy_series_routes_and_normalizes_them(self):
        html = """
        <a href="/anime/example-show">
          <h3>Example Show</h3>
          <img alt="Example Show Cover" data-src="/covers/example.jpg">
        </a>
        <a href="/anime/stream/legacy-show"><h3>Legacy Show</h3></a>
        <a href="/anime/example-show/staffel-1">Season page, not a series</a>
        <a href="/genre/action">Action</a>
        <a href="https://evil.example/anime/not-ours">External</a>
        """
        parser = _AniWorldIndexParser()
        parser.feed(html)
        parser.close()

        self.assertEqual(
            [item["url"] for item in parser.items],
            [
                "https://aniworld.to/anime/stream/example-show",
                "https://aniworld.to/anime/stream/legacy-show",
            ],
        )
        self.assertEqual(parser.items[0]["title"], "Example Show")
        self.assertEqual(
            parser.items[0]["poster_url"],
            "https://aniworld.to/covers/example.jpg",
        )

    def test_current_v2_poster_card_keeps_lazy_loaded_cover_url(self):
        parser = _AniWorldIndexParser()
        parser.feed(
            """
            <a href="/anime/example-show" class="v2-poster">
              <img src="/placeholder.gif" data-src="/media/example-poster.jpg" alt="">
              <span class="v2-poster__title" title="Example &amp; Friends">Example &amp; Friends</span>
            </a>
            """
        )
        parser.close()

        self.assertEqual(len(parser.items), 1)
        self.assertEqual(parser.items[0]["title"], "Example & Friends")
        self.assertEqual(
            parser.items[0]["poster_url"],
            "https://aniworld.to/media/example-poster.jpg",
        )

    def test_accepts_new_route_with_www_host_and_canonicalizes_host(self):
        parser = _AniWorldIndexParser()
        parser.feed('<a href="https://www.aniworld.to/anime/new-show"><h3>New Show</h3></a>')
        parser.close()
        self.assertEqual(
            parser.items[0]["url"],
            "https://aniworld.to/anime/stream/new-show",
        )


if __name__ == "__main__":
    unittest.main()
