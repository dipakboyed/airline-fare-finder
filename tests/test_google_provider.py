import json
import urllib.parse
from datetime import date
from pathlib import Path

import pytest

from farefinder.config import load_search_config
from farefinder.models import FareOffer
from farefinder.providers.google_flights import (
    GoogleFlightsError,
    GoogleFlightsProvider,
    extract_items_from_html,
    google_flights_url,
    parse_itineraries,
)

FIXTURE = Path(__file__).parent / "fixtures" / "google_sea_ccu_items.json"

COMMON = dict(
    origin="SEA",
    destination="CCU",
    depart_date=date(2026, 7, 21),
    return_date=date(2026, 8, 4),
    cabin="ECONOMY",
    currency="USD",
    preferred_airlines=("SQ", "EK", "QR"),
    max_stops=1,
)


def load_items():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_fixture_parses_to_well_formed_offers():
    offers = parse_itineraries(load_items(), **COMMON)
    assert offers, "expected at least one offer from fixture"
    for o in offers:
        assert isinstance(o, FareOffer)
        assert o.is_well_formed(), f"malformed: {o}"
        assert o.airline in {"SQ", "EK", "QR"}
        assert o.max_stops <= 1
        assert o.currency == "USD"
        assert o.source == "google"
        assert o.booking_url.startswith("https://www.google.com/travel/flights")


def test_fixture_expected_carriers_and_prices():
    # Fixture holds QR ($1783) and EK ($2661); SQ has a hidden price -> skipped.
    offers = {o.airline: o for o in parse_itineraries(load_items(), **COMMON)}
    assert "QR" in offers and offers["QR"].price == 1783.0
    assert "EK" in offers and offers["EK"].price == 2661.0
    assert "SQ" not in offers  # price hidden by Google -> must be dropped, not crash


def test_preferred_airline_filter():
    offers = parse_itineraries(load_items(), **{**COMMON, "preferred_airlines": ("QR",)})
    assert {o.airline for o in offers} == {"QR"}


def test_max_stops_filter_excludes_too_many():
    offers = parse_itineraries(load_items(), **{**COMMON, "max_stops": 0})
    assert offers == []  # all fixture itineraries have 1 stop


def test_empty_and_garbage_items_do_not_raise():
    assert parse_itineraries(None, **COMMON) == []
    assert parse_itineraries([], **COMMON) == []
    assert parse_itineraries([[["QR"]], [123], "junk"], **COMMON) == []


def test_google_url_is_well_formed():
    url = google_flights_url("SEA", "CCU", date(2026, 7, 21), date(2026, 8, 4), "BUSINESS")
    assert url.startswith("https://www.google.com/travel/flights?q=")
    assert "SEA" in url and "CCU" in url


def google_html(items):
    payload = [None, None, None, [items]]
    return '<script class="ds:1">AF_initDataCallback({data:' + json.dumps(payload) + ',sideChannel:{}});</script>'


def test_extract_items_from_html_handles_hidden_prices():
    items = load_items()
    assert extract_items_from_html(google_html(items)) == items
    assert extract_items_from_html(google_html(None)) == []


@pytest.mark.parametrize("html", [
    "<html><title>Consent</title></html>",
    '<script class="ds:1">data:invalid,sideChannel:{}</script>',
    '<script class="ds:1">data:[],sideChannel:{}</script>',
    google_html(42),
])
def test_extract_items_rejects_missing_or_invalid_data(html):
    with pytest.raises(GoogleFlightsError):
        extract_items_from_html(html)


def test_google_error_status_is_not_misreported_as_schema_drift():
    html = '<script class="ds:1">AF_initDataCallback({data:[null],errorHasStatus: true,sideChannel:{}});</script>'
    with pytest.raises(GoogleFlightsError, match="error status") as error:
        extract_items_from_html(html)
    assert "schema drift" not in str(error.value)


def test_extract_items_ignores_trailing_callback_metadata():
    html = google_html(load_items()).replace("sideChannel:{}", "sideChannel:{value:[1,2]}")
    assert extract_items_from_html(html) == load_items()


def test_query_filters_both_legs_without_relaxing_trip(monkeypatch):
    import fast_flights

    cfg = load_search_config(Path(__file__).parents[1] / "config/searches/sea-ccu.yaml")
    captured = {}

    def create_filter(**kwargs):
        captured.update(kwargs)
        return "query"

    monkeypatch.setattr(fast_flights, "create_filter", create_filter)
    monkeypatch.setattr(fast_flights, "fetch_flights_html", lambda query: "html")
    result = GoogleFlightsProvider(0)._fetch_html(cfg, cfg.depart_from, date(2027, 2, 18), "BUSINESS")
    assert result == "html"
    assert [f.airlines for f in captured["flights"]] == [["SQ"], ["SQ"]]
    assert [f.max_stops for f in captured["flights"]] == [1, 1]
    assert captured["passengers"].adults == 3
    assert captured["seat"] == "business"
    assert captured["currency"] == "USD"


def test_singapore_hidden_price_is_diagnosed_not_reported_as_a_fare(monkeypatch):
    cfg = load_search_config(Path(__file__).parents[1] / "config/searches/sea-ccu.yaml")
    provider = GoogleFlightsProvider(0)
    monkeypatch.setattr(provider, "_fetch_html", lambda *args: google_html(load_items()))
    assert provider.search(cfg, [(cfg.depart_from, date(2027, 2, 18))], ["BUSINESS"]) == []
    assert "3 itineraries, 1 without a usable price" in provider.notes[0]
    assert "airlines=SQ" in provider.notes[0]
    assert "blocked" not in provider.notes[0]


def test_fetch_failure_is_reported_and_other_searches_continue(monkeypatch):
    cfg = load_search_config(Path(__file__).parents[1] / "config/searches/sea-ccu.yaml")
    provider = GoogleFlightsProvider(0)

    def fetch(cfg, dep, ret, cabin):
        if cabin == "BUSINESS":
            raise OSError("network unavailable")
        items = load_items()
        items[2][1] = [[None, 4500]]
        return google_html(items)

    monkeypatch.setattr(provider, "_fetch_html", fetch)
    offers = provider.search(cfg, [(cfg.depart_from, date(2027, 2, 18))], ["BUSINESS", "PREMIUM_ECONOMY"])
    assert len(offers) == 1
    assert offers[0].airline == "SQ"
    assert "fetch failed: OSError: network unavailable" in provider.notes[0]


def test_offer_link_preserves_the_actual_fetch_query(monkeypatch):
    import fast_flights

    cfg = load_search_config(Path(__file__).parents[1] / "config/searches/sea-ccu.yaml")
    captured = {}

    def fetch(query):
        captured.update(query.params())
        items = load_items()
        items[2][1] = [[None, 4500]]
        return google_html(items)

    monkeypatch.setattr(fast_flights, "fetch_flights_html", fetch)
    offers = GoogleFlightsProvider(0).search_pair(cfg, cfg.depart_from, date(2027, 2, 18), "BUSINESS")
    assert len(offers) == 1
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(offers[0].booking_url).query, keep_blank_values=True))
    assert params == captured
