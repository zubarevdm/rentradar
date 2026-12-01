import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from rentradar import runtime
from rentradar.collectors import avito, avito_access
from rentradar.config import SearchProfile


class FakeAccess(avito_access.AvitoAccess):
    def __init__(self, tmp_path):
        super().__init__(proxy="http://phone:1056", cookies_path=tmp_path / "c.json")
        self.recovered: list[bool] = []
        self.retries: list[bool] = []

    async def recover(self, *, ip_banned: bool, retry: bool = False) -> bool:
        self.recovered.append(ip_banned)
        self.retries.append(retry)
        self.cookies = {"ok": "1"}
        return True


def _resp(status: int, text: str):
    return SimpleNamespace(status_code=status, text=text, headers={})


def _run(monkeypatch, tmp_path, responses):
    access = FakeAccess(tmp_path)
    avito_access.configure(access)
    avito._blocked_until.clear()
    seen: list[dict | None] = []

    def fake_get(url, imp, params, proxy, timeout, cookies=None, headers=None):
        seen.append(dict(cookies or {}))
        return responses.pop(0)

    monkeypatch.setattr(avito, "_blocking_get", fake_get)
    try:
        html = asyncio.run(avito._avito_fetch_html("https://www.avito.ru/x", proxy=access.proxy))
    finally:
        avito_access.configure(None)
    return html, access, seen


def test_challenge_warms_and_retries_with_cookies(monkeypatch, tmp_path):
    html, access, seen = _run(monkeypatch, tmp_path, [
        _resp(439, "Доступ ограничен: проверка безопасности"), _resp(200, "<html>ok</html>"),
    ])
    assert html == "<html>ok</html>"
    assert access.recovered == [False]
    assert seen[-1] == {"ok": "1"}


def test_http_forbidden_pauses_without_inline_recovery(monkeypatch, tmp_path):
    html, access, seen = _run(monkeypatch, tmp_path, [_resp(403, "Доступ ограничен")])
    assert html is None and not access.recovered and len(seen) == 1


def test_mobile_rate_limit_persists_between_processes(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "_database", tmp_path / "app.db")
    monkeypatch.setattr(avito, "_blocked_until", {})
    limited = _resp(429, "limited")
    limited.headers["Retry-After"] = "1700"
    html, access, seen = _run(monkeypatch, tmp_path, [limited])
    assert html is None and not access.recovered and len(seen) == 1
    avito._blocked_until.clear()
    assert avito._in_cooldown(access.proxy)
    assert avito._cooldown_record(access.proxy)[0] - time.time() >= 1699


def test_second_block_retries_on_new_ip(monkeypatch, tmp_path):
    html, access, _ = _run(monkeypatch, tmp_path, [
        _resp(439, "проверка безопасности"), _resp(439, "проверка безопасности"),
        _resp(200, "ok"),
    ])
    assert html == "ok" and access.retries == [False, True]


def test_gives_up_after_two_recoveries(monkeypatch, tmp_path):
    html, access, _ = _run(monkeypatch, tmp_path, [_resp(439, "проверка безопасности")] * 3)
    assert html is None and access.retries == [False, True]
    assert avito._blocked_until["http://phone:1056"] > 0


def _counting_access(tmp_path):
    access = avito_access.AvitoAccess(
        proxy=None, cookies_path=tmp_path / "c.json", rotate_cmd="true", rotate_wait_sec=0,
    )
    calls: list[str] = []

    async def warm():
        calls.append("warm")
        access._last_warm_ok = avito_access.time.monotonic()
        return True

    async def rotate():
        calls.append("rotate")
        return True

    access.warm, access.rotate_ip = warm, rotate
    return access, calls


def test_block_soon_after_warm_rotates_ip(tmp_path):
    access, calls = _counting_access(tmp_path)
    assert asyncio.run(access.recover(ip_banned=False))
    access._last_recover -= 1000  # прошла пауза между восстановлениями
    assert asyncio.run(access.recover(ip_banned=False))
    assert calls == ["warm", "rotate", "warm"]


def test_retry_skips_gap_and_rotates(tmp_path):
    access, calls = _counting_access(tmp_path)
    assert asyncio.run(access.recover(ip_banned=False))
    assert asyncio.run(access.recover(ip_banned=False, retry=True))
    assert calls == ["warm", "rotate", "warm"]


def test_recover_is_rate_limited(tmp_path):
    access = avito_access.AvitoAccess(proxy=None, cookies_path=tmp_path / "c.json")
    calls = []

    async def warm():
        calls.append(1)
        return True

    access.warm = warm
    assert asyncio.run(access.recover(ip_banned=False))
    assert not asyncio.run(access.recover(ip_banned=False))
    assert calls == [1]


def test_recovery_accepts_first_request_on_a_recently_booted_host(monkeypatch, tmp_path):
    access, calls = _counting_access(tmp_path)
    monkeypatch.setattr(avito_access, "time", SimpleNamespace(monotonic=lambda: 0.5))
    assert asyncio.run(access.recover(ip_banned=False))
    assert not asyncio.run(access.recover(ip_banned=False))
    assert calls == ["warm"]


async def test_collection_accepts_first_request_on_a_recently_booted_host(monkeypatch):
    fetch = AsyncMock(return_value="<html></html>")
    monkeypatch.setattr(avito, "_avito_fetch_html", fetch)
    monkeypatch.setattr(avito, "_parse_cards", lambda html: [])
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 0.5)
    collector = avito.AvitoCollector(min_interval_sec=360)
    assert await collector.fetch(SearchProfile(name="fixture", city="Москва")) == []
    fetch.assert_awaited_once()


def test_phone_monitor_alerts_only_on_sustained_change():
    mon = avito_access.PhoneMonitor(proxy="http://phone:1056", fail_after=3)
    results = iter([False, False, True, False, False, False, False, True])

    async def probe():
        return next(results)

    mon._checks = {"proxy": probe}
    seen = [asyncio.run(mon.check()) for _ in range(8)]
    # Два сбоя и восстановление — тишина; три подряд — алерт один раз; возврат — алерт.
    assert seen == [[], [], [], [], [], [("proxy", False)], [], [("proxy", True)]]


def test_phone_monitor_reminds_while_down():
    mon = avito_access.PhoneMonitor(proxy="http://phone:1056", fail_after=1, remind_sec=100)

    async def probe():
        return False

    mon._checks = {"proxy": probe}
    assert asyncio.run(mon.check()) == [("proxy", False)]
    assert asyncio.run(mon.check()) == []
    mon._down["proxy"] -= 200  # прошло больше remind_sec
    assert asyncio.run(mon.check()) == [("proxy", False)]


def test_session_roundtrip_keeps_user_agent(tmp_path):
    path = tmp_path / "c.json"
    a = avito_access.AvitoAccess(proxy=None, cookies_path=path)
    a.user_agent, a.cookies = "Firefox/158.0", {"u": "1"}
    a._save()
    b = avito_access.AvitoAccess(proxy=None, cookies_path=path)
    assert b.headers == {"User-Agent": "Firefox/158.0"} and b.cookies == {"u": "1"}


# ── 429/403: смена IP вместо долгой паузы ────────────────────────────────
class RotatingAccess(FakeAccess):
    def __init__(self, tmp_path, *, allow: bool = True):
        super().__init__(tmp_path)
        self.allow = allow
        self.limit_calls: list[int] = []

    async def rotate_on_limit(self, status: int) -> bool:
        self.limit_calls.append(status)
        return self.allow


def _run_rotating(monkeypatch, tmp_path, responses, *, allow=True):
    access = RotatingAccess(tmp_path, allow=allow)
    avito_access.configure(access)
    avito._blocked_until.clear()
    monkeypatch.setattr(avito, "_blocking_get", lambda *a, **k: responses.pop(0))
    try:
        html = asyncio.run(avito._avito_fetch_html("https://www.avito.ru/x", proxy=access.proxy))
    finally:
        avito_access.configure(None)
    return html, access


def test_rate_limit_rotates_ip_and_retries_instead_of_pausing(monkeypatch, tmp_path):
    html, access = _run_rotating(monkeypatch, tmp_path, [
        _resp(429, "limited"), _resp(200, "<html>ok</html>"),
    ])
    assert html == "<html>ok</html>"
    assert access.limit_calls == [429]
    assert not avito._in_cooldown(access.proxy)


def test_rate_limit_pauses_when_rotation_refused(monkeypatch, tmp_path):
    html, access = _run_rotating(monkeypatch, tmp_path, [_resp(429, "limited")], allow=False)
    assert html is None and access.limit_calls == [429]
    assert avito._in_cooldown(access.proxy)


def _real_access(tmp_path):
    return avito_access.AvitoAccess(
        proxy="http://phone:1056", cookies_path=tmp_path / "c.json", rotate_cmd="rotate",
    )


def test_rotate_on_limit_rotates_and_records(monkeypatch, tmp_path):
    access = _real_access(tmp_path)
    monkeypatch.setattr(access, "rotate_ip", AsyncMock(return_value=True))
    assert asyncio.run(access.rotate_on_limit(429)) is True
    access.rotate_ip.assert_awaited_once()


def test_rotate_on_limit_refuses_right_after_fresh_ip(monkeypatch, tmp_path):
    access = _real_access(tmp_path)
    access._record_rotation()  # IP только что сменили — 429 не из-за IP
    monkeypatch.setattr(access, "rotate_ip", AsyncMock(return_value=True))
    assert asyncio.run(access.rotate_on_limit(429)) is False
    access.rotate_ip.assert_not_awaited()


def test_rotate_on_limit_respects_hourly_cap_shared_between_processes(monkeypatch, tmp_path):
    other = _real_access(tmp_path)  # второй процесс (детали) с тем же файлом кук
    old = time.time() - 600
    other._rotations_path.write_text(
        "[" + ",".join(str(old - i) for i in range(avito_access._LIMIT_ROTATIONS_PER_HOUR)) + "]"
    )
    access = _real_access(tmp_path)
    monkeypatch.setattr(access, "rotate_ip", AsyncMock(return_value=True))
    assert asyncio.run(access.rotate_on_limit(429)) is False


def test_rotation_journal_forgets_entries_older_than_hour(tmp_path):
    access = _real_access(tmp_path)
    access._rotations_path.write_text(f"[{time.time() - 4000}, {time.time() - 10}]")
    assert len(access._rotations()) == 1


def test_rotate_on_limit_without_rotate_cmd_is_noop(tmp_path):
    access = avito_access.AvitoAccess(proxy="http://phone:1056", cookies_path=tmp_path / "c.json")
    assert asyncio.run(access.rotate_on_limit(429)) is False


def test_challenge_after_limit_rotation_warms_without_second_rotation(monkeypatch, tmp_path):
    html, access = _run_rotating(monkeypatch, tmp_path, [
        _resp(429, "limited"), _resp(439, "Доступ ограничен: проверка безопасности"),
        _resp(200, "<html>ok</html>"),
    ])
    assert html == "<html>ok</html>"
    assert access.limit_calls == [429]
    assert access.retries == [False]  # прогрев, а не «повтор со сменой IP»
