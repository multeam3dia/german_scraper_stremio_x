"""Regression tests for safe Turnstile checkbox retry behaviour."""

import time
import unittest
from unittest.mock import Mock, patch

from aniworld.playwright.captcha import _ChallengeSolver


class ChallengeSolverTests(unittest.TestCase):
    @patch("aniworld.playwright.captcha._present_challenge_kinds", return_value=["turnstile"])
    @patch("aniworld.playwright.captcha._is_challenge_token_ready", return_value=False)
    @patch("aniworld.playwright.captcha._click_challenge_checkbox", return_value=True)
    def test_checkbox_is_not_clicked_repeatedly_while_token_is_pending(
        self, click_checkbox, _token_ready, _challenge_kinds
    ):
        solver = _ChallengeSolver()
        solver._first_seen["turnstile"] = time.time() - 10
        page = Mock()

        self.assertFalse(solver.ready_to_submit(page))
        self.assertEqual(click_checkbox.call_count, 1)

        # Simulate the old retry interval expiring without a token.
        solver._last_click["turnstile"] = time.time() - 10
        logger = Mock()
        self.assertFalse(solver.ready_to_submit(page, logger))

        self.assertEqual(click_checkbox.call_count, 1)
        logger.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
