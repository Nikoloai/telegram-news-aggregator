import io
import json
from zipfile import ZipFile

import pytest
import requests

from aggregator.longreads import load_queue
from scripts import longread_queue

REVISION = "a" * 40
ARCHIVE_PREFIX = f"telegram-news-aggregator-{REVISION}/"


def github_snapshot(monkeypatch, files):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, contents in files.items():
            archive.writestr(ARCHIVE_PREFIX + name, contents)
    requested = []

    def download(session, url, limit):
        requested.append(url)
        if url == longread_queue.MAIN_REF:
            return json.dumps({
                "ref": "refs/heads/main",
                "object": {"sha": REVISION, "type": "commit"},
            }).encode()
        assert url == f"{longread_queue.ARCHIVE_ROOT}/{REVISION}"
        return buffer.getvalue()

    monkeypatch.setattr(longread_queue, "download", download)
    return requested


def test_loads_queue_and_article_from_the_same_main_revision(monkeypatch, tmp_path):
    queue = [{
        "slug": "new-article",
        "article": "new-article.md",
        "announcement": "new-article.txt",
        "publish_at": "2026-12-27T18:00:00+03:00",
        "approved": True,
        "publish_immediately": False,
    }]
    requested = github_snapshot(monkeypatch, {
        "content/longreads/queue.json": json.dumps(queue),
        "content/longreads/new-article.md": "# Article from main\n\nThe new version.",
        "content/longreads/new-article.txt": "A short article announcement with a complete description. " * 2,
        "scripts/railway_cron.py": "Unrelated application file",
    })

    assert longread_queue.stage_main_queue(tmp_path) == (REVISION, 1)
    assert requested == [longread_queue.MAIN_REF, f"{longread_queue.ARCHIVE_ROOT}/{REVISION}"]
    assert load_queue(tmp_path)[0]["_title"] == "Article from main"
    assert not (tmp_path / "scripts").exists()


def test_incomplete_github_snapshot_is_not_accepted(monkeypatch, tmp_path):
    github_snapshot(monkeypatch, {
        "content/longreads/queue.json": json.dumps([{
            "slug": "incomplete",
            "article": "missing.md",
            "announcement": "missing.txt",
            "publish_at": "2026-12-27T18:00:00+03:00",
            "approved": True,
        }]),
    })

    with pytest.raises(longread_queue.QueueUnavailable, match="invalid longread queue"):
        longread_queue.stage_main_queue(tmp_path)


def test_temporary_github_outage_retries_before_skipping_the_queue(monkeypatch):
    calls = []

    def timed_out(url, **options):
        calls.append(url)
        raise requests.Timeout("temporary test timeout")

    with requests.Session() as session:
        monkeypatch.setattr(session, "get", timed_out)
        with pytest.raises(longread_queue.QueueUnavailable, match="Timeout"):
            longread_queue.download(session, longread_queue.MAIN_REF, 1000)

    assert calls == [longread_queue.MAIN_REF] * 2
