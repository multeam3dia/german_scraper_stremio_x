"""Tests for the SQLite-backed Stremio catalog routes."""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch

import catalog_db
import app
from catalog_identity import add_external_id, create_title, link_provider_title


class CatalogRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous_path = os.environ.get("CATALOG_DB_PATH")
        os.environ["CATALOG_DB_PATH"] = os.path.join(self.tmp.name, "catalog.sqlite3")
        catalog_db.init_db()
        catalog_db.record_discovery(
            "series",
            "tt1234567",
            "serienstream",
            "Provider title",
            year=2020,
            metadata={
                "poster_url": "https://provider.example/poster.jpg",
                "description": "Provider description",
            },
            genres=["Action"],
        )
        catalog_db.update_title_metadata(
            "series",
            "tt1234567",
            {
                "tmdb": {
                    "title": "Localized title",
                    "year": 2021,
                    "poster_url": "https://image.tmdb.org/t/p/w500/poster.jpg",
                    "backdrop_url": "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
                    "overview": "TMDB overview",
                },
                "mdblist": {
                    "status": "found",
                    "imdb_rating": 8.4,
                    "description": "MDBList fallback description",
                },
            },
            genres=["Action"],
        )

    def tearDown(self):
        if self.previous_path is None:
            os.environ.pop("CATALOG_DB_PATH", None)
        else:
            os.environ["CATALOG_DB_PATH"] = self.previous_path
        self.tmp.cleanup()

    def test_catalog_route_maps_sqlite_record_to_stremio_meta(self):
        response = app.get_catalog("series", "german_scraper_shows", genre="Action")
        self.assertEqual(len(response["metas"]), 1)
        meta = response["metas"][0]
        self.assertEqual(meta["id"], "tt1234567")
        self.assertEqual(meta["name"], "Localized title")
        self.assertEqual(meta["poster"], "https://image.tmdb.org/t/p/w500/poster.jpg")
        self.assertEqual(meta["background"], "https://image.tmdb.org/t/p/w1280/backdrop.jpg")
        self.assertEqual(meta["description"], "TMDB overview")
        self.assertEqual(meta["imdbRating"], "8.4")
        self.assertEqual(meta["genres"], ["Action"])

    def test_path_encoded_extra_arguments_are_parsed(self):
        response = app.get_catalog_with_extra(
            "series", "german_scraper_shows", "genre=Action&skip=0&search=Localized"
        )
        self.assertEqual([meta["id"] for meta in response["metas"]], ["tt1234567"])

    def test_local_catalog_can_be_disabled_without_disabling_live_resources(self):
        with patch.dict(os.environ, {"ENABLE_LOCAL_CATALOG": "false"}):
            manifest = app._manifest_response()
            catalog = app.get_catalog("series", "german_scraper_shows")

        self.assertEqual(manifest["catalogs"], [])
        self.assertIn("stream", manifest["resources"])
        self.assertIn("meta", manifest["resources"])
        self.assertEqual(catalog, {"metas": []})

    def test_sqlite_failure_does_not_break_app_startup_or_manifest(self):
        with patch.dict(os.environ, {"ENABLE_LOCAL_CATALOG": "true"}), patch(
            "app.init_db", side_effect=RuntimeError("database unavailable")
        ), patch(
            "app.list_genres", side_effect=RuntimeError("database unavailable")
        ):
            asyncio.run(app.initialize_catalog_database())
            manifest = app._manifest_response()

        self.assertEqual(len(manifest["catalogs"]), 1)
        self.assertEqual(manifest["catalogs"][0]["type"], "series")
        self.assertIn("stream", manifest["resources"])

    def test_meta_route_uses_cached_mdblist_fields_without_overwriting_metadata(self):
        canonical_meta = {
            "id": "tt1234567",
            "type": "series",
            "name": "Canonical series title",
            "videos": [{
                "id": "tt1234567:1:1",
                "title": "Pilot",
                "season": 1,
                "episode": 1,
            }],
        }
        with patch("app.get_series_meta", return_value={"meta": canonical_meta}):
            response = app.get_meta("series", "tt1234567")

        meta = response["meta"]
        self.assertEqual(meta["name"], "Canonical series title")
        self.assertEqual(meta["imdbRating"], "8.4")
        self.assertEqual(meta["description"], "MDBList fallback description")
        self.assertEqual(meta["videos"], canonical_meta["videos"])

    def test_meta_route_fetches_mdblist_on_demand_for_core_metadata_gap(self):
        catalog_db.record_discovery(
            "series", "tt7654321", "aniworld", "Missing Metadata Show", year=2022
        )
        canonical_meta = {
            "id": "tt7654321",
            "type": "series",
            "name": "Missing Metadata Show",
            "videos": [],
        }
        fetched = {
            "status": "found",
            "poster_url": "https://mdblist.example/poster.jpg",
            "description": "MDBList overview",
            "year": 2022,
        }
        with patch.dict(os.environ, {"MDBLIST_API_KEY": "test-key"}), patch(
            "app.get_series_meta", return_value={"meta": canonical_meta}
        ), patch("app.find_mdblist_metadata", return_value=fetched) as lookup:
            first = app.get_meta("series", "tt7654321")
            second = app.get_meta("series", "tt7654321")

        lookup.assert_called_once()
        self.assertEqual(first["meta"]["poster"], fetched["poster_url"])
        self.assertEqual(first["meta"]["description"], fetched["description"])
        self.assertEqual(second["meta"]["description"], fetched["description"])
        stored = catalog_db.get_title_metadata("series", "tt7654321")
        self.assertEqual(stored["metadata"]["mdblist"]["status"], "found")

    def test_meta_route_persists_mdblist_no_match_and_does_not_retry(self):
        catalog_db.record_discovery(
            "movie", "tt7654322", "serienstream", "Missing Movie Metadata", year=2021
        )
        with patch.dict(os.environ, {"MDBLIST_API_KEY": "test-key"}), patch(
            "app.get_metadata",
            return_value={"id": "tt7654322", "type": "movie", "name": "Example"},
        ), patch(
            "app.find_mdblist_metadata", side_effect=app.MDBListNotFound("not found")
        ) as lookup:
            app.get_meta("movie", "tt7654322")
            app.get_meta("movie", "tt7654322")

        lookup.assert_called_once()
        stored = catalog_db.get_title_metadata("movie", "tt7654322")
        self.assertEqual(stored["metadata"]["mdblist"]["status"], "no_match")

    def test_meta_route_does_not_query_mdblist_when_core_fields_exist(self):
        canonical_meta = {
            "id": "tt1234567",
            "type": "series",
            "name": "Complete",
            "poster": "https://example.org/poster.jpg",
            "description": "Complete description",
            "releaseInfo": "2020",
            "videos": [],
        }
        with patch.dict(os.environ, {"MDBLIST_API_KEY": "test-key"}), patch(
            "app.get_series_meta", return_value={"meta": canonical_meta}
        ), patch("app.find_mdblist_metadata") as lookup:
            app.get_meta("series", "tt1234567")
        lookup.assert_not_called()

    def test_meta_fallback_preserves_canonical_episode_list(self):
        canonical_meta = {
            "id": "tt7654321",
            "type": "series",
            "name": "Example",
            "videos": [{
                "id": "tt7654321:1:1",
                "title": "Pilot",
                "season": 1,
                "episode": 1,
            }],
        }
        with patch("app.get_series_meta", side_effect=RuntimeError("catalog unavailable")), patch(
            "app.get_metadata", return_value=canonical_meta
        ):
            response = app.get_meta("series", "tt7654321")

        self.assertEqual(response["meta"]["videos"], canonical_meta["videos"])




    def test_first_episode_streams_append_correction_action_after_playable_streams(self):
        provider_url = "https://aniworld.to/anime/stream/provider-show"
        catalog_db.record_discovery(
            "series", "tt1234567", "aniworld", "Provider title",
            provider_title="Provider title", provider_url=provider_url,
        )
        playable = [{"name": "720p", "url": "https://cdn.example/episode.mp4"}]
        with patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://addon.example"}), patch(
            "app.get_series_streams_for_episode", return_value=playable
        ):
            response = app.get_stream("series", "tt1234567:1:1")

        self.assertEqual(response["streams"][0], playable[0])
        self.assertEqual(len(response["streams"]), 2)
        correction = response["streams"][1]
        self.assertEqual(correction["name"], "Zuordnung korrigieren")
        self.assertEqual(
            correction["title"], "Falscher Titel? Richtige Zuordnung für Aniworld melden"
        )
        self.assertTrue(correction["externalUrl"].startswith(
            "https://addon.example/correction/"
        ))
        token = correction["externalUrl"].rsplit("/", 1)[-1]
        form = app.correction_form(token)
        self.assertEqual(form.status_code, 200)
        self.assertIn("Richtige IMDb-ID", form.body.decode("utf-8"))

    def test_correction_action_is_not_added_to_later_episodes(self):
        provider_url = "https://aniworld.to/anime/stream/provider-show"
        catalog_db.record_discovery(
            "series", "tt1234567", "aniworld", "Provider title",
            provider_title="Provider title", provider_url=provider_url,
        )
        playable = [{"name": "720p", "url": "https://cdn.example/episode.mp4"}]
        with patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://addon.example"}), patch(
            "app.get_series_streams_for_episode", return_value=playable
        ):
            response = app.get_stream("series", "tt1234567:1:2")
        self.assertEqual(response["streams"], playable)


    def test_gsx_titles_without_imdb_are_listed_in_separate_catalog(self):
        title_id = create_title(
            "series", "Series without IMDb", year=2024,
            metadata={"description": "Canonical description"},
        )
        link_provider_title(
            title_id, "aniworld",
            "https://aniworld.to/anime/stream/no-imdb",
            provider_title="Series without IMDb",
        )
        manifest = app._manifest_response()
        gsx_catalogs = [
            item for item in manifest["catalogs"]
            if item["id"] == "german_scraper_gsx_shows"
        ]
        self.assertEqual(len(gsx_catalogs), 1)
        response = app.get_catalog("series", "german_scraper_gsx_shows")
        self.assertEqual(len(response["metas"]), 1)
        self.assertEqual(response["metas"][0]["id"], title_id)
        self.assertEqual(response["metas"][0]["name"], "Series without IMDb")
        self.assertEqual(
            response["metas"][0]["description"], "Canonical description"
        )

    def test_manifest_accepts_canonical_gsx_ids(self):
        manifest = app._manifest_response()
        self.assertIn("gsx:series:", manifest["idPrefixes"])
        self.assertIn("gsx:movie:", manifest["idPrefixes"])

    def test_gsx_series_meta_is_routed_to_canonical_provider_metadata(self):
        title_id = create_title("series", "Series without IMDb")
        link_provider_title(
            title_id, "aniworld",
            "https://aniworld.to/anime/stream/example",
            provider_title="Series without IMDb",
        )
        expected = {
            "meta": {
                "id": title_id, "type": "series",
                "name": "Series without IMDb", "videos": [],
            }
        }
        with patch("app.get_gsx_series_meta", return_value=expected) as resolver:
            response = app.get_meta("series", title_id)
        self.assertEqual(response, expected)
        resolver.assert_called_once_with(title_id)

    def test_gsx_meta_includes_correction_link_and_moves_provider_link(self):
        title_id = create_title("series", "Wrong GSX title")
        provider_url = "https://aniworld.to/anime/stream/wrong-gsx-title"
        link_provider_title(
            title_id, "aniworld", provider_url,
            provider_title="Provider title for correction",
        )
        expected = {
            "meta": {
                "id": title_id, "type": "series",
                "name": "Wrong GSX title", "videos": [],
            }
        }
        with patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://addon.example"}), patch(
            "app.get_gsx_series_meta", return_value=expected
        ):
            response = app.get_meta("series", title_id)

        links = response["meta"].get("links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["name"], "Zuordnung korrigieren (Aniworld)")
        token = links[0]["url"].rsplit("/", 1)[-1]
        form = app.correction_form(token)
        self.assertEqual(form.status_code, 200)
        self.assertIn("Provider title for correction", form.body.decode("utf-8"))

        result = app.apply_gsx_identity_correction(token, "tt7654321", "Correct GSX title")
        self.assertEqual(result["target_imdb_id"], "tt7654321")
        self.assertEqual(result["target_title"], "Correct GSX title")
        self.assertEqual(
            app.get_gsx_provider_links(title_id), []
        )
        corrected = app.get_canonical_title(result["target_title_id"])
        self.assertEqual(corrected["external_ids"]["imdb"]["id"], "tt7654321")
        self.assertEqual(
            app.get_gsx_provider_links(result["target_title_id"])[0]["provider_url"],
            provider_url,
        )
        with self.assertRaises(ValueError):
            app.apply_gsx_identity_correction(token, "tt7654322", "Second target")

    def test_gsx_series_stream_route_uses_canonical_provider_resolver(self):
        title_id = create_title("series", "Series without IMDb")
        episode_id = f"{title_id}:1:2"
        expected = [{"name": "Direct provider stream", "url": "https://cdn.example/episode.mp4"}]
        with patch("app.get_gsx_series_streams_for_episode", return_value=expected) as resolver:
            response = app.get_stream("series", episode_id)
        self.assertEqual(response["streams"], expected)
        resolver.assert_called_once_with(title_id, 1, 2)

    def test_manifest_advertises_only_configured_catalog_sources(self):
        manifest = app._manifest_response()
        self.assertIn("meta", manifest["resources"])
        self.assertNotIn("player", manifest["resources"])
        player_manifest = app._manifest_response(enable_player_events=True)
        self.assertIn(
            "player",
            [
                resource if isinstance(resource, str) else resource.get("name")
                for resource in player_manifest["resources"]
            ],
        )
        self.assertEqual(len(manifest["catalogs"]), 1)
        show_catalog = manifest["catalogs"][0]
        self.assertEqual(show_catalog["id"], "german_scraper_shows")
        self.assertEqual(show_catalog["type"], "series")
        extra_names = [item["name"] for item in show_catalog["extra"]]
        self.assertIn("search", extra_names)
        self.assertIn("skip", extra_names)
        self.assertIn("genre", extra_names)
        self.assertEqual(show_catalog["genres"], ["Action"])


    def test_imdb_meta_correction_links_include_gsx_provider_sources(self):
        title_id = create_title("series", "A Condition Called Love")
        add_external_id(
            title_id, "imdb", "tt29899598",
            source="manual_test", confidence=1.0, verified=True,
        )
        provider_url = "https://aniworld.to/anime/stream/a-condition-called-love"
        link_provider_title(
            title_id, "aniworld", provider_url,
            provider_title="A Condition Called Love",
        )

        response = app._attach_identity_correction_links(
            {"meta": {"id": "tt29899598", "type": "series", "name": "A Condition Called Love"}},
            "series", "tt29899598", "https://addon.example",
        )

        links = response["meta"].get("links", [])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["name"], "Zuordnung korrigieren (Aniworld)")
        self.assertIn("/correction/", links[0]["url"])
        token = links[0]["url"].rsplit("/", 1)[-1]
        request = app.get_gsx_identity_correction_request(token)
        self.assertEqual(request["title_id"], title_id)
        self.assertEqual(request["provider_url"], provider_url)

    def test_identity_correction_link_and_submission_reassign_provider_entry(self):
        catalog_db.record_discovery(
            "series", "tt1111111", "aniworld", "Wrong Mapping",
            provider_title="Provider Show",
            provider_url="https://aniworld.to/anime/stream/provider-show",
            year=2020,
        )
        response = app._attach_identity_correction_links(
            {"meta": {"id": "tt1111111", "type": "series", "name": "Wrong Mapping"}},
            "series", "tt1111111", "https://addon.example",
        )
        self.assertEqual(len(response["meta"]["links"]), 1)
        token = response["meta"]["links"][0]["url"].rsplit("/", 1)[-1]
        self.assertTrue(token)
        form = app.correction_form(token)
        self.assertEqual(form.status_code, 200)
        self.assertIn("Richtige IMDb-ID", form.body.decode("utf-8"))

        result = catalog_db.apply_identity_correction(token, "tt2222222", "Correct Show")
        self.assertEqual(result["target_imdb_id"], "tt2222222")
        self.assertEqual(
            catalog_db.get_provider_entries_for_title("series", "tt1111111"), []
        )
        moved = catalog_db.get_provider_entries_for_title("series", "tt2222222")
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["provider_title"], "Provider Show")
        with self.assertRaises(ValueError):
            catalog_db.apply_identity_correction(token, "tt3333333", "Another Show")

    def test_manual_identity_correction_wins_over_future_provider_recrawls(self):
        provider_url = "https://serienstream.to/serie/example"
        catalog_db.record_discovery(
            "series", "tt4444444", "serienstream", "Wrong Mapping",
            provider_title="Provider Example", provider_url=provider_url,
        )
        token = catalog_db.create_identity_correction_token(
            "series", "tt4444444", "serienstream", provider_url,
        )
        catalog_db.apply_identity_correction(token, "tt5555555", "Correct Mapping")

        # A later automatic resolver/crawler result for the old ID must not undo
        # the user's explicit correction for this exact provider URL.
        catalog_db.record_discovery(
            "series", "tt4444444", "serienstream", "Wrong Mapping",
            provider_title="Provider Example", provider_url=provider_url,
        )
        catalog_db.record_unresolved_title(
            "serienstream", provider_url, "Provider Example", "series",
        )
        self.assertEqual(
            catalog_db.get_provider_entries_for_title("series", "tt4444444"), []
        )
        corrected = catalog_db.get_provider_entries_for_title("series", "tt5555555")
        self.assertEqual(len(corrected), 1)
        self.assertEqual(corrected[0]["provider_url"], provider_url)
        self.assertEqual(catalog_db.get_unresolved_titles(provider="serienstream"), [])

    def test_identity_correction_rejects_invalid_imdb_ids(self):
        catalog_db.record_discovery(
            "series", "tt3333333", "aniworld", "Source",
            provider_url="https://aniworld.to/anime/stream/source",
        )
        token = catalog_db.create_identity_correction_token(
            "series", "tt3333333", "aniworld",
            "https://aniworld.to/anime/stream/source",
        )
        with self.assertRaises(ValueError):
            catalog_db.apply_identity_correction(token, "not-an-imdb-id")

if __name__ == "__main__":
    unittest.main()
