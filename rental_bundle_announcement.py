"""Owner-approved, one-time private Telegram album for SA STORE."""
import asyncio
import base64
import hashlib
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import InputMediaPhoto
from telegram.error import BadRequest, Forbidden, RetryAfter

CAMPAIGN = "rental-bundle-2-album-2026-12-17-v1"
DEADLINE = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
PROJECT = "47fbaf89-7d8c-4fc8-b571-dfda4c0e2796"
ENVIRONMENT = "21825e79-8246-4425-b62a-2556bbf45310"
CAPTION = "🎮 بكج إيجار الألعاب ٢ من SA STORE، ٢٥ عنوان على PS4 وPS5. شهر بـ١٠ آلاف دينار، أساسي أو ثانوي. بعض الألعاب خاصة بـPS5. للحجز: @Sijadsa"
HASHES = (
    "ac63ca6af2e7ad59d64cdc2e9e47cc5bcf5e9a9d50afdf199cb92c87a40edabf",
    "2d707808e585010e52ad0f358c93ec1f6499f406dcbf185b06b6c9820c742ad8",
    "033c3db4278eefed9a69bbf9d3025b60c33fb520bf9e3c8b9055cc4e3750543e",
    "78dca7370643806daad6a9927e5a5824921662caaa738b88225c0db4554b4930",
    "53364731eb9742919f71afe5b266c074ee7e71c0fea9b2c6f7780dcdfcc8611b",
)
LOG = "SA STORE BUNDLE 2 ANNOUNCEMENT: "


def utcnow():
    return datetime.now(timezone.utc)


def load_album():
    root = Path(__file__).resolve().parent / "campaign_assets"
    album = []
    for i, expected in enumerate(HASHES, 1):
        data = base64.b64decode((root / f"rental_bundle2_{i:02}.jpg.b64").read_bytes(), validate=True)
        if not data.startswith(b"\xff\xd8\xff") or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Invalid approved campaign asset")
        album.append(data)
    return album


async def send_rental_bundle_announcement(application, db_file):
    if os.getenv("RAILWAY_PROJECT_ID") != PROJECT or os.getenv("RAILWAY_ENVIRONMENT_ID") != ENVIRONMENT:
        return
    if utcnow() >= DEADLINE:
        return
    try:
        album = load_album()
    except (ValueError, OSError):
        print(LOG + "approved assets unavailable; nothing sent", flush=True)
        return

    with sqlite3.connect(db_file, timeout=15) as db:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute("INSERT OR IGNORE INTO rental_announcement_runs VALUES(?)", (CAMPAIGN,)).rowcount
        if fresh:
            db.execute("INSERT INTO rental_announcement_recipients SELECT ?,uid,'pending' FROM bot_audience WHERE uid>0", (CAMPAIGN,))

    while utcnow() < DEADLINE:
        with sqlite3.connect(db_file, timeout=15) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT uid FROM rental_announcement_recipients WHERE campaign=? AND state='pending' ORDER BY uid LIMIT 1", (CAMPAIGN,)).fetchone()
            if not row:
                break
            uid = row[0]
            db.execute("UPDATE rental_announcement_recipients SET state='sending' WHERE campaign=? AND uid=?", (CAMPAIGN, uid))

        state = "uncertain"
        for attempt in range(3):
            if utcnow() >= DEADLINE:
                state = "expired"
                break
            try:
                media = [InputMediaPhoto(data, caption=CAPTION if i == 0 else None) for i, data in enumerate(album)]
                delivered = await application.bot.send_media_group(chat_id=uid, media=media)
                state = "sent" if len(delivered) == len(album) else "uncertain"
                break
            except RetryAfter as exc:
                delta = exc.retry_after
                wait = delta.total_seconds() if hasattr(delta, "total_seconds") else float(delta)
                wait = max(1, wait + 1)
                if attempt >= 2 or utcnow() + timedelta(seconds=wait) >= DEADLINE:
                    state = "rate_limited"
                    break
                await asyncio.sleep(wait)
            except (BadRequest, Forbidden):
                state = "failed"
                break
            except Exception:
                # Transport failure may follow successful delivery; do not retry.
                break

        with sqlite3.connect(db_file, timeout=15) as db:
            db.execute("UPDATE rental_announcement_recipients SET state=? WHERE campaign=? AND uid=?", (state, CAMPAIGN, uid))
        await asyncio.sleep(.34)

    with sqlite3.connect(db_file, timeout=15) as db:
        counts = dict(db.execute("SELECT state,COUNT(*) FROM rental_announcement_recipients WHERE campaign=? GROUP BY state", (CAMPAIGN,)))
    keys = ("sent", "failed", "rate_limited", "pending", "expired", "uncertain", "sending")
    print(LOG + f"total={sum(counts.values())}; " + ", ".join(f"{key}={counts.get(key,0)}" for key in keys), flush=True)
