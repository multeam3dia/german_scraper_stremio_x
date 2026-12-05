"""Tests for optional AniWorld account authentication."""

import os
import unittest
from unittest.mock import patch

from aniworld.models.aniworld_to.auth import ensure_aniworld_login


class AniWorldAuthTests(unittest.TestCase):
    def test_login_is_skipped_when_credentials_are_not_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(ensure_aniworld_login())

    def test_login_is_skipped_when_only_one_credential_is_configured(self):
        with patch.dict(
            os.environ,
            {"ANIWORLD_EMAIL": "user@example.test"},
            clear=True,
        ):
            self.assertFalse(ensure_aniworld_login())


if __name__ == "__main__":
    unittest.main()
