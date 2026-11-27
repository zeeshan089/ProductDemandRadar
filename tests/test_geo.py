"""Tests for coordinate -> geo scope resolution.

Nominatim is never contacted here: the payloads below are real responses
captured from the live service, and the resolution logic is pure so it can be
tested against them directly.
"""

from __future__ import annotations

import unittest

from pdradar.geo import (
    TRENDS_SUBDIVISION_COUNTRIES,
    GeocodingError,
    build_user_agent,
    resolve_from_payload,
    reverse_geocode,
    validate_coordinates,
)

from .support import make_settings


def payload(address: dict) -> dict:
    return {"place_id": 1, "address": address}


# Captured from nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=8.
SAN_FRANCISCO = payload(
    {
        "city": "San Francisco",
        "county": "San Francisco",
        "state": "California",
        "ISO3166-2-lvl4": "US-CA",
        "country": "United States",
        "country_code": "us",
    }
)
MUMBAI = payload(
    {
        "state_district": "Mumbai Suburban District",
        "state": "Maharashtra",
        "ISO3166-2-lvl4": "IN-MH",
        "country": "India",
        "country_code": "in",
    }
)
PARIS = payload(
    {
        "city": "Paris",
        "state": "Ile-de-France",
        "ISO3166-2-lvl4": "FR-IDF",
        "country": "France",
        "country_code": "fr",
    }
)
NAIROBI = payload(
    {
        "state": "Nairobi County",
        "ISO3166-2-lvl4": "KE-30",
        "country": "Kenya",
        "country_code": "ke",
    }
)
LONDON = payload(
    {
        "state": "England",
        "ISO3166-2-lvl4": "GB-ENG",
        "country": "United Kingdom",
        "country_code": "gb",
    }
)


class TestCoordinateValidation(unittest.TestCase):
    def test_rounds_to_coarse_precision(self) -> None:
        """Coordinates are blunted before they leave the process."""
        self.assertEqual(validate_coordinates(37.774929, -122.419418), (37.77, -122.42))

    def test_rejects_out_of_range(self) -> None:
        for lat, lon in ((91.0, 0.0), (-91.0, 0.0), (0.0, 181.0), (0.0, -181.0)):
            with self.assertRaises(GeocodingError):
                validate_coordinates(lat, lon)

    def test_rejects_non_numeric(self) -> None:
        with self.assertRaises(GeocodingError):
            validate_coordinates("north", 0.0)  # type: ignore[arg-type]


class TestResolution(unittest.TestCase):
    def test_supported_country_resolves_to_subdivision(self) -> None:
        location = resolve_from_payload(SAN_FRANCISCO)
        self.assertEqual(location.geo, "US-CA")
        self.assertEqual(location.country_code, "US")
        self.assertEqual(location.label, "California, United States")
        self.assertTrue(location.is_subdivision)
        self.assertEqual(location.notes, [])

    def test_india_resolves_to_state(self) -> None:
        location = resolve_from_payload(MUMBAI)
        self.assertEqual(location.geo, "IN-MH")
        self.assertEqual(location.label, "Maharashtra, India")

    def test_uk_nation_is_a_supported_subdivision(self) -> None:
        self.assertEqual(resolve_from_payload(LONDON).geo, "GB-ENG")

    def test_france_falls_back_to_country(self) -> None:
        """France is the reason the allowlist exists.

        Nominatim returns the current ISO 3166-2 code (FR-IDF), but Google
        Trends only accepts the legacy pre-2016 French region codes (FR-J)
        and answers HTTP 400 for anything else. Country level is the honest
        answer rather than guessing at a code vintage.
        """
        location = resolve_from_payload(PARIS)
        self.assertEqual(location.geo, "FR")
        self.assertEqual(location.country_code, "FR")
        self.assertEqual(location.label, "France")
        self.assertFalse(location.is_subdivision)
        self.assertTrue(any("region codes" in note for note in location.notes))

    def test_unsupported_country_falls_back_and_explains(self) -> None:
        location = resolve_from_payload(NAIROBI)
        self.assertEqual(location.geo, "KE")
        self.assertEqual(location.label, "Kenya")
        self.assertTrue(location.notes)

    def test_france_is_not_in_the_allowlist(self) -> None:
        self.assertNotIn("FR", TRENDS_SUBDIVISION_COUNTRIES)
        self.assertIn("US", TRENDS_SUBDIVISION_COUNTRIES)

    def test_country_only_payload(self) -> None:
        location = resolve_from_payload(payload({"country": "Japan", "country_code": "jp"}))
        self.assertEqual(location.geo, "JP")
        self.assertEqual(location.label, "Japan")

    def test_mismatched_subdivision_prefix_is_ignored(self) -> None:
        """A code that does not belong to the country must not be trusted."""
        location = resolve_from_payload(
            payload(
                {
                    "country": "United States",
                    "country_code": "us",
                    "ISO3166-2-lvl4": "CA-ON",
                }
            )
        )
        self.assertEqual(location.geo, "US")

    def test_missing_country_is_an_error(self) -> None:
        with self.assertRaises(GeocodingError):
            resolve_from_payload(payload({"city": "Nowhere"}))


class FakeClient:
    """Stands in for :class:`pdradar.net.HttpClient`."""

    def __init__(self, response: object) -> None:
        self.response = response
        self.calls: list[dict] = []

    def get_json(self, url: str, **kwargs: object) -> object:
        self.calls.append({"url": url, **kwargs})
        return self.response


class TestReverseGeocode(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings()

    def test_sends_rounded_coordinates(self) -> None:
        client = FakeClient(SAN_FRANCISCO)
        reverse_geocode(self.settings, 37.774929, -122.419418, client=client)
        params = client.calls[0]["params"]
        self.assertEqual(params["lat"], 37.77)
        self.assertEqual(params["lon"], -122.42)
        self.assertEqual(params["format"], "jsonv2")

    def test_unmappable_coordinates_raise(self) -> None:
        """Mid-ocean coordinates come back as HTTP 200 with an error body."""
        client = FakeClient({"error": "Unable to geocode"})
        with self.assertRaises(GeocodingError):
            reverse_geocode(self.settings, 30.0, -40.0, client=client)

    def test_unexpected_payload_raises(self) -> None:
        with self.assertRaises(GeocodingError):
            reverse_geocode(self.settings, 1.0, 1.0, client=FakeClient(["not", "a", "dict"]))


class TestUserAgent(unittest.TestCase):
    def test_contact_is_appended(self) -> None:
        settings = make_settings()
        settings.web.nominatim_user_agent = "ProductDemandRadar/0.1"
        settings.web.nominatim_contact = "radar@yourdomain.com"
        self.assertEqual(
            build_user_agent(settings),
            "ProductDemandRadar/0.1 (contact: radar@yourdomain.com)",
        )

    def test_contact_is_not_duplicated(self) -> None:
        settings = make_settings()
        settings.web.nominatim_user_agent = "Radar/0.1 (radar@yourdomain.com)"
        settings.web.nominatim_contact = "radar@yourdomain.com"
        self.assertEqual(build_user_agent(settings), "Radar/0.1 (radar@yourdomain.com)")

    def test_default_agent_avoids_the_placeholder_nominatim_blocks(self) -> None:
        """Nominatim answers 403 to any User-Agent containing example.com."""
        self.assertNotIn("example.com", build_user_agent(make_settings()))


if __name__ == "__main__":
    unittest.main()
