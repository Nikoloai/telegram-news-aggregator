"""Read-only public reach sampling; never sends Telegram messages."""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

LOG = logging.getLogger("growth")
WINDOWS = (1, 6, 24, 48)


def parse_views(value: str) -> int | None:
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([KM]?)", value.strip(), re.I)
    if not match:
        return None
    number = float(match[1].replace(",", "."))
    return int(number * {"": 1, "K": 1000, "M": 1000000}[match[2].upper()])


def public_views(html: str, username: str) -> dict[int, tuple[int, str]]:
    out = {}
    for block in BeautifulSoup(html, "html.parser").select(".tgme_widget_message[data-post]"):
        match = re.fullmatch(re.escape(username) + r"/(\d+)", block["data-post"], re.I)
        views = block.select_one(".tgme_widget_message_views")
        if not match or views is None:
            continue
        label = views.get_text(strip=True)
        count = parse_views(label)
        if count is not None:
            out[int(match[1])] = (count, label)
    return out


def collect(path: str) -> None:
    channel = os.environ.get("TELEGRAM_CHANNEL", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if channel != "@GVOZDIchKAAA" or not token:
        return
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    username = channel[1:]
    count = None
    try:
        response = requests.post("https://api.telegram.org/bot" + token + "/getChatMemberCount",
                                 json={"chat_id": channel}, timeout=(5, 10))
        data = response.json()
        if data.get("ok") and type(data.get("result")) is int:
            count = data["result"]
    except (requests.RequestException, ValueError, AttributeError):
        LOG.warning("Subscriber count unavailable")
    views = {}
    try:
        response = requests.get("https://t.me/s/" + username, timeout=(5, 10))
        response.raise_for_status()
        views = public_views(response.text, username)
    except (requests.RequestException, ValueError):
        LOG.warning("Public view counters unavailable")
    with sqlite3.connect(path, timeout=5) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS growth_subscribers (
            observed_at TEXT PRIMARY KEY, count INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS growth_views (
            message_id INTEGER NOT NULL, target_hours INTEGER NOT NULL,
            observed_at TEXT NOT NULL, age_hours REAL NOT NULL,
            views INTEGER NOT NULL, raw_label TEXT NOT NULL,
            PRIMARY KEY(message_id, target_hours));
        """)
        if count is not None:
            conn.execute("INSERT OR IGNORE INTO growth_subscribers VALUES (?,?)", (stamp, count))
        rows = conn.execute("""
            SELECT telegram_message_id, MIN(published_at) FROM publications
            WHERE telegram_message_id IS NOT NULL AND published_at >= ?
            GROUP BY telegram_message_id
        """, ((now - timedelta(hours=51)).isoformat(),)).fetchall()
        for message_id, published in rows:
            if message_id not in views:
                continue
            try:
                start = datetime.fromisoformat(published)
                if start.tzinfo is None:
                    continue
                age = (now - start).total_seconds() / 3600
            except (TypeError, ValueError):
                continue
            for target in WINDOWS:
                # A missed time window remains missing; never backfill with later views.
                if target <= age < target + 2:
                    value, raw = views[message_id]
                    conn.execute("INSERT OR IGNORE INTO growth_views VALUES (?,?,?,?,?,?)",
                                 (message_id, target, stamp, age, value, raw))
        conn.execute("DELETE FROM growth_subscribers WHERE observed_at < ?",
                     ((now - timedelta(days=90)).isoformat(),))
        conn.execute("DELETE FROM growth_views WHERE observed_at < ?",
                     ((now - timedelta(days=90)).isoformat(),))
        prior = conn.execute("SELECT count FROM growth_subscribers WHERE observed_at <= ? ORDER BY observed_at DESC LIMIT 1",
                             ((now - timedelta(days=7)).isoformat(),)).fetchone()
        delta = count - prior[0] if count is not None and prior else None
        values = [r[0] for r in conn.execute(
            "SELECT views FROM growth_views WHERE target_hours=24 AND observed_at>=?",
            ((now - timedelta(days=7)).isoformat(),))]
        LOG.info("Growth: subscribers=%s 7d_net=%s 24h_sample=%d 24h_median=%s (public counters, approximate)",
                 count, delta, len(values), statistics.median(values) if values else None)
        if len(values) >= 10:
            median = statistics.median(values)
            outliers = conn.execute("""
                SELECT message_id, views FROM growth_views
                WHERE target_hours=24 AND observed_at>=? AND views>=?
                ORDER BY views DESC LIMIT 5
            """, ((now - timedelta(days=7)).isoformat(), max(1, median * 2))).fetchall()
            LOG.info("Above 2x 24h median (not recommendation attribution): %s", outliers)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    try:
        collect(os.environ.get("STATE_DB", "/data/state.db"))
    except Exception as error:
        # Never emit exception text: a request URL may include a bot credential.
        LOG.warning("Growth sampling unavailable (%s)", type(error).__name__)


if __name__ == "__main__":
    main()
