"""Regression tests for the redesigned AniWorld /r player redirect."""

import unittest
from unittest.mock import patch

from aniworld.models.aniworld_to.episode import AniworldEpisode
from aniworld.models.common.http import get_saved_login_player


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
                "aniworld.models.aniworld_to.episode.get_saved_login_player",
                return_value=None,
            ),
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


    def test_saved_login_cookie_is_sent_only_to_first_party_player_url(self):
        class RedirectResponse(FakeResponse):
            status_code = 302
            is_redirect = True
            headers = {"Location": PROVIDER_URL}

        with (
            patch.dict("os.environ", {"ANIWORLD_ANIWORLD_REMEMBER_TOKEN": "safe-token"}),
            patch(
                "aniworld.models.common.http.GLOBAL_SESSION.get",
                side_effect=[RedirectResponse(REDIRECT_URL), FakeResponse(PROVIDER_URL)],
            ) as get,
        ):
            response = get_saved_login_player(
                REDIRECT_URL,
                host="aniworld.to",
                site_hosts=("aniworld.to",),
            )

        self.assertEqual(response.url, PROVIDER_URL)
        first_call = get.call_args_list[0]
        self.assertEqual(first_call.args[0], REDIRECT_URL)
        self.assertEqual(first_call.kwargs["headers"], {"Cookie": "remember_token=safe-token"})
        self.assertFalse(first_call.kwargs["allow_redirects"])
        second_call = get.call_args_list[1]
        self.assertEqual(second_call.args[0], PROVIDER_URL)
        self.assertNotIn("headers", second_call.kwargs)

    def test_saved_login_is_optional_when_token_is_not_configured(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("aniworld.models.common.http.GLOBAL_SESSION.get") as get,
        ):
            response = get_saved_login_player(
                REDIRECT_URL,
                host="aniworld.to",
                site_hosts=("aniworld.to",),
            )

        self.assertIsNone(response)
        get.assert_not_called()

    def test_saved_login_rejects_cookie_values_with_header_injection(self):
        with patch.dict(
            "os.environ",
            {"ANIWORLD_ANIWORLD_REMEMBER_TOKEN": "token\\r\\nCookie: stolen"},
        ):
            with self.assertRaises(ValueError):
                get_saved_login_player(
                    REDIRECT_URL,
                    host="aniworld.to",
                    site_hosts=("aniworld.to",),
                )

    def test_normal_external_redirect_does_not_open_browser(self):
        episode = self.make_episode()
        with (
            patch.object(episode, "provider_link", return_value=REDIRECT_URL),
            patch(
                "aniworld.models.aniworld_to.episode.get_saved_login_player",
                return_value=None,
            ),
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
