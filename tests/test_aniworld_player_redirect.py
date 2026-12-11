"""Regression tests for the redesigned AniWorld /r player redirect."""

import unittest
from unittest.mock import patch

from aniworld.models.aniworld_to.episode import AniworldEpisode


EPISODE_URL = (
    "https://aniworld.to/anime/stream/my-hero-academia-anime/"
    "staffel-2/episode-2"
)
REDIRECT_URL = "https://aniworld.to/r?watch=example-token"
PROVIDER_URL = "https://voe.sx/e/example"


class FakeResponse:
    def __init__(self, url):
        self.url = url

    def raise_for_status(self):
        return None


class AniWorldPlayerRedirectTests(unittest.TestCase):
    def make_episode(self):
        episode = AniworldEpisode(EPISODE_URL)
        episode.selected_language = "German Dub"
        episode.selected_provider = "VOE"
        return episode

    def test_r_redirect_uses_browser_player_when_http_stays_on_aniworld(self):
        episode = self.make_episode()
        with (
            patch.object(episode, "provider_link", return_value=REDIRECT_URL),
            patch(
                "aniworld.models.aniworld_to.episode.GLOBAL_SESSION.get",
                return_value=FakeResponse("https://aniworld.to/"),
            ),
            patch(
                "aniworld.playwright.captcha.solve_sto_modal",
                return_value=PROVIDER_URL,
            ) as solve_player,
        ):
            self.assertEqual(episode.provider_url, PROVIDER_URL)

        solve_player.assert_called_once_with(
            EPISODE_URL,
            "VOE",
            "German Dub",
            redirect_url=REDIRECT_URL,
        )

    def test_normal_external_redirect_does_not_open_browser(self):
        episode = self.make_episode()
        with (
            patch.object(episode, "provider_link", return_value=REDIRECT_URL),
            patch(
                "aniworld.models.aniworld_to.episode.GLOBAL_SESSION.get",
                return_value=FakeResponse(PROVIDER_URL),
            ),
            patch(
                "aniworld.playwright.captcha.solve_sto_modal"
            ) as solve_player,
        ):
            self.assertEqual(episode.provider_url, PROVIDER_URL)

        solve_player.assert_not_called()


if __name__ == "__main__":
    unittest.main()
