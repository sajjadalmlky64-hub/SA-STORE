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

CAMPAIGN = "rental-bundle-album-2026-12-17-v1"
DEADLINE = datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)
PROJECT = "47fbaf89-7d8c-4fc8-b571-dfda4c0e2796"
ENVIRONMENT = "21825e79-8246-4425-b62a-2556bbf45310"
CAPTION = (
    "🎮 بكج إيجار ألعاب PS4 وPS5 من SA STORE\n"
    "شهر بـ١٠ آلاف دينار للبكج، أساسي أو ثانوي. بعض الألعاب خاصة بـPS5.\n"
    "للحجز: @Sijadsa"
)
HASHES = (
    "333376e36db1208c156cac78458bcd6d688c5ed35332558f758401140ff5dfda",
    "4c7a48dc540c8e94d8ede2dd0926fb772a9df5b2c36338f19482d5103af473ad",
    "9d6a3f1174047a5e13488214f5d3429fad2ebbf46aca660f4f8974c72c3401f5",
    "c48489b9f603f6ebaf244f57dd1ce3d79b1d3a181bfbd47b9de848495382c3cc",
    "4a700a2ebd9eed9a352c66631a73de982a6b4bd1c463b7ad5c8d7c3a35755679",
)
LOG = "SA STORE BUNDLE ANNOUNCEMENT: "


def utcnow():
    return datetime.now(timezone.utc)


def load_album():
    root = Path(__file__).resolve().parent / "campaign_assets"
    album = []
    for i, expected in enumerate(HASHES, 1):
        data = base64.b64decode((root / f"rental_bundle_{i:02}.jpg.b64").read_bytes(), validate=True)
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
