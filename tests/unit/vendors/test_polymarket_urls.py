"""Market links must open the market, not Polymarket's homepage."""
from __future__ import annotations

import pytest

from vendors.polymarket.urls import polymarket_market_url, repair_polymarket_url

SLUG = "will-5-ships-transit-the-strait-of-hormuz-on-any-day-week-of-november-23"
EVENT = "peak-daily-ship-traffic-through-the-strait-of-hormuz-week-of-november-23"


def test_a_market_slug_alone_links_to_the_market_not_the_homepage() -> None:
    """Regression: ``/?marketSlug=`` renders the homepage; ``/market/`` redirects to the market."""
    assert polymarket_market_url(slug=SLUG) == f"https://polymarket.com/market/{SLUG}"


def test_an_event_and_market_slug_link_to_the_market_inside_its_event() -> None:
    assert polymarket_market_url(slug=SLUG, event_slug=EVENT, condition_id="0xc8") == (
        f"https://polymarket.com/event/{EVENT}/{SLUG}"
    )


def test_a_single_market_event_whose_slugs_match_uses_the_market_form() -> None:
    assert polymarket_market_url(slug="rain", event_slug="rain") == "https://polymarket.com/market/rain"


def test_an_event_slug_alone_keeps_the_event_page() -> None:
    assert polymarket_market_url(event_slug=EVENT, condition_id="0xc8") == (
        f"https://polymarket.com/event/{EVENT}?tid=0xc8"
    )
    assert polymarket_market_url() == ""


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (f"https://polymarket.com/?marketSlug={SLUG}", f"https://polymarket.com/market/{SLUG}"),
        (f"https://polymarket.com/event/{EVENT}", f"https://polymarket.com/event/{EVENT}"),
        ("https://kalshi.com/?marketSlug=x", "https://kalshi.com/?marketSlug=x"),
        ("", ""),
    ],
)
def test_a_stored_homepage_link_is_repaired_and_others_pass_through(stored: str, shown: str) -> None:
    assert repair_polymarket_url(stored) == shown


def test_a_notification_title_links_a_stored_old_form_url_to_the_market() -> None:
    from notify.formatting import _linked_title

    html = _linked_title({"title": "Hormuz", "market_url": f"https://polymarket.com/?marketSlug={SLUG}"}, 80)
    assert f'href="https://polymarket.com/market/{SLUG}"' in html
