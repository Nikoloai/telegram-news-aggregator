"""Brief Telegram outages skip one hourly run instead of crashing the Railway cron."""
from __future__ import annotations

import subprocess
from typing import Any

import pytest
import requests

from aggregator import telegram as telegram_module
from aggregator.telegram import TelegramAPIError, TelegramClient, is_transient
from scripts import check_telegram_access, railway_cron
from scripts.longread_queue import QueueUnavailable


class Reply:
    def __init__(self, status: int, result: dict[str, Any] | None = None, retry_after: int | None = None):
        self.status_code = status
        self._result = result or {}
        self._retry_after = retry_after

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, object]:
        if self.status_code >= 400:
            parameters = {"retry_after": self._retry_after} if self._retry_after else {}
            return {"ok": False, "error_code": self.status_code, "parameters": parameters}
        return {"ok": True, "result": self._result}


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    calls: list[float] = []
    monkeypatch.setattr(telegram_module, "_sleep", calls.append)
    return calls


def scripted(monkeypatch, replies: list[object]) -> list[str]:
    seen: list[str] = []
    queue = iter(replies)

    def fake_get(url: str, params: dict[str, object], timeout: int) -> Reply:
        seen.append(url.rsplit("/", 1)[-1])
        reply = next(queue)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("aggregator.telegram.requests.get", fake_get)
    return seen


def test_read_call_recovers_after_timeout_and_server_error(monkeypatch, sleeps) -> None:
    seen = scripted(monkeypatch, [requests.ReadTimeout("slow"), Reply(502),
                                  Reply(200, {"id": 1, "username": "bot"})])
    assert TelegramClient("secret").get_identity() == (1, "bot")
    assert seen == ["getMe", "getMe", "getMe"]
    assert sleeps == [2, 5]


def test_rate_limit_waits_for_telegram_retry_after_with_cap(monkeypatch, sleeps) -> None:
    scripted(monkeypatch, [Reply(429, retry_after=60), Reply(200, {"id": 1, "username": "bot"})])
    TelegramClient("secret").get_identity()
    assert sleeps == [10]


def test_broken_token_is_not_retried(monkeypatch, sleeps) -> None:
    seen = scripted(monkeypatch, [Reply(401)])
    with pytest.raises(TelegramAPIError) as raised:
        TelegramClient("secret").get_identity()
    assert raised.value.status_code == 401
    assert not is_transient(raised.value)
    assert seen == ["getMe"] and sleeps == []


def test_access_check_reports_temporary_failure_after_retries(monkeypatch, sleeps) -> None:
    scripted(monkeypatch, [requests.ConnectionError("reset")] * 3)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    monkeypatch.setenv("TELEGRAM_CHANNEL", "@GVOZDIchKAAA")
    assert check_telegram_access.main() == check_telegram_access.TEMPORARY_FAILURE


def test_access_check_still_fails_on_revoked_token(monkeypatch, sleeps) -> None:
    scripted(monkeypatch, [Reply(401)])
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    monkeypatch.setenv("TELEGRAM_CHANNEL", "@GVOZDIchKAAA")
    assert check_telegram_access.main() == 1


def cron_env(monkeypatch, tmp_path, codes: list[int]) -> list[list[str]]:
    commands: list[list[str]] = []
    results = iter(codes)

    def fake_run(argv: list[str], check: bool = False, timeout: int | None = None):
        commands.append(argv[1:])
        code = 0 if "scripts.growth_metrics" in argv else next(results)
        return subprocess.CompletedProcess(argv, code)

    monkeypatch.setattr(railway_cron.subprocess, "run", fake_run)
    monkeypatch.setattr(railway_cron, "ensure_state", lambda path: None)
    monkeypatch.setattr(railway_cron, "last_publication", lambda path: "same")
    monkeypatch.setattr(railway_cron, "stage_main_queue", lambda folder: ("a" * 40, 1))
    monkeypatch.setattr("sys.argv", ["railway_cron", "--live"])
    state = tmp_path / "state.db"
    monkeypatch.setattr(railway_cron, "STATE_PATH", state)
    monkeypatch.setenv("STATE_DB", str(state))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("TELEGRAM_CHANNEL", "@GVOZDIchKAAA")
    monkeypatch.setenv("REVIEW_MODE", "false")
    monkeypatch.setenv("GROWTH_METRICS", "false")
    return commands


def test_cron_skips_hour_without_crash_when_telegram_is_briefly_down(monkeypatch, tmp_path) -> None:
    commands = cron_env(monkeypatch, tmp_path, [railway_cron.TEMPORARY_FAILURE])
    assert railway_cron.main() == 0
    assert commands == [["-m", "scripts.check_telegram_access"]]  # nothing published


def test_cron_skips_hour_when_longread_preflight_is_briefly_down(monkeypatch, tmp_path) -> None:
    commands = cron_env(monkeypatch, tmp_path, [0, railway_cron.TEMPORARY_FAILURE])
    assert railway_cron.main() == 0
    assert ["main.py", "--scheduled-release", "--max-items", "1"] not in commands


def test_cron_still_fails_closed_on_real_errors(monkeypatch, tmp_path) -> None:
    cron_env(monkeypatch, tmp_path, [1])
    assert railway_cron.main() == 1


def test_cron_does_not_publish_a_stale_longread_when_github_is_unavailable(monkeypatch, tmp_path, caplog):
    commands = cron_env(monkeypatch, tmp_path, [0, 0])

    def unavailable(_):
        raise QueueUnavailable("GitHub timed out")

    monkeypatch.setattr(railway_cron, "stage_main_queue", unavailable)
    assert railway_cron.main() == 0
    assert commands == [
        ["-m", "scripts.check_telegram_access"],
        ["main.py", "--scheduled-release", "--max-items", "1"],
    ]
    assert "Longread queue unavailable" in caplog.text


def test_cron_sends_only_the_longread_when_a_new_snapshot_has_a_due_article(monkeypatch, tmp_path):
    commands = cron_env(monkeypatch, tmp_path, [0, 0])
    folders = []
    stamps = iter(["before", "after"])

    def stage(folder):
        folders.append(str(folder))
        return "a" * 40, 1

    monkeypatch.setattr(railway_cron, "stage_main_queue", stage)
    monkeypatch.setattr(railway_cron, "last_publication", lambda path: next(stamps))
    assert railway_cron.main() == 0
    assert commands == [
        ["-m", "scripts.check_telegram_access"],
        ["-m", "scripts.publish_longread", "--live", "--content-root", folders[0]],
    ]
