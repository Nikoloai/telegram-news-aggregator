"""Load approved longread files from one public GitHub main snapshot."""
from __future__ import annotations

import io
import json
import re
import stat
from pathlib import Path
from time import monotonic
from zipfile import BadZipFile, ZipFile

import requests

from aggregator.longreads import load_queue

REPOSITORY = "Nikoloai/telegram-news-aggregator"
MAIN_REF = f"https://api.github.com/repos/{REPOSITORY}/git/ref/heads/main"
ARCHIVE_ROOT = f"https://codeload.github.com/{REPOSITORY}/zip"
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_LONGREAD_BYTES = 8 * 1024 * 1024


class QueueUnavailable(RuntimeError):
    """No validated copy of the live editorial queue is available."""


def download(session: requests.Session, url: str, limit: int) -> bytes:
    for attempt in range(2):
        try:
            deadline = monotonic() + 18
            with session.get(url, headers={"Cache-Control": "no-cache"}, stream=True,
                             allow_redirects=False, timeout=(4, 10)) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise QueueUnavailable("unexpected response from GitHub")
                data = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if monotonic() > deadline:
                        raise requests.Timeout("GitHub download ran out of time")
                    if len(data) + len(chunk) > limit:
                        raise QueueUnavailable("GitHub response exceeds the size limit")
                    data.extend(chunk)
                return bytes(data)
        except requests.RequestException as error:
            status = error.response.status_code if error.response is not None else None
            transient = isinstance(error, (requests.ConnectionError, requests.Timeout,
                                           requests.exceptions.ChunkedEncodingError))
            retryable_status = status == 429 or (status is not None and status >= 500)
            if attempt == 0 and (transient or retryable_status):
                continue
            detail = f"HTTP {status}" if status is not None else type(error).__name__
            raise QueueUnavailable(f"GitHub request failed ({detail})") from error
    raise AssertionError("GitHub read did not return a result")


def stage_main_queue(destination: Path) -> tuple[str, int]:
    """Copy only editorial data. Never execute code from the downloaded snapshot."""
    with requests.Session() as session:
        session.trust_env = False
        try:
            ref = json.loads(download(session, MAIN_REF, 16 * 1024))
            revision = ref["object"]["sha"]
            if (ref["ref"] != "refs/heads/main" or ref["object"]["type"] != "commit"
                    or not re.fullmatch(r"[0-9a-f]{40}", revision)):
                raise ValueError("invalid main reference")
        except (KeyError, TypeError, ValueError) as error:
            raise QueueUnavailable("GitHub did not return a valid main reference") from error

        data = download(session, f"{ARCHIVE_ROOT}/{revision}", MAX_ARCHIVE_BYTES)

    prefix = f"telegram-news-aggregator-{revision}/content/longreads/"
    total = 0
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                if member.is_dir() or not member.filename.startswith(prefix):
                    continue
                name = member.filename.removeprefix(prefix)
                parts = name.split("/")
                if (any(part in {"", ".", ".."} for part in parts)
                        or "\\" in name or ":" in name or stat.S_ISLNK(member.external_attr >> 16)):
                    raise ValueError("invalid path in the longread archive")
                total += member.file_size
                if total > MAX_LONGREAD_BYTES:
                    raise ValueError("longread directory exceeds the size limit")
                target = destination.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(archive.read(member))
        count = len(load_queue(destination))
    except (BadZipFile, EOFError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise QueueUnavailable(f"invalid longread queue at {revision[:12]} ({type(error).__name__})") from error
    return revision, count
