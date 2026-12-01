"""Авито: если на странице почти нет знакомых объявлений — догружаем следующую."""

import asyncio

from rentradar.collectors import avito
from rentradar.config import SearchProfile
from rentradar.models import RawListing


def _page(start: int, n: int = 50) -> list[dict]:
    return [{"id": str(i)} for i in range(start, start + n)]


def _collect(monkeypatch, collector, pages_by_num):
    requested: list[int] = []

    async def fake_html(url, *, params=None, proxy=None, timeout=25.0):
        requested.append(params["p"])
        return str(params["p"])

    monkeypatch.setattr(avito, "_avito_fetch_html", fake_html)
    monkeypatch.setattr(avito, "_parse_cards", lambda html: pages_by_num.get(int(html), []))
    monkeypatch.setattr(avito, "_wrap_card", lambda c: RawListing(
        source="avito", external_id=c["id"], url=f"https://avito.ru/{c['id']}", payload=c))
    monkeypatch.setattr(avito, "_in_cooldown", lambda proxy: False)

    async def run():
        collector._next_fetch_at = float("-inf")
        return [raw async for page in collector.fetch_pages(
            SearchProfile(name="t", city="Москва"), limit=50) for raw in page]

    return asyncio.run(run()), requested


def test_gap_fetches_next_page(monkeypatch):
    c = avito.AvitoCollector(max_pages=1, min_delay=0.0, gap_pages=2)
    c._note_seen([str(i) for i in range(1000, 1050)])  # история есть, но страница вся новая
    got, requested = _collect(monkeypatch, c, {1: _page(0), 2: _page(50), 3: _page(1000)})
    assert requested == [1, 2, 3]
    assert len(got) == 150


def test_no_gap_when_page_has_known_listings(monkeypatch):
    c = avito.AvitoCollector(max_pages=1, min_delay=0.0)
    c._note_seen([str(i) for i in range(0, 40)])
    got, requested = _collect(monkeypatch, c, {1: _page(0), 2: _page(50)})
    assert requested == [1] and len(got) == 50


def test_first_pass_without_history_does_not_chase_pages(monkeypatch):
    c = avito.AvitoCollector(max_pages=1, min_delay=0.0)
    _, requested = _collect(monkeypatch, c, {1: _page(0), 2: _page(50)})
    assert requested == [1]


def test_gap_chase_is_bounded(monkeypatch):
    c = avito.AvitoCollector(max_pages=1, min_delay=0.0, gap_pages=2)
    c._note_seen(["x"])
    pages = {n: _page(n * 100) for n in range(1, 10)}
    _, requested = _collect(monkeypatch, c, pages)
    assert requested == [1, 2, 3]
