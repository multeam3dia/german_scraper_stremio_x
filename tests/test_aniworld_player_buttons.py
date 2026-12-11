"""Regression tests for AniWorld's current player-button markup."""
import unittest

from aniworld.config import Audio, Subtitles
from aniworld.models.aniworld_to.episode import AniworldEpisode


class AniWorldPlayerButtonTests(unittest.TestCase):
    def test_current_player_buttons_extract_hosters_and_language_tracks(self):
        episode = AniworldEpisode(
            "https://aniworld.to/anime/stream/example/staffel-1/episode-1"
        )
        episode._AniworldEpisode__html = """
        <button data-provider-name="VOE" data-language-id="1"
                data-play-url="/r?watch=123"></button>
        <button data-provider-name="Filemoon" data-language-id="1"
                data-play-url="/r?watch=456"></button>
        <button data-provider-name="VOE" data-language-id="3"
                data-play-url="/r?watch=789"></button>
        <button data-provider-name="EnglishHost" data-language-id="4"
                data-play-url="/r?watch=999"></button>
        """
        data = episode.provider_data._data

        self.assertEqual(
            data[(Audio.GERMAN, Subtitles.NONE)]["VOE"],
            "https://aniworld.to/r?watch=123",
        )
        self.assertEqual(
            data[(Audio.GERMAN, Subtitles.NONE)]["Filemoon"],
            "https://aniworld.to/r?watch=456",
        )
        self.assertEqual(
            data[(Audio.JAPANESE, Subtitles.GERMAN)]["VOE"],
            "https://aniworld.to/r?watch=789",
        )
        self.assertEqual(
            data[(Audio.ENGLISH, Subtitles.NONE)]["EnglishHost"],
            "https://aniworld.to/r?watch=999",
        )

    def test_legacy_player_list_markup_remains_supported(self):
        episode = AniworldEpisode(
            "https://aniworld.to/anime/stream/example/staffel-1/episode-1"
        )
        episode._AniworldEpisode__html = """
        <li data-lang-key="1">
          <a class="watchEpisode" href="/redirect/123"><h4>VOE</h4></a>
        </li>
        """
        data = episode.provider_data._data
        self.assertEqual(
            data[(Audio.GERMAN, Subtitles.NONE)]["VOE"],
            "https://aniworld.to/redirect/123",
        )


if __name__ == "__main__":
    unittest.main()
