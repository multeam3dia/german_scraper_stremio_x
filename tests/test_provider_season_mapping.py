"""Tests for provider-to-canonical season numbering in GSX playback."""

import unittest

from providers.lazy import _canonical_season_number, _provider_season_number


class ProviderSeasonMappingTests(unittest.TestCase):
    def test_provider_season_is_exposed_as_canonical_season(self):
        entry = {"season_mapping": {"1": 4}}
        self.assertEqual(_canonical_season_number(entry, 1), 4)

    def test_canonical_season_is_translated_back_for_provider_lookup(self):
        entry = {"season_mapping": {"1": 4}}
        self.assertEqual(_provider_season_number(entry, 4), 1)

    def test_unmapped_seasons_keep_identity_numbering(self):
        entry = {"season_mapping": {"1": 4}}
        self.assertEqual(_canonical_season_number(entry, 2), 2)
        self.assertEqual(_provider_season_number(entry, 5), 5)

    def test_ambiguous_reverse_mapping_does_not_guess(self):
        entry = {"season_mapping": {"1": 4, "2": 4}}
        self.assertEqual(_provider_season_number(entry, 4), 4)


if __name__ == "__main__":
    unittest.main()
