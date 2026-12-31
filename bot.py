import time
import os
import re
import html
import math
import asyncio
import difflib
import sqlite3
import base64
import json
from contextlib import closing
import tempfile
import requests

from datetime import datetime, timezone, timedelta
from collections import Counter
from urllib.parse import quote
from telegram.error import BadRequest, Forbidden, TelegramError

from telegram import (
    Update,
    BotCommand,
    BotCommandScopeAllPrivateChats,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)

try:
    from telegram import CopyTextButton
except ImportError:
    CopyTextButton = None

from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ChatMemberHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    TypeHandler,
    filters
)


# =========================================================
# الإعدادات
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = (os.getenv("ADMIN_CHAT_ID") or "2063512934").strip()
# Telegram private-chat IDs are numeric. Public channel/group usernames may begin with @.
if ADMIN_CHAT_ID.lstrip("-").isdigit():
    ADMIN_CHAT_ID = int(ADMIN_CHAT_ID)

ORDER_URL = "https://t.me/Sijadsa"
VOLUME_PATH = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
DB_FILE = os.path.abspath(os.getenv("DB_FILE") or os.path.join(VOLUME_PATH or ".", "price_alerts.db"))
if os.getenv("RAILWAY_ENVIRONMENT_ID") or os.getenv("RAILWAY_PROJECT_ID"):
    if not VOLUME_PATH or not os.path.ismount(VOLUME_PATH) or os.path.commonpath([os.path.realpath(DB_FILE), os.path.realpath(VOLUME_PATH)]) != os.path.realpath(VOLUME_PATH):
        print("WARNING: Rental database is not on a verified Railway Volume; data may be lost on redeploy.", flush=True)

# PlatPrices fallback: set PLATPRICES_API_KEY only with a plan that permits commercial use.
PLATPRICES_API_KEY = (os.getenv("PLATPRICES_API_KEY") or "").strip()

# منتجات الاشتراكات المعروضة داخل البوت
GAME_PASS_PRODUCTS = {
    "ultimate": {
        "title": "🎮 Xbox Game Pass Ultimate XBOX",
        "sections": [("🆕 حساب جديد", [
            ("20 يوم", "5,000 دينار"), ("شهرين", "22,000 دينار"),
            ("70 يوم", "25,000 دينار"), ("3 أشهر", "32,000 دينار"),
            ("4 أشهر و50 يوم", "43,000 دينار"), ("6 أشهر", "62,000 دينار"),
            ("8 أشهر", "80,000 دينار"), ("10 أشهر", "100,000 دينار"),
            ("12 شهر", "125,000 دينار"),
        ])],
    },
    "pc": {
        "title": "🎮 Game Pass PC",
        "sections": [
            ("🆕 حساب جديد", [
                ("14 يوم", "5,000 ألف"), ("شهر", "13,000 ألف"),
                ("3 أشهر", "25,000 ألف"), ("4 أشهر", "27,000 ألف"),
            ]),
            ("🔄 تجديد Game Pass", [("3 أشهر", "25,000 ألف")]),
        ],
    },
    "core": {
        "title": "🎮 Xbox Game Pass Core XBOX",
        "sections": [("🆕 حساب جديد", [
            ("شهر", "12,000 ألف"), ("6 أشهر", "32,000 ألف"),
            ("12 شهر", "60,000 ألف"),
        ])],
    },
}

# Public, time-limited Ultimate offer; regular and wholesale prices are unchanged.
ULTIMATE_PROMO_CATEGORY = "ultimate_promo_202701"
ULTIMATE_PROMO_PLAN = "Game Pass Ultimate — حساب جديد (عرض)"
ULTIMATE_PROMO_END_UTC = datetime(2027, 1, 14, 11, 15, tzinfo=timezone.utc)
ULTIMATE_PROMO_PRICES = (
    ("شهرين", 20000),
    ("75 يوم", 24000),
    ("3 أشهر", 28000),
)
# Owner-approved Asia prices apply to new orders in this promotion only.
ULTIMATE_PROMO_ASIA_PRICES = {
    "شهرين": 22000,
    "75 يوم": 25000,
    "3 أشهر": 30000,
}


def retired_ultimate_duration(plan, duration):
    # Supplier corrected this offer from the originally displayed duration to 75 days.
    return plan == ULTIMATE_PROMO_PLAN and duration == "شهرين و50 يوم"


def ultimate_promo_active():
    return datetime.now(timezone.utc) < ULTIMATE_PROMO_END_UTC


def ultimate_promo_nav_rows(chat_type):
    if chat_type != "private" or not ultimate_promo_active():
        return []
    return [[InlineKeyboardButton("🔥 الخصومات — Game Pass Ultimate", callback_data="discounts:ultimate")]]


if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN غير موجود في Variables")


# =========================================================
# Headers
# =========================================================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# كاش دائم داخل تشغيل البوت لنتائج البحث
SEARCH_RESULT_CACHE = {}

# آخر قائمة نتائج بحث لكل مستخدم، حتى نقدر نرجع لها بعد اختيار إصدار.
SEARCH_SELECTIONS = {}

# نتائج PlayStation Store التركي (TR)
PS_SEARCH_CACHE = {}
PS_SELECTIONS = {}


# =========================================================
# قاعدة البيانات
# =========================================================

def init_database():

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            game_name TEXT NOT NULL,
            url TEXT NOT NULL,
            old_price INTEGER NOT NULL,
            active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS last_requests (
            user_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            game_name TEXT NOT NULL,
            url TEXT NOT NULL,
            current_price INTEGER NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, product_id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS favorites (
            user_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            game_name TEXT NOT NULL,
            url TEXT NOT NULL,
            current_price INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, product_id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recent_searches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            game_name TEXT NOT NULL,
            url TEXT NOT NULL,
            current_price INTEGER NOT NULL,
            searched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            game_name TEXT NOT NULL,
            product_id TEXT NOT NULL,
            price INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    init_steam_catalog(cursor)
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_watch (game INTEGER, slot TEXT, user INTEGER, PRIMARY KEY(game,slot,user))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_notices (game INTEGER, slot TEXT, ends REAL, kind TEXT, PRIMARY KEY(game,slot,ends,kind))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rentals (game INTEGER, slot TEXT, state TEXT, ends REAL, PRIMARY KEY(game,slot))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_delivery (game INTEGER, slot TEXT, uid INTEGER, status TEXT, PRIMARY KEY(game,slot))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_backup (day TEXT PRIMARY KEY)")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_customers (game INTEGER, slot TEXT, customer TEXT NOT NULL, PRIMARY KEY(game,slot))")
    cursor.execute("CREATE TABLE IF NOT EXISTS loyalty (uid INTEGER PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0)")
    cursor.execute("CREATE TABLE IF NOT EXISTS loyalty_orders (id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, game INTEGER NOT NULL, option INTEGER NOT NULL, price INTEGER NOT NULL, status TEXT NOT NULL)")
    cursor.execute("CREATE TABLE IF NOT EXISTS coupons (code TEXT PRIMARY KEY, uid INTEGER NOT NULL, kind TEXT NOT NULL, value INTEGER NOT NULL, status TEXT NOT NULL)")
    cursor.execute("CREATE TABLE IF NOT EXISTS coupon_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, uid INTEGER NOT NULL, game INTEGER NOT NULL, option INTEGER NOT NULL, price INTEGER NOT NULL, discount INTEGER NOT NULL, status TEXT NOT NULL)")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_sale_state (campaign TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_announcement_runs (campaign TEXT PRIMARY KEY)")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_announcement_recipients (campaign TEXT NOT NULL, uid INTEGER NOT NULL, state TEXT NOT NULL, PRIMARY KEY(campaign,uid))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_payment_config (method TEXT PRIMARY KEY, destination TEXT NOT NULL)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS game_pass_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, plan TEXT NOT NULL,
        duration TEXT NOT NULL, price INTEGER NOT NULL CHECK(price > 0),
        state TEXT NOT NULL CHECK(state IN ('awaiting_payment','review','preparing','delivered','cancelled')),
        method TEXT, proof TEXT, revision INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS game_pass_orders_customer ON game_pass_orders(uid,id)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS pubg_topup_players (
        order_id INTEGER PRIMARY KEY REFERENCES game_pass_orders(id),
        player_id TEXT NOT NULL
    )""")
    cursor.execute("CREATE TABLE IF NOT EXISTS supplier_group_test_state (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), chat_id INTEGER NOT NULL CHECK(chat_id < 0), sent INTEGER NOT NULL CHECK(sent IN (0, 1)))")
    cursor.execute("CREATE TABLE IF NOT EXISTS supplier_forward_control (singleton INTEGER PRIMARY KEY CHECK(singleton=1), chat_id INTEGER NOT NULL CHECK(chat_id<0), cutoff_order_id INTEGER NOT NULL CHECK(cutoff_order_id>=0))")
    cursor.execute("CREATE TABLE IF NOT EXISTS supplier_forward_receipts (order_id INTEGER PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('sending','sent','not_sent','uncertain')))")
    cursor.execute("CREATE TABLE IF NOT EXISTS subscription_prices (offer TEXT PRIMARY KEY, price INTEGER NOT NULL CHECK(price > 0))")
    cursor.execute("""CREATE TABLE IF NOT EXISTS store_asia_payment_quotes (
        order_id INTEGER PRIMARY KEY, asia_amount INTEGER NOT NULL CHECK(asia_amount > 0)
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS subscription_deliveries (
        order_id INTEGER PRIMARY KEY,
        state TEXT NOT NULL CHECK(state IN ('sending','uncertain','sent')),
        started_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
    )""")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_payment_choices (kind TEXT NOT NULL, order_id INTEGER NOT NULL, uid INTEGER NOT NULL, method TEXT NOT NULL, PRIMARY KEY(kind,order_id,uid))")
    cursor.execute("CREATE TABLE IF NOT EXISTS rental_order_customer_names (kind TEXT NOT NULL, order_id INTEGER NOT NULL, uid INTEGER NOT NULL, display_name TEXT NOT NULL, PRIMARY KEY(kind,order_id,uid))")
    trade_init(cursor)
    connection.commit()
    connection.close()


# =========================================================
# المفضلة
# =========================================================

def favorite_exists(user_id, product_id):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        "SELECT 1 FROM favorites WHERE user_id = ? AND product_id = ? LIMIT 1",
        (user_id, product_id)
    )

    exists = cursor.fetchone() is not None
    connection.close()

    return exists


def add_favorite(user_id, product_id, game_name, url, current_price):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        """
        INSERT OR REPLACE INTO favorites
        (user_id, product_id, game_name, url, current_price)
        VALUES (?, ?, ?, ?, ?)
        """,
        (user_id, product_id, game_name, url, current_price)
    )

    connection.commit()
    connection.close()


def remove_favorite(user_id, product_id):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        "DELETE FROM favorites WHERE user_id = ? AND product_id = ?",
        (user_id, product_id)
    )

    changed = cursor.rowcount
    connection.commit()
    connection.close()

    return changed > 0


def get_favorites(user_id):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        """
        SELECT product_id, game_name, url, current_price
        FROM favorites
        WHERE user_id = ?
        ORDER BY created_at DESC
        """,
        (user_id,)
    )

    rows = cursor.fetchall()
    connection.close()

    return rows


# =========================================================
# حساب السعر العراقي
# =========================================================

def calculate_price(price):
    price = float(price)
    for limit, amount in [(25, 4000), (50, 5000), (100, 7000), (150, 9000), (200, 11000), (249, 12000), (260, 13000), (300, 15000), (400, 17000), (500, 20000), (550, 23000), (650, 27000), (750, 30000), (850, 34000), (1000, 39000)]:
        if price <= limit:
            return amount
    return 39000 + math.ceil((price - 1000) / 100) * 4000


# =========================================================
# استخراج Product ID من الرابط
# =========================================================

def get_product_id(url):

    matches = re.findall(
        r"(?<![A-Za-z0-9])([A-Za-z0-9]{12})(?![A-Za-z0-9])",
        url
    )

    if matches:
        return matches[-1].upper()

    return None


# =========================================================
# تحويل السعر
# =========================================================

def to_float(value):

    if value is None:
        return None

    if isinstance(value, (int, float)):
        return float(value)

    value = str(value).strip()

    value = (
        value
        .replace("₺", "")
        .replace("TRY", "")
        .replace("TL", "")
        .replace("\xa0", "")
        .replace(" ", "")
    )

    if "," in value and "." in value:

        if value.rfind(",") > value.rfind("."):

            value = value.replace(".", "")
            value = value.replace(",", ".")

        else:

            value = value.replace(",", "")

    elif "," in value:

        value = value.replace(",", ".")

    try:
        return float(value)

    except Exception:
        return None


# =========================================================
# جلب بيانات المنتج
# =========================================================

def get_product_data(product_id):

    url = (
        "https://displaycatalog.mp.microsoft.com/"
        "v7.0/products"
    )

    params = {
        "bigIds": product_id,
        "market": "TR",
        "languages": "tr-TR,en-US",
        "fieldsTemplate": "Details",
        "actionFilter": "Browse"
    }

    response = SESSION.get(
        url,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    products = data.get("Products", [])

    if products:
        return products[0]

    product = data.get("Product")

    if product:
        return product

    raise Exception(
        "Microsoft لم يعثر على اللعبة"
    )


# =========================================================
# اسم اللعبة
# =========================================================

def get_game_name(product):

    localized = product.get(
        "LocalizedProperties",
        []
    )

    for item in localized:

        title = item.get("ProductTitle")

        if title:
            return title

    title = product.get("ProductTitle")

    if title:
        return title

    return "لعبة Xbox"


# =========================================================

def get_prices(product):

    results = []

    sku_availabilities = product.get(
        "DisplaySkuAvailabilities",
        []
    )

    for sku_data in sku_availabilities:

        for availability in sku_data.get(
            "Availabilities",
            []
        ):

            price_data = availability.get(
                "OrderManagementData",
                {}
            ).get(
                "Price",
                {}
            )

            if not price_data:
                continue

            currency = price_data.get(
                "CurrencyCode",
                ""
            )

            if currency:

                if currency.upper() not in (
                    "TRY",
                    "TL"
                ):
                    continue

            current = to_float(
                price_data.get("ListPrice")
            )

            original = to_float(
                price_data.get("MSRP")
            )

            if current is None:
                continue

            if current <= 0:
                continue

            end_date = availability.get(
                "Conditions",
                {}
            ).get(
                "EndDate"
            )

            if (
                original is not None
                and original > current
            ):

                results.append(
                    (
                        current,
                        original,
                        end_date
                    )
                )

            else:

                results.append(
                    (
                        current,
                        None,
                        end_date
                    )
                )

    return results


# =========================================================
# اختيار أفضل سعر
# =========================================================

def best_price(items):

    valid = []

    for current, original, end_date in items:

        try:
            current = float(current)

        except Exception:
            continue

        if current <= 0:
            continue

        if current > 50000:
            continue

        if original is not None:

            try:
                original = float(original)

            except Exception:
                original = None

        if original is not None:

            if (
                original <= current
                or original > 50000
            ):
                original = None

            else:

                discount = (
                    (original - current)
                    / original
                ) * 100

                if discount >= 99:
                    original = None

        valid.append(
            (
                current,
                original,
                end_date
            )
        )

    discounted = []

    for current, original, end_date in valid:

        if (
            original is not None
            and original > current
        ):

            discount = (
                (original - current)
                / original
            ) * 100

            if 1 <= discount < 99:

                discounted.append(
                    (
                        round(current, 2),
                        round(original, 2),
                        end_date
                    )
                )

    if discounted:

        # إذا Microsoft أعاد أكثر من سعر مخفّض لنفس المنتج،
        # نختار السعر الأكثر تكراراً. عند التعادل نختار الأعلى
        # حتى لا يظهر سعر أقل من سعر المتجر بالخطأ.
        counts = Counter(
            round(x[0], 2)
            for x in discounted
        )

        best_count = max(counts.values())
        candidates = [
            price for price, count in counts.items()
            if count == best_count
        ]
        price = max(candidates)

        matching = [
            item for item in discounted
            if round(item[0], 2) == price
        ]

        # نفس السعر المخفّض قد يظهر بأكثر من MSRP في استجابات Microsoft.
        # نختار أعلى MSRP حتى تكون نسبة الخصم مبنية على السعر الأصلي
        # الحقيقي الظاهر في المتجر، بدل اختيار أول Availability فقط.
        matching.sort(
            key=lambda x: (x[1], x[2] or ""),
            reverse=True
        )

        return matching[0]

    if not valid:
        return None, None, None

    counter = Counter(
        round(x[0], 2)
        for x in valid
    )

    best_count = max(counter.values())
    candidates = [
        price for price, count in counter.items()
        if count == best_count
    ]
    price = max(candidates)

    matching = [
        item for item in valid
        if round(item[0], 2) == price
    ]
    matching.sort(
        key=lambda x: (x[2] or "")
    )

    return matching[0][0], matching[0][1], matching[0][2]


# =========================================================
# معلومات اللعبة من Product ID
# =========================================================

def get_game_info_by_product_id(product_id):

    product = get_product_data(
        product_id
    )

    game_name = get_game_name(
        product
    )

    prices = get_prices(
        product
    )

    (
        current_price,
        original_price,
        end_date
    ) = best_price(
        prices
    )

    if current_price is None:

        raise Exception(
            "Microsoft لم يعثر على سعر اللعبة"
        )

    return (
        product_id.upper(),
        game_name,
        current_price,
        original_price,
        end_date
    )


# =========================================================
# معلومات اللعبة من الرابط
# =========================================================

def get_game_info(url):

    product_id = get_product_id(
        url
    )

    if not product_id:

        raise Exception(
            "ماكدر أطلع Product ID من الرابط"
        )

    # المحاولة الأساسية: الـ Product ID الموجود بالرابط.
    try:
        return get_game_info_by_product_id(product_id)
    except Exception as direct_error:
        print("DIRECT URL LOOKUP FAILED:", product_id, repr(direct_error))

    # احتياط: بعض روابط Xbox القديمة/المحدّثة يكون الـID فيها
    # غير قابل للاسترجاع مباشرة من Display Catalog. نستخدم slug
    # من الرابط ونبحث عن المنتج الحالي بدل إرجاع خطأ للمستخدم.
    try:
        from urllib.parse import urlparse

        path = urlparse(str(url)).path.strip("/")
        parts = [part for part in path.split("/") if part]

        slug = None
        for index, part in enumerate(parts):
            if part.lower() == "store" and index + 1 < len(parts):
                slug = parts[index + 1]
                break

        if slug:
            query = re.sub(r"[-_]+", " ", slug).strip()

            results = search_xbox_games_enhanced(
                query,
                10
            )

            for alternative_id, alternative_name in results:
                try:
                    info = get_game_info_by_product_id(
                        alternative_id
                    )
                    SEARCH_RESULT_CACHE[product_id] = info
                    SEARCH_RESULT_CACHE[alternative_id] = info
                    return info
                except Exception as alternative_error:
                    print(
                        "URL FALLBACK FAILED:",
                        alternative_id,
                        alternative_name,
                        repr(alternative_error)
                    )

    except Exception as fallback_error:
        print("URL SLUG FALLBACK ERROR:", repr(fallback_error))

    raise direct_error


# =========================================================
# البحث باسم اللعبة
# =========================================================

def search_xbox_games(
    query,
    top=5
):

    url = (
        "https://displaycatalog.mp.microsoft.com/"
        "v7.0/productFamilies/autosuggest"
    )

    params = {
        "languages": "tr-TR,en-US",
        "market": "TR",
        "platformdependencyname": "windows.xbox",
        "productFamilyNames": "Games,Apps",
        "query": query,
        "topProducts": top
    }

    response = SESSION.get(
        url,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    results = []

    # الشكل الأساسي لاستجابة Microsoft
    for result_group in data.get(
        "Results",
        []
    ):

        for item in result_group.get(
            "Products",
            []
        ):

            product_id = item.get(
                "ProductId"
            )

            title = item.get(
                "Title"
            )

            if not product_id or not title:
                continue

            results.append(
                (
                    str(product_id).upper(),
                    str(title)
                )
            )

    # احتياط إذا تغير شكل الاستجابة
    if not results:

        def walk(value):

            found = []

            if isinstance(value, dict):

                product_id = value.get(
                    "ProductId"
                )

                title = value.get(
                    "Title"
                )

                if product_id and title:

                    found.append(
                        (
                            str(product_id).upper(),
                            str(title)
                        )
                    )

                for child in value.values():

                    found.extend(
                        walk(child)
                    )

            elif isinstance(value, list):

                for child in value:

                    found.extend(
                        walk(child)
                    )

            return found

        results = walk(data)

    # إزالة التكرار
    unique = []
    seen = set()

    for product_id, title in results:

        if product_id in seen:
            continue

        seen.add(product_id)

        unique.append(
            (
                product_id,
                title
            )
        )

        if len(unique) >= top:
            break

    return unique



# =========================================================
# PlayStation Store التركي (TR)
# =========================================================

PS_STORE_BASE = "https://store.playstation.com"
PS_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": PS_STORE_BASE,
    "Referer": PS_STORE_BASE + "/tr-tr/",
}


def _ps_request(path, params=None):
    response = SESSION.get(
        PS_STORE_BASE + path,
        params=params,
        headers=PS_HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _ps_number(value):
    """Parse Sony TRY prices, including formatted strings and minor-unit integers."""
    if value is None:
        return None
    if isinstance(value, dict):
        # Sony's current product schema uses snake_case formatted and raw fields.
        for key in (
            "formatted_discounted_price", "formatted_base_price",
            "formattedValue", "displayValue", "formattedPrice",
            "formatted_price", "priceText", "label", "display",
            "discounted_price", "base_price", "display_price",
        ):
            if value.get(key) not in (None, ""):
                parsed = to_float(value.get(key))
                if parsed is not None:
                    return parsed
        for key in (
            "discounted_value", "base_price_value", "amount", "rawValue",
            "value", "discountedValue", "basePriceValue",
        ):
            raw = value.get(key)
            if isinstance(raw, (int, float)):
                number = float(raw)
                # TRY is represented in kuruş in Sony's numeric value fields.
                if number >= 1000 and number.is_integer():
                    number /= 100.0
                return number
            if raw not in (None, ""):
                parsed = to_float(raw)
                if parsed is not None:
                    return parsed
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number >= 1000 and number.is_integer():
            number /= 100.0
        return number
    return to_float(value)


def _ps_sku_objects(data):
    """Return SKU/edition objects so price fields from different editions aren't mixed."""
    found = []
    for item in _walk_dicts(data):
        for key in ("default_sku", "defaultSku", "sku"):
            sku = item.get(key) if isinstance(item, dict) else None
            if isinstance(sku, dict) and sku not in found:
                found.append(sku)
        for key in ("skus", "editions"):
            entries = item.get(key) if isinstance(item, dict) else None
            if isinstance(entries, list):
                found.extend(x for x in entries if isinstance(x, dict) and x not in found)
    # Some Sony responses put price data directly on the product/edition object.
    if not found:
        for item in _walk_dicts(data):
            if isinstance(item, dict) and (
                isinstance(item.get("price"), dict)
                or any(k in item for k in (
                    "discountedPrice", "discounted_price", "basePrice",
                    "base_price", "originalPrice", "display_price"
                ))
            ) and item not in found:
                found.append(item)
    return found


def _ps_price_from_object(obj):
    """Return the payable Sony price; legacy Chihiro promotions live in rewards.

    IMPORTANT: In Chihiro payloads default_sku.price/display_price can be the
    undiscounted list price, while the active promotion is stored in rewards.
    Therefore rewards must be checked BEFORE generic price/base fields.
    """
    if not isinstance(obj, dict):
        return None

    # Legacy Sony Chihiro format: the active/latest reward carries the sale price.
    rewards = obj.get("rewards")
    if isinstance(rewards, list) and rewards:
        for reward in reversed(rewards):
            if not isinstance(reward, dict):
                continue
            for key in (
                "display_price", "discounted_price", "discounted_value",
                "sale_price", "salePrice", "price",
            ):
                raw = reward.get(key)
                if raw not in (None, "", 0, "0"):
                    number = _ps_number(raw)
                    if number is not None and number > 0:
                        return number

    # Explicit discounted fields on the SKU/product object.
    nested = obj.get("price")
    if isinstance(nested, dict):
        for key in ("discounted_price", "discounted_value", "salePrice", "sale_price"):
            raw = nested.get(key)
            if raw not in (None, "", 0, "0"):
                number = _ps_number(raw)
                if number is not None and number > 0:
                    return number

        # Chihiro search results commonly expose price as {"display": "...", "value": ...}.
        # Keep this after explicit sale keys so a regular price cannot override a sale.
        for key in ("value", "display", "formattedValue", "formatted_price", "amount"):
            raw = nested.get(key)
            if raw not in (None, "", 0, "0"):
                number = _ps_number(raw)
                if number is not None and number > 0:
                    return number

    for key in (
        "discounted_price", "discounted_value", "discountedPrice",
        "discountPrice", "salePrice", "sale_price", "currentPrice",
        "current_price",
    ):
        raw = obj.get(key)
        if raw not in (None, "", 0, "0"):
            number = _ps_number(raw)
            if number is not None and number > 0:
                return number

    # No sale found: fall back to regular/list price fields.
    if isinstance(nested, dict):
        for key in ("base_price", "base_price_value", "regular_price", "list_price"):
            raw = nested.get(key)
            if raw not in (None, ""):
                number = _ps_number(raw)
                if number is not None and number > 0:
                    return number
    for key in ("display_price", "base_price", "basePrice", "regularPrice", "price"):
        raw = obj.get(key)
        if raw not in (None, "") and not isinstance(raw, dict):
            number = _ps_number(raw)
            if number is not None and number > 0:
                return number
    return None


def _ps_original_price(obj, sale_price=None):
    if not isinstance(obj, dict):
        return None
    nested = obj.get("price")
    if isinstance(nested, dict):
        for key in ("base_price", "base_price_value", "original_price", "regular_price"):
            if nested.get(key) not in (None, ""):
                number = _ps_number(nested.get(key))
                if number is not None and (sale_price is None or number >= sale_price):
                    return number
    for key in (
        "base_price", "basePrice", "original_price", "originalPrice",
        "strikethroughPrice", "regular_price", "regularPrice",
        "listPrice", "fullPrice", "display_price",
    ):
        if obj.get(key) not in (None, ""):
            number = _ps_number(obj.get(key))
            if number is not None and (sale_price is None or number >= sale_price):
                return number
    # Legacy Chihiro default_sku display_price is the original price.
    if obj.get("display_price") not in (None, ""):
        number = _ps_number(obj.get("display_price"))
        if number is not None and (sale_price is None or number >= sale_price):
            return number
    return None

def _platprices_request(path, params=None):
    if not PLATPRICES_API_KEY:
        return None
    response = SESSION.get(
        "https://platprices.com/api/v2" + path,
        params=params,
        headers={"X-API-Key": PLATPRICES_API_KEY, "Accept": "application/json"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success"):
        error = payload.get("error") or {}
        raise Exception("PlatPrices API: " + str(error.get("code") or error.get("message") or "unknown error"))
    return payload.get("data")


def _platprices_search(query, top=8):
    data = _platprices_request("/games/search", {"q": query, "region": "tr"})
    results = []
    for item in (data or []):
        if not isinstance(item, dict):
            continue
        name = item.get("ProductName")
        product_url = item.get("PSStoreURL") or ""
        product_id = _ps_product_id_from_url(product_url) or item.get("PSNID") or str(item.get("PPID") or "")
        if not name or not product_id:
            continue
        results.append({"id": str(product_id), "name": str(name), "url": product_url or f"{PS_STORE_BASE}/tr-tr/product/{product_id}"})
        if len(results) >= top:
            break
    return results


def _platprices_game_info(product_id, result_name=None, result_url=None):
    # Try the PSN product identifier first; the API also accepts PPID but search
    # results normally include PSNID and a store URL.
    data = _platprices_request(f"/games/by-psnid/{product_id}", {"region": "tr"})
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise Exception("PlatPrices لم يرجع بيانات اللعبة")
    base = data.get("BasePrice")
    sale = data.get("SalePrice")
    # PlatPrices stores TRY prices in minor units (kuruş).
    def minor_units(value):
        try:
            return float(value) / 100.0 if value is not None else None
        except (TypeError, ValueError):
            return None
    original = minor_units(base)
    current = minor_units(sale) if sale not in (None, 0, "0") else original
    if current is None:
        raise Exception("PlatPrices لم يرجع سعراً")
    return {
        "id": str(product_id),
        "name": result_name or data.get("ProductName") or "لعبة PlayStation",
        "url": result_url or data.get("PSStoreURL") or f"{PS_STORE_BASE}/tr-tr/product/{product_id}",
        "try_price": current,
        "original_price": original,
        "end_date": None,
        "price_source": "PlatPrices",
    }

def _ps_extract_store_price(data):
    """Read a matched base/sale pair from the PlayStation Store payload."""
    for node in _walk_dicts(data):
        if not isinstance(node, dict):
            continue
        skus=[]
        for key in ("default_sku", "defaultSku", "sku"):
            v=node.get(key)
            if isinstance(v,dict): skus.append(v)
        for key in ("skus", "editions"):
            v=node.get(key)
            if isinstance(v,list): skus.extend(x for x in v if isinstance(x,dict))
        if any(k in node for k in ("display_price","rewards","discounted_price")):
            skus.append(node)
        for sku in skus:
            base=None
            for key in ("display_price","base_price","basePrice","original_price"):
                if sku.get(key) not in (None,""):
                    base=_ps_number(sku.get(key))
                    if base and base>0: break
            rewards=sku.get("rewards") or []
            if isinstance(rewards,dict): rewards=[rewards]
            for reward in reversed(rewards):
                if not isinstance(reward,dict): continue
                sale=None
                for key in ("display_price","discounted_price","discounted_value","sale_price","salePrice"):
                    raw=reward.get(key)
                    if raw not in (None,"",0,"0"):
                        sale=_ps_number(raw)
                        if sale and sale>0: break
                if sale and base and base>sale:
                    return sale,base,_ps_end_date(reward) or _ps_end_date(sku)
            price_obj=sku.get("price")
            if isinstance(price_obj,dict):
                b=_ps_number(price_obj.get("base_price") or price_obj.get("base_price_value"))
                d=_ps_number(price_obj.get("discounted_price") or price_obj.get("discounted_value"))
                if b and d and b>d>0: return d,b,_ps_end_date(price_obj)
            sale=None
            for key in ("discounted_price","discounted_value","sale_price","salePrice"):
                if sku.get(key) not in (None,"",0,"0"):
                    sale=_ps_number(sku.get(key))
                    if sale and sale>0: break
            if sale and base and base>sale:
                return sale,base,_ps_end_date(sku)
    # Conservative fallback: accept only an explicit pair found in Sony's response.
    sale,base,node=_ps_find_discount_in_tree(data)
    if sale and base and base>sale:
        return sale,base,_ps_end_date(node) or _ps_end_date(data)
    return None,None,None


def _ps_find_discount_in_tree(data):
    """Find a discounted Sony price anywhere in the product tree.

    Chihiro may place `rewards` beside (not inside) default_sku.  Looking only
    at SKU objects therefore falls back to display_price (the regular price).
    Search all nodes for an explicit sale/reward price, then pair it with the
    product's regular/base price.  Return only a verified pair where sale < base.
    """
    nodes = list(_walk_dicts(data))
    # Product-level base price is useful when Sony puts rewards on a sibling node.
    tree_base = None
    for node in nodes:
        candidate_base = _ps_original_price(node)
        if candidate_base is not None and (tree_base is None or candidate_base > tree_base):
            tree_base = candidate_base

    candidates = []
    sale_keys = (
        "discounted_price", "discountedPrice", "discounted_value",
        "sale_price", "salePrice", "discountPrice", "currentPrice",
        "current_price", "promo_price", "promotion_price",
    )
    for node in nodes:
        # Check explicit sale fields first. Do not treat generic `price` or
        # `display_price` as a sale unless it belongs to a rewards entry.
        raw_values = []
        nested_price = node.get("price")
        if isinstance(nested_price, dict):
            for key in sale_keys:
                if nested_price.get(key) not in (None, "", 0, "0"):
                    raw_values.append(nested_price.get(key))
            for key in ("formatted_discounted_price", "discounted_value", "discountedPriceValue"):
                if nested_price.get(key) not in (None, "", 0, "0"):
                    raw_values.append(nested_price.get(key))
        for key in sale_keys:
            if node.get(key) not in (None, "", 0, "0"):
                raw_values.append(node.get(key))

        rewards = node.get("rewards")
        if isinstance(rewards, dict):
            rewards = [rewards]
        if isinstance(rewards, list):
            for reward in rewards:
                if not isinstance(reward, dict):
                    continue
                for key in ("display_price", "discounted_price", "discounted_value", "sale_price", "salePrice", "price"):
                    raw = reward.get(key)
                    if raw not in (None, "", 0, "0"):
                        raw_values.append(raw)

        for raw in raw_values:
            sale = _ps_number(raw)
            if sale is None or sale <= 0:
                continue
            base = _ps_original_price(node, sale)
            if base is None:
                base = tree_base
            if base is not None and base > sale:
                candidates.append((sale, base, node))

    if not candidates:
        return None, None, None
    # When the API repeats the same reward at several nesting levels, the
    # lowest valid sale price is the payable price for this product.
    candidates.sort(key=lambda item: item[0])
    sale, base, source_node = candidates[0]
    return sale, base, source_node


def _ps_end_date(obj):
    """Find promotion end date in nested Sony product/price metadata."""
    date_keys = ("endDate", "end_date", "validUntil", "valid_until", "endTime",
                 "end_time", "discountEndDate", "discount_end_date",
                 "promotionEndDate", "promotion_end_date", "expirationDate", "expiresAt")
    for item in _walk_dicts(obj):
        for key in date_keys:
            if item.get(key):
                return item[key]
    return None


def _ps_product_id_from_url(url):
    match = re.search(r"/product/([A-Za-z0-9_-]+)", str(url), re.I)
    return match.group(1) if match else None


class PSLinkMatchError(ValueError):
    pass


PS_STORE_LINK = re.compile(
    r"(?<![\w.@/-])(?:https?://)?store\.playstation\.com/"
    r"(?P<locale>[a-z]{2,3}(?:-[a-z]{4})?-[a-z]{2})/"
    r"(?P<kind>product|concept)/(?P<item>[a-z0-9_-]{1,90})(?![\w-])",
    re.I,
)
PS_SKU_PATTERN = re.compile(r"[A-Z]{2}\d{4}-[A-Z0-9]{9}_00-[A-Z0-9_-]{1,55}", re.I)
PS_CONCEPT_PATTERN = re.compile(r"\d{1,15}")


def _ps_store_page_metadata(locale, kind, item, expected_key):
    # Rebuild from validated IDs; never follow a user-supplied hostname or redirects.
    url = f"{PS_STORE_BASE}/{locale}/{kind}/{item}"
    response = SESSION.get(
        url, headers={"Accept": "text/html,application/xhtml+xml",
                      "Accept-Language": "en-GB,en;q=0.9",
                      "User-Agent": HEADERS["User-Agent"]},
        timeout=10, allow_redirects=False,
    )
    response.raise_for_status()
    if response.status_code != 200:
        raise PSLinkMatchError("Unexpected Sony page redirect")
    match = re.search(r'<script\b[^>]*\bid=["\x27]__NEXT_DATA__["\x27][^>]*>(.*?)</script\s*>',
                      response.text, re.I | re.S)
    if not match:
        raise PSLinkMatchError("Sony storefront metadata absent")
    import json
    try:
        data = json.loads(match.group(1))
        props = data["props"]["pageProps"]
        id_field = "productId" if kind == "product" else "conceptId"
        if str(props.get(id_field, "")).upper() != item.upper() or props.get("locale") != locale:
            raise PSLinkMatchError("Sony returned a different regional page")
        cache = {}
        for part in ("game-title", "cta", "editions", "star-rating", "info"):
            body = props.get("batarangs", {}).get(part, {}).get("text") or ""
            for payload in re.findall(r'<script\b[^>]*>(.*?)</script\s*>', body, re.I | re.S):
                try:
                    records = json.loads(payload).get("cache", {})
                except (ValueError, AttributeError):
                    continue
                for key, value in records.items():
                    if key.startswith(("Product:", "Concept:")) and isinstance(value, dict):
                        cache.setdefault(key, {}).update(value)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        if isinstance(error, PSLinkMatchError):
            raise
        raise PSLinkMatchError("Unrecognized Sony storefront metadata") from error
    if expected_key not in cache:
        raise PSLinkMatchError("Sony has no matching product or concept")
    return cache


def _ps_concept_ref(product):
    ref = (product.get("concept") or {}).get("__ref", "")
    key = ref.removeprefix("Concept:")
    if ref.startswith("Concept:") and PS_CONCEPT_PATTERN.fullmatch(key):
        return key
    raise PSLinkMatchError("Product has no verified concept")


def _ps_edition_signature(product):
    import unicodedata
    def normalize(value):
        value = unicodedata.normalize("NFKC", str(value).replace("™", "").replace("®", ""))
        return " ".join(re.findall(r"\w+", value.casefold()))
    name = normalize(product.get("name") or "")
    edition = product.get("edition")
    platforms = product.get("platforms")
    classification = product.get("storeDisplayClassification")
    if (not name or not isinstance(edition, dict) or "name" not in edition or
            not isinstance(platforms, list) or not platforms or not classification):
        return None
    return name, normalize(edition.get("name") or ""), tuple(sorted(set(map(str, platforms)))), classification


def _ps_turkish_concept_products(concept_id):
    concept_ref = "Concept:" + concept_id
    records = _ps_store_page_metadata("en-tr", "concept", concept_id, concept_ref)
    candidates = {}
    entries = records[concept_ref].get("products")
    if not isinstance(entries, list) or not entries:
        raise PSLinkMatchError("Sony returned no Turkish editions")
    for entry in entries:
        ref = entry.get("__ref", "") if isinstance(entry, dict) else ""
        sku = ref.removeprefix("Product:")
        product = records.get(ref)
        if (not ref.startswith("Product:") or not PS_SKU_PATTERN.fullmatch(sku) or
                not product or _ps_concept_ref(product) != concept_id or
                _ps_edition_signature(product) is None):
            raise PSLinkMatchError("Incomplete Turkish edition list")
        candidates[sku] = product
    return candidates


def resolve_playstation_store_link(text):
    match = PS_STORE_LINK.search(text)
    if not match:
        raise PSLinkMatchError("Not a recognized Sony product link")
    locale = match.group("locale").lower()
    kind = match.group("kind").lower()
    item = match.group("item").upper()
    if kind == "concept":
        if not PS_CONCEPT_PATTERN.fullmatch(item):
            raise PSLinkMatchError("Malformed concept ID")
        candidates = _ps_turkish_concept_products(item)
        if len(candidates) != 1:
            raise PSLinkMatchError("No unique Turkish edition for this concept")
        sku, product = next(iter(candidates.items()))
        return sku, product.get("name")
    if not PS_SKU_PATTERN.fullmatch(item):
        raise PSLinkMatchError("Malformed product ID")
    if locale.endswith("-tr"):
        return item, None

    # Prefer English within the input market so regional title translations
    # are not compared against Turkey's English text.
    market = locale.rsplit("-", 1)[-1]
    input_locale = "en-" + market
    key = "Product:" + item
    try:
        source = _ps_store_page_metadata(input_locale, "product", item, key)[key]
    except (PSLinkMatchError, requests.RequestException):
        if locale == input_locale:
            raise
        source = _ps_store_page_metadata(locale, "product", item, key)[key]
    signature = _ps_edition_signature(source)
    if signature is None:
        raise PSLinkMatchError("Source product is missing edition information")
    candidates = _ps_turkish_concept_products(_ps_concept_ref(source))
    matches = [(sku, product) for sku, product in candidates.items()
               if _ps_edition_signature(product) == signature]
    if len(matches) != 1:
        raise PSLinkMatchError("No exact and unique Turkish product edition")
    sku, product = matches[0]
    return sku, product["name"]


def search_playstation_games(query, top=8):
    # Sony's public Chihiro search endpoint; TR/tr selects Turkish store and TRY.
    from urllib.parse import quote
    encoded_query = quote(str(query).strip().replace(" ", "_"), safe="")
    try:
        data = _ps_request(
            f"/store/api/chihiro/00_09_000/tumbler/TR/tr/999/{encoded_query}",
            params={"suggested_size": top, "mode": "game"},
        )
    except Exception:
        if PLATPRICES_API_KEY:
            return _platprices_search(query, top)
        raise
    results = []
    for item in _walk_dicts(data):
        name = item.get("name") or item.get("title")
        url = item.get("url") or item.get("web_url") or item.get("product_url")
        # إذا رابط النتيجة يحتوي Product ID نفضّله على id العام/Concept ID.
        product_id = _ps_product_id_from_url(url) if url else None
        product_id = product_id or item.get("productId") or item.get("id") or item.get("conceptId")
        if not name or not product_id:
            continue
        # Filter obvious non-game items if Sony returns mixed catalog results.
        kind = str(item.get("type") or item.get("content_type") or item.get("classification") or "").lower()
        if any(x in kind for x in ("avatar", "theme", "currency", "soundtrack")):
            continue
        price = _ps_price_from_object(item)
        original = _ps_original_price(item, price)
        # Always use the human-facing Turkish storefront page, never an API URL.
        url = f"{PS_STORE_BASE}/tr-tr/product/{product_id}"
        record = {
            "id": str(product_id), "name": str(name), "url": str(url),
            "try_price": price, "original_price": original,
            "_sony_payload": item,
        }
        if record["id"] not in {r["id"] for r in results}:
            results.append(record)
        if len(results) >= top:
            break
    if not results and PLATPRICES_API_KEY:
        try:
            return _platprices_search(query, top)
        except Exception as fallback_error:
            print("PLATPRICES SEARCH FALLBACK ERROR:", repr(fallback_error))
    return results


def _ps_public_page_price(product_id):
    # Read the actual storefront purchase card, not legacy catalog prices.
    from html.parser import HTMLParser
    class PriceParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack = []
            self.values = {}
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            key = attrs.get("data-qa", "")
            if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
                self.stack.append((tag, key))
        def handle_endtag(self, tag):
            for i in range(len(self.stack)-1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break
        def handle_data(self, data):
            for _, key in self.stack:
                if key and "price" in key.lower():
                    self.values[key] = self.values.get(key, "") + data
    url = f"{PS_STORE_BASE}/en-tr/product/{product_id}"
    response = SESSION.get(url, headers={"Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-GB,en;q=0.9", "User-Agent": HEADERS["User-Agent"]}, timeout=15)
    response.raise_for_status()
    parser = PriceParser()
    parser.feed(response.text)
    def money(text):
        match = re.search(r"(?:₺\s*[\d.,]+|[\d.,]+\s*(?:TL|TRY|₺))", text)
        return to_float(match.group()) if match else None
    # Offer zero can be the PS Plus subscription rather than the purchase.
    offers = {}
    for key, value in parser.values.items():
        match = re.fullmatch(r"mfectamain#offer(\d+)#(finalprice|originalprice)", key.lower())
        if match:
            offers.setdefault(int(match.group(1)), {})[match.group(2)] = money(value)
    valid = [(v.get("finalprice"), v.get("originalprice")) for v in offers.values()
             if v.get("finalprice") is not None and v["finalprice"] > 0]
    # Prefer an explicit discounted purchase pair, not a subscription label.
    discounted = [(c, o) for c, o in valid if o is not None and o > c]
    if not valid:
        raise ValueError("Storefront purchase price not found; price keys=" + repr(list(parser.values)[:25]))
    current, original = min(discounted, key=lambda pair: pair[0]) if discounted else valid[0]
    end_date = None
    if original and original > current:
        # English storefront commonly displays DD/MM/YYYY and local clock.
        match = re.search(r"Offer ends\s*(\d{1,2}/\d{1,2}/\d{4})\s*(\d{1,2}:\d{2})?", html.unescape(re.sub(r"<[^>]+>", " ", response.text)), re.I)
        if match:
            try:
                end_date = datetime.strptime(match.group(1) + " " + (match.group(2) or "23:59"), "%d/%m/%Y %H:%M").replace(tzinfo=timezone(timedelta(hours=3))).isoformat()
            except ValueError:
                pass
    else:
        original = None
    print("PS STOREFRONT PRICE:", product_id, current, original, end_date, flush=True)
    return current, original, end_date


def get_playstation_game_info(product_id, result_name=None, result_url=None):
    cached = PS_SEARCH_CACHE.get(str(product_id))
    name = result_name or (cached.get("name") if cached else None)
    # Product links in Telegram must always open the public store page.
    # Do not trust URL fields returned by Chihiro; some are raw JSON endpoints.
    url = f"{PS_STORE_BASE}/tr-tr/product/{product_id}"
    try:
        current, original, end_date = _ps_public_page_price(product_id)
        if not original or original <= current:
            try:
                for item in search_playstation_games(name or str(product_id), top=20):
                    if str(item["id"]).upper() != str(product_id).upper():
                        continue
                    sale, base, expiry = _ps_extract_store_price(item.get("_sony_payload", {}))
                    if sale and base and base > sale and abs(base-current) < 0.01:
                        current, original, end_date = sale, base, expiry
                    break
            except Exception as exc:
                print("PS DISCOUNT CROSSCHECK FAILED", repr(exc))
        if not name:
            # Obtain title separately without letting legacy prices override the page.
            try:
                payload = _ps_request(f"/store/api/chihiro/00_09_000/container/TR/tr/999/{product_id}")
                name = payload.get("name") or payload.get("title")
            except Exception:
                pass
        return {"id": str(product_id), "name": name or "لعبة PlayStation", "url": url,
                "try_price": current, "original_price": original, "end_date": end_date,
                "price_source": "Sony public storefront"}
    except Exception as page_error:
        print("PS STOREFRONT FAILED:", product_id, repr(page_error), flush=True)

    try:
        # Sony official Turkish storefront is always the primary source.
        # Try the product container first. Some products that return 404 here
        # are still available through Sony's older viewfinder route.
        data = None
        last_request_error = None
        product_paths = (
            f"/store/api/chihiro/00_09_000/container/TR/tr/999/{product_id}",
            f"/chihiro-api/viewfinder/TR/tr/999/{product_id}",
        )
        for product_path in product_paths:
            try:
                data = _ps_request(product_path)
                break
            except requests.RequestException as request_error:
                last_request_error = request_error
                print("SONY PRODUCT ENDPOINT FAILED:", product_path, repr(request_error))

        if data is None:
            if last_request_error:
                raise last_request_error
            raise Exception("Sony did not return product data")

        for item in _walk_dicts(data):
            if not name:
                name = item.get("name") or item.get("title")
            # Ignore URLs embedded in API payloads; keep the canonical store URL.
            pass

        price = original = end_date = None

        # The product/container endpoint can expose only the list price even
        # while the Turkish storefront search payload contains the active deal.
        # Cross-check the exact product in Sony's own search response before
        # accepting a non-discounted container price.
        if name:
            try:
                storefront_results = search_playstation_games(name, top=20)
                wanted_id = str(product_id).upper()
                for search_item in storefront_results:
                    item_id = str(search_item.get("id", "")).upper()
                    item_url_id = _ps_product_id_from_url(search_item.get("url", ""))
                    if item_id != wanted_id and str(item_url_id or "").upper() != wanted_id:
                        continue

                    search_payload = search_item.get("_sony_payload", search_item)
                    sale, base, sale_end = _ps_extract_store_price(search_payload)
                    if sale is None:
                        candidate_sale = search_item.get("try_price")
                        candidate_base = search_item.get("original_price")
                        if candidate_sale is not None and candidate_base is not None and candidate_base > candidate_sale:
                            sale, base = candidate_sale, candidate_base
                    if sale is not None and base is not None and base > sale:
                        return {
                            "id": str(product_id), "name": name or search_item.get("name") or "لعبة PlayStation",
                            "url": f"{PS_STORE_BASE}/tr-tr/product/{product_id}", "try_price": float(sale),
                            "original_price": float(base),
                            "end_date": sale_end or _ps_end_date(search_payload) or _ps_end_date(data),
                            "price_source": "Sony Turkish Store search",
                        }
                    break
            except Exception as search_error:
                print("SONY SEARCH PRICE CROSSCHECK FAILED:", str(product_id), repr(search_error))

        # IMPORTANT: Sony may attach the promotion/rewards to the product
        # container while default_sku.display_price remains the old full price.
        # Resolve a verified sale across the whole response BEFORE reading SKU
        # list prices, otherwise the original price wins and discounts disappear.
        sale_price, sale_original, sale_end_date = _ps_extract_store_price(data)
        if sale_price is not None:
            price, original = sale_price, sale_original
            end_date = sale_end_date or _ps_end_date(data)

        for sku in ([] if price is not None else _ps_sku_objects(data)):
            candidate = _ps_price_from_object(sku)
            candidate_original = _ps_original_price(sku, candidate)
            if candidate is not None:
                # Prefer an SKU that explicitly contains a sale price and base price.
                price, original = candidate, candidate_original
                end_date = _ps_end_date(sku)
                break
        if price is None:
            # Some product payloads expose SKU-level pricing in the product tree.
            for item in _walk_dicts(data):
                if not isinstance(item, dict):
                    continue
                candidate = _ps_price_from_object(item)
                candidate_original = _ps_original_price(item, candidate)
                if candidate is not None:
                    price, original = candidate, candidate_original
                    end_date = _ps_end_date(item)
                    break
        if end_date is None:
            end_date = _ps_end_date(data)
        if price is None:
            raise Exception("Sony response did not contain a usable SKU price")

        return {
            "id": str(product_id), "name": name or "لعبة PlayStation",
            "url": f"{PS_STORE_BASE}/tr-tr/product/{product_id}", "try_price": float(price),
            "original_price": original, "end_date": end_date,
            "price_source": "Sony",
        }
    except Exception as sony_error:
        print("SONY PRICE ERROR:", str(product_id), repr(sony_error))
        # Optional fallback. PlatPrices requires a paid commercial-use key for a store bot.
        if PLATPRICES_API_KEY:
            try:
                return _platprices_game_info(product_id, name, url)
            except Exception as fallback_error:
                print("PLATPRICES PRICE FALLBACK ERROR:", repr(fallback_error))
        raise

def create_playstation_result(info):
    """Format PlayStation results to match the existing Xbox price card."""
    try_price = info["try_price"]
    store_price = calculate_price(try_price)
    original = info.get("original_price")
    discount = None

    if original is not None and original > try_price:
        discount = round((original - try_price) / original * 100)

    game_name = html.escape(normalize_edition_name(info["name"]))
    price_text = format_store_price(store_price)

    # نفس تنسيق Xbox: اسم اللعبة، الخصم، الوقت المتبقي، ثم السعر العراقي فقط.
    text = f"🎮 <b>{game_name}</b>\n\n"
    if discount is not None:
        text += "🔥 <b>اللعبة عليها تخفيض!</b>\n\n"
        text += f"📉 نسبة الخصم: <b>{discount}%</b>\n"
        remaining = get_remaining_text(info.get("end_date"))
        if remaining:
            text += f"📅 <b>{html.escape(remaining[0])}</b>\n"
        text += f"\n💰 سعر اللعبة: <b>{price_text}</b> 🇮🇶"
    else:
        text += f"💰 سعر اللعبة: <b>{price_text}</b> 🇮🇶"

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 اطلب الآن", url=ORDER_URL)],
        [InlineKeyboardButton("🔗 فتح اللعبة بمتجر PlayStation", url=info["url"])],
        [InlineKeyboardButton("🔙 تغيير المنصة", callback_data="platform:choose")],
    ])
    return text, keyboard


# تطبيع أسماء الإصدارات + البحث الذكي
# =========================================================

EDITION_REPLACEMENTS = [
    ("game of the year sürümü", "Game of the Year Edition"),
    ("game of the year edition", "Game of the Year Edition"),
    ("yılın oyunu sürümü", "Game of the Year Edition"),
    ("nihai sürüm", "Ultimate Edition"),
    ("ultimate sürüm", "Ultimate Edition"),
    ("altın sürüm", "Gold Edition"),
    ("gold sürüm", "Gold Edition"),
    ("lüks sürüm", "Deluxe Edition"),
    ("deluxe sürüm", "Deluxe Edition"),
    ("standart sürüm", "Standard Edition"),
    ("standard sürüm", "Standard Edition"),
    ("tam sürüm", "Complete Edition"),
    ("komple sürüm", "Complete Edition"),
    ("premium sürüm", "Premium Edition"),
    ("özel sürüm", "Special Edition"),
    ("legendary sürüm", "Legendary Edition"),
    ("definitive sürüm", "Definitive Edition"),
    ("director's cut sürüm", "Director's Cut Edition"),
    ("director’s cut sürüm", "Director's Cut Edition"),
]


def normalize_edition_name(title):
    if not title:
        return title

    result = str(title)

    for old, new in EDITION_REPLACEMENTS:
        result = re.sub(
            re.escape(old),
            new,
            result,
            flags=re.IGNORECASE
        )

    result = re.sub(
        r"\bSürüm\b",
        "Edition",
        result,
        flags=re.IGNORECASE
    )

    return result


def normalize_search_text(text):
    text = str(text or "").lower().strip()
    text = text.replace("’", "'").replace("–", "-").replace("—", "-")
    text = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", text)
    text = re.sub(
        r"\b(edition|sürüm|version)\b",
        " ",
        text
    )
    return re.sub(r"\s+", " ", text).strip()


def search_similarity(query, title):
    query_norm = normalize_search_text(query)
    title_norm = normalize_search_text(title)

    if not query_norm or not title_norm:
        return 0.0

    return difflib.SequenceMatcher(
        None,
        query_norm,
        title_norm
    ).ratio()


def find_search_suggestion(query, results):
    """
    يرجع نتيجة واحدة فقط إذا كان واضح أن المستخدم أخطأ
    بخطأ إملائي بسيط، وإلا يرجع None.
    """
    query_norm = normalize_search_text(query)

    if not query_norm or not results:
        return None

    best = None

    for product_id, title in results:
        title_norm = normalize_search_text(title)

        if not title_norm:
            continue

        if query_norm == title_norm:
            continue

        score = search_similarity(query, title)
        length_difference = abs(
            len(query_norm) - len(title_norm)
        )

        if score < 0.88 or length_difference > 3:
            continue

        candidate = (
            score,
            product_id,
            title
        )

        if best is None or score > best[0]:
            best = candidate

    if best:
        return best[1], best[2], best[0]

    return None


def generate_typo_variants(query, max_variants=12):
    """
    يولد محاولات بسيطة للأخطاء الإملائية:
    - إضافة حرف صوتي مفقود
    - حذف حرف زائد
    - تبديل حرفين متجاورين
    """
    query = str(query or "").strip()

    if not query:
        return []

    variants = []
    seen = {query.lower()}

    def add(value):
        value = value.strip()

        if (
            len(value) < 2
            or value.lower() in seen
            or len(variants) >= max_variants
        ):
            return

        seen.add(value.lower())
        variants.append(value)

    words = query.split()

    # أولاً: إضافة حرف صوتي. هذا يعالج أخطاء مثل Raidr -> Raider.
    vowels = "eaiou"

    for vowel in vowels:
        for word_index, word in enumerate(words):
            if len(word) < 3:
                continue

            for char_index in range(len(word) + 1):
                new_word = (
                    word[:char_index]
                    + vowel
                    + word[char_index:]
                )

                new_words = list(words)
                new_words[word_index] = new_word
                add(" ".join(new_words))

                if len(variants) >= max_variants:
                    return variants

    # ثانياً: حذف حرف زائد.
    for word_index, word in enumerate(words):
        if len(word) < 4:
            continue

        for char_index in range(len(word)):
            new_word = (
                word[:char_index]
                + word[char_index + 1:]
            )

            new_words = list(words)
            new_words[word_index] = new_word
            add(" ".join(new_words))

            if len(variants) >= max_variants:
                return variants

    # ثالثاً: تبديل حرفين متجاورين.
    for word_index, word in enumerate(words):
        if len(word) < 4:
            continue

        for char_index in range(len(word) - 1):
            chars = list(word)
            chars[char_index], chars[char_index + 1] = (
                chars[char_index + 1],
                chars[char_index]
            )

            new_words = list(words)
            new_words[word_index] = "".join(chars)
            add(" ".join(new_words))

            if len(variants) >= max_variants:
                return variants

    return variants


def search_xbox_games_enhanced(query, top=5):
    """
    البحث العادي أولاً.
    إذا لم نجد نتائج، نجرب تصحيحات إملائية بسيطة.
    """
    results = search_xbox_games(query, top)

    if results:
        return results

    for variant in generate_typo_variants(query):
        try:
            variant_results = search_xbox_games(
                variant,
                top
            )

            if variant_results:
                return variant_results

        except Exception as error:
            print(
                "TYPO SEARCH FAILED:",
                variant,
                repr(error)
            )

    return []

# =========================================================
# حل نتيجة البحث بشكل موثوق
# =========================================================

def resolve_search_result(product_id, result_name=None):

    product_id = str(product_id).upper()

    # إذا البيانات موجودة بالكاش نستخدمها مباشرة
    cached = SEARCH_RESULT_CACHE.get(product_id)

    if cached:
        return cached

    # المحاولة الأولى: Product ID المباشر
    try:

        info = get_game_info_by_product_id(product_id)
        SEARCH_RESULT_CACHE[product_id] = info
        return info

    except Exception as first_error:

        print(
            "DIRECT PRODUCT LOOKUP FAILED:",
            product_id,
            repr(first_error)
        )

    # بعض نتائج autosuggest تكون IDs لنسخة/إضافة
    # بينما الاسم نفسه يحتوي على المنتج الأساسي.
    # نعيد البحث بالاسم ونجرّب كل IDs الناتجة.
    if result_name:

        try:

            alternatives = search_xbox_games(
                result_name,
                top=10
            )

            tried = set()

            for alternative_id, alternative_name in alternatives:

                alternative_id = alternative_id.upper()

                if alternative_id in tried:
                    continue

                tried.add(alternative_id)

                try:

                    info = get_game_info_by_product_id(
                        alternative_id
                    )

                    SEARCH_RESULT_CACHE[product_id] = info
                    SEARCH_RESULT_CACHE[alternative_id] = info

                    return info

                except Exception as alternative_error:

                    print(
                        "ALTERNATIVE PRODUCT FAILED:",
                        alternative_id,
                        alternative_name,
                        repr(alternative_error)
                    )

        except Exception as search_error:

            print(
                "ALTERNATIVE SEARCH FAILED:",
                result_name,
                repr(search_error)
            )

    raise Exception(
        "ماكدرت أجيب سعر نتيجة البحث"
    )


# =========================================================
# تنسيق السعر
# =========================================================

def format_store_price(price):

    price = int(price)

    if price % 1000 == 0:

        return (
            f"{price // 1000} ألف"
        )

    return (
        f"{price:,} دينار"
        .replace(",", ".")
    )


# =========================================================
# حفظ آخر بحث
# =========================================================

def save_last_request(
    user_id,
    product_id,
    game_name,
    url,
    current_price
):

    connection = sqlite3.connect(
        DB_FILE
    )

    cursor = connection.cursor()

    cursor.execute(
        """
        INSERT OR REPLACE INTO last_requests
        (
            user_id,
            product_id,
            game_name,
            url,
            current_price,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (
            user_id,
            product_id,
            game_name,
            url,
            int(current_price)
        )
    )

    connection.commit()
    connection.close()


# =========================================================
# سجل آخر 10 عمليات بحث لكل مستخدم
# =========================================================

def save_recent_search(user_id, product_id, game_name, url, current_price):
    connection = sqlite3.connect(DB_FILE)
    connection.execute(
        "INSERT INTO recent_searches (user_id, product_id, game_name, url, current_price) VALUES (?, ?, ?, ?, ?)",
        (user_id, str(product_id), game_name, url, int(current_price))
    )
    # نحتفظ بآخر 10 عمليات فقط لكل مستخدم
    connection.execute(
        "DELETE FROM recent_searches WHERE user_id = ? AND id NOT IN (SELECT id FROM recent_searches WHERE user_id = ? ORDER BY searched_at DESC, id DESC LIMIT 10)",
        (user_id, user_id)
    )
    connection.commit()
    connection.close()


def get_recent_searches(user_id, limit=10):
    connection = sqlite3.connect(DB_FILE)
    rows = connection.execute(
        "SELECT product_id, game_name, url, current_price FROM recent_searches WHERE user_id = ? GROUP BY product_id ORDER BY MAX(searched_at) DESC, MAX(id) DESC LIMIT ?",
        (user_id, limit)
    ).fetchall()
    connection.close()
    return rows


# =========================================================
# آخر بحث
# =========================================================

def get_last_request(
    user_id,
    product_id
):

    connection = sqlite3.connect(
        DB_FILE
    )

    result = connection.execute(
        """
        SELECT
            game_name,
            url,
            current_price
        FROM last_requests
        WHERE user_id = ?
        AND product_id = ?
        LIMIT 1
        """,
        (
            user_id,
            product_id
        )
    ).fetchone()

    connection.close()

    return result


# =========================================================
# التنبيه موجود؟
# =========================================================

def alert_exists(
    user_id,
    product_id
):

    connection = sqlite3.connect(
        DB_FILE
    )

    result = connection.execute(
        """
        SELECT id
        FROM alerts
        WHERE user_id = ?
        AND product_id = ?
        AND active = 1
        LIMIT 1
        """,
        (
            user_id,
            product_id
        )
    ).fetchone()

    connection.close()

    return result is not None


# =========================================================
# إضافة تنبيه
# =========================================================

def add_alert(
    user_id,
    chat_id,
    product_id,
    game_name,
    url,
    old_price
):

    connection = sqlite3.connect(
        DB_FILE
    )

    existing = connection.execute(
        """
        SELECT id
        FROM alerts
        WHERE user_id = ?
        AND product_id = ?
        AND active = 1
        LIMIT 1
        """,
        (
            user_id,
            product_id
        )
    ).fetchone()

    if existing:

        connection.close()

        return False

    connection.execute(
        """
        INSERT INTO alerts
        (
            user_id,
            chat_id,
            product_id,
            game_name,
            url,
            old_price,
            active
        )
        VALUES (?, ?, ?, ?, ?, ?, 1)
        """,
        (
            user_id,
            chat_id,
            product_id,
            game_name,
            url,
            int(old_price)
        )
    )

    connection.commit()
    connection.close()

    return True


# =========================================================
# إلغاء التنبيه
# =========================================================

def cancel_alert(
    user_id,
    product_id
):

    connection = sqlite3.connect(
        DB_FILE
    )

    cursor = connection.cursor()

    cursor.execute(
        """
        UPDATE alerts
        SET active = 0
        WHERE user_id = ?
        AND product_id = ?
        AND active = 1
        """,
        (
            user_id,
            product_id
        )
    )

    changed = cursor.rowcount

    connection.commit()
    connection.close()

    return changed > 0


# =========================================================
# التنبيهات الفعالة
# =========================================================

def get_active_alerts():

    connection = sqlite3.connect(
        DB_FILE
    )

    rows = connection.execute(
        """
        SELECT
            id,
            user_id,
            chat_id,
            product_id,
            game_name,
            url,
            old_price
        FROM alerts
        WHERE active = 1
        """
    ).fetchall()

    connection.close()

    return rows


# =========================================================
# إيقاف التنبيه
# =========================================================

def deactivate_alert(
    alert_id
):

    connection = sqlite3.connect(
        DB_FILE
    )

    connection.execute(
        """
        UPDATE alerts
        SET active = 0
        WHERE id = ?
        """,
        (
            alert_id,
        )
    )

    connection.commit()
    connection.close()


# =========================================================
# التاريخ
# =========================================================

def parse_end_date(end_date):

    if not end_date:
        return None

    try:

        value = str(
            end_date
        ).strip()

        if value.endswith("Z"):

            value = (
                value[:-1]
                + "+00:00"
            )

        return datetime.fromisoformat(
            value
        )

    except Exception:

        return None


# =========================================================
# الوقت المتبقي
# =========================================================

def get_remaining_text(end_date):

    dt = parse_end_date(
        end_date
    )

    if not dt:
        return None

    if dt.tzinfo is None:

        dt = dt.replace(
            tzinfo=timezone.utc
        )

    else:

        dt = dt.astimezone(
            timezone.utc
        )

    remaining = (
        dt
        - datetime.now(timezone.utc)
    )

    if remaining.total_seconds() <= 0:
        return None

    seconds = int(
        remaining.total_seconds()
    )

    days = seconds // 86400

    hours = (
        seconds % 86400
    ) // 3600

    minutes = (
        seconds % 3600
    ) // 60

    if days > 1:

        text = (
            f"متبقي: {days} يوم"
        )

        if hours:
            text += (
                f" و{hours} ساعة"
            )

    elif days == 1:

        text = "متبقي: يوم واحد"

        if hours:
            text += (
                f" و{hours} ساعة"
            )

    elif hours:

        text = (
            f"متبقي: {hours} ساعة"
        )

        if minutes:
            text += (
                f" و{minutes} دقيقة"
            )

    else:

        text = (
            f"متبقي: {max(minutes, 1)} دقيقة"
        )

    return (
        text,
        dt.strftime("%Y-%m-%d"),
        dt.strftime("%H:%M")
    )


# =========================================================
# تمييز DLC / الإضافات
# =========================================================

def is_dlc_title(game_name):

    title = str(game_name or "").lower()

    markers = (
        "dlc",
        "add-on",
        "addon",
        "add on",
        "expansion",
        "season pass",
        "content pack",
        "expansion pass"
    )

    return any(marker in title for marker in markers)


# =========================================================
# أزرار اللعبة
# =========================================================

def get_game_keyboard(
    product_id,
    active,
    show_back=False,
    has_discount=False,
    is_favorite=False,
    game_name=None
):

    buttons = [
        [
            InlineKeyboardButton(
                "🛒 اطلب الآن",
                callback_data=f"order:{product_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "🔄 تحديث السعر",
                callback_data=f"refresh:{product_id}"
            ),
            InlineKeyboardButton(
                "🕘 آخر عمليات البحث",
                callback_data="recentlist"
            )
        ],
        [
            InlineKeyboardButton(
                "📋 نسخ تفاصيل اللعبة",
                callback_data=f"copy:{product_id}"
            ),
            InlineKeyboardButton(
                "💛 إزالة من المفضلة" if is_favorite else "⭐ أضف للمفضلة",
                callback_data=f"favremove:{product_id}" if is_favorite else f"favadd:{product_id}"
            )
        ],
        [
            InlineKeyboardButton(
                "⭐ ألعابي المفضلة",
                callback_data="favlist"
            )
        ]
    ]

    # Xbox price cards use this keyboard; PlayStation has its own formatter.
    title = " ".join((normalize_edition_name(game_name) or "").split())[:150]
    draft = f"السلام عليكم، أكو سعر أرخص للعبة {title} على Xbox؟" if title else "السلام عليكم، أكو سعر أرخص للعبة على Xbox؟"
    buttons.insert(1, [
        InlineKeyboardButton(
            "💬 اسأل إذا أكو سعر أرخص",
            url=f"{ORDER_URL}?text={quote(draft, safe='')}"
        )
    ])
    if title and CopyTextButton is not None:
        buttons.insert(2, [
            InlineKeyboardButton("📋 نسخ سؤال السعر", copy_text=CopyTextButton(draft))
        ])

    # زر التنبيه يظهر فقط للألعاب العادية غير المخفضة.
    # DLC / Add-On / Expansion لا يظهر لها زر التنبيه.
    if not has_discount and not is_dlc_title(game_name):

        if active:

            buttons.append(
                [
                    InlineKeyboardButton(
                        "🔕 إلغاء التنبيه",
                        callback_data=f"cancel:{product_id}"
                    )
                ]
            )

        else:

            buttons.append(
                [
                    InlineKeyboardButton(
                        "🔔 نبهني إذا نزل السعر",
                        callback_data=f"alert:{product_id}"
                    )
                ]
            )

    if show_back:

        buttons.append(
            [
                InlineKeyboardButton(
                    "🔙 رجوع للإصدارات",
                    callback_data="backsearch"
                )
            ]
        )

    return InlineKeyboardMarkup(buttons)


# =========================================================
# إنشاء نتيجة اللعبة
# =========================================================

def create_game_result(
    update,
    product_id,
    game_name,
    turkey_price,
    original_price,
    end_date,
    reference,
    show_back=False
):

    store_price = calculate_price(
        turkey_price
    )

    # create_game_result() يُستخدم من الرسائل العادية ومن ضغط الأزرار.
    # في الرسالة العادية يكون لدينا Update.effective_user،
    # أما CallbackQuery فالمستخدم موجود في from_user.
    user = getattr(update, "effective_user", None)

    if user is None:
        user = getattr(update, "from_user", None)

    if user is None:
        raise Exception("ماكدرت أحدد المستخدم")

    save_last_request(
        user.id,
        product_id,
        game_name,
        reference,
        store_price
    )
    save_recent_search(
        user.id, product_id, game_name, reference, store_price
    )

    discount_percent = None

    if (
        original_price is not None
        and original_price > turkey_price
    ):

        discount_percent = round(
            (
                (
                    original_price
                    - turkey_price
                )
                / original_price
            ) * 100
        )

    expiry_text = ""

    if discount_percent is not None:

        dt = parse_end_date(end_date)

        if dt:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)

            seconds_left = int(
                (dt - datetime.now(timezone.utc)).total_seconds()
            )

            if seconds_left > 0:
                days_left = seconds_left // 86400

                if days_left > 0:
                    expiry_text = (
                        f"📅 <b>متبقي: {days_left} يوم</b>\n"
                    )
                else:
                    expiry_text = (
                        "📅 <b>متبقي: أقل من يوم</b>\n"
                    )

    price_text = format_store_price(
        store_price
    )

    display_game_name = normalize_edition_name(
        game_name
    )

    if discount_percent is not None:

        message = (
            f"🎮 <b>{display_game_name}</b>\n\n"
            "🔥 <b>اللعبة عليها تخفيض!</b>\n\n"
            f"📉 نسبة الخصم: "
            f"<b>{discount_percent}%</b>\n"
            f"{expiry_text}\n"
            f"💰 سعر اللعبة: "
            f"<b>{price_text}</b> 🇮🇶"
        )

    else:

        message = (
            f"🎮 <b>{display_game_name}</b>\n\n"
            f"💰 سعر اللعبة: "
            f"<b>{price_text}</b> 🇮🇶"
        )

    keyboard = get_game_keyboard(
        product_id,
        alert_exists(
            user.id,
            product_id
        ),
        show_back,
        discount_percent is not None,
        favorite_exists(
            user.id,
            product_id
        ),
        game_name=game_name
    )

    return message, keyboard


# =========================================================
# START
# =========================================================

# SA STORE giveaway
CONTEST_CHANNEL = '@sastore44'
CONTEST_URL = 'https://t.me/sastore44'

def contest_init():
    with sqlite3.connect(DB_FILE) as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS contests(id INTEGER PRIMARY KEY, prize TEXT, required INTEGER, ends REAL, winner INTEGER, status TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS contest_entries(cid INTEGER, uid INTEGER, ref INTEGER, joined REAL, PRIMARY KEY(cid,uid));''')

def contest_current():
    with sqlite3.connect(DB_FILE) as c:
        return c.execute('SELECT id,prize,required,ends,winner,status FROM contests ORDER BY id DESC LIMIT 1').fetchone()

async def contest_member(bot, uid):
    m = await bot.get_chat_member(CONTEST_CHANNEL, uid)
    return m.status in ('member','administrator','creator') or (m.status == 'restricted' and m.is_member)

async def contest_join(update, context):
    uid=update.effective_user.id
    if update.effective_chat.type != 'private': return
    row=contest_current()
    if not row or row[5]!='open' or row[3]<=datetime.now().timestamp(): return
    ref=None
    if context.args and re.fullmatch(r'g_\d+_\d+',context.args[0]):
        _,cid,r=context.args[0].split('_')
        if int(cid)==row[0] and int(r)!=uid: ref=int(r)
    with sqlite3.connect(DB_FILE) as c:
        if ref and not c.execute('SELECT 1 FROM contest_entries WHERE cid=? AND uid=?',(row[0],ref)).fetchone(): ref=None
        c.execute('INSERT OR IGNORE INTO contest_entries VALUES(?,?,?,?)',(row[0],uid,ref,datetime.now().timestamp()))

async def contest_create(update,context):
    if str(update.effective_user.id)!=str(ADMIN_CHAT_ID) or update.effective_chat.type!='private': return
    try:
        days,required=map(int,context.args[:2]); prize=' '.join(context.args[2:]).strip()
        if not (1<=days<=365 and 1<=required<=100 and 1<=len(prize)<=200): raise ValueError()
    except (ValueError,TypeError):
        await update.message.reply_text('الاستخدام: /giveaway_create 5 3 بطاقة ستور 25$'); return
    try:
        me=await context.bot.get_me(); member=await context.bot.get_chat_member(CONTEST_CHANNEL,me.id)
        if member.status not in ('administrator','creator'): raise ValueError()
    except Exception:
        await update.message.reply_text('اجعل البوت مشرفاً في القناة أولاً.'); return
    with sqlite3.connect(DB_FILE) as c:
        c.execute('BEGIN IMMEDIATE')
        if c.execute("SELECT 1 FROM contests WHERE status='open'").fetchone():
            await update.message.reply_text('توجد مسابقة لم تُغلق بعد.'); return
        c.execute('INSERT INTO contests(prize,required,ends) VALUES(?,?,?)',(prize,required,datetime.now().timestamp()+days*86400))
    await update.message.reply_text('تم إنشاء المسابقة. انشر رابط البوت في القناة.')

# Direct channel referral contests. Creating this schema never opens a contest.
CHANNEL_INVITE_PRIZES = {"xbox": "Game Pass Ultimate لمدة شهر", "ps": "PlayStation Plus Deluxe لمدة شهر"}


def channel_invite_init(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS channel_invite_campaigns (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL,
        required INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
        xbox_winner INTEGER, ps_winner INTEGER
    );
    CREATE TABLE IF NOT EXISTS channel_invite_links (
        cid INTEGER NOT NULL, uid INTEGER NOT NULL, platform TEXT NOT NULL, link TEXT NOT NULL UNIQUE,
        PRIMARY KEY(cid, uid)
    );
    CREATE TABLE IF NOT EXISTS channel_invite_entries (
        cid INTEGER NOT NULL, invitee INTEGER NOT NULL, inviter INTEGER,
        active INTEGER NOT NULL, PRIMARY KEY(cid, invitee)
    );
    CREATE INDEX IF NOT EXISTS channel_invite_by_owner ON channel_invite_entries(cid, inviter, active);
    CREATE TABLE IF NOT EXISTS channel_invite_notices (
        cid INTEGER NOT NULL, uid INTEGER NOT NULL, PRIMARY KEY(cid, uid)
    );
    """)


def channel_invite_campaign(c):
    return c.execute("SELECT id,chat_id,ends,required,status,xbox_winner,ps_winner,starts "
                     "FROM channel_invite_campaigns ORDER BY id DESC LIMIT 1").fetchone()


def channel_invite_keep_pending():
    # Keep queued membership events when restarting during an active contest.
    from pathlib import Path
    try:
        with sqlite3.connect(Path(DB_FILE).as_uri() + "?mode=ro", uri=True) as c:
            campaign = channel_invite_campaign(c)
            return bool(campaign and campaign[4] == "open"
                        and campaign[2] > datetime.now(timezone.utc).timestamp())
    except (sqlite3.Error, ValueError):
        return False


def channel_invite_stats(c, cid, required):
    row = c.execute("""
        SELECT COUNT(*), COALESCE(SUM(n),0),
               COUNT(CASE WHEN n>=? THEN 1 END),
               COUNT(CASE WHEN n>=? AND platform='xbox' THEN 1 END),
               COUNT(CASE WHEN n>=? AND platform='ps' THEN 1 END)
        FROM (
            SELECT l.uid,l.platform,COUNT(e.invitee) AS n
            FROM channel_invite_links l
            LEFT JOIN channel_invite_entries e
              ON e.cid=l.cid AND e.inviter=l.uid AND e.active=1
            WHERE l.cid=? GROUP BY l.uid,l.platform
        )
    """, (required, required, required, cid)).fetchone()
    return row


def channel_invite_owner(user_id):
    return bool(ADMIN_CHAT_ID and str(user_id) == str(ADMIN_CHAT_ID))


def channel_invite_member(member):
    return member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and bool(getattr(member, "is_member", False)))


async def channel_invite_create(update, context):
    if update.effective_chat.type != "private" or not channel_invite_owner(update.effective_user.id):
        return
    msg = update.effective_message
    if len(context.args) != 2 or any(not re.fullmatch(r"[0-9]{1,2}", a) for a in context.args):
        await msg.reply_text("للتشغيل فقط: /channel_invite_create 5 3\nالأول عدد الأيام والثاني أقل عدد دعوات للتأهل.")
        return
    days, required = map(int, context.args)
    if not (1 <= days <= 30 and 1 <= required <= 50):
        await msg.reply_text("حدد من 1 إلى 30 يوم، ومن 1 إلى 50 دعوة.")
        return
    try:
        chat = await context.bot.get_chat(CONTEST_CHANNEL)
        me = await context.bot.get_me()
        admin = await context.bot.get_chat_member(chat.id, me.id)
        if chat.type != "channel" or not (admin.status == "creator" or
                 (admin.status == "administrator" and getattr(admin, "can_invite_users", False))):
            raise ValueError()
    except (TelegramError, ValueError):
        await msg.reply_text("تأكد إن البوت مشرف بقناة المتجر وعنده صلاحية دعوة المستخدمين.")
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        existing = channel_invite_campaign(c)
        if existing and existing[4] == "open":
            created = False
        else:
            start = int(datetime.now(timezone.utc).timestamp())
            c.execute("INSERT INTO channel_invite_campaigns(chat_id,starts,ends,required) VALUES(?,?,?,?)",
                      (chat.id, start, start + days * 86400, required))
            created = True
    await msg.reply_text("تم فتح المسابقة بالبوت. ما انرسل أي إعلان." if created else
                         "اكو مسابقة دعوات مفتوحة. أغلقها قبل ما تفتح غيرها.")


async def channel_invite_event(update, context):
    event = update.chat_member
    if not event or event.chat.type != "channel":
        return
    stamp = int(event.date.timestamp())
    uid = event.new_chat_member.user.id
    if event.new_chat_member.user.is_bot:
        return
    notify_owner = None
    before, after = map(channel_invite_member, (event.old_chat_member, event.new_chat_member))
    if before == after:
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        row = channel_invite_campaign(c)
        if not row or row[4] != "open" or row[1] != event.chat.id or not row[7] <= stamp < row[2]:
            return
        if not after:
            c.execute("UPDATE channel_invite_entries SET active=0 WHERE cid=? AND invitee=?", (row[0], uid))
            return
        invite = event.invite_link
        owner = None
        if invite:
            known = c.execute("SELECT uid FROM channel_invite_links WHERE cid=? AND link=?",
                              (row[0], invite.invite_link)).fetchone()
            if known and known[0] != uid:
                owner = known[0]
        inserted = c.execute("INSERT OR IGNORE INTO channel_invite_entries VALUES(?,?,?,1)", (row[0], uid, owner)).rowcount
        if inserted and owner and datetime.now(timezone.utc).timestamp() < row[2]:
            qualifies = c.execute(
                "SELECT 1 FROM channel_invite_links WHERE cid=? AND uid=? AND platform='' AND "
                "(SELECT COUNT(*) FROM channel_invite_entries WHERE cid=? AND inviter=? AND active=1)>=?",
                (row[0], owner, row[0], owner, row[3]),
            ).fetchone()
            if qualifies and c.execute("INSERT OR IGNORE INTO channel_invite_notices VALUES(?,?)",
                                       (row[0], owner)).rowcount:
                notify_owner = owner
    if notify_owner:
        try:
            await context.bot.send_message(notify_owner, "🎉 كملت الدعوات المطلوبة! تريد Ultimate لو Deluxe؟",
                                           reply_markup=InlineKeyboardMarkup(channel_invite_prize_rows(row[0])))
        except TelegramError:
            pass


def channel_invite_prize_rows(cid):
    return [
        [InlineKeyboardButton("🟢 شهر Game Pass Ultimate", callback_data=f"cinv:xbox:{cid}")],
        [InlineKeyboardButton("🔵 شهر PlayStation Plus Deluxe", callback_data=f"cinv:ps:{cid}")],
    ]


async def channel_invite_callback(query, context, data):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص.", show_alert=True)
        return
    parts = data.split(":")
    action = parts[1]
    uid = query.from_user.id
    is_owner = channel_invite_owner(uid)
    if action in ("admin", "draw") and not is_owner:
        await query.answer("غير مصرح.", show_alert=True)
        return
    if action not in ("home", "xbox", "ps", "link", "admin", "draw"):
        await query.answer("خيار غير صالح.", show_alert=True)
        return
    b = InlineKeyboardButton
    home = [b("⬅️ المسابقات", callback_data="give:show")]
    back = [b("⬅️ مسابقة الدعوات", callback_data="cinv:home")]
    with sqlite3.connect(DB_FILE) as c:
        campaign = channel_invite_campaign(c)
        entry = (c.execute("SELECT platform,link FROM channel_invite_links WHERE cid=? AND uid=?",
                           (campaign[0], uid)).fetchone() if campaign else None)
    if not campaign:
        text = "ماكو مسابقة دعوات مباشرة مفتوحة هسه."
        if is_owner:
            text += "\nللتشغيل لما تكون جاهز: /channel_invite_create 5 3"
        await show_rental_order_menu(query, text, [home])
        return
    cid, chat_id, ends, required, status, xbox, ps, _ = campaign
    now = int(datetime.now(timezone.utc).timestamp())
    if action == "admin":
        with sqlite3.connect(DB_FILE) as c:
            participants, joins, qualified, ultimate, deluxe = channel_invite_stats(c, cid, required)
        text = ("📊 إحصائيات مسابقة دعوات القناة\n"
                f"المشاركون اللي طلعوا رابط: {participants}\n"
                f"الانضمامات المحتسبة: {joins}\n"
                f"اللي كملوا {required} دعوات: {qualified}\n"
                f"اختاروا Ultimate: {ultimate}\n"
                f"اختاروا Deluxe: {deluxe}\n"
                f"متأهلين بعدهم ما اختاروا: {qualified - ultimate - deluxe}\n\n"
                "الأعداد حسب سجل البوت. عند السحب ينراجع الاشتراك بالقناة من جديد.")
        rows = [[b("🔄 تحديث الإحصائيات", callback_data="cinv:admin")], back, home]
        try:
            await show_rental_order_menu(query, text, rows)
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
        return
    if action == "draw":
        if parts != ["cinv", "draw", str(cid)] or status != "open" or now < ends:
            await show_rental_order_menu(query, "السحب متاح بعد انتهاء المدة، مرة وحدة.", [back, home])
            return
        with sqlite3.connect(DB_FILE) as c:
            candidates = c.execute(
                "SELECT l.uid,l.platform,e.invitee FROM channel_invite_links l JOIN channel_invite_entries e "
                "ON l.cid=e.cid AND l.uid=e.inviter WHERE l.cid=? AND l.platform IN ('xbox','ps') AND e.active=1 ORDER BY l.uid,e.invitee", (cid,)
            ).fetchall()
        await query.answer("جاري التحقق من العضوية.")
        counts, checked = {}, {}
        try:
            for inviter, platform, invitee in candidates:
                for user in (inviter, invitee):
                    if user not in checked:
                        checked[user] = channel_invite_member(await context.bot.get_chat_member(chat_id, user))
                if checked[inviter] and checked[invitee]:
                    counts[(platform, inviter)] = counts.get((platform, inviter), 0) + 1
        except TelegramError:
            await query.message.reply_text("تعذر التحقق من العضوية، ما تم اعتماد نتيجة. جرب مرة ثانية.")
            return
        from secrets import choice
        winners = {}
        for platform in CHANNEL_INVITE_PRIZES:
            eligible = sorted(u for (p, u), n in counts.items() if p == platform and n >= required)
            winners[platform] = choice(eligible) if eligible else None
        with sqlite3.connect(DB_FILE) as c:
            changed = c.execute("UPDATE channel_invite_campaigns SET status='closed',xbox_winner=?,ps_winner=? "
                                "WHERE id=? AND status='open'", (winners["xbox"], winners["ps"], cid)).rowcount
        if changed:
            await query.message.reply_text(
                f"النتيجة للإدارة فقط؛ ما انرسل إعلان.\nUltimate: {winners['xbox'] or 'لا يوجد مؤهل'}"
                f"\nDeluxe: {winners['ps'] or 'لا يوجد مؤهل'}"
            )
        return
    if status != "open" or now >= ends:
        text = "انتهت مدة المشاركة بمسابقة الدعوات."
        rows = [home]
        if is_owner and status == "open":
            rows.insert(0, [b("اعتماد الفائزين بدون نشر", callback_data=f"cinv:draw:{cid}")])
        elif is_owner:
            text += f"\nUltimate: {xbox or 'لا يوجد مؤهل'}\nDeluxe: {ps or 'لا يوجد مؤهل'}"
        await show_rental_order_menu(query, text, rows)
        return
    if action in CHANNEL_INVITE_PRIZES:
        if parts != ["cinv", action, str(cid)] or not entry or entry[0]:
            await query.answer("الخيار مو متاح لهالمسابقة أو الجائزة مختارة من قبل.", show_alert=True)
            return
        with sqlite3.connect(DB_FILE) as c:
            c.execute("BEGIN IMMEDIATE")
            current = channel_invite_campaign(c)
            approved = bool(current and current[0] == cid and current[4] == "open"
                            and current[2] > datetime.now(timezone.utc).timestamp()
                            and c.execute(
                                "UPDATE channel_invite_links SET platform=? WHERE cid=? AND uid=? AND platform='' "
                                "AND (SELECT COUNT(*) FROM channel_invite_entries WHERE cid=? AND inviter=? AND active=1)>=?",
                                (action, cid, uid, cid, uid, required),
                            ).rowcount)
        await query.answer()
        result = f"ثبتنا اختيارك: {CHANNEL_INVITE_PRIZES[action]}. تدخل السحب إذا بقيت دعواتك مؤهلة." if approved else "بعدك ما مستوفي العدد، أو الخيار مو متاح."
        await query.message.reply_text(result, reply_markup=InlineKeyboardMarkup([back]))
        return
    if action == "link" and not entry:
        await query.answer()
        try:
            member = await context.bot.get_chat_member(chat_id, uid)
            if not channel_invite_member(member):
                await query.message.reply_text("انضم لقناة المتجر أولا وبعدين اختار جائزتك.",
                    reply_markup=InlineKeyboardMarkup([[b("افتح القناة", url=CONTEST_URL)], back]))
                return
            invite = await context.bot.create_chat_invite_link(chat_id, expire_date=ends, name=f"SA {cid} {uid}")
        except TelegramError:
            await query.message.reply_text("تعذر إنشاء رابط الدعوة هسه. تأكد من الاشتراك وحاول مرة ثانية.")
            return
        kept = False
        with sqlite3.connect(DB_FILE) as c:
            c.execute("BEGIN IMMEDIATE")
            current = channel_invite_campaign(c)
            if current and current[0] == cid and current[4] == "open" and current[2] > datetime.now(timezone.utc).timestamp():
                kept = bool(c.execute("INSERT OR IGNORE INTO channel_invite_links VALUES(?,?,?,?)",
                                      (cid, uid, "", invite.invite_link)).rowcount)
        if not kept:
            try:
                await context.bot.revoke_chat_invite_link(chat_id, invite.invite_link)
            except TelegramError:
                pass
        await query.message.reply_text("رابطك جاهز. افتحه من زر مسابقة الدعوات." if kept else
                                       "ما انحفظ رابط جديد. ارجع لقائمة المسابقة وتأكد.",
                                       reply_markup=InlineKeyboardMarkup([back]))
        return
    end_label = datetime.fromtimestamp(ends, timezone(timedelta(hours=3))).strftime("%Y/%m/%d %H:%M")
    title = f"🎁 مسابقة دعوات SA STORE\nالنهاية: {end_label} بتوقيت العراق."
    if not entry:
        await show_rental_order_menu(query, title + "\nالمشاركة مجانية.\n"
             f"كمل {required} دعوة مؤهلة، وبعدين اختار Ultimate لو Deluxe. الدعوات الزايدة ما تزيد فرصتك.",
             [[b("🔗 طلع رابط دعوتك", callback_data="cinv:link")], home])
        return
    with sqlite3.connect(DB_FILE) as c:
        count = c.execute("SELECT COUNT(*) FROM channel_invite_entries WHERE cid=? AND inviter=? AND active=1",
                          (cid, uid)).fetchone()[0]
    platform, link = entry
    prizes = channel_invite_prize_rows(cid) if not platform and count >= required else []
    progress = ("\nاختار جائزة حتى تدخل السحب." if prizes else
                f"\nجائزتك: {CHANNEL_INVITE_PRIZES[platform]}" if platform else
                "\nاختيار الجائزة يفتح بعد اكتمال الدعوات.")
    try:
        await show_rental_order_menu(query, title + progress
         + f"\nدعواتك الحالية: {count} (أقل عدد للتأهل: {required})."
         f"\nشارك رابط القناة هذا ويا أصدقائك:\n{link}\n"
         "الانضمام من رابطك ينحسب مرة وحدة إذا العضو بقى بالقناة. كل متأهل إله فرصة وحدة بالسحب.",
             prizes + [[b("تحديث عدد الدعوات", callback_data="cinv:home")], home])
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


async def contest_callback(update,context):
    import secrets
    q=update.callback_query; uid=q.from_user.id; action=q.data.split(':')[1]
    admin=str(uid)==str(ADMIN_CHAT_ID)
    await q.answer()
    if q.message.chat.type!='private': return
    back=[InlineKeyboardButton('🔙 القائمة الرئيسية',callback_data='platform:choose')]
    if action in ('admin','draw','cancel') and not admin: return
    row=contest_current()
    if action=='admin':
        text='إدارة المسابقات\nإنشاء: /giveaway_create 5 3 بطاقة ستور 25$'
        buttons=[]
        if row:
            with sqlite3.connect(DB_FILE) as c: n=c.execute('SELECT COUNT(*) FROM contest_entries WHERE cid=?',(row[0],)).fetchone()[0]
            text+=f'\nالجائزة: {row[1]}\nالمسجلون: {n}\nالحالة: {row[5]}'
            if row[5]=='open': buttons=[[InlineKeyboardButton('سحب بعد انتهاء المدة',callback_data='give:draw')],[InlineKeyboardButton('إلغاء المسابقة',callback_data='give:cancel')]]
        buttons.append([InlineKeyboardButton('📊 إحصائيات مسابقة الدعوات',callback_data='cinv:admin')])
        await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup(buttons+[back])); return
    direct = [InlineKeyboardButton('🔗 مسابقة دعوات القناة',callback_data='cinv:home')]
    if not row:
        await q.edit_message_text('🎁 مسابقات SA STORE',reply_markup=InlineKeyboardMarkup([direct,back])); return
    cid,prize,required,ends,winner,status=row
    if action=='cancel':
        with sqlite3.connect(DB_FILE) as c: c.execute("UPDATE contests SET status='cancelled' WHERE id=? AND status='open'",(cid,))
        await q.edit_message_text('تم إلغاء المسابقة.',reply_markup=InlineKeyboardMarkup([back])); return
    if action=='draw':
        if status!='open' or datetime.now().timestamp()<ends:
            await q.edit_message_text('السحب متاح بعد انتهاء المدة فقط.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('الإدارة',callback_data='give:admin')],back])); return
        with sqlite3.connect(DB_FILE) as c: entries=c.execute('SELECT uid,ref FROM contest_entries WHERE cid=?',(cid,)).fetchall()
        try:
            members=set()
            for u,r in entries:
                if await contest_member(context.bot,u): members.add(u)
                await asyncio.sleep(.05)
        except Exception:
            await q.edit_message_text('تعذر التحقق من العضوية. أعد المحاولة.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('الإدارة',callback_data='give:admin')],back])); return
        counts=Counter(r for u,r in entries if u in members and r in members)
        eligible=sorted(u for u in members if counts[u]>=required)
        winner=secrets.choice(eligible) if eligible else None
        with sqlite3.connect(DB_FILE) as c:
            changed=c.execute("UPDATE contests SET winner=?,status='closed' WHERE id=? AND status='open'",(winner,cid)).rowcount
        if not changed: return
        text=f'انتهت المسابقة 🎁\nالجائزة: {prize}\nالمؤهلون: {len(eligible)}\n'+(f'معرف الفائز: {winner}' if winner else 'لا يوجد مؤهلون')
        await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup([back]))
        try: await context.bot.send_message(CONTEST_CHANNEL,text)
        except Exception: await q.message.reply_text('تعذر النشر بالقناة؛ انشر النتيجة يدوياً.')
        if winner:
            try: await context.bot.send_message(winner,f'مبروك! ربحت {prize}. تواصل مع {ORDER_URL}')
            except Exception: await q.message.reply_text('تعذر إشعار الفائز.')
        return
    if status!='open' or datetime.now().timestamp()>=ends:
        await q.edit_message_text('انتهت المسابقة أو أُغلقت.'+(f'\nمعرف الفائز: {winner}' if winner else ''),reply_markup=InlineKeyboardMarkup([direct,back])); return
    with sqlite3.connect(DB_FILE) as c:
        c.execute('INSERT OR IGNORE INTO contest_entries VALUES(?,?,NULL,?)',(cid,uid,datetime.now().timestamp()))
        refs=c.execute('SELECT uid FROM contest_entries WHERE cid=? AND ref=?',(cid,uid)).fetchall()
    try:
        member=await contest_member(context.bot,uid); count=0
        for (u,) in refs:
            if await contest_member(context.bot,u): count+=1
    except Exception:
        await q.edit_message_text('تعذر التحقق من الاشتراك حالياً.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('إعادة المحاولة',callback_data='give:show')],back])); return
    me=await context.bot.get_me(); link=f'https://t.me/{me.username}?start=g_{cid}_{uid}'
    end=datetime.fromtimestamp(ends,timezone(timedelta(hours=3))).strftime('%Y/%m/%d %H:%M')
    text=f'🎁 مسابقة SA STORE\nالجائزة: {prize}\nالدعوات: {count}/{required}\nالاشتراك: '+('✅' if member else '❌')+f'\nالنهاية: {end} بتوقيت العراق\n'+('✅ مؤهل للسحب حالياً' if member and count>=required else 'أكمل الشروط للدخول في السحب')+f'\nشارك رابطك مع أصدقاء جدد في المسابقة:\n{link}\nالمشاركة مجانية. يجب استمرار الاشتراك حتى السحب.'
    await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('اشترك بالقناة',url=CONTEST_URL)],[InlineKeyboardButton('تحديث الدعوات والتحقق',callback_data='give:show')],direct,back]))


def init_steam_catalog(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS steam_catalog (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL COLLATE NOCASE UNIQUE CHECK(length(title) BETWEEN 1 AND 72),
        price INTEGER NOT NULL CHECK(price BETWEEN 1000 AND 10000000 AND price % 1000 = 0),
        visible INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0,1))
    )""")
    cursor.executemany("INSERT OR IGNORE INTO steam_catalog(id,title,price) VALUES(?,?,?)", (
        (1, "Battlefield 6", 16000), (2, "EA Sports FC 27", 27000),
        (3, "Squad", 19000), (4, "Rust", 15000),
        (5, "Battlefield 1 Revolution", 6000), (6, "Battlefield 4 Premium Edition", 6000),
    ))


def steam_nav_button():
    return InlineKeyboardButton("💻 حسابات ستيم أونلاين", callback_data="steam:list:0")


def steam_is_admin(user_id):
    return bool(ADMIN_CHAT_ID and str(user_id) == str(ADMIN_CHAT_ID))


def steam_catalog_screen(page, management, owner):
    scope = "" if management else " WHERE visible=1"
    route = "manage" if management else "list"
    b = InlineKeyboardButton
    with sqlite3.connect(DB_FILE) as c:
        count = c.execute("SELECT COUNT(*) FROM steam_catalog" + scope).fetchone()[0]
        last = max(0, (count - 1) // 8)
        page = min(last, page)
        games = c.execute("SELECT id, title, price, visible FROM steam_catalog" + scope +
                          " ORDER BY id LIMIT 8 OFFSET ?", (8 * page,)).fetchall()
    buttons = []
    if management:
        buttons.append([b("➕ إضافة لعبة", callback_data="steam:add")])
    for game, title, price, visible in games:
        mark = ("🟢 " if visible else "⚪ ") if management else ""
        detail = "adminitem" if management else "view"
        buttons.append([b(f"{mark}{title} | {price:,} د.ع", callback_data=f"steam:{detail}:{game}:{page}")])
    nav = []
    if page:
        nav.append(b("⬅️ السابق", callback_data=f"steam:{route}:{page - 1}"))
    if page < last:
        nav.append(b("التالي ➡️", callback_data=f"steam:{route}:{page + 1}"))
    if nav:
        buttons.append(nav)
    if owner and not management:
        buttons.append([b("⚙️ إدارة ألعاب ستيم", callback_data="steam:manage:0")])
    buttons.append([b("⬅️ رجوع", callback_data="steam:list:0" if management else "platform:choose")])
    heading = "⚙️ إدارة ألعاب ستيم" if management else "💻 حسابات ستيم أونلاين"
    hint = "اختار اللعبة حتى تعدلها." if management else "اختار اللعبة للاستفسار عن التوفر."
    return f"{heading}\n{hint}\nصفحة {page+1} من {last+1}" if games else f"{heading}\nماكو ألعاب بالقائمة هسه.", buttons


async def steam_catalog_callback(query, context, data):
    context.user_data.pop("steam_catalog_input", None)
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص.", show_alert=True)
        return
    parts = data.split(":")
    action = parts[1]
    owner = steam_is_admin(query.from_user.id)
    if action in ("manage", "adminitem", "add", "edit", "hide", "show") and not owner:
        await query.answer("غير مصرح", show_alert=True)
        return
    b = InlineKeyboardButton
    if action in ("list", "manage") and len(parts) == 3 and re.fullmatch(r"[0-9]{1,6}", parts[2]):
        text, rows = steam_catalog_screen(int(parts[2]), action == "manage", owner)
        await show_rental_order_menu(query, text, rows)
        return
    game_id = None
    if action == "add" and len(parts) == 2:
        page = 0
    elif (action in ("view", "adminitem", "edit", "hide", "show") and len(parts) == 4 and
          re.fullmatch(r"[1-9][0-9]{0,17}", parts[2]) and re.fullmatch(r"[0-9]{1,6}", parts[3])):
        game_id, page = int(parts[2]), int(parts[3])
        with sqlite3.connect(DB_FILE) as c:
            game = c.execute("SELECT title,price,visible FROM steam_catalog WHERE id=?", (game_id,)).fetchone()
        if not game or (action == "view" and not game[2]):
            await query.answer("اللعبة مو متاحة بالقائمة.", show_alert=True)
            return
    else:
        await query.answer("خيار غير صالح.", show_alert=True)
        return
    if action in ("add", "edit"):
        hint = "رد على هالرسالة بهذا الشكل:\nاسم اللعبة | السعر بالدينار\nمثال: Portal 2 | 6000\nللإلغاء اكتب /start."
        if action == "edit":
            hint = f"الحالي: {game[0]} | {game[1]:,}\n\n" + hint
        await query.answer()
        prompt = await query.message.reply_text(hint, reply_markup=ForceReply())
        context.user_data["steam_catalog_input"] = (prompt.message_id, game_id, page)
        return
    if action in ("hide", "show"):
        visible = int(action == "show")
        with sqlite3.connect(DB_FILE) as c:
            c.execute("UPDATE steam_catalog SET visible=? WHERE id=?", (visible, game_id))
        text, rows = steam_catalog_screen(page, True, True)
        await show_rental_order_menu(query, text, rows)
        return
    title, price, visible = game
    text = f"💻 {title}\nالسعر: {price:,} دينار عراقي"
    if action == "adminitem":
        text += "\nظاهرة للزبائن" if visible else "\nمخفية عن الزبائن"
        rows = [[b("✏️ تعديل الاسم والسعر", callback_data=f"steam:edit:{game_id}:{page}")],
                [b("إخفاء" if visible else "إظهار", callback_data=f"steam:{'hide' if visible else 'show'}:{game_id}:{page}")],
                [b("⬅️ رجوع", callback_data=f"steam:manage:{page}")]]
    else:
        from urllib.parse import quote
        greeting = quote(f"السلام عليكم، أستفسر عن توفر {title} على Steam.")
        rows = [[b("💬 استفسر عن التوفر", url=f"{ORDER_URL}?text={greeting}")],
                [b("⬅️ رجوع", callback_data=f"steam:list:{page}")]]
    await show_rental_order_menu(query, text, rows)


async def steam_catalog_input(update, context):
    pending = context.user_data.get("steam_catalog_input")
    if not pending or update.effective_chat.type != "private" or not steam_is_admin(update.effective_user.id):
        return
    message = update.effective_message
    prompt, game_id, page = pending
    if not is_reply_to_rental_prompt(message, prompt):
        return
    name, sep, price_text = (message.text or "").rpartition("|")
    name = name.strip()
    amount = price_text.strip().replace(",", "").replace("٬", "")
    if (not sep or not 1 <= len(name) <= 72 or not name.isprintable() or "|" in name or
        not re.fullmatch(r"[0-9٠-٩۰-۹]{1,8}", amount) or
        not 1000 <= int(amount) <= 10000000 or int(amount) % 1000):
        await message.reply_text("رد على الرسالة الأصلية بصيغة اسم اللعبة | 6000. السعر يكون بالألف، بدون كسور.")
        raise ApplicationHandlerStop
    try:
        with sqlite3.connect(DB_FILE) as c:
            if game_id is None:
                game_id = c.execute("INSERT INTO steam_catalog(title,price) VALUES(?,?)", (name, int(amount))).lastrowid
            else:
                c.execute("UPDATE steam_catalog SET title=?,price=? WHERE id=?", (name, int(amount), game_id))
            saved = c.execute("SELECT title,price,visible FROM steam_catalog WHERE id=?", (game_id,)).fetchone()
    except sqlite3.IntegrityError:
        await message.reply_text("هالاسم موجود بالقائمة. عدل اللعبة الموجودة أو رد باسم ثاني.")
        raise ApplicationHandlerStop
    context.user_data.pop("steam_catalog_input", None)
    label = f"تم الحفظ: {saved[0]} | {saved[1]:,} دينار" if saved else "اللعبة ما عادت موجودة."
    await message.reply_text(label, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("⚙️ إدارة ألعاب ستيم", callback_data=f"steam:manage:{page}")]
    ]))
    raise ApplicationHandlerStop


# Private wholesale board: permission is checked for every request, not just menu visibility.
def trade_owner(uid):
    return bool(ADMIN_CHAT_ID and str(uid) == str(ADMIN_CHAT_ID))


def trade_allowed(uid):
    if trade_owner(uid):
        return True
    with sqlite3.connect(DB_FILE) as c:
        return c.execute("SELECT 1 FROM trade_members WHERE uid=?", (uid,)).fetchone() is not None


def trade_nav_rows(uid, chat_type):
    if chat_type != "private" or not trade_allowed(uid):
        return []
    rows = [[InlineKeyboardButton("🏪 عروض التجار", callback_data="trade:feed:0")]]
    if trade_owner(uid):
        rows.append([InlineKeyboardButton("⚙️ إدارة التجار", callback_data="trade:admin")])
    return rows


TRADE_CATEGORIES = {
    "ultimate": "🟢 Game Pass Ultimate Xbox",
    "psplus_ua": "🇺🇦 PS Plus أوكراني",
}
TRADE_LEGACY = "legacy"
TRADE_GAMEPASS_PLAN = "Game Pass Ultimate — حساب جديد (تاجر)"
TRADE_GAMEPASS_DURATIONS = (
    "20 يوم", "شهرين", "70 يوم", "3 أشهر", "4 أشهر", "4 أشهر ونصف",
    "6 أشهر", "8 أشهر", "10 أشهر", "12 شهر",
)


def trade_gamepass_offers(conn=None):
    """Read the most recent owner-published pricing post; never fall back after hiding it."""
    from hashlib import sha256
    if conn is None:
        with sqlite3.connect(DB_FILE) as c:
            return trade_gamepass_offers(c)
    candidates = conn.execute(
        "SELECT id,body,visible FROM trade_posts WHERE category='ultimate' ORDER BY id DESC"
    )
    for pid, body, visible in candidates:
        heading = (body.splitlines() or [""])[0]
        if "Xbox Game Pass Ultimate" not in heading or "حساب جديد" not in heading:
            continue
        if not visible:
            return {}
        offers = {}
        for line in body.splitlines()[1:]:
            if "┃" not in line:
                continue
            m = re.fullmatch(r"\s*🟢\s*(.+?)\s*┃\s*([0-9,]+)\s*د\.ع\s*", line)
            if not m:
                return {}
            duration, raw = m.groups()
            digits = raw.replace(",","")
            if not digits.isdecimal() or len(digits)>7:
                return {}
            price = int(digits)
            if duration not in TRADE_GAMEPASS_DURATIONS or duration in offers or not 1<=price<=1000000:
                return {}
            offers[duration] = (sha256(f"{pid}|{duration}|{price}".encode()).hexdigest()[:16],price)
        return {duration: offers[duration] for duration in TRADE_GAMEPASS_DURATIONS if duration in offers}
    return {}


def trade_gamepass_payment_options():
    return {key:value for key,value in configured_rental_payments().items() if key != "asia"}


def gp_plan_without_asia(plan):
    return plan == TRADE_GAMEPASS_PLAN or plan in MOBILE_TOPUP_PLANS


async def trade_gamepass_order(query, context, parts):
    # This entry point is protected separately, in addition to the outer trade callback gate.
    if query.message.chat.type != "private" or not trade_allowed(query.from_user.id):
        await query.answer("القسم للتجار المعتمدين فقط.",show_alert=True)
        return
    uid=query.from_user.id
    b=InlineKeyboardButton
    if parts[1]=="order" and len(parts)==2:
        offers=trade_gamepass_offers()
        if not offers or not trade_gamepass_payment_options():
            await query.answer("الطلب غير متاح حالياً، تواصل ويه الإدارة.",show_alert=True)
            return
        rows=[[b(f"🛒 {duration} — {price:,} د.ع",callback_data=f"trade:buy:{token}")]
              for duration,(token,price) in offers.items()]
        rows += [[b("📋 طلباتي",callback_data="gpord:mine")],
                 [b("⬅️ رجوع للعروض",callback_data="trade:feed:ultimate:0")]]
        await query.answer()
        await query.message.reply_text("🟢 Game Pass Ultimate Xbox — حساب جديد\nاختار المدة بسعر التوريد. الدفع بدون رصيد آسيا.",
                                      reply_markup=InlineKeyboardMarkup(rows),protect_content=True)
        return
    if parts[1]!="buy" or len(parts)!=3 or not re.fullmatch(r"[0-9a-f]{16}",parts[2]):
        await query.answer("خيار غير صالح.",show_alert=True)
        return
    if not ADMIN_CHAT_ID or not trade_gamepass_payment_options():
        await query.answer("الدفع مو متاح هسه، تواصل ويه الإدارة.",show_alert=True)
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        if not trade_owner(uid) and not c.execute("SELECT 1 FROM trade_members WHERE uid=?",(uid,)).fetchone():
            c.rollback()
            await query.answer("القسم للتجار المعتمدين فقط.",show_alert=True)
            return
        offer=next(((duration,price) for duration,(token,price) in trade_gamepass_offers(c).items() if token==parts[2]),None)
        if offer is None:
            c.rollback()
            await query.answer("السعر قديم أو غير متاح، افتح قائمة الطلبات من جديد.",show_alert=True)
            return
        duration,price=offer
        existing=c.execute(
            "SELECT id FROM game_pass_orders WHERE uid=? AND plan=? AND duration=? AND "
            "(state IN ('review','preparing') OR (state='awaiting_payment' AND (price=? OR method IS NOT NULL))) "
            "ORDER BY id DESC LIMIT 1",(uid,TRADE_GAMEPASS_PLAN,duration,price)
        ).fetchone()
        oid=existing[0] if existing else c.execute(
            "INSERT INTO game_pass_orders(uid,plan,duration,price,state) VALUES(?,?,?,?,'awaiting_payment')",
            (uid,TRADE_GAMEPASS_PLAN,duration,price)
        ).lastrowid
        # No Asia quote is ever written for a wholesale checkout.
    order=game_pass_order_get(oid,uid)
    await query.answer()
    await query.message.reply_text(game_pass_order_details(order),reply_markup=InlineKeyboardMarkup(game_pass_order_rows(order)),protect_content=True)


def trade_category_label(category):
    return TRADE_CATEGORIES.get(category, "📂 عروض سابقة")


def trade_init(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS trade_members (
        uid INTEGER PRIMARY KEY CHECK(uid > 0),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS trade_posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        body TEXT NOT NULL,
        photo TEXT,
        visible INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0,1)),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    if "category" not in {row[1] for row in cursor.execute("PRAGMA table_info(trade_posts)")}:
        cursor.execute("ALTER TABLE trade_posts ADD COLUMN category TEXT NOT NULL DEFAULT 'legacy'")
    cursor.execute("CREATE INDEX IF NOT EXISTS trade_posts_category ON trade_posts(category,visible,id)")
    cursor.execute("CREATE TABLE IF NOT EXISTS trade_seed_migrations (key TEXT PRIMARY KEY)")
    # Optional one-time merchant posts supplied privately on the deployment service.
    # Never put actual wholesale prices or private offers in the public repository.
    try:
        seeds = json.loads(os.getenv("TRADE_BOOTSTRAP_POSTS_JSON", "[]"))
    except (ValueError, TypeError):
        seeds = []
        print("Invalid private trade bootstrap configuration.", flush=True)
    if isinstance(seeds, list):
        for seed in seeds:
            if not isinstance(seed,dict):
                continue
            key, category, body = seed.get("key"), seed.get("category"), seed.get("body")
            if not isinstance(key,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",key) or not isinstance(category,str) or category not in TRADE_CATEGORIES or not isinstance(body,str) or not body.strip() or len(body.encode("utf-16-le"))//2>4096:
                continue
            if cursor.execute("SELECT 1 FROM trade_seed_migrations WHERE key=?", (key,)).fetchone():
                continue
            # Preserve manually posted copies (and their existing visibility).
            existing = cursor.execute("SELECT id,category FROM trade_posts WHERE body=? AND photo IS NULL AND category IN (?,?) ORDER BY id LIMIT 1", (body,category,TRADE_LEGACY)).fetchone()
            if existing:
                if existing[1]==TRADE_LEGACY:
                    cursor.execute("UPDATE trade_posts SET category=? WHERE id=?", (category,existing[0]))
            else:
                cursor.execute("INSERT INTO trade_posts(body,category) VALUES(?,?)",(body,category))
            cursor.execute("INSERT INTO trade_seed_migrations(key) VALUES(?)",(key,))


def trade_clear(context):
    context.user_data.pop("trade_input", None)
    context.user_data.pop("trade_draft", None)


def trade_category_menu(management=False, choosing=False):
    b = InlineKeyboardButton
    route = "new" if choosing else ("posts" if management else "feed")
    rows = [[b(label, callback_data=f"trade:{route}:{key}" if choosing else f"trade:{route}:{key}:0")]
            for key,label in TRADE_CATEGORIES.items()]
    if not choosing:
        where = "" if management else " AND visible=1"
        with sqlite3.connect(DB_FILE) as c:
            legacy = c.execute("SELECT 1 FROM trade_posts WHERE category=?" + where + " LIMIT 1", (TRADE_LEGACY,)).fetchone()
        if legacy:
            rows.append([b(trade_category_label(TRADE_LEGACY),callback_data=f"trade:{route}:{TRADE_LEGACY}:0")])
    if management and not choosing:
        rows.insert(0, [b("➕ نشر عرض جديد",callback_data="trade:new")])
    rows.append([b("⬅️ رجوع",callback_data="trade:posts:0" if choosing else ("trade:admin" if management else "platform:choose"))])
    return rows


def trade_list(page, management, category):
    where = " WHERE category=?" + ("" if management else " AND visible=1")
    route = "posts" if management else "feed"
    with sqlite3.connect(DB_FILE) as c:
        count = c.execute("SELECT COUNT(*) FROM trade_posts" + where,(category,)).fetchone()[0]
        last = max(0, (count-1)//7)
        page = min(page, last)
        posts = c.execute("SELECT id,visible,created_at FROM trade_posts" + where +
                          " ORDER BY id DESC LIMIT 7 OFFSET ?", (category,page*7)).fetchall()
    b = InlineKeyboardButton
    rows = []
    for pid, visible, date in posts:
        mark = ("🟢 " if visible else "⚪ ") if management else ""
        action = "review" if management else "view"
        rows.append([b(f"{mark}عرض #{pid} | {date[:10]}", callback_data=f"trade:{action}:{pid}:{page}")])
    nav = []
    if page:
        nav.append(b("⬅️ السابق", callback_data=f"trade:{route}:{category}:{page-1}"))
    if page < last:
        nav.append(b("التالي ➡️", callback_data=f"trade:{route}:{category}:{page+1}"))
    if nav:
        rows.append(nav)
    if management and category in TRADE_CATEGORIES:
        rows.insert(0, [b("➕ نشر عرض بهذا القسم", callback_data=f"trade:new:{category}")])
    if not management and category=="ultimate" and trade_gamepass_offers():
        rows.insert(0,[b("🛒 طلب Game Pass للتاجر",callback_data="trade:order")])
    rows.append([b("⬅️ رجوع للأقسام", callback_data=f"trade:{route}:0")])
    title = ("⚙️ إدارة " if management else "🏪 ") + trade_category_label(category)
    msg = title + (f"\nصفحة {page+1} من {last+1}\nاختار العرض حتى تشوف التفاصيل." if posts else "\nماكو عروض منشورة حالياً.")
    return msg, rows


async def trade_callback(query, context, data):
    # Fail closed for all forged callbacks, old buttons and group chats.
    if not query.message or query.message.chat.type != "private" or not trade_allowed(query.from_user.id):
        await query.answer("القسم للتجار المعتمدين فقط.", show_alert=True)
        return
    uid = query.from_user.id
    owner = trade_owner(uid)
    parts = data.split(":")
    if len(parts) < 2:
        await query.answer("خيار غير صالح.", show_alert=True)
        return
    action = parts[1]
    if action not in ("feed", "view", "order", "buy") and not owner:
        await query.answer("غير مصرح.", show_alert=True)
        return
    context.user_data.pop("trade_input", None)
    if action not in ("publish", "discard"):
        context.user_data.pop("trade_draft", None)
    b = InlineKeyboardButton
    if action in ("order","buy"):
        await trade_gamepass_order(query,context,parts)
        return
    back = [[b("⬅️ رجوع للإدارة", callback_data="trade:admin")]]
    if action == "admin" and len(parts) == 2:
        rows = [[b("➕ إضافة تاجر بالـ ID", callback_data="trade:add")],
                [b("👥 قائمة التجار / إزالة", callback_data="trade:members:0")],
                [b("📝 إدارة المنشورات", callback_data="trade:posts:0")],
                [b("👁 معاينة قسم التجار", callback_data="trade:feed:0")],
                [b("⬅️ القائمة الرئيسية", callback_data="platform:choose")]]
        await show_rental_order_menu(query, "⚙️ إدارة التجار\nالدخول حصراً بالـ ID المعتمد. المنشورات ما تنرسل للزبائن.", rows)
        return
    if action in ("feed", "posts") and len(parts) == 3 and re.fullmatch(r"[0-9]{1,6}", parts[2]):
        await show_rental_order_menu(query, "🏪 اختار قسم عروض التجار:", trade_category_menu(action == "posts"))
        return
    if action in ("feed", "posts") and len(parts) == 4 and (parts[2] in TRADE_CATEGORIES or parts[2] == TRADE_LEGACY) and re.fullmatch(r"[0-9]{1,6}",parts[3]):
        msg, rows = trade_list(int(parts[3]), action == "posts", parts[2])
        await show_rental_order_menu(query, msg, rows)
        return
    if action == "members" and len(parts) == 3 and re.fullmatch(r"[0-9]{1,6}", parts[2]):
        page = int(parts[2])
        with sqlite3.connect(DB_FILE) as c:
            count = c.execute("SELECT COUNT(*) FROM trade_members").fetchone()[0]
            last = max(0,(count-1)//10)
            page = min(page,last)
            members = c.execute("SELECT uid FROM trade_members ORDER BY uid LIMIT 10 OFFSET ?", (page*10,)).fetchall()
        rows = [[b(f"إزالة {mid}", callback_data=f"trade:remove:{mid}:{page}")] for (mid,) in members]
        nav = []
        if page:
            nav.append(b("⬅️ السابق", callback_data=f"trade:members:{page-1}"))
        if page < last:
            nav.append(b("التالي ➡️", callback_data=f"trade:members:{page+1}"))
        if nav:
            rows.append(nav)
        await show_rental_order_menu(query, f"👥 التجار المعتمدون: {count}\nاختار ID لإلغاء صلاحية صاحبه.", rows+back)
        return
    if action in ("remove", "revoke") and len(parts) == 4 and re.fullmatch(r"[1-9][0-9]{0,15}",parts[2]) and re.fullmatch(r"[0-9]{1,6}",parts[3]):
        mid,page = int(parts[2]),int(parts[3])
        if action == "remove":
            await show_rental_order_menu(query, f"إلغاء صلاحية التاجر {mid}؟", [[b("✅ تأكيد الإزالة",callback_data=f"trade:revoke:{mid}:{page}")],[b("إلغاء",callback_data=f"trade:members:{page}")]])
        else:
            with sqlite3.connect(DB_FILE) as c:
                c.execute("DELETE FROM trade_members WHERE uid=?", (mid,))
            await show_rental_order_menu(query, "تم إلغاء صلاحية التاجر؛ ما يقدر يفتح عروض جديدة.", [[b("رجوع للتجار",callback_data=f"trade:members:{page}")]]+back)
        return
    if action == "new" and len(parts)==2:
        await show_rental_order_menu(query, "اختار القسم اللي تريد تنشر بيه:", trade_category_menu(management=True,choosing=True))
        return
    if (action=="add" and len(parts)==2) or (action=="new" and len(parts)==3 and parts[2] in TRADE_CATEGORIES):
        category = parts[2] if action=="new" else None
        prompt_text = ("رد على هذه الرسالة بالـ ID الرقمي للتاجر فقط. يقدر يعرف الـ ID من أمر /id.\nللإلغاء: /start."
                       if action=="add" else f"{trade_category_label(category)}\nرد على هذه الرسالة بنص العرض أو صورة مع وصف. راح يطلعلك تأكيد قبل النشر داخل القسم فقط.\nللإلغاء: /start.")
        await query.answer()
        prompt = await query.message.reply_text(prompt_text, reply_markup=ForceReply())
        context.user_data["trade_input"] = (action, prompt.message_id, category)
        return
    if action in ("publish","discard") and len(parts)==3 and re.fullmatch(r"[0-9]{1,12}",parts[2]):
        draft = context.user_data.get("trade_draft")
        if not draft or len(draft)!=4 or draft[0] != int(parts[2]) or draft[3] not in TRADE_CATEGORIES:
            await query.answer("المسودة انتهت؛ أضف العرض من جديد.", show_alert=True)
            return
        if action == "publish":
            with sqlite3.connect(DB_FILE) as c:
                pid = c.execute("INSERT INTO trade_posts(body,photo,category) VALUES(?,?,?)", (draft[1],draft[2],draft[3])).lastrowid
            msg=f"✅ تم نشر العرض #{pid} داخل قسم {trade_category_label(draft[3])} للتجار فقط، بدون إرسال جماعي."
        else:
            msg="تم إلغاء المسودة."
        context.user_data.pop("trade_draft",None)
        await show_rental_order_menu(query,msg,[[b("إدارة المنشورات",callback_data="trade:posts:0")]]+back)
        return
    if action in ("view","review","hide","show") and len(parts)==4 and re.fullmatch(r"[1-9][0-9]{0,17}",parts[2]) and re.fullmatch(r"[0-9]{1,6}",parts[3]):
        pid,page=int(parts[2]),int(parts[3])
        with sqlite3.connect(DB_FILE) as c:
            post=c.execute("SELECT body,photo,visible,category FROM trade_posts WHERE id=?",(pid,)).fetchone()
        if not post or (action=="view" and not post[2]):
            await query.answer("العرض غير متاح.",show_alert=True)
            return
        if action in ("hide","show"):
            with sqlite3.connect(DB_FILE) as c:
                c.execute("UPDATE trade_posts SET visible=? WHERE id=?", (int(action=="show"),pid))
            msg,rows = trade_list(page,True,post[3])
            await show_rental_order_menu(query,msg,rows)
            return
        body,photo,visible,category=post
        if action=="review":
            rows=[[b("إخفاء العرض" if visible else "إظهار العرض",callback_data=f"trade:{'hide' if visible else 'show'}:{pid}:{page}")],
                  [b("⬅️ رجوع للمنشورات",callback_data=f"trade:posts:{category}:{page}")]]
        else:
            greeting=quote(f"السلام عليكم، أريد أستفسر عن عرض التجار #{pid}.")
            rows=[[b("💬 اطلب / استفسر",url=f"{ORDER_URL}?text={greeting}")],
                  [b("⬅️ رجوع للعروض",callback_data=f"trade:feed:{category}:{page}")]]
            if category=="ultimate" and trade_gamepass_offers():
                rows.insert(0,[b("🛒 طلب Game Pass داخل البوت",callback_data="trade:order")])
        # Send private protected content, without editing a possibly forwarded public message.
        await query.answer()
        if photo:
            await query.message.reply_photo(photo,caption=body or None,reply_markup=InlineKeyboardMarkup(rows),protect_content=True)
        else:
            await query.message.reply_text(body,reply_markup=InlineKeyboardMarkup(rows),protect_content=True)
        return
    await query.answer("خيار غير صالح.", show_alert=True)


async def trade_board_input(update, context):
    pending=context.user_data.get("trade_input")
    if not pending or not update.effective_chat or update.effective_chat.type!="private" or not trade_owner(update.effective_user.id):
        return
    m=update.message
    if not m or not is_reply_to_rental_prompt(m,pending[1]):
        return
    action=pending[0]
    b=InlineKeyboardButton
    if action=="add":
        value=(m.text or "").strip()
        if not re.fullmatch(r"[0-9]{1,16}",value) or not 0<int(value)<2**52:
            await m.reply_text("أرسل ID رقمي صحيح بالرد على الرسالة الأصلية.")
            raise ApplicationHandlerStop
        mid=int(value)
        if trade_owner(mid):
            await m.reply_text("هذا ID الإدارة، صلاحيتك موجودة أصلاً.")
            raise ApplicationHandlerStop
        with sqlite3.connect(DB_FILE) as c:
            c.execute("INSERT OR IGNORE INTO trade_members(uid) VALUES(?)",(mid,))
        context.user_data.pop("trade_input",None)
        await m.reply_text(f"✅ التاجر {mid} معتمد. يظهر القسم عند /start.",reply_markup=InlineKeyboardMarkup([[b("إدارة التجار",callback_data="trade:admin")]]))
        raise ApplicationHandlerStop
    if action=="new":
        category = pending[2] if len(pending)==3 else None
        if category not in TRADE_CATEGORIES:
            context.user_data.pop("trade_input",None)
            await m.reply_text("أعد اختيار قسم العرض من إدارة التجار.")
            raise ApplicationHandlerStop
        photo=m.photo[-1].file_id if m.photo else None
        body=(m.caption or "") if photo else (m.text or "").strip()
        if not photo and not body:
            await m.reply_text("أرسل نص العرض أو صورة مع وصف.")
            raise ApplicationHandlerStop
        if len(body.encode("utf-16-le"))//2 > (1024 if photo else 4096):
            await m.reply_text("النص طويل؛ اختصره ورد على الرسالة الأصلية.")
            raise ApplicationHandlerStop
        context.user_data.pop("trade_input",None)
        context.user_data["trade_draft"]=(m.message_id,body,photo,category)
        await m.reply_text(f"راجع رسالتك أعلاه. تأكيد النشر داخل {trade_category_label(category)} للتجار فقط، مو نشر جماعي.",
                           reply_markup=InlineKeyboardMarkup([[b("✅ نشر للتجار فقط",callback_data=f"trade:publish:{m.message_id}"),b("إلغاء",callback_data=f"trade:discard:{m.message_id}")]]))
        raise ApplicationHandlerStop



def broadcast_menu_button():
    return InlineKeyboardButton("📢 نشر جماعي", callback_data="cat:broadcast")


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not update.message:
        return

    await contest_join(update, context)
    trade_clear(context)
    if context.user_data.get("catalog_input", (None,))[0] == "broadcast":
        context.user_data.pop("catalog_input", None)
    context.user_data.pop("broadcast_draft", None)
    context.user_data.pop("steam_catalog_input", None)
    context.user_data.pop("subscription_delivery_input", None)
    context.user_data.pop("subscription_delivery_confirm", None)
    context.user_data.pop("store_help_prompt",None)
    context.user_data.pop("subscription_price_input", None)
    context.user_data.pop("subscription_price_confirm", None)
    # ابدأ جلسة اختيار منصة جديدة عند كل /start حتى لا تبقى المنصة القديمة عالقة.
    context.user_data.pop("platform", None)
    context.user_data.pop("rental_customer_input", None)
    context.user_data.pop("rental_days_input", None)
    context.user_data.pop("rental_search_prompt", None)
    context.user_data.pop("payment_proof_input", None)
    context.user_data.pop("payment_config_input", None)

    buttons = [
        [InlineKeyboardButton("🎮 PlayStation", callback_data="platform:playstation")],
        [InlineKeyboardButton("🟢 Xbox", callback_data="platform:xbox")],
    ]
    buttons.append([steam_nav_button()])
    buttons.extend(ultimate_promo_nav_rows(update.effective_chat.type))
    buttons.extend(trade_nav_rows(update.effective_user.id, update.effective_chat.type))
    if update.effective_chat.type == "private":
        buttons.append([InlineKeyboardButton("📱 شحن ألعاب الموبايل", callback_data="pubg:menu")])
    context.user_data.pop("pubg_input", None)
    context.user_data.pop("pubg_confirmation", None)
    buttons.append([store_help_button()])
    buttons.append([InlineKeyboardButton("🎁 المسابقات", callback_data="give:show")])
    if ADMIN_CHAT_ID and str(update.effective_user.id) == str(ADMIN_CHAT_ID):
        buttons.append([InlineKeyboardButton("⚙️ إدارة المسابقات", callback_data="give:admin")])
        buttons.append([InlineKeyboardButton("🧾 سجل الطلبات", callback_data="adminorders")])
        if update.effective_chat.type == "private":
            buttons.extend([
                [broadcast_menu_button()],
                [InlineKeyboardButton("⚙️ إدارة طلبات الاشتراكات والبطاقات", callback_data="gpord:admin")],
                [InlineKeyboardButton("💰 تعديل أسعار الاشتراكات والبطاقات", callback_data="subprice:menu")],
            ])
    await update.message.reply_text(
        "🎮 <b>أهلا بيك في SA STORE</b>\n"
        "\n"
        "كل خدمات الألعاب بمكان واحد:\n"
        "\n"
        "🔍 البحث عن أسعار الألعاب بالاسم أو الرابط\n"
        "🎮 تأجير ألعاب PS4 وPS5 ومعرفة توفرها\n"
        "💳 شراء بطاقات الستور والاشتراكات\n"
        "💻 حسابات ألعاب Steam\n"
        "📱 شحن ألعاب الموبايل\n"
        "🎁 مسابقات ومكافآت\n"
        "📦 متابعة حالة طلباتك\n"
        "\n"
        "اختار الخدمة اللي تحتاجها من القائمة أدناه، وإذا تحتاج مساعدة اضغط على دليل البوت.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


# =========================================================
# ID
# =========================================================

async def my_id(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if update.message:

        await update.message.reply_text(
            f"🆔 Telegram ID مالك:\n\n"
            f"{update.effective_user.id}"
        )


# =========================================================
# سجل الطلبات - أمر الأدمن
# =========================================================


CUSTOMER_ORDERS_TEXT = "📋 طلباتي\nاختار نوع الطلب حتى تتابع حالته."


def customer_orders_home_rows():
    b = InlineKeyboardButton
    return [
        [b("🎮 طلبات الإيجار", callback_data="myord:rent:0")],
        [b("⏳ متابعة الإيجارات", callback_data="myord:active:0")],
        [b("🛍️ الاشتراكات والبطاقات وشحن الموبايل", callback_data="gpord:mine")],
        [b("🟢 طلبات ألعاب Xbox", callback_data="myord:xbox:0")],
        [b("⬅️ القائمة الرئيسية", callback_data="platform:choose")],
    ]


async def customer_orders_command(update, context):
    if not update.message or not update.effective_chat or update.effective_chat.type != "private":
        return
    if (context.args is not None and update.message.text.split(maxsplit=1)[0].split("@")[0].lower() == "/orders"
            and ADMIN_CHAT_ID and str(update.effective_user.id) == str(ADMIN_CHAT_ID)):
        await admin_orders_command(update, context)
        return
    await update.message.reply_text(CUSTOMER_ORDERS_TEXT, reply_markup=InlineKeyboardMarkup(customer_orders_home_rows()))


def customer_orders_page(uid, section, page, now):
    page_size = 8
    limit = page_size + 1
    offset = page_size * page
    with sqlite3.connect(DB_FILE) as c:
        if section == "rent":
            rows = c.execute("""
                SELECT id,game,status,kind FROM (
                  SELECT id,game,status,'rent' AS kind FROM loyalty_orders WHERE uid=?
                  UNION ALL
                  SELECT id,game,status,'coupon' AS kind FROM coupon_requests WHERE uid=?
                )
                ORDER BY id DESC, kind ASC LIMIT ? OFFSET ?
            """, (uid, uid, limit, offset)).fetchall()
        elif section == "active":
            rows = c.execute("""
                SELECT r.game,r.slot,r.state,r.ends FROM rental_delivery d
                JOIN rentals r ON r.game=d.game AND r.slot=d.slot
                WHERE d.uid=? AND r.state IN ('active','download','hold')
                ORDER BY r.ends DESC,r.game,r.slot LIMIT ? OFFSET ?
            """, (uid, limit, offset)).fetchall()
        else:
            rows = c.execute("SELECT id,game_name FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                             (uid, limit, offset)).fetchall()

    def game_title(i):
        return str(RENTALS[i][0])[:80] if isinstance(i, int) and 0 <= i < len(RENTALS) else "لعبة إيجار"

    def label(raw):
        return " ".join((raw or "").split())[:80] or "لعبة Xbox"

    if section == "rent":
        title = "🎮 طلبات الإيجار"
        states = {"pending": "بانتظار الدفع أو المراجعة", "approved": "تم قبول الطلب",
                  "rejected": "لم تتم الموافقة", "cancelled": "ملغي"}
        lines = [f"{'طلب كوبون' if kind == 'coupon' else 'طلب إيجار'} #{oid} · {game_title(game)}\n"
                 f"الحالة: {states.get(state, 'تواصل ويه الإدارة')}" for oid, game, state, kind in rows[:page_size]]
    elif section == "active":
        title = "⏳ متابعة الإيجارات"
        def rental_label(state, ends):
            if state == "download":
                return "بانتظار تسجيل الدخول أو اكتمال التحميل"
            if state == "hold":
                return "تواصل ويه الإدارة"
            if not ends or ends <= now:
                return "انتهى الإيجار"
            hours = max(1, math.ceil((ends - now) / 3600))
            days, remainder = divmod(hours, 24)
            left = f"{days} يوم و{remainder} ساعة" if days else f"{remainder} ساعة"
            return f"الإيجار فعال · باقي {left} تقريبا"
        lines = [f"{game_title(game)} · {'أساسي' if slot == 'p' else 'ثانوي'}\nالحالة: {rental_label(state, ends)}"
                 for game, slot, state, ends in rows[:page_size]]
    else:
        title = "🟢 طلبات ألعاب Xbox"
        lines = [f"طلب #{oid} · {label(name)}\nالحالة: الطلب مسجل، تابع ويا الإدارة."
                 for oid, name in rows[:page_size]]
    return title + "\n\n" + ("\n\n".join(lines) if lines else "ماكو طلبات بهالقسم."), len(rows) > page_size


async def customer_orders_callback(query):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص.", show_alert=True)
        return
    if query.data == "myord:home":
        await show_rental_order_menu(query, CUSTOMER_ORDERS_TEXT, customer_orders_home_rows())
        return
    match = re.fullmatch(r"myord:(rent|active|xbox):([0-9]{1,6})", query.data)
    if not match:
        await query.answer("خيار غير صالح.", show_alert=True)
        return
    section, page_text = match.groups()
    page = int(page_text)
    text, more = customer_orders_page(query.from_user.id, section, page, time.time())
    b = InlineKeyboardButton
    nav = []
    if page:
        nav.append(b("⬅️ السابق", callback_data=f"myord:{section}:{page-1}"))
    if more:
        nav.append(b("التالي ➡️", callback_data=f"myord:{section}:{page+1}"))
    rows = [nav] if nav else []
    rows.append([b("⬅️ طلباتي", callback_data="myord:home")])
    await show_rental_order_menu(query, text, rows)


async def configure_customer_orders_command(bot):
    scope = BotCommandScopeAllPrivateChats()
    try:
        scoped = await bot.get_my_commands(scope=scope)
        current = scoped or await bot.get_my_commands()
        if not current:
            current = [BotCommand("start", "القائمة الرئيسية"), BotCommand("subs", "الاشتراكات")]
        if any(c.command == "orders" and c.description == "طلباتي" for c in current):
            return
        updated = [BotCommand(c.command, "طلباتي") if c.command == "orders" else c for c in current]
        if not any(c.command == "orders" for c in updated):
            updated.append(BotCommand("orders", "طلباتي"))
        await bot.set_my_commands(updated, scope=scope)
    except TelegramError as e:
        print("CUSTOMER ORDERS MENU:", type(e).__name__, flush=True)


async def admin_orders_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if not update.message:
        return

    if not ADMIN_CHAT_ID or str(update.effective_user.id) != str(ADMIN_CHAT_ID):
        await update.message.reply_text(
            "❌ هذا الأمر للأدمن فقط."
        )
        return

    orders = get_orders(50)

    if not orders:
        await update.message.reply_text(
            "🧾 سجل الطلبات\n\nماكو طلبات مسجلة حالياً."
        )
        return

    lines = ["🧾 <b>سجل الطلبات</b>", ""]

    for order_id, customer_name, game_name, price, created_at in orders:
        price_text = (
            format_store_price(price)
            if price is not None
            else "غير معروف"
        )
        lines.append(
            f"<b>#{order_id}</b> 🎮 {game_name[:45]}\n"
            f"👤 {customer_name}\n"
            f"💰 {price_text} 🇮🇶\n"
            f"🕐 {created_at}"
        )
        lines.append("────────────")

    lines.append("\n📌 آخر 50 طلب فقط")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "🔄 تحديث",
                    callback_data="adminorders"
                )
            ]
        ])
    )


# =========================================================
# استقبال الرابط أو اسم اللعبة
# =========================================================

def is_reply_to_rental_prompt(message, prompt_id):
    reply = message.reply_to_message
    return bool(reply and reply.message_id == prompt_id)



# Local customer guide. No external API, payments, or order mutations.
def store_help_button():
    return InlineKeyboardButton("❓ دليل البوت", callback_data="help:home")


def store_help_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 من وين أجيب رابط اللعبة؟", callback_data="help:links")],
        [InlineKeyboardButton("🔎 البحث عن السعر", callback_data="help:buy"),
         InlineKeyboardButton("🎟️ الاشتراكات", callback_data="help:sub")],
        [InlineKeyboardButton("🔔 التنبيهات والمفضلة", callback_data="help:saved")],
        [InlineKeyboardButton("🎮 الإيجار والدفع", callback_data="help:rent"),
         InlineKeyboardButton("🏷️ العروض والمكافآت", callback_data="help:rewards")],
        [InlineKeyboardButton("🎁 المسابقات", callback_data="help:contest")],
        [InlineKeyboardButton("💬 اسأل عن لعبة أو طريقة الاستخدام", callback_data="help:ask")],
        [InlineKeyboardButton("👤 تواصل ويه الإدارة", url=ORDER_URL)],
        [InlineKeyboardButton("رجوع", callback_data="platform:choose")],
    ])


def store_help_answer(topic):
    if topic in ("links","pslink","xblink"):
        platforms = {
            "pslink": ("PlayStation", "https://store.playstation.com/tr-tr/pages/latest", "متجر PlayStation التركي"),
            "xblink": ("Xbox", "https://www.xbox.com/tr-TR/games/browse", "متجر Xbox التركي"),
        }
        name,url,label = platforms.get(topic,("PlayStation أو Xbox",None,None))
        rows = ([[InlineKeyboardButton(label,url=url)]] if url else [
            [InlineKeyboardButton("متجر PlayStation التركي",url=platforms["pslink"][1])],
            [InlineKeyboardButton("متجر Xbox التركي",url=platforms["xblink"][1])]])
        rows.append([InlineKeyboardButton("ارجع لاختيار المنصة",callback_data="platform:choose")])
        return (f"🔗 رابط لعبة {name}:\n"
                "١. افتح المتجر من الزر وابحث عن اسم اللعبة.\n"
                "٢. افتح صفحة اللعبة نفسها واختار النسخة اللي تريدها، مو صفحة نتائج البحث.\n"
                "٣. من شريط عنوان المتصفح انسخ الرابط، أو اضغط «مشاركة» وبعدها «نسخ الرابط».\n"
                "٤. ارجع للبوت، اختار المنصة والصق الرابط برسالة عادية.\n\n"
                "ما عندك رابط؟ اكتب اسم اللعبة بالإنكليزي ويه اسم النسخة إذا تعرفه.",rows)
    if topic in ("sub","psplus","gpass"):
        rows = []
        if topic != "gpass":
            rows.append([InlineKeyboardButton("PlayStation Plus",callback_data="psplus_menu")])
        if topic != "psplus":
            rows.append([InlineKeyboardButton("Xbox Game Pass",callback_data="gpass_menu")])
        return ("🎟️ افتح الاشتراك المطلوب من الزر. البوت يعرض الأنواع والمدد والأسعار. "
                "اختار الباقة والمدة قبل متابعة الطلب.",rows)
    if topic == "saved":
        return ("🔔 من نتيجة سعر اللعبة، اضغط «نبهني إذا نزل السعر» إذا الزر ظاهر. "
                "وتكدر تحفظ اللعبة بالمفضلة أو ترجع لآخر عمليات البحث.\n"
                "للإيجار: إذا الحساب مو متاح، افتح صفحة اللعبة وفعّل «نبهني عند توفر» للحساب اللي تريده.",
                [[InlineKeyboardButton("⭐ ألعابي المفضلة",callback_data="favlist"),
                  InlineKeyboardButton("🕘 آخر بحث",callback_data="recentlist")],
                 [InlineKeyboardButton("🎮 تأجير الألعاب",callback_data="rent:list:0")]])
    if topic == "rewards":
        return ("🏷️ بقسم العروض تگدر تشوف خصومات الإيجار الحالية. إذا عندك كوبون، افتح «كوبوناتي». "
                "شوف تقدمك من «مكافآتي». الكوبون والعرض ما ينحسبن سوا.",
                [[InlineKeyboardButton("خصومات الإيجار",callback_data="rent:sale:0")],
                 [InlineKeyboardButton("كوبوناتي",callback_data="cp:mine"),
                  InlineKeyboardButton("مكافآتي",callback_data="lo:mine")]])
    if topic == "contest":
        return ("🎁 افتح «المسابقات» حتى تشوف إذا أكو مسابقة فعّالة وشروط المشاركة.",
                [[InlineKeyboardButton("افتح المسابقات",callback_data="give:show")]])
    if topic == "rent":
        return ("🎮 شلون تستأجر:\n١. افتح «تأجير الألعاب» واختار اللعبة.\n"
                "٢. اختار الحساب والمدة المتاحة.\n٣. اختار طريقة الدفع ودز سكرين التحويل من زر الطلب.\n"
                "٤. انتظر قبول الإدارة. أيام التحميل لا تحتسب من مدة الإيجار.",
                [[InlineKeyboardButton("🎮 افتح قائمة الإيجار", callback_data="rent:list:0")],
                 [InlineKeyboardButton("طرق الدفع",callback_data="help:pay"),
                  InlineKeyboardButton("إثبات التحويل",callback_data="help:proof")]])
    if topic == "pay":
        active = configured_rental_payments()
        methods = "، ".join(label for label, _ in active.values())
        msg = ("اختار طريقة الدفع بعد ما تختار اللعبة والمدة. البوت يطلعلك المبلغ ورقم التحويل ويعطيك زر للنسخ. "
               "استخدم بس الرقم الظاهر داخل طلبك.")
        return ((f"💳 الطرق المتاحة هسه: {methods}.\n\n" if methods else "💳 ماكو طريقة دفع مفعّلة هسه. تواصل ويه الإدارة.\n\n") + msg,
                [[InlineKeyboardButton("🎮 افتح قائمة الإيجار", callback_data="rent:list:0")]])
    if topic == "proof":
        return ("📸 من داخل طلبك اضغط «إرسال سكرين التحويل» وردّ بصورة الإثبات على رسالة البوت. "
                "الإدارة تراجع الدفع. لا تدز الصورة هنا بالدليل.", [])
    if topic == "account":
        return ("إذا سؤالك عن طلبك الحالي أو تسجيل الدخول، تواصل ويه الإدارة من الزر. "
                "لا تدز كلمة مرور أو رمز تحقق للدليل.", [])
    if topic == "buy":
        return ("🔎 اختار PlayStation أو Xbox، وبعدها دز اسم اللعبة أو رابط صفحتها بالمتجر برسالة عادية. "
                "إذا طلعلك أكثر من إصدار، اختار النسخة المطلوبة حتى تشوف سعرها من المتجر التركي.",
                [[InlineKeyboardButton("PlayStation",callback_data="platform:playstation"),
                  InlineKeyboardButton("Xbox",callback_data="platform:xbox")],
                 [InlineKeyboardButton("شلون أجيب الرابط؟",callback_data="help:links")]])
    return ("ما لقيت جواب أكيد. جرّب تكتب اسم اللعبة أو تسأل «شلون أستأجر؟»، وتكدر تراسل الإدارة من الزر.", [])


def store_help_result_markup(rows):
    return InlineKeyboardMarkup(rows + [
        [InlineKeyboardButton("اسأل سؤال ثاني", callback_data="help:ask")],
        [InlineKeyboardButton("رجوع للدليل", callback_data="help:home"),
         InlineKeyboardButton("تواصل ويه الإدارة", url=ORDER_URL)],
    ])


async def store_help_callback(query, context, data):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص",show_alert=True)
        return
    topic = data.split(":",1)[1]
    if topic == "home":
        await query.answer()
        body = "❓ دليل SA STORE\nاختار موضوع أو اسأل عن الروابط والأسعار والاشتراكات والإيجار وباقي الخدمات."
        if query.message.text is None:
            await query.message.reply_text(body,reply_markup=store_help_menu())
        else:
            try:
                await query.edit_message_text(body,reply_markup=store_help_menu())
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        return
    if topic == "ask":
        await query.answer()
        prompt = await query.message.reply_text(
            "ردّ على هالرسالة باسم اللعبة أو سؤال، مثل «شلون أجيب رابط لعبة إكس بوكس؟» أو «وين اشتراك بلس؟».\n"
            "لا تكتب كلمة مرور، رقم تحويل أو بيانات حساب.",
            reply_markup=ForceReply(selective=True),
        )
        context.user_data["store_help_prompt"] = (query.message.chat.id,prompt.message_id,datetime.now(timezone.utc).timestamp())
        return
    if topic not in ("rent","pay","proof","account","buy","links","pslink","xblink","sub","psplus","gpass","saved","rewards","contest"):
        await query.answer("خيار غير صالح")
        return
    await query.answer()
    body, rows = store_help_answer(topic)
    await query.edit_message_text(body,reply_markup=store_help_result_markup(rows))


def store_help_normalize(text):
    import unicodedata
    text = ''.join(ch for ch in unicodedata.normalize('NFKD',text.casefold()) if not unicodedata.combining(ch))
    text = text.translate(str.maketrans("أإآٱىةگك٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "اااايهكك01234567890123456789"))
    return ' '.join(re.findall(r'[\w]+',text))


def store_help_catalog(question):
    q = store_help_normalize(question)
    aliases = (
        (r'\b(?:ريزدنت|رزدنت)(?:\s+ايفل)?\b', 'resident evil'),
        (r'\bسايلنت هيل\b|\bسيلنت هيل\b', 'silent hill'),
        (r'\bغوست\b|\bكوست\b|\bشبح\b', 'ghost'),
        (r'\bريانيمل\b|\bري انمل\b', 'reanimal'),
        (r'\bكود\b', 'call of duty'),
        (r'\bقراند\b|\bجراند\b|\bgta\b', 'grand theft auto'),
        (r'\bوولفرين\b|\bولفرين\b', 'wolverine'),
        (r'\bفورزا\b', 'forza'),
    )
    for pattern, replacement in aliases:
        q = re.sub(pattern,replacement,q)
    digits = question.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹","01234567890123456789")).replace(",","").replace("٬","")
    match = re.search(r"([0-9]{1,5})\s*(?:[أا]لف|آلاف|الاف|k\b)", digits,re.I)
    cash = re.search(r"([0-9]{3,6})\s*دينار", digits)
    bare = re.search(r"(?:اقل|دون|حدود|حد)\s*(?:من\s*)?([0-9]{4,6})\b", store_help_normalize(digits))
    budget = int(match[1])*1000 if match else int(cash[1]) if cash else int(bare[1]) if bare else None
    strict_budget = bool(re.search(r'\b(?:باقل|اقل|دون)\b',q))
    horror = bool(re.search(r'\b(?:رعب|horror)\b',q))
    platform = "4" if re.search(r'\bps\s*4\b|\bبلايستيشن\s*4\b',q) else None
    ignore = set("اكو عندكم عندك شكد كم بيش بكم سعر اسعار ايجار تاجير استاجر لعبة لعبه العاب لعب لل ايش من اقل باقل دون حدود بحدود الف دينار على متاح متوفر موجود اريد اعرض هل اليوم لعبه ps ps4 ps5 playstation بلايستيشن".split())
    words = [w for w in q.split() if w not in ignore and not w.isdecimal() and len(w)>1]
    with coupon_db() as c:
        sale_on = rental_sale_enabled(c)
        free = {(i,slot) for i,slot in c.execute("SELECT game,slot FROM rentals WHERE state='free'")}
    found = []
    for i in rental_public_ids():
        row = RENTALS[i]
        if platform and platform not in row[1]:
            continue
        title = store_help_normalize(row[0])
        genre_match = title.startswith(("resident evil", "silent hill", "reanimal", "little nightmares", "alan wake"))
        terms = [w for w in words if w not in ("رعب","horror","الاف","الميزانيه")]
        match_game = bool(terms) and all(w in title.split() or (len(w)>=4 and w in title) for w in terms)
        title_numbers = set(re.findall(r'\b[0-9]+\b',title))
        if match_game and budget is None:
            requested_version = [v for v in re.findall(r'\b[0-9]+\b',re.sub(r"\bps\s*[45]\b","",q)) if len(v)<=2]
            if requested_version and not set(requested_version).issubset(title_numbers):
                continue
        if horror and not genre_match:
            continue
        if not (match_game or (not terms and (budget is not None or horror))):
            continue
        options = []
        for k in rental_group_members(i):
            for o in range(3):
                slot,days,_,price = rental_offer_price(k,o,sale_on)
                if (k,slot) in free and rental_state(k,slot).startswith("🟢") and days>0 and price>0 and (budget is None or price < budget or (not strict_budget and price==budget)):
                    options.append((price,days,slot))
        if options:
            price,days,slot = min(options)
            found.append((0,price,i,days,slot))
        elif match_game and budget is None:
            found.append((1,0,i,0,None))
    if not found:
        return None
    matches = sorted(found)[:5]
    lines = ["🎮 من كتالوج الإيجار:"]
    rows = []
    for unavailable,price,i,days,slot in matches:
        name = RENTALS[i][0]
        detail = 'ماكو خيار متاح هسه' if unavailable else f'{price:,} دينار / {days} يوم ({"أساسي" if slot=="p" else "ثانوي"})'
        lines.append(f"{name}: {detail}")
        rows.append([InlineKeyboardButton(name,callback_data=f"rent:game:{i}")])
    return '\n'.join(lines),rows


async def store_help_reply(update,context,text):
    message = update.message
    prompt = context.user_data.get("store_help_prompt")
    if not prompt or update.effective_chat.type!="private" or message.chat.id!=prompt[0] or not is_reply_to_rental_prompt(message,prompt[1]):
        return False
    context.user_data.pop("store_help_prompt",None)
    if datetime.now(timezone.utc).timestamp()-prompt[2]>300:
        await message.reply_text("انتهى وقت هالسؤال. اضغط «اسأل سؤال ثاني».", reply_markup=store_help_result_markup([]))
        return True
    q = store_help_normalize(text[:256])
    if len(text)>256 or re.search(r"(?:\d[\s\-]*){7,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",text) or re.search(r"كلمه (?:مرور|السر)|رمز تحقق|حسابي|طلبي|password|otp",q):
        result = store_help_answer("account")
    elif re.search(r"\b(?:رابط|لينك|link)\b",q):
        if re.search(r"\b(?:xbox|اكس|اكسبوكس|اكس بوكس)\b",q):
            result = store_help_answer("xblink")
        elif re.search(r"\b(?:playstation|بلايستيشن|بلاستيشن|بليستيشن|بلاي ستيشن|ps4|ps5)\b",q):
            result = store_help_answer("pslink")
        else:
            result = store_help_answer("links")
    elif re.search(r"\b(?:game pass|كيم باس|جيم باس|جيم باث|قيم باس)\b",q):
        result = store_help_answer("gpass")
    elif re.search(r"\b(?:بلس|ps plus|playstation plus)\b",q):
        result = store_help_answer("psplus")
    elif re.search(r"\b(?:اشتراك|اشتراكات|باقه|باقات)\b",q):
        result = store_help_answer("sub")
    elif re.search(r"مفضل|تنبيه|نبهني|آخر بحث|اخر بحث|عمليات البحث|نزل السعر",q):
        result = store_help_answer("saved")
    elif re.search(r"مسابقه|مسابقات|جائزه|سحب",q):
        result = store_help_answer("contest")
    elif re.search(r"كوبون|مكاف",q):
        result = store_help_answer("rewards")
    elif re.search(r"سكرين|اثبات|ايصال|صوره التحويل|وصل التحويل",q):
        result = store_help_answer("proof")
    elif re.search(r"\b(?:ادفع|الدفع|تحويل|زين كاش|كي كارد|رصيد اسيا|fib)\b",q):
        result = store_help_answer("pay")
    elif re.search(r"شلون.*(?:اجر|ايجار|استاجر|استخدم)|طريقه (?:الاستخدام|الايجار|التاجير)|كيف.*(?:اجر|استاجر|استخدم)",q) or q in ("ايجار","تاجير"):
        result = store_help_answer("rent")
    elif re.search(r"اشتري|شراء|سعر المتجر|رابط المتجر",q):
        result = store_help_answer("buy")
    elif re.search(r"خصم|تخفيض|عروض",q):
        result = ("تگدر تشوف الألعاب المشمولة وأسعارها الحالية بقائمة الخصومات.",
                  [[InlineKeyboardButton("🏷️ شوف الخصومات",callback_data="rent:sale:0")]])
    else:
        result = store_help_catalog(text) or store_help_answer("unknown")
    body, rows = result
    await message.reply_text(body, reply_markup=store_help_result_markup(rows))
    return True


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    if not update.message:
        return

    text = update.message.text.strip()
    pending_days=context.user_data.get('rental_days_input')
    if pending_days and str(update.effective_user.id)==str(ADMIN_CHAT_ID):
        if not text.isdecimal() or len(text)>4 or not 0<=int(text)<=3650:
            await update.message.reply_text('أرسل عدد الأيام من 0 إلى 3650.'); return
        i,slot,prompt_id=pending_days
        if not is_reply_to_rental_prompt(update.message, prompt_id):
            return
        days=int(text)
        rental_set(i,slot,'active' if days else 'hold',days)
        context.user_data.pop('rental_days_input',None)
        await update.message.reply_text(f'تم حفظ المدة: {days} يوم. الحساب محجوز.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('رجوع للإدارة',callback_data=f'rent:manage:{i}')]]))
        return
    pending=context.user_data.get('rental_customer_input')
    if pending and str(update.effective_user.id)==str(ADMIN_CHAT_ID):
        if not text or len(text)>300:
            await update.message.reply_text('أرسل اسم أو رابط لا يتجاوز 300 حرف.'); return
        i,slot,prompt_id=pending
        if not is_reply_to_rental_prompt(update.message, prompt_id):
            return
        with sqlite3.connect(DB_FILE) as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute("INSERT INTO rentals VALUES(?,?,'hold',0) ON CONFLICT(game,slot) DO UPDATE SET state='hold',ends=0 WHERE rentals.state='free'",(i,slot))
            c.execute('INSERT OR REPLACE INTO rental_customers(game,slot,customer) VALUES(?,?,?)',(i,slot,text))
        context.user_data.pop('rental_customer_input',None)
        await update.message.reply_text('تم حفظ معلومات الزبون: '+text,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('رجوع للإدارة',callback_data=f'rent:manage:{i}')]]))
        return

    if await rental_search_reply(update, context, text):
        return

    if await store_help_reply(update,context,text):
        return

    if len(text) < 2:
        return

    # التعرف التلقائي على المنصة من الرابط، حتى لو كانت آخر منصة مختارة Xbox.
    lowered_text = text.lower()
    if "store.playstation.com" in lowered_text or "playstation.com/" in lowered_text:
        context.user_data["platform"] = "playstation"
    elif "xbox.com" in lowered_text or "microsoft.com/store" in lowered_text:
        context.user_data["platform"] = "xbox"

    platform = context.user_data.get("platform")
    if platform not in ("xbox", "playstation"):
        await update.message.reply_text(
            "اختار المنصة أولاً:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎮 PlayStation", callback_data="platform:playstation")],
                [InlineKeyboardButton("🟢 Xbox", callback_data="platform:xbox")],
                [InlineKeyboardButton("🎁 المسابقات", callback_data="give:show")],
            ])
        )
        return

    processing = await update.message.reply_text(
        "⏳ جاري البحث..."
    )

    try:

        # =================================================
        # PlayStation Store التركي: رابط أو اسم اللعبة
        # =================================================
        if platform == "playstation":
            if "store.playstation.com" in text.lower():
                try:
                    product_id, product_name = await asyncio.to_thread(resolve_playstation_store_link, text)
                except (PSLinkMatchError, requests.RequestException):
                    await processing.edit_text(
                        "ما گدرت أطابق نفس الإصدار بالستور التركي. أرسل رابط المنتج التركي المباشر "
                        "اللي بيه /product/، حتى ما أعطيك سعر إصدار ثاني."
                    )
                    return
                try:
                    info = await asyncio.to_thread(get_playstation_game_info, product_id, product_name)
                except Exception as error:
                    print("PS LINK PRICE UNAVAILABLE:", product_id, type(error).__name__, flush=True)
                    await processing.edit_text("لكيت رابط المنتج التركي، بس سعره مو متاح هسه. جرّب الرابط من الستور أو ارجع بعدين.")
                    return
                print("PS LINK RESOLVED:", product_id, flush=True)
                PS_SEARCH_CACHE[product_id] = info
                message, keyboard = create_playstation_result(info)
                await processing.edit_text(message, parse_mode="HTML", reply_markup=keyboard)
                return

            # روابط صفحات PlayStation التعريفية (playstation.com/.../games/slug)
            # ليست روابط شراء؛ نحول آخر جزء من المسار إلى كلمات بحث في متجر TR.
            ps_search_query = text
            if "playstation.com/" in lowered_text and "store.playstation.com" not in lowered_text:
                from urllib.parse import urlparse, unquote
                path_parts = [part for part in urlparse(text).path.split("/") if part]
                if path_parts:
                    slug = unquote(path_parts[-1])
                    ps_search_query = re.sub(r"[-_]+", " ", slug).strip() or text

            results = await asyncio.to_thread(search_playstation_games, ps_search_query, 8)
            if not results:
                await processing.edit_text(
                    "❌ ما لكيت اللعبة بمتجر PlayStation التركي.\n\n"
                    "جرّب الاسم بالإنجليزي أو أرسل رابط اللعبة من PlayStation Store."
                )
                return

            priced = []
            for search_item in results:
                try:
                    info = await asyncio.to_thread(
                        get_playstation_game_info, search_item["id"], search_item["name"], search_item["url"]
                    )
                    PS_SEARCH_CACHE[info["id"]] = info
                    priced.append(info)
                except Exception as error:
                    # If the details endpoint fails, do not lose a valid Sony search result.
                    search_price = search_item.get("try_price")
                    if search_price is not None and float(search_price) > 0:
                        info = {
                            "id": str(search_item["id"]),
                            "name": search_item["name"],
                            "url": search_item["url"],
                            "try_price": float(search_price),
                            "original_price": search_item.get("original_price"),
                            "end_date": None,
                            "price_source": "Sony PlayStation Store search",
                        }
                        PS_SEARCH_CACHE[info["id"]] = info
                        priced.append(info)
                        print("PS DETAIL FAILED; USING SONY SEARCH DATA:", info["id"], repr(error))
                    else:
                        print("PS RESULT SKIPPED:", search_item.get("id"), repr(error))

            if not priced:
                await processing.edit_text(
                    "❌ لكيت اللعبة، لكن متجر PlayStation ما رجّع سعر متاح حالياً."
                )
                return

            if len(priced) == 1:
                message, keyboard = create_playstation_result(priced[0])
                await processing.edit_text(message, parse_mode="HTML", reply_markup=keyboard)
                return

            PS_SELECTIONS[update.effective_user.id] = priced
            buttons = []
            for item in priced[:8]:
                buttons.append([InlineKeyboardButton(
                    f"🎮 {item['name'][:48]}",
                    callback_data=f"psselect:{item['id']}"
                )])
            await processing.edit_text(
                "🔍 <b>لكيت أكثر من إصدار/نتيجة:</b>\n\nاختار اللعبة المطلوبة:",
                parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons)
            )
            return

        # =================================================
        # رابط Xbox
        # =================================================

        if "xbox.com" in text.lower():

            (
                product_id,
                game_name,
                turkey_price,
                original_price,
                end_date
            ) = await asyncio.to_thread(
                get_game_info,
                text
            )

            message, keyboard = create_game_result(
                update,
                product_id,
                game_name,
                turkey_price,
                original_price,
                end_date,
                text
            )

            await processing.edit_text(
                message,
                parse_mode="HTML",
                reply_markup=keyboard
            )

            return

        # =================================================
        # اسم اللعبة
        # =================================================

        results = await asyncio.to_thread(
            search_xbox_games_enhanced,
            text,
            5
        )

        if not results:

            await processing.edit_text(
                "❌ ما لكيت اللعبة.\n\n"
                "جرب تكتب الاسم بالإنجليزي "
                "أو أرسل رابط Xbox Store."
            )

            return

        # نفحص النتائج قبل عرضها، لكن نحتفظ باسم النتيجة.
        # إذا كان Product ID المباشر غير قابل للتسعير،
        # resolve_search_result يبحث عن النسخة القابلة للتسعير.
        valid_results = []

        for product_id, result_name in results:

            try:

                info = await asyncio.to_thread(
                    resolve_search_result,
                    product_id,
                    result_name
                )

                resolved_product_id = info[0]
                resolved_name = info[1]

                SEARCH_RESULT_CACHE[product_id] = info
                SEARCH_RESULT_CACHE[resolved_product_id] = info

                valid_results.append(
                    (
                        product_id,
                        result_name
                    )
                )

            except Exception as error:

                print(
                    "SEARCH RESULT SKIPPED:",
                    product_id,
                    result_name,
                    repr(error)
                )

        if not valid_results:

            await processing.edit_text(
                "❌ لكيت نتائج للعبة، لكن ماكو سعر متاح "
                "إلها حالياً.\n\n"
                "جرب اسم اللعبة مرة ثانية أو أرسل رابط Xbox Store."
            )

            return

        # =================================================
        # اقتراح تصحيح إملائي واضح
        # =================================================

        suggestion = find_search_suggestion(
            text,
            valid_results
        )

        if suggestion:
            (
                suggestion_product_id,
                suggestion_name,
                suggestion_score
            ) = suggestion

            suggestion_display_name = normalize_edition_name(
                suggestion_name
            )

            await processing.edit_text(
                "🔎 <b>هل تقصد:</b>\n\n"
                f"🎮 <b>{suggestion_display_name[:70]}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            f"🎮 {suggestion_display_name[:55]}",
                            callback_data=(
                                f"suggestsearch:{suggestion_product_id}"
                            )
                        )
                    ]
                ])
            )

            return

        # =================================================
        # نتيجة واحدة
        # =================================================

        if len(valid_results) == 1:

            product_id, result_name = valid_results[0]

            info = SEARCH_RESULT_CACHE.get(
                product_id
            )

            if not info:

                info = await asyncio.to_thread(
                    resolve_search_result,
                    product_id,
                    result_name
                )

            (
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date
            ) = info

            message, keyboard = create_game_result(
                update,
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date,
                f"xboxid:{resolved_product_id}"
            )

            await processing.edit_text(
                message,
                parse_mode="HTML",
                reply_markup=keyboard
            )

            return

        # =================================================
        # أكثر من نتيجة
        # =================================================

        # نحفظ آخر قائمة نتائج لهذا المستخدم حتى يقدر يرجع لها
        # بعد فتح أي إصدار.
        SEARCH_SELECTIONS[update.effective_user.id] = list(
            valid_results
        )

        buttons = []

        for product_id, result_name in valid_results:

            display_name = normalize_edition_name(
                result_name
            )

            buttons.append(
                [
                    InlineKeyboardButton(
                        f"🎮 {display_name[:50]}",
                        callback_data=(
                            f"searchselect:{product_id}"
                        )
                    )
                ]
            )

        await processing.edit_text(
            "🔍 <b>لكيت أكثر من نتيجة:</b>\n\n"
            "اختار اللعبة المطلوبة 👇",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                buttons
            )
        )

    except Exception as error:

        print(
            "GAME ERROR:",
            repr(error)
        )

        await processing.edit_text(
            "❌ صار خطأ أثناء جلب معلومات اللعبة.\n\n"
            "تأكد من الاسم أو الرابط وجرب مرة ثانية."
        )


# =========================================================
# التنبيهات
# =========================================================

async def check_price_alerts(
    app
):

    alerts = get_active_alerts()

    for (
        alert_id,
        user_id,
        chat_id,
        product_id,
        game_name,
        reference,
        old_price
    ) in alerts:

        try:

            if reference.startswith(
                "xboxid:"
            ):

                (
                    new_product_id,
                    new_game_name,
                    turkey_price,
                    original_price,
                    end_date
                ) = await asyncio.to_thread(
                    get_game_info_by_product_id,
                    product_id
                )

            else:

                (
                    new_product_id,
                    new_game_name,
                    turkey_price,
                    original_price,
                    end_date
                ) = await asyncio.to_thread(
                    get_game_info,
                    reference
                )

            new_price = calculate_price(
                turkey_price
            )

            if new_price < old_price:

                message = (
                    "🚨 <b>انخفض سعر اللعبة!</b>\n\n"
                    f"🎮 <b>{new_game_name}</b>\n\n"
                    f"💰 السعر السابق: "
                    f"<b>{format_store_price(old_price)}</b> 🇮🇶\n"
                    f"🔥 السعر الجديد: "
                    f"<b>{format_store_price(new_price)}</b> 🇮🇶\n\n"
                    "🛒 تقدر تطلبها الآن"
                )

                keyboard = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "🛒 اطلب الآن",
                            callback_data=f"order:{product_id}"
                        )
                    ]
                ])

                await app.bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    parse_mode="HTML",
                    reply_markup=keyboard
                )

                deactivate_alert(
                    alert_id
                )

        except Exception as error:

            print(
                "ALERT ERROR:",
                alert_id,
                repr(error)
            )


# =========================================================
# سجل الطلبات
# =========================================================

def save_order(
    user_id,
    customer_name,
    game_name,
    product_id,
    price
):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        """
        INSERT INTO orders
        (user_id, customer_name, game_name, product_id, price)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            user_id,
            customer_name,
            game_name,
            product_id,
            price
        )
    )

    connection.commit()
    connection.close()


def get_orders(limit=50):

    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    cursor.execute(
        """
        SELECT id, customer_name, game_name, price, created_at
        FROM orders
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,)
    )

    rows = cursor.fetchall()
    connection.close()
    return rows


# =========================================================
# حلقة التنبيهات
# =========================================================

async def alert_loop(
    app
):

    await asyncio.sleep(
        60
    )

    while True:

        try:

            await check_price_alerts(
                app
            )

        except Exception as error:

            print(
                "ALERT LOOP ERROR:",
                repr(error)
            )

        await asyncio.sleep(
            172800
        )


# =========================================================
# الأزرار
# =========================================================

# Rental catalog: days and prices in thousands of IQD.
RENTALS = [
('Ghost of Yotei Complete Edition','5',10,9,20,13,15,9),
('Ghost of Tsushima Director’s Cut','45',20,5,60,10,30,5),
('Onimusha: Way of the Sword','5',10,9,20,13,15,9),
('God of War Ragnarok','45',20,5,30,10,20,5),
('Resident Evil 4 Gold Edition','45',15,5,30,10,20,5),
('Resident Evil 2 + DLC','45',15,5,30,10,20,5),
('Resident Evil 3','45',15,5,30,10,20,5),
('Resident Evil Requiem Deluxe','5',20,9,30,13,30,9),
('Reanimal','5',10,5,20,10,15,5),
('Little Nightmares III','45',10,5,20,9,15,5),
('Pragmata','5',20,9,30,13,30,9),
('Crimson Desert','5',20,9,30,13,30,9),
('Call of Duty — مجموعة غير محددة الاسم','45',20,9,30,13,30,9),
('Call of Duty WWII + MW2 Campaign + MW Remastered','45',15,5,30,9,20,5),
('Call of Duty Modern Warfare','45',20,5,30,10,20,5),
('Alan Wake II Deluxe','5',20,5,30,10,20,5),
('Hollow Knight + Silksong','45',15,5,30,9,20,5),
('The Last of Us Part II Remastered','5',15,5,30,9,20,5),
('Battlefield 6','5',10,9,20,13,15,9),
('Resident Evil 7 + Village Gold','45',15,5,30,10,20,5),
('Mortal Shell II','5',10,9,20,13,15,9),
('The First Berserker Khazan','5',15,9,30,13,20,9),
('Sekiro','45',15,5,30,9,20,5),
('Resonance: A Plague Tale Legacy','5',10,9,20,13,15,9),
('STALKER 2','5',10,9,20,13,15,9),
('Ninja Gaiden 4','5',15,9,30,13,20,9),
('Silent Hill f','5',20,9,30,13,30,9),
('Death Stranding 2','5',10,9,20,13,15,9),
('007 First Light','5',10,9,20,13,15,9),
('Call of Duty Black Ops III Chronicles','45',15,5,30,10,20,5),
('Cyberpunk 2077','45',20,5,60,10,30,5),
('Mafia The Old Country','5',20,9,30,13,30,9),
('Dying Light The Beast','5',20,9,30,13,30,9),
('Black Myth Wukong','5',10,9,20,13,15,9),
('Split Fiction','5',10,9,20,13,15,9),
('Metal Gear Solid Delta','5',20,9,30,13,30,9),
('Call of Duty Black Ops 7','45',15,5,30,10,20,5),
('Call of Duty Black Ops 6','45',15,5,30,10,20,5),
('Call of Duty Modern Warfare III','45',15,5,30,10,20,5),
('Call of Duty Modern Warfare II','45',15,5,30,10,20,5),
('Forza Horizon 5','5',10,5,20,10,15,5),
('Silent Hill Townfall','5',10,9,20,13,15,9),
('Wolverine','5',10,9,20,13,15,9),
('The Blood of Dawnwalker','5',10,9,20,13,15,9),
('Call of Duty Modern Warfare 4','5',10,13,15,17,15,12),
('Phantom Blade Zero','5',10,13,15,17,15,12),
('Horizon Forbidden West','45',15,5,30,10,20,5),
('Borderlands 4','5',15,5,30,10,20,5),
('Assassin’s Creed IV Black Flag','5',10,9,20,13,15,9),
('Assassin’s Creed Mirage Deluxe','45',20,5,30,7,30,7),
('Assassin’s Creed Shadows','5',20,9,30,13,30,9),
('Clair Obscur Expedition 33','5',10,9,20,13,15,9),
('Grand Theft Auto VI','5',20,20,30,30,30,25),
]

HIDDEN_RENTALS = set()
# Extra rental copies keep their own stable physical catalog ID.
RENTAL_ACCOUNT_PARENTS = {}

RENTAL_BUNDLE_NAME = "بكج إيجار الألعاب"
RENTAL_BUNDLE_ROW = (RENTAL_BUNDLE_NAME, "45", 30, 10, 0, 0, 30, 10)
RENTAL_BUNDLE_GAMES = [
    "Assassin’s Creed IV: Black Flag",
    "Assassin’s Creed Origins",
    "Assassin’s Creed III Remastered",
    "Borderlands: Game of the Year Edition",
    "Assassin’s Creed Odyssey",
    "Mass Effect: Andromeda",
    "BioShock Legacy Collection",
    "Assassin’s Creed Valhalla",
    "Marvel’s Spider-Man: Miles Morales",
    "Diablo II: Resurrected",
    "Prototype Biohazard Bundle",
    "The Elder Scrolls V: Skyrim Special Edition",
    "Borderlands 3",
    "The Witcher 3: Wild Hunt",
    "Hogwarts Legacy",
    "Diablo IV: Lord of Hatred",
    "Horizon Forbidden West",
    "Assassin’s Creed Mirage",
    "Baldur’s Gate 3",
    "Cyberpunk 2077",
    "Tiny Tina’s Wonderlands",
    "Fallout 4",
    "Marvel’s Spider-Man Remastered",
    "Horizon Zero Dawn Remastered",
    "Minecraft",
    "Dragon Age: The Veilguard",
    "The Elder Scrolls IV: Oblivion Remastered",
    "Assassin’s Creed Shadows",
    "Planet Coaster: Console Edition",
    "Saints Row: The Third Remastered",
    "Borderlands 4"
]


RENTAL_BUNDLE_2_NAME = "بكج إيجار الألعاب ٢"
RENTAL_BUNDLE_2_ROW = (RENTAL_BUNDLE_2_NAME, "45", 30, 10, 0, 0, 30, 10)
RENTAL_BUNDLE_2_GAMES = [
    "Phantom Blade Zero",
    "Tiny Tina’s Wonderlands: Chaotic Great Edition",
    "Ace Combat 7: Skies Unknown",
    "Watch Dogs: Legion",
    "Ghostrunner",
    "Deus Ex: Mankind Divided",
    "Final Fantasy VII Remake",
    "Prey",
    "The King of Fighters XIV",
    "Control Ultimate Edition",
    "Battlefield 1",
    "Bloodborne",
    "Marvel’s Spider-Man: Game of the Year Edition",
    "Uncharted: Legacy of Thieves Collection",
    "Ghost of Tsushima",
    "Yakuza Kiwami 2",
    "Red Dead Redemption 2",
    "Elden Ring",
    "Batman: Arkham Collection",
    "Assassin’s Creed Syndicate",
    "Horizon Forbidden West",
    "Star Wars Jedi: Fallen Order",
    "Resident Evil 2",
    "Resident Evil 3",
    "Death Stranding"
]
RENTAL_BUNDLE_TITLES = {
    RENTAL_BUNDLE_NAME: RENTAL_BUNDLE_GAMES,
    RENTAL_BUNDLE_2_NAME: RENTAL_BUNDLE_2_GAMES,
}


def rental_is_bundle(i):
    return 0 <= i < len(RENTALS) and RENTALS[i][0] in RENTAL_BUNDLE_TITLES


def rental_bundle_pending(c, i, slot):
    if not rental_is_bundle(i):
        return False
    return any(c.execute(
        f"SELECT 1 FROM {table} WHERE game=? AND status='pending' "
        "AND CASE WHEN option=2 THEN 's' ELSE 'p' END=? LIMIT 1",
        (i, slot),
    ).fetchone() for table in ('loyalty_orders', 'coupon_requests'))


def install_rental_bundle(row=RENTAL_BUNDLE_ROW, key="rental-bundle-listing-2026-12-17", number=1):
    # Append after the persisted catalog to keep every existing game ID stable.
    import json
    with sqlite3.connect(DB_FILE, timeout=15) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS store_migrations (name TEXT PRIMARY KEY)")
        if c.execute("SELECT 1 FROM store_migrations WHERE name=?", (key,)).fetchone():
            return
        if any(item[0] == row[0] for item in RENTALS):
            return
        i = len(RENTALS)
        occupied = c.execute("SELECT 1 FROM rental_catalog WHERE id>=? LIMIT 1", (i,)).fetchone()
        if occupied or any(c.execute(f"SELECT 1 FROM {table} WHERE game=? LIMIT 1", (i,)).fetchone()
                           for table in ('rentals','rental_delivery','rental_customers','loyalty_orders','coupon_requests')):
            print(f"SA STORE RENTAL BUNDLE {number}: catalog ID conflict; not added", flush=True)
            return
        c.execute("INSERT INTO rental_catalog VALUES(?,?,0)", (i, json.dumps(row, ensure_ascii=False)))
        c.executemany("INSERT INTO rentals(game,slot,state,ends) VALUES(?,?,'free',0)", [(i, 'p'), (i, 's')])
        c.execute("INSERT INTO store_migrations VALUES(?)", (key,))
    RENTALS.append(row)
    print(f"SA STORE RENTAL BUNDLE {number}: listing created; PS4/PS5; primary and secondary; 30 days; 10000 IQD", flush=True)

def catalog_load():
    import json
    with sqlite3.connect(DB_FILE) as c:
        c.execute('CREATE TABLE IF NOT EXISTS rental_catalog (id INTEGER PRIMARY KEY, payload TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0)')
        c.execute('CREATE TABLE IF NOT EXISTS bot_audience (uid INTEGER PRIMARY KEY)')
        c.execute('CREATE TABLE IF NOT EXISTS rental_account_parents (game INTEGER PRIMARY KEY, parent INTEGER NOT NULL CHECK(game != parent))')
        RENTAL_ACCOUNT_PARENTS.clear()
        for i,payload,hidden in c.execute('SELECT id,payload,hidden FROM rental_catalog ORDER BY id'):
            row=tuple(json.loads(payload))
            if i==len(RENTALS): RENTALS.append(row)
            elif i<len(RENTALS): RENTALS[i]=row
            if hidden: HIDDEN_RENTALS.add(i)
        for game, parent in c.execute('SELECT game,parent FROM rental_account_parents'):
            if 0 <= parent < game < len(RENTALS) and not rental_is_bundle(parent):
                RENTAL_ACCOUNT_PARENTS[game] = parent


def rental_group_root(i):
    return RENTAL_ACCOUNT_PARENTS.get(i, i)


def rental_group_members(i, visible=True):
    root = rental_group_root(i)
    members = [root] + sorted(k for k, v in RENTAL_ACCOUNT_PARENTS.items() if v == root)
    return [k for k in members if 0 <= k < len(RENTALS) and (not visible or k not in HIDDEN_RENTALS)]


def rental_is_multi(i):
    return len(rental_group_members(i, visible=False)) > 1


def rental_public_ids():
    return [i for i in range(len(RENTALS))
            if rental_group_root(i) == i and rental_group_members(i)]


def rental_search_normalize(text):
    q = store_help_normalize(text)
    aliases = (
        (r'\b(?:سبايدر\s?مان|سبيدر\s?مان|spiderman)\b', 'spider man'),
        (r'\b(?:ريزدنت|رزدنت|ريزيدنت)(?:\s+ايفل)?\b', 'resident evil'),
        (r'\b(?:سايلنت|سيلنت)\s+هيل\b', 'silent hill'),
        (r'\b(?:قوست|غوست|كوست|شبح)\b', 'ghost'),
        (r'\b(?:كود|cod)\b', 'call of duty'),
        (r'\b(?:قراند|جراند|غراند|gta)\b', 'grand theft auto'),
        (r'\b(?:والفرين|وولفرين|ولفرين|وولفيرين)\b', 'wolverine'),
        (r'\b(?:اونيموشا|اونموشا)\b', 'onimusha'),
        (r'\b(?:ريانيمل|ري انمل|ريانيمل)\b', 'reanimal'),
        (r'\b(?:فورزا)\b', 'forza'),
        (r'\b(?:باتلفيلد|باتل فيلد|bf)\b', 'battlefield'),
        (r'\b(?:فانتوم بليد|فانتوم بلايد)\b', 'phantom blade'),
        (r'\b(?:اساسن كريد|اساسنز كريد|اساسين كريد|اساسنز)\b', 'assassin creed'),
        (r'\b(?:الدن رينك|الدن رينغ|الدن رينج|الدن رنج)\b', 'elden ring'),
        (r'\b(?:فيفا)\b', 'fc'),
        (r'\b(?:بكجات|باكج|بكج)\b', 'بكج'),
        (r"\bassassin s\b", 'assassin'),
        (r"\bmarvel s\b", 'marvel'),
    )
    for pattern, replacement in aliases:
        q = re.sub(pattern, replacement, q)
    roman = {'i':'1','ii':'2','iii':'3','iv':'4','v':'5','vi':'6','vii':'7','viii':'8','ix':'9','x':'10'}
    return ' '.join(roman.get(word, word) for word in q.split())


def rental_search_rank(needle, title):
    title = rental_search_normalize(title)
    if needle == title:
        return 0
    if ' ' + needle + ' ' in ' ' + title + ' ':
        return 1
    words = title.split()
    if all(w in words or (len(w) >= 3 and not w.isdecimal() and any(v.startswith(w) for v in words)) for w in needle.split()):
        return 2
    return None


def rental_search_matches(text):
    needle = rental_search_normalize(text)
    if not needle or not any(ch.isalpha() for ch in needle) or len(needle) < 2:
        return []
    found = []
    for i in rental_public_ids():
        name = rental_group_name(i)
        rank = rental_search_rank(needle, name)
        if rank is not None:
            found.append((rank, i, name, False))
        elif rental_is_bundle(i):
            # A bundle match is clearly marked, never presented as a standalone rental.
            contained = [game for game in RENTAL_BUNDLE_TITLES[name] if rental_search_rank(needle, game) is not None]
            if contained:
                found.append((3, i, name, True))
    return sorted(found)


async def rental_search_reply(update, context, text):
    prompt = context.user_data.get("rental_search_prompt")
    message = update.message
    if not prompt or not message or update.effective_chat.type != "private" or message.chat.id != prompt[0]:
        return False
    # Accept a plain name after pressing Search or a reply to its prompt.
    if message.reply_to_message and not is_reply_to_rental_prompt(message, prompt[1]):
        return False
    context.user_data.pop("rental_search_prompt", None)
    rows = [
        [InlineKeyboardButton("🔎 بحث عن لعبة ثانية", callback_data="rent:search")],
        [InlineKeyboardButton("⬅️ رجوع لقائمة الإيجار", callback_data="rent:list:0")],
    ]
    if time.monotonic() > prompt[2]:
        body = "انتهت مهلة البحث. اضغط بحث عن لعبة ثانية."
    elif len(text) > 100 or not any(ch.isalpha() for ch in text):
        body = "اكتب اسم اللعبة فقط (بالعربي أو الإنكليزي)."
    else:
        matches = rental_search_matches(text)
        if matches:
            body = "🔎 نتائج البحث بقسم الإيجار\nاختار اللعبة حتى تشوف الأسعار والمدد وحالة الحساب.\n🟢 كلاهما متاح | 🟡 أحدهما متاح | 🔴 غير متاح"
            if len(matches) > 12:
                body += "\nأول 12 نتيجة؛ اكتب اسم أدق حتى تضيق البحث."
            result_rows = []
            for _, i, name, in_bundle in matches[:12]:
                label = f"{name} (ضمن البكج)" if in_bundle else name
                result_rows.append([InlineKeyboardButton(f"{rental_group_status(i)} {label}", callback_data=f"rent:game:{i}")])
            rows = result_rows + rows
        else:
            body = "❌ ما لكيت لعبة مطابقة بقسم الإيجار. جرّب جزء من الاسم أو الاسم بالإنكليزي."
    await message.reply_text(body, reply_markup=InlineKeyboardMarkup(rows))
    return True


def rental_public_page(i):
    ids = rental_public_ids()
    root = rental_group_root(i)
    return ids.index(root) // 10 if root in ids else 0


def rental_account_label(i):
    if rental_is_multi(i) and i == rental_group_root(i):
        return RENTALS[i][0] + " — حساب 1"
    return RENTALS[i][0]


def rental_group_name(i):
    return RENTALS[rental_group_root(i)][0]


def rental_copy_add(parent, expected_count):
    """Append a held copy, or link an exact existing account-N row. Never reassign old records."""
    import json
    root = rental_group_root(parent)
    if not 0 <= root < len(RENTALS) or rental_is_bundle(root):
        return None
    copies = rental_group_members(root, visible=False)
    if len(copies) != expected_count or len(copies) >= 20:
        return None
    with sqlite3.connect(DB_FILE, timeout=15) as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT COUNT(*) FROM rental_account_parents WHERE parent=?", (root,)).fetchone()[0] != expected_count - 1:
            return None
        number = len(copies) + 1
        name = RENTALS[root][0]
        aliases = {name.casefold() + " - حساب " + str(number), name.casefold() + " — حساب " + str(number)}
        existing = [i for i, row in enumerate(RENTALS) if i not in copies and row[0].strip().casefold() in aliases]
        if existing:
            if len(existing) != 1 or existing[0] <= root or rental_is_multi(existing[0]) or rental_is_bundle(existing[0]):
                return None
            i = existing[0]
            if RENTALS[i][1] != RENTALS[root][1]:
                return None
            c.execute("INSERT INTO rental_account_parents VALUES(?,?)", (i, root))
            linked = True
        else:
            i = len(RENTALS)
            if c.execute("SELECT 1 FROM rental_catalog WHERE id>=? LIMIT 1", (i,)).fetchone():
                return None
            if any(c.execute(f"SELECT 1 FROM {table} WHERE game>=? LIMIT 1", (i,)).fetchone()
                   for table in ("rentals", "rental_delivery", "rental_customers", "loyalty_orders", "coupon_requests", "rental_watch", "rental_notices")):
                return None
            row = (name + f" — حساب {number}", *RENTALS[root][1:])
            c.execute("INSERT INTO rental_catalog VALUES(?,?,0)", (i, json.dumps(row, ensure_ascii=False)))
            c.executemany("INSERT INTO rentals(game,slot,state,ends) VALUES(?,?,'hold',0)", [(i, 'p'), (i, 's')])
            c.execute("INSERT INTO rental_account_parents VALUES(?,?)", (i, root))
            linked = False
    if not linked:
        RENTALS.append(row)
    RENTAL_ACCOUNT_PARENTS[i] = root
    return i, linked


def rental_multi_pending(c, i, slot):
    if not rental_is_multi(i):
        return False
    return any(c.execute(
        f"SELECT 1 FROM {table} WHERE game=? AND status='pending' "
        "AND CASE WHEN option=2 THEN 's' ELSE 'p' END=? LIMIT 1", (i, slot)
    ).fetchone() for table in ("loyalty_orders", "coupon_requests"))


def rental_group_available(i, slot):
    return any(rental_state(k, slot).startswith("🟢") and
               any(s == slot and days > 0 and price > 0 for s, days, price in (coupon_price(k,o) for o in range(3)))
               for k in rental_group_members(i))


def rental_group_status(i):
    p, s = (rental_group_available(i, slot) for slot in ("p", "s"))
    return "🟢" if p and s else "🟡" if p or s else "🔴"


def rental_group_offers(i, enabled=False, coupon=False, available_only=True):
    # Preserve the physical ID in every callback/order. Equivalent quotes appear once.
    options, seen = [], set()
    for k in rental_group_members(i):
        if available_only:
            available, _ = rental_duration_options(k)
        else:
            available = [(o, *coupon_price(k,o)) for o in range(3)]
        for o, slot, days, price in available:
            if days <= 0 or price <= 0:
                continue
            _, _, original, current = rental_offer_price(k, o, enabled)
            price = original if coupon else current
            key = (slot, days, price)
            if key in seen:
                continue
            seen.add(key)
            options.append((k, o, slot, days, original, price))
    return sorted(options, key=lambda v: (v[2] != "p", v[3], v[5], v[0]))


def catalog_save(i,row,hidden=0):
    import json
    with sqlite3.connect(DB_FILE) as c:
        c.execute('INSERT OR REPLACE INTO rental_catalog VALUES(?,?,?)',(i,json.dumps(row,ensure_ascii=False),hidden))
    if i==len(RENTALS): RENTALS.append(tuple(row))
    else: RENTALS[i]=tuple(row)
    if hidden: HIDDEN_RENTALS.add(i)
    else: HIDDEN_RENTALS.discard(i)

async def audience_track(update,context):
    if update.effective_chat and update.effective_chat.type=='private' and update.effective_user:
        with sqlite3.connect(DB_FILE) as c:
            c.execute('INSERT OR IGNORE INTO bot_audience VALUES(?)',(update.effective_user.id,))

async def catalog_input(update,context):
    from telegram.ext import ApplicationHandlerStop
    if str(update.effective_user.id)!=str(ADMIN_CHAT_ID): return
    pending=context.user_data.get('catalog_input')
    if not pending: return
    m=update.message
    if not m: return
    action,i=pending
    if action=='broadcast':
        if update.effective_chat.type != 'private':
            return
        if not (m.text or m.photo):
            await m.reply_text('أرسل نص أو صورة مع وصف.'); raise ApplicationHandlerStop
        context.user_data['broadcast_draft']=(m.chat_id,m.message_id)
        context.user_data.pop('catalog_input',None)
        await m.reply_text('راجع رسالتك أعلاه. ما ينرسل الإعلان إلا بعد التأكيد.', reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton('تأكيد الإرسال للجميع', callback_data=f'cat:send:{m.message_id}'),
            InlineKeyboardButton('إلغاء', callback_data=f'cat:bcancel:{m.message_id}'),
        ]]))
        raise ApplicationHandlerStop
    try:
        if action=='add':
            name,platform,values=m.text.split('|'); name=name.strip(); platform=platform.strip()
        else:
            name,platform=RENTALS[i][:2]; values=m.text
        if name in RENTAL_BUNDLE_TITLES:
            raise ValueError('البكج إله سعر ومدة ثابتة.')
        nums=list(map(int,values.split()))
        if len(nums)!=6 or not name or len(name)>100 or platform not in ('5','45') or any(n<=0 or n>10000 for n in nums): raise ValueError()
        if action=='edit' and nums[::2]!=list(RENTALS[i][2::2]):
            with sqlite3.connect(DB_FILE) as c:
                if any(c.execute(f"SELECT 1 FROM {t} WHERE game=? AND status='pending'",(i,)).fetchone() for t in ('loyalty_orders','coupon_requests')): raise ValueError('يوجد طلب معلق؛ لا تغير المدد قبل مراجعته')
        catalog_save(i,(name,platform,*nums),int(i in HIDDEN_RENTALS))
    except Exception as e:
        await m.reply_text('صيغة غير صالحة أو تعذر الحفظ. '+(str(e) if isinstance(e,ValueError) else ''))
        raise ApplicationHandlerStop
    context.user_data.pop('catalog_input',None)
    await m.reply_text('تم الحفظ',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('إدارة التأجير',callback_data='rent:admin:0')]]))
    raise ApplicationHandlerStop

async def catalog_callback(query,context):
    if str(query.from_user.id)!=str(ADMIN_CHAT_ID):
        await query.answer('غير مصرح',show_alert=True); return
    parts=query.data.split(':'); action=parts[1]
    back=InlineKeyboardMarkup([[InlineKeyboardButton('إلغاء / رجوع',callback_data='cat:cancel')]])
    if action in ('broadcast', 'send', 'bcancel') and query.message.chat.type != 'private':
        await query.answer('النشر الجماعي متاح بالخاص فقط.', show_alert=True)
        return
    if action in ('send', 'bcancel') and (action == 'send' or len(parts) > 2):
        draft = context.user_data.get('broadcast_draft')
        if not draft or parts[2:] != [str(draft[1])] or draft[0] != query.message.chat.id:
            await query.answer('هذي المعاينة قديمة. افتح «نشر جماعي» وراجع الإعلان الحالي.', show_alert=True)
            return
    await query.answer()
    if action=='bcancel':
        context.user_data.pop('catalog_input', None)
        context.user_data.pop('broadcast_draft', None)
        await query.edit_message_text('تم إلغاء الإعلان.', reply_markup=InlineKeyboardMarkup([[broadcast_menu_button()]]))
        return
    if action=='cancel':
        context.user_data.pop('catalog_input',None); context.user_data.pop('broadcast_draft',None)
        await rental_handler(query,'rent:admin:0',context); return
    if action=='send':
        draft=context.user_data.pop('broadcast_draft',None)
        if not draft: return
        with sqlite3.connect(DB_FILE) as c: users=c.execute('SELECT uid FROM bot_audience').fetchall()
        await query.edit_message_text('جاري الإرسال...')
        ok=failed=0
        for (uid,) in users:
            try:
                await context.bot.copy_message(uid,*draft); ok+=1
            except Exception: failed+=1
            await asyncio.sleep(.06)
        await query.message.reply_text(f'تم الإرسال: {ok}\nتعذر: {failed}')
        return
    if action=='broadcast':
        context.user_data.pop('broadcast_draft', None)
        context.user_data['catalog_input']=(action,0)
        await query.edit_message_text('أرسل نص الإعلان أو صورة ويا وصف، وبعدين راجع المعاينة قبل التأكيد.',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('إلغاء', callback_data='cat:bcancel')]]))
        return
    i=int(parts[2]) if len(parts)>2 else len(RENTALS)
    if action=='delete':
        await query.edit_message_text('تأكيد إخفاء '+RENTALS[i][0]+' من قائمة الزبائن؟',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('تأكيد',callback_data=f'cat:hide:{i}')],[InlineKeyboardButton('إلغاء',callback_data='cat:cancel')]])); return
    if action=='hide':
        with sqlite3.connect(DB_FILE) as c:
            busy=c.execute("SELECT 1 FROM rentals WHERE game=? AND state!='free'",(i,)).fetchone() or any(c.execute(f"SELECT 1 FROM {t} WHERE game=? AND status='pending'",(i,)).fetchone() for t in ('loyalty_orders','coupon_requests'))
        if busy: await query.edit_message_text('لا يمكن حذف لعبة لها إيجار أو طلب معلق.',reply_markup=back); return
        catalog_save(i,RENTALS[i],1)
        await query.edit_message_text('تم إخفاء اللعبة مع حفظ سجلها.',reply_markup=back); return
    if action=='restore':
        catalog_save(i,RENTALS[i]); await query.edit_message_text('تمت إعادة اللعبة.',reply_markup=back); return
    if action in ('add','edit'):
        context.user_data['catalog_input']=(action,i)
        hint='المدة والسعر بالألف لكل خيار: أساسي أول، أساسي ثاني، ثانوي.\nمثال: 10 9 20 13 15 9'
        if action=='add': hint+='\nأرسل بهذا الشكل: اسم اللعبة | 5 أو 45 | 10 9 20 13 15 9'
        else: hint+='\nالحالي: '+' '.join(map(str,RENTALS[i][2:]))
        await query.edit_message_text(hint,reply_markup=back)


def rental_state(i, slot):
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute('SELECT state, ends FROM rentals WHERE game=? AND slot=?',(i,slot)).fetchone()
        pending = bool(row and row[0]=='free' and (rental_bundle_pending(c,i,slot) or rental_multi_pending(c,i,slot)))
    if pending: return '🟡 بانتظار مراجعة طلب'
    if not row: return '🟡 بانتظار تأكيد التوفر'
    if row[0]=='free': return '🟢 متوفر'
    if row[0] not in ('active','download','hold'): return '🟡 بانتظار تأكيد التوفر'
    if row[0]=='download': return '🟠 مؤجر — بانتظار تسجيل الدخول' if rental_is_bundle(i) else '🟠 مؤجر — جاري التحميل'
    if row[0]=='hold': return '🔴 غير متوفر'
    remaining = math.ceil((row[1]-datetime.now(timezone.utc).timestamp())/3600)
    if remaining<=0: return '🟡 بانتظار تأكيد التوفر'
    return f'🔴 مؤجر — التوفر المتوقع بعد {remaining//24} يوم و{remaining%24} ساعة'

def rental_set(i,slot,state,days=0):
    ends = datetime.now(timezone.utc).timestamp()+days*86400 if state=='active' else 0
    with sqlite3.connect(DB_FILE) as c:
        c.execute('INSERT OR REPLACE INTO rentals(game,slot,state,ends) VALUES(?,?,?,?)',(i,slot,state,ends))
        if state=='free':
            c.execute('DELETE FROM rental_delivery WHERE game=? AND slot=?',(i,slot))
            c.execute('DELETE FROM rental_customers WHERE game=? AND slot=?',(i,slot))

def rental_customer(i,slot):
    with sqlite3.connect(DB_FILE) as c:
        row=c.execute('SELECT customer FROM rental_customers WHERE game=? AND slot=?',(i,slot)).fetchone()
    return row[0] if row else 'غير مسجل'

async def rental_admin_notice_once(bot, i, slot, ends, kind):
    if not ADMIN_CHAT_ID or not 0 <= i < len(RENTALS) or slot not in ("p", "s"):
        return
    if kind == "end" and (not isinstance(ADMIN_CHAT_ID, int) or ADMIN_CHAT_ID <= 0):
        return  # Never put renter details in a group or channel.

    def current():
        with sqlite3.connect(DB_FILE) as c:
            return c.execute("""
                SELECT rc.customer, d.uid
                FROM rentals r
                LEFT JOIN rental_customers rc ON rc.game=r.game AND rc.slot=r.slot
                LEFT JOIN rental_delivery d ON d.game=r.game AND d.slot=r.slot
                WHERE r.game=? AND r.slot=? AND r.ends=? AND r.state='active'
                  AND NOT EXISTS (
                    SELECT 1 FROM rental_notices n
                    WHERE n.game=r.game AND n.slot=r.slot AND n.ends=r.ends AND n.kind=?
                  )
            """, (i, slot, ends, kind)).fetchone()

    record = current()
    if record is None:
        return
    label = "الأساسي" if slot == "p" else "الثانوي"
    text = f"⏰ {rental_account_label(i)} — {label}: متبقي أقل من 24 ساعة."
    kwargs = {}
    if kind == "end":
        stored, uid = record
        customer = " ".join((stored or "").split())
        uid = uid if isinstance(uid, int) and uid > 0 else None
        if uid and (not customer or customer.isdecimal()):
            try:
                chat = await bot.get_chat(uid, read_timeout=5, connect_timeout=5)
                customer = " ".join(rental_order_display_name(chat).split())
            except Exception:
                pass
            if current() != record:
                return  # A different rental, extension or cleared slot superseded this notice.
        if customer.isdecimal():
            customer = ""
        text = (f"⏰ انتهى إيجار {rental_account_label(i)} — {label}\n"
                f"الزبون: {customer[:120] or 'الاسم مو مسجل'}\n\n"
                "راسل الزبون حتى يحذف حساب الإيجار من جهازه قبل ما تتيح الحساب من جديد.")
        if uid:
            target = f"tg://user?id={uid}"
        elif re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", customer):
            target = "https://t.me/" + customer[1:]
        else:
            target = None
        if target:
            kwargs["reply_markup"] = InlineKeyboardMarkup([[InlineKeyboardButton("💬 راسل الزبون", url=target)]])
    try:
        await bot.send_message(ADMIN_CHAT_ID, text, **kwargs)
    except Exception as e:
        print("RENTAL ADMIN NOTICE:", type(e).__name__)
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("INSERT OR IGNORE INTO rental_notices VALUES(?,?,?,?)", (i, slot, ends, kind))


async def rental_notice_loop(application):
    while True:
        try:
            now = datetime.now(timezone.utc).timestamp()
            with sqlite3.connect(DB_FILE) as c:
                watches = c.execute("SELECT w.game,w.slot,w.user FROM rental_watch w").fetchall()
                active = c.execute("SELECT game,slot,ends FROM rentals WHERE state='active' AND ends<=?", (now+86400,)).fetchall()
            for i,slot,user in watches:
                if not 0 <= i < len(RENTALS) or not rental_group_available(i,slot): continue
                try:
                    await application.bot.send_message(user, f'🔔 {rental_group_name(i)} — {"الأساسي" if slot=="p" else "الثانوي"} متوفر الآن!\nللطلب: {ORDER_URL}')
                except Exception as e:
                    print('RENTAL WATCH:', type(e).__name__)
                    if type(e).__name__ != 'Forbidden': continue
                with sqlite3.connect(DB_FILE) as c:
                    c.execute('DELETE FROM rental_watch WHERE game=? AND slot=? AND user=?',(i,slot,user))
            for i,slot,ends in active:
                await rental_admin_notice_once(application.bot, i, slot, ends, 'end' if ends <= now else 'day')
        except Exception as e:
            print('RENTAL NOTICE LOOP:',type(e).__name__)
        await asyncio.sleep(30)


def coupon_db():
    return sqlite3.connect(DB_FILE, timeout=15)

def coupon_price(i, option):
    r=RENTALS[i]
    return [('p',r[2],r[3]*1000),('p',r[4],r[5]*1000),('s',r[6],r[7]*1000)][option]

# Each offer is tied to the signed-off duration and original price.
RENTAL_SALE_CAMPAIGN = "december-2026"
# Midnight starting 24 December in Iraq (UTC+3).
RENTAL_SALE_END_UTC = datetime(2026, 12, 23, 21, 0, tzinfo=timezone.utc)
RENTAL_SALE_END_LABEL = "آخر يوم للعرض: 23 ديسمبر (بتوقيت العراق)."
RENTAL_SALE_PRICES = {
    "Forza Horizon 5": ((10, 5, 3), (20, 10, 7), (15, 5, 3)),
    "Silent Hill Townfall": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "Wolverine": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "The Blood of Dawnwalker": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "Call of Duty Modern Warfare 4": ((10, 13, 6), (15, 17, 9), (15, 12, 6)),
    "Phantom Blade Zero": ((10, 13, 6), (15, 17, 9), (15, 12, 6)),
    "Horizon Forbidden West": ((15, 5, 3), (30, 10, 7), (20, 5, 3)),
    "Borderlands 4": ((15, 5, 3), (30, 10, 7), (20, 5, 3)),
    "Mortal Shell II": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "The First Berserker Khazan": ((15, 9, 6), (30, 13, 9), (20, 9, 6)),
    "Sekiro": ((15, 5, 3), (30, 9, 6), (20, 5, 3)),
    "Resonance: A Plague Tale Legacy": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "Silent Hill f": ((20, 9, 6), (30, 13, 9), (30, 9, 6)),
    "Death Stranding 2": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
    "Assassin’s Creed Mirage Deluxe": (None, (30, 7, 5), (30, 7, 5)),
    "Clair Obscur Expedition 33": ((10, 9, 6), (20, 13, 9), (15, 9, 6)),
}


def rental_sale_expired():
    return datetime.now(timezone.utc) >= RENTAL_SALE_END_UTC


def rental_sale_enabled(connection):
    if rental_sale_expired():
        return False
    row = connection.execute("SELECT enabled FROM rental_sale_state WHERE campaign=?", (RENTAL_SALE_CAMPAIGN,)).fetchone()
    return row is None or row[0] == 1


def rental_offer_price(i, option, enabled):
    slot, days, original = coupon_price(i, option)
    if enabled and not rental_is_bundle(i):
        offers = RENTAL_SALE_PRICES.get(RENTALS[i][0])
        deal = offers[option] if offers else None
        if deal and (days, original) == (deal[0], deal[1] * 1000) and 0 < deal[2] * 1000 < original:
            return slot, days, original, deal[2] * 1000
        if days > 0 and original > 1000:
            # Apply 30% to other options, then round down to whole thousands.
            reduced = max(1000, (original * 70 // 100_000) * 1000)
            return slot, days, original, reduced
    return slot, days, original, original


def has_rental_sale(i, enabled):
    return enabled and any((price := rental_offer_price(i, o, enabled))[2] > price[3] for o in range(3))


def rental_price_label(original, current):
    if current < original:
        return f"🔥 {current:,} دينار (بدل {original:,})"
    return f"{current:,} دينار"


# Time-limited, one-time announcement. Only the existing private bot audience,
# and only when the live catalog contains at least one enabled sale.
RENTAL_ANNOUNCEMENT_ID = "december-2026-year-end-poster"
RENTAL_ANNOUNCEMENT_END = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)


async def send_year_end_sale_announcement(application):
    import base64
    from pathlib import Path
    from telegram.error import BadRequest, Forbidden, RetryAfter

    if datetime.now(timezone.utc) >= RENTAL_ANNOUNCEMENT_END:
        return
    try:
        banner = base64.b64decode(Path(__file__).with_name("rental_year_end.png.b64").read_bytes(), validate=True)
        if not banner.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Not a PNG")
    except (OSError, ValueError):
        print("SA STORE YEAR END ANNOUNCEMENT: banner unavailable", flush=True)
        return

    caption = ("🔥 خصومات نهاية السنة على كل ألعاب الإيجار في SA STORE!\n"
               "العروض لغاية 23 ديسمبر بتوقيت العراق.\n"
               "شوف الألعاب والأسعار من الزر أدناه.\n"
               "أيام التحميل لا تحتسب من مدة الإيجار.")
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🎮 شوف الخصومات", callback_data="rent:sale:0")]])
    with coupon_db() as c:
        c.execute("BEGIN IMMEDIATE")
        enabled = rental_sale_enabled(c)
        if not any(has_rental_sale(i, enabled) for i in range(len(RENTALS)) if i not in HIDDEN_RENTALS):
            return
        new_run = c.execute("INSERT OR IGNORE INTO rental_announcement_runs VALUES(?)", (RENTAL_ANNOUNCEMENT_ID,)).rowcount
        if new_run:
            c.execute(
                "INSERT INTO rental_announcement_recipients SELECT ?,uid,'pending' "
                "FROM rental_announcement_recipients WHERE campaign=? AND uid>0",
                (RENTAL_ANNOUNCEMENT_ID, RENTAL_SALE_CAMPAIGN),
            )

    while datetime.now(timezone.utc) < RENTAL_ANNOUNCEMENT_END:
        with coupon_db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not rental_sale_enabled(c):
                break
            row = c.execute("SELECT uid FROM rental_announcement_recipients WHERE campaign=? AND state='pending' ORDER BY uid LIMIT 1", (RENTAL_ANNOUNCEMENT_ID,)).fetchone()
            if not row:
                break
            uid = row[0]
            # Record the attempt before Telegram is contacted. After a crash or
            # ambiguous transport failure, never risk sending the same ad again.
            c.execute("UPDATE rental_announcement_recipients SET state='sending' WHERE campaign=? AND uid=?", (RENTAL_ANNOUNCEMENT_ID, uid))

        result = "uncertain"
        for retry in range(3):
            if datetime.now(timezone.utc) >= RENTAL_ANNOUNCEMENT_END:
                result = "pending"
                break
            try:
                await application.bot.send_photo(chat_id=uid, photo=banner, caption=caption, reply_markup=markup)
                result = "sent"
                break
            except RetryAfter as error:
                delay = error.retry_after
                delay = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                if retry == 2 or datetime.now(timezone.utc) + timedelta(seconds=delay+1) >= RENTAL_ANNOUNCEMENT_END:
                    result = "rate_limited"
                    break
                await asyncio.sleep(max(1, delay+1))
                with coupon_db() as c:
                    if not rental_sale_enabled(c):
                        result = "pending"
                        break
            except (BadRequest, Forbidden):
                result = "failed"
                break
            except Exception:
                break
        with coupon_db() as c:
            c.execute("UPDATE rental_announcement_recipients SET state=? WHERE campaign=? AND uid=?", (result, RENTAL_ANNOUNCEMENT_ID, uid))
        await asyncio.sleep(.15)

    with coupon_db() as c:
        counts = dict(c.execute("SELECT state,COUNT(*) FROM rental_announcement_recipients WHERE campaign=? GROUP BY state", (RENTAL_ANNOUNCEMENT_ID,)))
    print("SA STORE YEAR END ANNOUNCEMENT: " + ", ".join(f"{key}={counts.get(key,0)}" for key in ("sent","failed","rate_limited","pending","uncertain","sending")), flush=True)


def coupon_discount(price, kind, value):
    return min(price, price*value//100 if kind=='percent' else value)

async def coupon_create(update, context):
    if str(update.effective_user.id)!=str(ADMIN_CHAT_ID): return
    try:
        uid,kind,value=context.args
        uid=int(uid); value=int(value)
        if uid<=0 or kind not in ('percent','fixed') or not 0<value<=(100 if kind=='percent' else 1000000): raise ValueError()
    except (ValueError,TypeError):
        await update.message.reply_text('الاستخدام: /coupon 123456789 percent 10\nأو /coupon 123456789 fixed 2000'); return
    import secrets
    code='SA-'+secrets.token_hex(6).upper()
    with coupon_db() as c:
        c.execute('INSERT INTO coupons(code,uid,kind,value,status) VALUES(?,?,?,?,?)',(code,uid,kind,value,'available'))
    label=f'{value}%' if kind=='percent' else f'{value:,} دينار'
    try:
        await context.bot.send_message(uid,f'🎁 كوبون خاص من SA STORE\n{code}\nخصم {label}\nبدون انتهاء — مرة واحدة لألعاب الإيجار فقط.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🎟️ كوبوناتي',callback_data='cp:mine')]]))
        result='تم إرسال الكوبون'
    except Exception:
        result='تم إنشاء الكوبون لكن تعذر إرساله؛ يظهر للزبون في كوبوناتي بعد تشغيل البوت.'
    await update.message.reply_text(f'{result}\n{code}')

def rental_order_display_name(user):
    import unicodedata
    username = getattr(user, "username", None)
    if username and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        return "@" + username
    name = getattr(user, "full_name", None)
    if not name:
        name = " ".join(x for x in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if x)
    name = " ".join("".join(c for c in name if not unicodedata.category(c).startswith("C")).split())
    return name[:120] or str(user.id)


def save_rental_order_customer(connection, kind, order_id, user):
    connection.execute("INSERT OR REPLACE INTO rental_order_customer_names VALUES(?,?,?,?)",
                       (kind, order_id, user.id, rental_order_display_name(user)))


def stored_rental_order_name(connection, kind, order_id, uid):
    row = connection.execute("SELECT display_name FROM rental_order_customer_names WHERE kind=? AND order_id=? AND uid=?",
                             (kind, order_id, uid)).fetchone()
    return row[0] if row else None


async def fetch_legacy_rental_order_name(kind, order_id, bot):
    sql = ("SELECT uid FROM coupon_requests WHERE id=? AND status='pending'" if kind == "cp" else
           "SELECT uid FROM loyalty_orders WHERE id=? AND status='pending'")
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute(sql, (order_id,)).fetchone()
        if not row:
            return None
        uid = row[0]
        name = stored_rental_order_name(c, kind, order_id, uid)
    if name:
        return uid, name
    try:
        user = await bot.get_chat(uid, read_timeout=5, connect_timeout=5)
        return uid, rental_order_display_name(user)
    except Exception:
        return uid, str(uid)


def rental_duration_options(i):
    states = {slot: rental_state(i, slot) for slot in ("p", "s")}
    options = []
    for option in range(3):
        slot, days, price = coupon_price(i, option)
        if states[slot].startswith("🟢") and days > 0 and price > 0:
            options.append((option, slot, days, price))
    return options, states


def no_rental_duration_text(i, states):
    print(f"SA STORE RENTAL MENU: no available duration for catalog item {i}", flush=True)
    return (
        f"{RENTALS[i][0]}\n"
        "ماكو مدة إيجار متاحة لهاللعبة هسه. حدّث الحالة أو فعّل تنبيه التوفر من صفحة اللعبة.\n"
        f"الأساسي: {states['p']}\nالثانوي: {states['s']}"
    )


async def show_rental_order_menu(query, msg, rows):
    await query.answer()
    markup = InlineKeyboardMarkup(rows)
    if query.message.text is None:
        await query.message.reply_text(msg, reply_markup=markup)
    else:
        await query.edit_message_text(msg, reply_markup=markup)


async def coupon_handler(query, context):
    p=query.data.split(':'); action=p[1]; uid=query.from_user.id
    admin=str(uid)==str(ADMIN_CHAT_ID)
    def b(t,d): return [InlineKeyboardButton(t,callback_data=d)]
    async def show(msg,rows):
        await show_rental_order_menu(query, msg, rows)
    if action in ('admin','revoke','approve','reject') and not admin:
        await query.answer('غير مصرح',show_alert=True); return
    if action in ('mine','admin'):
        page=max(0,int(p[2])) if len(p)>2 else 0
        with coupon_db() as c:
            rows=c.execute('SELECT code,uid,kind,value,status FROM coupons '+('' if admin and action=='admin' else 'WHERE uid=? ')+ 'ORDER BY rowid DESC LIMIT 11 OFFSET ?', (page*10,) if admin and action=='admin' else (uid,page*10)).fetchall()
        buttons=[]; lines=['🎟️ إدارة الكوبونات' if action=='admin' else '🎟️ كوبوناتي']
        if action=='admin': lines.append('إنشاء: /coupon ID percent 10 أو /coupon ID fixed 2000')
        for code,owner,kind,value,status in rows[:10]:
            label=f'{value}%' if kind=='percent' else f'{value:,} دينار'
            lines.append(f'{code} | {label} | '+{'available':'متاح','pending':'محجوز','used':'مستخدم','revoked':'ملغى'}[status]+(f' | {owner}' if action=='admin' else ''))
            if action=='admin' and status in ('available','pending'): buttons.append(b('إلغاء '+code,'cp:revoke:'+code))
            if action=='admin' and status=='pending':
                with coupon_db() as c: req=c.execute("SELECT id FROM coupon_requests WHERE code=? AND status='pending'",(code,)).fetchone()
                if req: buttons.append(b('عرض الطلب '+str(req[0]),'cp:review:'+str(req[0])))
            if action=='mine' and status=='available': buttons.append(b('استخدام '+code,'cp:games:'+code+':0'))
        if page: buttons.append(b('السابق',f'cp:{action}:{page-1}'))
        if len(rows)>10: buttons.append(b('التالي',f'cp:{action}:{page+1}'))
        buttons.append(b('رجوع','rent:list:0')); await show('\n'.join(lines),buttons); return
    if action=='review':
        if not admin: await query.answer('غير مصرح',show_alert=True); return
        with coupon_db() as c: r=c.execute('SELECT id,uid,game,option,price,discount,status FROM coupon_requests WHERE id=?',(int(p[2]),)).fetchone()
        if not r: await query.answer('غير موجود'); return
        rid,owner,i,o,price,discount,status=r; slot,days,_=coupon_price(i,o)
        await show(f'طلب {rid}\nزبون {owner}\n{RENTALS[i][0]} — {slot} — {days} يوم\nالسعر {price:,}\nالخصم {discount:,}\nالمطلوب {price-discount:,} دينار\n{status}',[b('موافقة بعد الدفع','cp:approve:'+str(rid)),b('رفض','cp:reject:'+str(rid)),b('رجوع','cp:admin')]); return
    if action in ('approve','reject','revoke'):
        display = await fetch_legacy_rental_order_name("cp", int(p[2]), context.bot) if action == 'approve' else None
        with coupon_db() as c:
            c.execute('BEGIN IMMEDIATE')
            if action=='revoke':
                c.execute("UPDATE coupons SET status='revoked' WHERE code=? AND status IN ('available','pending')",(p[2],)); c.execute("UPDATE coupon_requests SET status='rejected' WHERE code=? AND status='pending'",(p[2],)); owner=None
            else:
                r=c.execute("SELECT r.code,r.uid,r.game,r.option FROM coupon_requests r JOIN coupons c ON c.code=r.code WHERE r.id=? AND r.status='pending' AND c.status='pending'",(int(p[2]),)).fetchone()
                if not r: await query.answer('الطلب غير فعال',show_alert=True); return
                code,owner,i,o=r; slot,days,_=coupon_price(i,o)
                if action=='approve':
                    state=c.execute('SELECT state FROM rentals WHERE game=? AND slot=?',(i,slot)).fetchone()
                    if not state or state[0]!='free': await query.answer('الحساب غير متوفر',show_alert=True); return
                    c.execute("INSERT OR REPLACE INTO rentals VALUES(?,?,'download',0)",(i,slot))
                    c.execute('INSERT OR REPLACE INTO rental_delivery VALUES(?,?,?,?)',(i,slot,owner,'waiting'))
                    c.execute('INSERT OR REPLACE INTO rental_customers VALUES(?,?,?)',(i,slot,display[1] if display and display[0] == owner else str(owner)))
                c.execute('UPDATE coupons SET status=? WHERE code=?',('used' if action=='approve' else 'available',code)); c.execute('UPDATE coupon_requests SET status=? WHERE id=?',('approved' if action=='approve' else 'rejected',int(p[2])))
        if owner:
            try: await context.bot.send_message(owner,'تم قبول طلب الإيجار. أرسل صورة باركود تسجيل الدخول من جهازك هنا.' if action=='approve' else 'تم رفض الطلب، كوبونك متاح مجدداً.')
            except Exception: pass
        await show('تم تنفيذ العملية',[b('إدارة الكوبونات','cp:admin')]); return
    code=p[2]
    with coupon_db() as c: coupon=c.execute("SELECT kind,value FROM coupons WHERE code=? AND uid=? AND status='available'",(code,uid)).fetchone()
    if not coupon: await query.answer('الكوبون غير متاح لك',show_alert=True); return
    kind,value=coupon
    if action=='games':
        ids = rental_public_ids()
        page=max(0,min(int(p[3]),max(0,(len(ids)-1)//10))); rows=[b(rental_group_name(i),f'cp:options:{code}:{i}') for i in ids[page*10:page*10+10]]
        if page: rows.append(b('السابق',f'cp:games:{code}:{page-1}'))
        if (page+1)*10<len(ids): rows.append(b('التالي',f'cp:games:{code}:{page+1}'))
        await show('اختار اللعبة',rows+[b('رجوع','cp:mine')]); return
    i=int(p[3]);
    if not 0<=i<len(RENTALS) or (i in HIDDEN_RENTALS and not (action=='options' and rental_group_members(i))): await query.answer('خيار غير صالح'); return
    if action=='options' and rental_is_multi(i):
        root = rental_group_root(i)
        offers = rental_group_offers(root, coupon=True)
        rows = [b(f'{"أساسي" if slot=="p" else "ثانوي"} {days} يوم — {price-coupon_discount(price,kind,value):,} دينار',
                  f'cp:request:{code}:{k}:{o}') for k, o, slot, days, _, price in offers]
        await show(rental_group_name(root)+'\n'+('اختار مدة الإيجار والسعر بعد خصم الكوبون. الكوبون ما ينضاف فوق تخفيضات الإيجار.' if rows else 'ماكو مدة متاحة حاليا.'),
                   rows+[b('🔄 تحديث الحالة',f'cp:options:{code}:{root}'),b('رجوع',f'cp:games:{code}:{rental_public_page(root)}')]); return
    if action=='options':
        options, states = rental_duration_options(i)
        if not options:
            await show(no_rental_duration_text(i, states), [
                b('🔄 تحديث الحالة', query.data),
                b('رجوع', f'cp:games:{code}:{i//10}'),
            ]); return
        rows = [b(f'{"أساسي" if slot=="p" else "ثانوي"} {days} يوم — {price-coupon_discount(price,kind,value):,} دينار',
                  f'cp:request:{code}:{i}:{o}') for o, slot, days, price in options]
        await show(RENTALS[i][0]+'\nاختار مدة الإيجار والسعر بعد خصم الكوبون. الكوبون ما ينضاف فوق تخفيضات الإيجار.',rows+[b('شوف سعر العرض بدون كوبون',f'rent:game:{i}'),b('رجوع',f'cp:games:{code}:{i//10}')]); return
    if action=='request':
        o=int(p[4]);
        if o not in range(3): await query.answer('خيار غير صالح'); return
        slot,days,price=coupon_price(i,o); discount=coupon_discount(price,kind,value)
        if days <= 0 or price <= 0: await query.answer('خيار غير صالح',show_alert=True); return
        with coupon_db() as c:
            c.execute('BEGIN IMMEDIATE')
            state=c.execute('SELECT state FROM rentals WHERE game=? AND slot=?',(i,slot)).fetchone()
            if not state or state[0]!='free': await query.answer('غير متوفر',show_alert=True); return
            if rental_bundle_pending(c,i,slot) or rental_multi_pending(c,i,slot): await query.answer('أكو طلب لهذا الحساب قيد المراجعة. حدّث الخيارات.',show_alert=True); return
            changed=c.execute("UPDATE coupons SET status='pending' WHERE code=? AND uid=? AND status='available'",(code,uid)).rowcount
            if not changed: await query.answer('الكوبون محجوز أو مستخدم',show_alert=True); return
            rid=c.execute("INSERT INTO coupon_requests(code,uid,game,option,price,discount,status) VALUES(?,?,?,?,?,?,'pending')",(code,uid,i,o,price,discount)).lastrowid
            save_rental_order_customer(c, "cp", rid, query.from_user)
        try: await context.bot.send_message(ADMIN_CHAT_ID,f'طلب كوبون جديد #{rid}\n{rental_account_label(i)}\nالمطلوب {price-discount:,} دينار',reply_markup=InlineKeyboardMarkup([b('عرض الطلب',f'cp:review:{rid}')]))
        except Exception: pass
        instruction, payment_rows = payment_checkout_options('cp', rid)
        await show(f'تم تسجيل الطلب #{rid}\nالمطلوب {price-discount:,} دينار\n{instruction}\nالكوبون محجوز حتى الموافقة أو الرفض.',payment_rows+[b('كوبوناتي','cp:mine')]); return
    await query.answer('خيار غير صالح')


async def loyalty_handler(query, context):
    p=query.data.split(':'); action=p[1]; uid=query.from_user.id
    def b(t,d): return [InlineKeyboardButton(t,callback_data=d)]
    async def show(msg,rows):
        await show_rental_order_menu(query, msg, rows)
    if action in ('admin','review','approve','reject') and str(uid)!=str(ADMIN_CHAT_ID):
        await query.answer('غير مصرح',show_alert=True); return
    if action=='mine':
        with coupon_db() as c:
            r=c.execute('SELECT count FROM loyalty WHERE uid=?',(uid,)).fetchone()
        n=r[0] if r else 0
        await show(f'🎁 مكافآت SA STORE\n{n}/3 إيجارات\n'+('🟩'*n+'⬜'*(3-n))+f'\nباقي {3-n} إيجار للحصول على خصم 10%\nالإيجارات بالكوبون لا تحتسب.',[b('كوبوناتي','cp:mine'),b('رجوع','rent:list:0')]); return
    if action=='admin':
        page=max(0,int(p[2])) if len(p)>2 else 0
        with coupon_db() as c: orders=c.execute("SELECT id,uid FROM loyalty_orders WHERE status='pending' ORDER BY id LIMIT 11 OFFSET ?",(page*10,)).fetchall()
        rows=[b(f'طلب #{rid} — {owner}',f'lo:review:{rid}') for rid,owner in orders[:10]]
        if page: rows.append(b('السابق',f'lo:admin:{page-1}'))
        if len(orders)>10: rows.append(b('التالي',f'lo:admin:{page+1}'))
        await show('طلبات الإيجار — أكد بعد استلام المبلغ الظاهر في الطلب فقط',rows+[b('رجوع','rent:list:0')]); return
    if action in ('review','approve','reject'):
        rid=int(p[2]); reward=None
        display = await fetch_legacy_rental_order_name("lo", rid, context.bot) if action == 'approve' else None
        with coupon_db() as c:
            c.execute('BEGIN IMMEDIATE')
            r=c.execute('SELECT uid,game,option,price,status FROM loyalty_orders WHERE id=?',(rid,)).fetchone()
            if not r or r[4]!='pending': await query.answer('الطلب غير فعال',show_alert=True); return
            owner,i,o,price,_=r; slot,days,_=coupon_price(i,o)
            if action=='approve':
                state=c.execute('SELECT state FROM rentals WHERE game=? AND slot=?',(i,slot)).fetchone()
                if not state or state[0]!='free': await query.answer('الحساب غير متوفر',show_alert=True); return
                c.execute("INSERT OR REPLACE INTO rentals VALUES(?,?,'download',0)",(i,slot))
                c.execute('INSERT OR REPLACE INTO rental_delivery VALUES(?,?,?,?)',(i,slot,owner,'waiting'))
                c.execute('INSERT OR REPLACE INTO rental_customers VALUES(?,?,?)',(i,slot,display[1] if display and display[0] == owner else str(owner)))
                c.execute("UPDATE loyalty_orders SET status='approved' WHERE id=?",(rid,))
                c.execute('INSERT INTO loyalty(uid,count) VALUES(?,1) ON CONFLICT(uid) DO UPDATE SET count=count+1',(owner,))
                n=c.execute('SELECT count FROM loyalty WHERE uid=?',(owner,)).fetchone()[0]
                if n>=3:
                    import secrets
                    reward='SA-'+secrets.token_hex(6).upper()
                    c.execute("INSERT INTO coupons VALUES(?,?,'percent',10,'available')",(reward,owner))
                    c.execute('UPDATE loyalty SET count=count-3 WHERE uid=?',(owner,))
            elif action=='reject': c.execute("UPDATE loyalty_orders SET status='rejected' WHERE id=?",(rid,))
        if action=='review':
            await show(f'طلب #{rid}\nزبون {owner}\n{RENTALS[i][0]} — {slot} — {days} يوم\nالمطلوب {price:,} دينار',[b('تأكيد بعد الدفع',f'lo:approve:{rid}'),b('رفض',f'lo:reject:{rid}'),b('رجوع','lo:admin')]); return
        try:
            await context.bot.send_message(owner,('تم قبول إيجارك. أرسل صورة باركود تسجيل الدخول من جهازك هنا.') if action=='approve' else 'تم رفض طلب الإيجار.')
            if reward: await context.bot.send_message(owner,f'🎁 أكملت 3 إيجارات! حصلت على خصم 10%\n{reward}\nبدون انتهاء — مرة واحدة.',reply_markup=InlineKeyboardMarkup([b('كوبوناتي','cp:mine')]))
        except Exception as e: print('LOYALTY NOTICE',type(e).__name__)
        await show('تم تنفيذ العملية',[b('طلبات الإيجار','lo:admin')]); return
    if action in ('options','request'):
        i=int(p[2]);
        if not 0<=i<len(RENTALS) or (i in HIDDEN_RENTALS and not (action=='options' and rental_group_members(i))): await query.answer('خيار غير صالح'); return
        if action=='options' and rental_is_multi(i):
            root = rental_group_root(i)
            with coupon_db() as c:
                enabled = rental_sale_enabled(c)
            offers = rental_group_offers(root, enabled)
            rows = [b(f'{"أساسي" if slot=="p" else "ثانوي"} {days} يوم — {rental_price_label(original,price)}',
                      f'lo:request:{k}:{o}:{days}:{price}') for k,o,slot,days,original,price in offers]
            await show(rental_group_name(root)+'\n'+('اختار مدة الإيجار' if rows else 'ماكو مدة متاحة حاليا.'),
                        rows+[b('🔄 تحديث الحالة',f'lo:options:{root}'),b('رجوع',f'rent:game:{root}')]); return
        if action=='options':
            options, states = rental_duration_options(i)
            if not options:
                await show(no_rental_duration_text(i, states), [
                    b('🔄 تحديث الحالة', f'lo:options:{i}'),
                    b('🔔 صفحة اللعبة وتنبيه التوفر', f'rent:game:{i}'),
                ]); return
            with coupon_db() as c:
                enabled = rental_sale_enabled(c)
            rows = []
            for o, slot, days, _ in options:
                _, _, original, current = rental_offer_price(i, o, enabled)
                rows.append(b(f'{"أساسي" if slot=="p" else "ثانوي"} {days} يوم — {rental_price_label(original, current)}',
                              f'lo:request:{i}:{o}:{days}:{current}'))
            msg = RENTALS[i][0]+ ('\nاختار أساسي لو ثانوي' if rental_is_bundle(i) else '\nاختار مدة الإيجار')
            if any(rental_offer_price(i, o, enabled)[2] > rental_offer_price(i, o, enabled)[3] for o, _, _, _ in options):
                msg += '\n' + RENTAL_SALE_END_LABEL
            await show(msg,rows+[b('رجوع',f'rent:game:{i}')]); return
        o=int(p[3]);
        if o not in range(3): await query.answer('خيار غير صالح'); return
        with coupon_db() as c:
            c.execute('BEGIN IMMEDIATE')
            slot,days,_,price=rental_offer_price(i,o,rental_sale_enabled(c))
            if p[4:] != [str(days), str(price)] or days <= 0 or price <= 0:
                c.rollback()
                await show('حدّث خيارات الإيجار حتى تشوف السعر والمدة الحالية.',[b('عرض السعر الحالي',f'lo:options:{i}'),b('رجوع',f'rent:game:{i}')])
                return
            state=c.execute('SELECT state FROM rentals WHERE game=? AND slot=?',(i,slot)).fetchone()
            if not state or state[0]!='free': await query.answer('غير متوفر',show_alert=True); return
            old=c.execute("SELECT id FROM loyalty_orders WHERE uid=? AND game=? AND option=? AND status='pending'",(uid,i,o)).fetchone()
            if old: await query.answer('عندك طلب قيد المراجعة',show_alert=True); return
            if rental_bundle_pending(c,i,slot) or rental_multi_pending(c,i,slot): await query.answer('أكو طلب لهذا الحساب قيد المراجعة. حدّث الخيارات.',show_alert=True); return
            rid=c.execute("INSERT INTO loyalty_orders(uid,game,option,price,status) VALUES(?,?,?,?,'pending')",(uid,i,o,price)).lastrowid
            save_rental_order_customer(c, "lo", rid, query.from_user)
        try: await context.bot.send_message(ADMIN_CHAT_ID,f'طلب إيجار جديد #{rid}\n{rental_account_label(i)}\n{price:,} دينار',reply_markup=InlineKeyboardMarkup([b('عرض الطلب',f'lo:review:{rid}')]))
        except Exception: pass
        instruction, payment_rows = payment_checkout_options('lo', rid)
        await show(f'تم تسجيل طلب #{rid}\nالمطلوب {price:,} دينار\n{instruction}',payment_rows+[b('مكافآتي','lo:mine'),b('رجوع','rent:list:0')]); return
    await query.answer('خيار غير صالح')


RENTAL_PAYMENT_METHODS = {
    "zain": ("زين كاش", "SA_PAY_ZAIN_CASH"),
    "qi": ("كي كارد", "SA_PAY_QI_CARD"),
    "asia": ("رصيد آسيا", "SA_PAY_ASIACELL"),
    "fib": ("FIB", "SA_PAY_FIB"),
}


def valid_payment_destination(value, method):
    import unicodedata
    digits = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in value)
    compact = re.sub(r"[\s-]+", "", digits).upper()
    if not compact:
        return ""
    if re.fullmatch(r"\+?[0-9]{8,15}", compact):
        return compact
    if method == "fib" and re.fullmatch(r"IQ[0-9]{2}[A-Z0-9]{15,25}", compact):
        return compact
    raise ValueError("Invalid payment destination")


def configured_rental_payments():
    with sqlite3.connect(DB_FILE) as c:
        overrides = dict(c.execute("SELECT method,destination FROM rental_payment_config"))
    result = {}
    for key, (label, env) in RENTAL_PAYMENT_METHODS.items():
        try:
            number = valid_payment_destination(overrides.get(key, os.getenv(env, "")), key)
        except ValueError:
            continue
        if number:
            result[key] = (label, number)
    return result


def store_asia_amount(base):
    # Every 1,000 Asia credit returns 900 on conversion; round up to whole thousands.
    return ((base + 899) // 900) * 1000


def subscription_asia_amount(plan, duration, base):
    if plan == ULTIMATE_PROMO_PLAN:
        return ULTIMATE_PROMO_ASIA_PRICES.get(duration, store_asia_amount(base))
    return store_asia_amount(base)


def store_asia_quote(kind, order_id):
    if kind != "gp":
        return None
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute(
            "SELECT q.asia_amount,o.plan,o.duration,o.state,o.method,o.proof,"
            "EXISTS(SELECT 1 FROM rental_payment_choices p WHERE p.kind='gp' AND p.order_id=o.id AND p.uid=o.uid) "
            "FROM store_asia_payment_quotes q LEFT JOIN game_pass_orders o ON o.id=q.order_id "
            "WHERE q.order_id=?", (order_id,)
        ).fetchone()
    if not row:
        return None
    amount, plan, duration, state, method, proof, prior_choice = row
    # Old untouched promo orders show the lower current quote. Transfer details
    # are never repriced once a payment method or proof has been recorded.
    if plan == ULTIMATE_PROMO_PLAN and state == "awaiting_payment" and method is None and proof is None and not prior_choice:
        return min(amount, ULTIMATE_PROMO_ASIA_PRICES.get(duration, amount))
    return amount


def freeze_unselected_promo_asia_quote(conn, order_id, uid):
    # Atomically save the displayed lower amount before showing transfer details.
    for duration, amount in ULTIMATE_PROMO_ASIA_PRICES.items():
        conn.execute(
            "UPDATE store_asia_payment_quotes SET asia_amount=? "
            "WHERE order_id=? AND asia_amount>? AND EXISTS ("
            "SELECT 1 FROM game_pass_orders o WHERE o.id=? AND o.uid=? AND o.plan=? AND o.duration=? "
            "AND o.state='awaiting_payment' AND o.method IS NULL AND o.proof IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM rental_payment_choices p WHERE p.kind='gp' AND p.order_id=o.id AND p.uid=o.uid))",
            (amount, order_id, amount, order_id, uid, ULTIMATE_PROMO_PLAN, duration),
        )


def payment_method_amount(kind, order_id, method, base):
    return (store_asia_quote(kind, order_id) or base) if method == "asia" else base


def payment_checkout_options(kind, order_id):
    options = configured_rental_payments()
    gp_order = game_pass_order_get(order_id) if kind == "gp" else None
    blocked_asia = kind == "gp" and (pubg_order_player(order_id) is not None or (gp_order and gp_plan_without_asia(gp_order[2])))
    if blocked_asia:
        options = {key: value for key, value in options.items() if key != "asia"}
        if not options:
            return "الدفع لهالطلب مو متاح هسه. تواصل ويه الإدارة.", [[InlineKeyboardButton("💬 تواصل ويه الإدارة", url=ORDER_URL)]]
    if not options:
        return f"تواصل ويه الإدارة للدفع: {ORDER_URL}", [[InlineKeyboardButton("📸 إرسال إثبات الدفع", callback_data=f"payproof:{kind}:{order_id}")]]
    asia_total = store_asia_quote(kind, order_id) if "asia" in options else None
    return "💳 اختار طريقة الدفع حتى يطلعلك رقم التحويل:", [
        [InlineKeyboardButton(f"{label} — {asia_total:,}" if key == "asia" and asia_total else label,
                              callback_data=f"paymethod:{kind}:{order_id}:{key}")]
        for key, (label, _) in options.items()
    ]


def payment_admin_markup():
    active = configured_rental_payments()
    rows = []
    for key, (label, _) in RENTAL_PAYMENT_METHODS.items():
        status = f"ينتهي بـ {active[key][1][-4:]}" if key in active else "متوقف"
        rows.append([InlineKeyboardButton(f"{label}: {status}", callback_data=f"paycfg:edit:{key}")])
    rows.append([InlineKeyboardButton("رجوع", callback_data="rent:admin:0")])
    return InlineKeyboardMarkup(rows)


async def payment_admin_command(update, context):
    if update.effective_chat.type != "private" or str(update.effective_user.id) != str(ADMIN_CHAT_ID):
        return
    context.user_data.pop("payment_config_input", None)
    await update.message.reply_text("اختار طريقة الدفع لتعديل رقم الاستلام:", reply_markup=payment_admin_markup())


async def payment_admin_callback(query, context, data):
    if query.message.chat.type != "private" or str(query.from_user.id) != str(ADMIN_CHAT_ID):
        await query.answer("غير مصرح", show_alert=True)
        return
    await query.answer()
    if data == "paycfg:menu":
        await query.edit_message_text("اختار طريقة الدفع لتعديل رقم الاستلام:", reply_markup=payment_admin_markup())
        return
    key = data.removeprefix("paycfg:edit:")
    if not data.startswith("paycfg:edit:") or key not in RENTAL_PAYMENT_METHODS:
        return
    label = RENTAL_PAYMENT_METHODS[key][0]
    prompt = await query.message.reply_text(
        f"ردّ برقم الاستلام المخصص للتحويل عبر {label}. اكتب «إيقاف» لتعطيل الطريقة. "
        "الرقم راح يظهر للزبون؛ لا ترسل رمز تحقق أو معلومات البطاقة السرية.",
        reply_markup=ForceReply(),
    )
    context.user_data["payment_config_input"] = (key, prompt.message_id)


async def store_admin_text_inputs(update, context):
    await trade_board_input(update, context)
    await pubg_player_input(update, context)
    await steam_catalog_input(update, context)
    await subscription_delivery_input(update, context)
    await subscription_price_input(update, context)
    await payment_admin_input(update, context)


async def payment_admin_input(update, context):
    pending = context.user_data.get("payment_config_input")
    if (not pending or update.effective_chat.type != "private" or
            str(update.effective_user.id) != str(ADMIN_CHAT_ID) or
            not is_reply_to_rental_prompt(update.message, pending[1])):
        return
    key = pending[0]
    value = update.message.text.strip()
    try:
        number = "" if value in ("إيقاف", "ايقاف") else valid_payment_destination(value, key)
        if not number and value not in ("إيقاف", "ايقاف"):
            raise ValueError("Empty destination")
    except ValueError:
        await update.message.reply_text("الرقم مو بصيغة مقبولة. ردّ على الرسالة الأصلية برقم الاستلام، أو اكتب «إيقاف».")
        raise ApplicationHandlerStop
    with sqlite3.connect(DB_FILE) as c:
        c.execute("INSERT INTO rental_payment_config VALUES(?,?) ON CONFLICT(method) DO UPDATE SET destination=excluded.destination", (key, number))
    context.user_data.pop("payment_config_input", None)
    await update.message.reply_text("انحفظ التعديل.", reply_markup=payment_admin_markup())
    raise ApplicationHandlerStop


def chosen_payment_method(kind, order_id, uid):
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute("SELECT method FROM rental_payment_choices WHERE kind=? AND order_id=? AND uid=?", (kind, order_id, uid)).fetchone()
    return row[0] if row and row[0] in RENTAL_PAYMENT_METHODS else None


GAME_PASS_ORDER_STATUS = {
    "awaiting_payment": "بانتظار التحويل", "review": "إثبات الدفع قيد المراجعة",
    "preparing": "جاري تجهيز الاشتراك", "delivered": "تم التسليم", "cancelled": "ملغى",
}
GAME_PASS_PREP_TIME = "تجهيز اشتراكك ياخذ تقريباً 30 دقيقة."


PS_PLUS_PLANS = {
    "essential": ("بلس عادي — Essential", 13, 26, 60),
    "extra": ("بلس اكسترا — Extra", 18, 41, 92),
    "deluxe": ("بلس ديلوكس — Deluxe", 20, 47, 108),
}
PS_TURKISH_CARDS = (
    (250, 9000), (500, 17000), (750, 25000), (1000, 33000),
    (1500, 49000), (2000, 65000), (3000, 97000), (4000, 129000),
)
PS_TURKISH_CARD_PLAN = "بطاقة PlayStation Store — تركي"
XBOX_TURKISH_CARD_PLAN = "بطاقة Xbox Store — تركي"
XBOX_TURKISH_CARDS = (
    (300, 12000),
    (500, 17000),
    (1000, 34000),
    (1500, 51000),
    (3000, 102000),
    (5000, 170000),
)
STORE_CARD_CATEGORIES = ("pscards:tr", "xbcards:tr")


def is_store_card(plan):
    return plan in (PS_TURKISH_CARD_PLAN, XBOX_TURKISH_CARD_PLAN)
SUBSCRIPTION_CATEGORIES = {
    "pscards:tr": "بطاقات PlayStation التركية",
    "xbcards:tr": "بطاقات Xbox التركية",
    "ultimate": "Game Pass Ultimate", "pc": "Game Pass PC", "core": "Xbox Game Pass Core",
    "psplus:essential": "PlayStation Plus Essential", "psplus:extra": "PlayStation Plus Extra",
    "psplus:deluxe": "PlayStation Plus Deluxe",
}


SUBSCRIPTIONS_MENU_TEXT = "🛒 اشتراكات SA STORE\nاختار اشتراك حتى تشوف المدد والأسعار."


def subscriptions_menu_rows():
    b = InlineKeyboardButton
    xbox = [[b(SUBSCRIPTION_CATEGORIES[key], callback_data=f"gpass:{key}")] for key in GAME_PASS_PRODUCTS]
    ps = [[b(SUBSCRIPTION_CATEGORIES[f"psplus:{key}"], callback_data=f"psplus:{key}")] for key in PS_PLUS_PLANS]
    return ultimate_promo_nav_rows("private") + xbox + ps + [
        [b("📋 طلباتي", callback_data="gpord:mine")],
        [b("⬅️ رجوع لاختيار المنصة", callback_data="platform:choose")],
    ]


async def subscriptions_command(update, context):
    message = update.effective_message
    if not message or update.effective_chat.type != "private":
        return
    await message.reply_text(SUBSCRIPTIONS_MENU_TEXT, reply_markup=InlineKeyboardMarkup(subscriptions_menu_rows()))


def subscription_offers(category=None, conn=None):
    from hashlib import sha256
    if conn is None:
        with sqlite3.connect(DB_FILE) as c:
            return subscription_offers(category, c)
    overrides = dict(conn.execute("SELECT offer, price FROM subscription_prices"))
    offers = {}
    def put(key, section, plan, duration, default):
        identity = sha256(f"{key}|{section}|{duration}".encode()).hexdigest()[:16]
        amount = overrides.get(identity, default)
        # Ultimate keeps its original callback token when its price has not changed.
        quoted = f"{section}|{duration}|{amount}" if key == "ultimate" else f"{key}|{section}|{duration}|{amount}"
        quote = sha256(quoted.encode()).hexdigest()[:16]
        offers[identity] = (quote, plan, duration, amount, key, default)
    for key, product in GAME_PASS_PRODUCTS.items():
        if category not in (None, key):
            continue
        for section, prices in product["sections"]:
            renewal = section.startswith("🔄")
            plan = SUBSCRIPTION_CATEGORIES[key]
            if key != "ultimate":
                plan += " — تجديد" if renewal else " — حساب جديد"
            for duration, raw_price in prices:
                put(key, section, plan, duration, int(raw_price.split()[0].replace(",", "")))
    for key, (title, month, quarter, year) in PS_PLUS_PLANS.items():
        key = f"psplus:{key}"
        if category not in (None, key):
            continue
        for duration, thousands in zip(("شهر", "3 أشهر", "12 شهر"), (month, quarter, year)):
            put(key, "UA", f"PlayStation Plus — {title} — أوكراني", duration, thousands * 1000)
    if category in (None, ULTIMATE_PROMO_CATEGORY) and ultimate_promo_active():
        for duration, price in ULTIMATE_PROMO_PRICES:
            identity = sha256(f"{ULTIMATE_PROMO_CATEGORY}|{duration}".encode()).hexdigest()[:16]
            quote = sha256(f"{ULTIMATE_PROMO_CATEGORY}|{duration}|{price}".encode()).hexdigest()[:16]
            offers[identity] = (quote, ULTIMATE_PROMO_PLAN, duration, price, ULTIMATE_PROMO_CATEGORY, price)
    if category in (None, "pscards:tr"):
        for amount_try, price_iqd in PS_TURKISH_CARDS:
            put("pscards:tr", "TR", PS_TURKISH_CARD_PLAN, f"{amount_try:,} ليرة تركية", price_iqd)
    if category in (None, "xbcards:tr"):
        for amount_try, price_iqd in XBOX_TURKISH_CARDS:
            put("xbcards:tr", "TR", XBOX_TURKISH_CARD_PLAN, f"{amount_try:,} ليرة تركية", price_iqd)
    return offers


def sale_preparation_text(plan):
    if plan in MOBILE_TOPUP_PLANS:
        return "راح تشحن الإدارة الباقة على آيدي اللاعب المسجل بالطلب."
    return "تجهيز بطاقتك ياخذ تقريباً 30 دقيقة." if is_store_card(plan) else GAME_PASS_PREP_TIME


def sale_order_status(plan, state):
    if plan in MOBILE_TOPUP_PLANS:
        return {"preparing": "جاري الشحن", "delivered": "تم الشحن"}.get(state, GAME_PASS_ORDER_STATUS[state])
    return "جاري تجهيز البطاقة" if is_store_card(plan) and state == "preparing" else GAME_PASS_ORDER_STATUS[state]


def subscription_order_ref(oid, plan):
    if plan == TRADE_GAMEPASS_PLAN:
        return f"TGP-{oid}"
    if plan == PUBG_TOPUP_PLAN:
        return f"#{oid}"
    if plan == LUDO_TOPUP_PLAN:
        return f"LD-{oid}"
    if plan == FREE_FIRE_TOPUP_PLAN:
        return f"FF-{oid}"
    if plan == PS_TURKISH_CARD_PLAN:
        return f"TR-{oid}"
    if plan == XBOX_TURKISH_CARD_PLAN:
        return f"XB-{oid}"
    return f"PS-{oid}" if plan.startswith("PlayStation Plus") else f"GP-{oid}"


def subscription_order_name(plan):
    return "Game Pass Ultimate — حساب جديد" if plan == "Game Pass Ultimate" else plan


def subscription_checkout_buttons(offers):
    rows = []
    for quote, plan, duration, amount, category, _ in offers.values():
        prefix = "تجديد" if plan.endswith(" — تجديد") else "حساب جديد" if category == "pc" else "اطلب"
        rows.append([InlineKeyboardButton(f"🛒 {prefix} {duration} — {amount:,} دينار", callback_data=f"gpord:buy:{quote}")])
    return rows


def subscription_orders_menu_buttons(query):
    buttons = [[InlineKeyboardButton("📋 طلباتي — الاشتراكات والبطاقات", callback_data="gpord:mine")]]
    if str(query.from_user.id) == str(ADMIN_CHAT_ID) and query.message.chat.type == "private":
        buttons.extend([
            [InlineKeyboardButton("⚙️ إدارة طلبات الاشتراكات والبطاقات", callback_data="gpord:admin")],
            [InlineKeyboardButton("💰 تعديل أسعار الاشتراكات والبطاقات", callback_data="subprice:menu")],
        ])
    return buttons


async def subscription_price_callback(query, context):
    if query.message.chat.type != "private" or not ADMIN_CHAT_ID or str(query.from_user.id) != str(ADMIN_CHAT_ID):
        await query.answer("غير مصرح", show_alert=True)
        return
    action, _, arg = query.data.removeprefix("subprice:").partition(":")
    b = InlineKeyboardButton
    if action == "menu":
        context.user_data.pop("subscription_price_input", None)
        context.user_data.pop("subscription_price_confirm", None)
        rows = [[b(title, callback_data=f"subprice:list:{category}")] for category, title in SUBSCRIPTION_CATEGORIES.items()
                if category != "xbcards:tr" or XBOX_TURKISH_CARDS]
        rows.append([b("⬅️ رجوع للإدارة", callback_data="gpord:admin")])
        await show_rental_order_menu(query, "💰 تعديل أسعار الاشتراكات والبطاقات\nاختار الاشتراك أو البطاقة حتى تشوف الأسعار.", rows)
        return
    if action == "list" and arg in SUBSCRIPTION_CATEGORIES:
        context.user_data.pop("subscription_price_input", None)
        context.user_data.pop("subscription_price_confirm", None)
        rows = []
        for identity, (_, plan, duration, amount, _, _) in subscription_offers(arg).items():
            kind = "تجديد · " if plan.endswith(" — تجديد") else "حساب جديد · " if arg == "pc" else ""
            rows.append([b(f"{kind}{duration} — {amount:,} دينار", callback_data=f"subprice:edit:{identity}")])
        rows.append([b("⬅️ رجوع", callback_data="subprice:menu")])
        await show_rental_order_menu(query, f"💰 {SUBSCRIPTION_CATEGORIES[arg]}\nاضغط على الخيار لتعديل سعره بالدينار العراقي.", rows)
        return
    if action == "edit":
        info = subscription_offers().get(arg)
        if not info:
            await query.answer("هذا الاشتراك مو متاح.", show_alert=True)
            return
        context.user_data.pop("subscription_price_confirm", None)
        await query.answer()
        _, plan, duration, amount, _, _ = info
        prompt = await query.message.reply_text(
            f"{subscription_order_name(plan)} — {duration}\nالسعر الحالي: {amount:,} دينار. ردّ على هالرسالة بالسعر الجديد بالدينار، مثلاً 22000.",
            reply_markup=ForceReply(),
        )
        context.user_data["subscription_price_input"] = (arg, prompt.message_id, amount)
        return
    if action == "save":
        pending = context.user_data.get("subscription_price_confirm")
        if not pending or pending[0] != arg:
            await query.answer("التأكيد قديم؛ افتح الاشتراك من جديد.", show_alert=True)
            return
        _, identity, expected, amount = pending
        with sqlite3.connect(DB_FILE) as c:
            c.execute("BEGIN IMMEDIATE")
            info = subscription_offers(conn=c).get(identity)
            valid = bool(info and info[3] == expected)
            if valid:
                c.execute(
                    "INSERT INTO subscription_prices(offer,price) VALUES(?,?) "
                    "ON CONFLICT(offer) DO UPDATE SET price=excluded.price", (identity, amount)
                )
        context.user_data.pop("subscription_price_confirm", None)
        if not valid:
            await query.answer("السعر تغيّر؛ راجعه وعدّله من جديد.", show_alert=True)
            return
        _, plan, duration, _, category, _ = info
        await show_rental_order_menu(
            query, f"✅ انحفظ السعر: {subscription_order_name(plan)} — {duration} — {amount:,} دينار.\nأسعار الطلبات السابقة ما تغيّرت.",
            [[b("رجوع للأسعار", callback_data=f"subprice:list:{category}")]]
        )
        return
    await query.answer("الخيار غير متاح.", show_alert=True)


async def subscription_price_input(update, context):
    pending = context.user_data.get("subscription_price_input")
    if (not pending or update.effective_chat.type != "private" or
            not ADMIN_CHAT_ID or str(update.effective_user.id) != str(ADMIN_CHAT_ID) or
            not is_reply_to_rental_prompt(update.message, pending[1])):
        return
    identity, _, expected = pending
    raw = update.message.text.strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
    if not re.fullmatch(r"[0-9]{1,7}|[0-9]{1,3}(?:[,٬][0-9]{3}){1,2}", raw):
        await update.message.reply_text("اكتب السعر بالدينار أرقام فقط، مثلاً 22000.")
        raise ApplicationHandlerStop
    amount = int(raw.replace(",", "").replace("٬", ""))
    info = subscription_offers().get(identity)
    if not 1 <= amount <= 10_000_000:
        await update.message.reply_text("اكتب مبلغ بين 1 و10,000,000 دينار.")
        raise ApplicationHandlerStop
    context.user_data.pop("subscription_price_input", None)
    if not info or info[3] != expected:
        await update.message.reply_text("السعر تغيّر. افتح قائمة تعديل الأسعار من جديد.")
        raise ApplicationHandlerStop
    from secrets import token_hex
    nonce = token_hex(8)
    context.user_data["subscription_price_confirm"] = (nonce, identity, expected, amount)
    _, plan, duration, _, category, _ = info
    await update.message.reply_text(
        f"{subscription_order_name(plan)} — {duration}\nالسعر الحالي: {expected:,} دينار\nالسعر الجديد: {amount:,} دينار\nالتغيير للطلبات الجديدة فقط.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ حفظ السعر", callback_data=f"subprice:save:{nonce}")],
            [InlineKeyboardButton("إلغاء", callback_data=f"subprice:list:{category}")],
        ]),
    )
    raise ApplicationHandlerStop


def subscription_delivery_state(oid):
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute("SELECT state FROM subscription_deliveries WHERE order_id=?", (oid,)).fetchone()
        return row[0] if row else None


async def subscription_delivery_callback(query, context):
    if (query.message.chat.type != "private" or not ADMIN_CHAT_ID or
            str(query.from_user.id) != str(ADMIN_CHAT_ID)):
        await query.answer("غير مصرح", show_alert=True)
        return
    action, _, value = query.data.removeprefix("subdeliver:").partition(":")
    b = InlineKeyboardButton
    if action == "write":
        raw_id, _, rev = value.partition(":")
        if not re.fullmatch(r"[1-9][0-9]{0,17}", raw_id):
            await query.answer("الطلب غير صالح.", show_alert=True)
            return
        oid = int(raw_id)
        order = game_pass_order_get(oid)
        if not order or order[2] in MOBILE_TOPUP_PLANS or order[5] != "preparing" or rev != str(order[8]) or subscription_delivery_state(oid):
            await query.answer("ما تگدر ترسل لهذا الطلب هسه. افتح تفاصيله من جديد.", show_alert=True)
            return
        context.user_data.pop("subscription_delivery_confirm", None)
        await query.answer()
        card = is_store_card(order[2])
        instructions = ("ردّ على هالرسالة بكود البطاقة وتعليمات الاسترداد إذا تحتاج."
                        if card else "ردّ بنص التسليم: كود الاشتراك، بيانات الحساب الجديد المخصص للزبون، أو تأكيد التجديد.")
        prompt = await query.message.reply_text(
            f"📦 إرسال {'البطاقة' if card else 'الاشتراك'} لصاحب طلب {subscription_order_ref(oid, order[2])}\n"
            f"{subscription_order_name(order[2])} — {order[3]}\n"
            f"{instructions}\nلا ترسل كلمة مرور حسابك الشخصي أو رمز تحقق. ما راح ينرسل شي للزبون إلا بعد تأكيدك.",
            reply_markup=ForceReply(),
        )
        context.user_data["subscription_delivery_input"] = (oid, order[8], prompt.message_id)
        return
    pending = context.user_data.get("subscription_delivery_confirm")
    if action != "send" or not pending or value != pending[0]:
        await query.answer("تأكيد الإرسال قديم؛ افتح الطلب من جديد.", show_alert=True)
        return
    _, oid, revision, draft_id, checksum = pending
    from hashlib import sha256
    draft = query.message.reply_to_message
    if (not draft or draft.message_id != draft_id or not draft.from_user or
            draft.from_user.id != query.from_user.id or not draft.text or len(draft.text) > 1500 or
            sha256(draft.text.encode()).hexdigest() != checksum):
        context.user_data.pop("subscription_delivery_confirm", None)
        await query.answer("نص التسليم غير متاح. افتح الطلب واكتبه من جديد.", show_alert=True)
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT uid,plan,duration FROM game_pass_orders WHERE id=? AND state='preparing' AND revision=?",
            (oid, revision),
        ).fetchone()
        claimed = bool(row and c.execute(
            "INSERT OR IGNORE INTO subscription_deliveries(order_id,state) VALUES (?,'sending')", (oid,)
        ).rowcount)
    context.user_data.pop("subscription_delivery_confirm", None)
    if not claimed:
        await query.answer("الطلب منتهي أو جاي ينرسل؛ افتح تفاصيله من جديد.", show_alert=True)
        return
    customer_uid, plan, duration = row
    ref = subscription_order_ref(oid, plan)
    ready_label = "بطاقتك جاهزة" if is_store_card(plan) else "اشتراكك جاهز"
    # Never save the delivery message body or include it in logs, confirmations, or the database.
    try:
        await context.bot.send_message(
            customer_uid, f"📦 {ready_label} — طلب {ref}\n{subscription_order_name(plan)} — {duration}\n\n{draft.text}",
            protect_content=True, disable_web_page_preview=True,
        )
    except (BadRequest, Forbidden):
        with sqlite3.connect(DB_FILE) as c:
            c.execute("DELETE FROM subscription_deliveries WHERE order_id=? AND state='sending'", (oid,))
        await show_rental_order_menu(query, "ما انرسلت الرسالة؛ تأكد إن الزبون ما حاجب البوت، أو سلّمه بالخاص.", [
            [b("رجوع للطلب", callback_data=f"gpord:review:{oid}")],
        ])
        return
    except Exception:
        with sqlite3.connect(DB_FILE) as c:
            c.execute("UPDATE subscription_deliveries SET state='uncertain' WHERE order_id=? AND state='sending'", (oid,))
        await show_rental_order_menu(query, "ما تأكدنا إذا وصلت رسالة التسليم. لا تعيد الإرسال؛ راجع ويه الزبون بالخاص قبل تأكيد التسليم.", [
            [b("رجوع للطلب", callback_data=f"gpord:review:{oid}")],
        ])
        return
    with sqlite3.connect(DB_FILE) as c:
        c.execute("UPDATE subscription_deliveries SET state='sent' WHERE order_id=? AND state='sending'", (oid,))
        c.execute("UPDATE game_pass_orders SET state='delivered',proof=NULL WHERE id=? AND revision=? AND state='preparing'", (oid, revision))
    removed = True
    try:
        await context.bot.delete_message(chat_id=query.message.chat.id, message_id=draft_id)
    except Exception:
        removed = False
    await show_rental_order_menu(query, f"✅ انرسل التسليم لصاحب طلب {ref} وتعلّم «تم التسليم»." +
                                 ("" if removed else "\nتگدر تحذف مسودة بيانات التسليم من محادثتك ويه البوت."), [
        [b("⬅️ رجوع للطلبات", callback_data="gpord:admin")],
    ])


async def subscription_delivery_input(update, context):
    pending = context.user_data.get("subscription_delivery_input")
    if (not pending or update.effective_chat.type != "private" or not ADMIN_CHAT_ID or
            str(update.effective_user.id) != str(ADMIN_CHAT_ID) or
            not is_reply_to_rental_prompt(update.message, pending[2])):
        return
    if not update.message.text.strip() or len(update.message.text) > 1500:
        await update.message.reply_text("أرسل نص التسليم برسالة وحدة لا تتجاوز 1500 حرف.")
        raise ApplicationHandlerStop
    oid, revision, _ = pending
    order = game_pass_order_get(oid)
    context.user_data.pop("subscription_delivery_input", None)
    if not order or order[5] != "preparing" or order[8] != revision or subscription_delivery_state(oid):
        await update.message.reply_text("الطلب مو بانتظار التسليم. افتح تفاصيله من جديد.")
        raise ApplicationHandlerStop
    from secrets import token_hex
    nonce = token_hex(8)
    from hashlib import sha256
    checksum = sha256(update.message.text.encode()).hexdigest()
    context.user_data["subscription_delivery_confirm"] = (nonce, oid, revision, update.message.message_id, checksum)
    await update.message.reply_text(
        f"أرسل الرسالة اللي فوق لصاحب طلب {subscription_order_ref(oid, order[2])}؟\n"
        f"{subscription_order_name(order[2])} — {order[3]}",
        reply_to_message_id=update.message.message_id,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ أرسل للزبون", callback_data=f"subdeliver:send:{nonce}")],
            [InlineKeyboardButton("إلغاء", callback_data=f"gpord:review:{oid}")],
        ]),
    )
    raise ApplicationHandlerStop


# Forward only explicitly approved, new catalog subscriptions to the tested group.
def supplier_order_destination(connection, oid, plan, duration):
    if plan in MOBILE_TOPUP_PLANS or plan == ULTIMATE_PROMO_PLAN:
        return None
    if os.getenv("SA_SUPPLIER_FORWARD_READY") != "1":
        return None
    row = connection.execute(
        "SELECT t.chat_id FROM supplier_forward_control f JOIN supplier_group_test_state t "
        "ON t.singleton=f.singleton AND t.chat_id=f.chat_id AND t.sent=1 "
        "WHERE f.singleton=1 AND f.cutoff_order_id < ?", (oid,)
    ).fetchone()
    if not row:
        return None
    allowed = any(
        category not in STORE_CARD_CATEGORIES and (plan, duration) == (catalog_plan, catalog_duration)
        for _, catalog_plan, catalog_duration, _, category, _ in subscription_offers(conn=connection).values()
    )
    return row[0] if allowed else None


def supplier_forward_available(order):
    if not order[7]:
        return False
    with sqlite3.connect(DB_FILE) as c:
        return supplier_order_destination(c, order[0], order[2], order[3]) is not None


async def supplier_forward_control(update, context):
    chat, user, message = update.effective_chat, update.effective_user, update.message
    if not (chat and chat.type == "private" and user and not user.is_bot and
            ADMIN_CHAT_ID and str(user.id) == str(ADMIN_CHAT_ID) and message):
        return
    command = message.text.split()[0].split("@")[0].lower()
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        if command == "/supplier_forward_off":
            c.execute("DELETE FROM supplier_forward_control WHERE singleton=1")
            notice = "توقف الإرسال لليثي. تأكيد الدفع يشتغل مثل قبل."
        elif command == "/supplier_forward_on":
            row = c.execute("SELECT chat_id FROM supplier_group_test_state WHERE singleton=1 AND sent=1").fetchone()
            if os.getenv("SA_SUPPLIER_FORWARD_READY") != "1":
                notice = "الإرسال الحقيقي بعده مقفول من الإعدادات."
            elif not row:
                notice = "ما تفعّل الإرسال: لازم ينجح اختبار كروب المورد أولاً."
            elif c.execute("SELECT 1 FROM supplier_forward_control WHERE singleton=1").fetchone():
                notice = "الإرسال لليثي مفعّل أصلًا للطلبات الجديدة فقط."
            else:
                c.execute(
                    "INSERT INTO supplier_forward_control(singleton,chat_id,cutoff_order_id) "
                    "SELECT 1, ?, COALESCE(MAX(id),0) FROM game_pass_orders", (row[0],)
                )
                notice = ("تفعّل الإرسال لليثي للطلبات الجديدة من هسه: بلص وكيم بأس فقط.\n"
                          "من تراجع التحويل، اضغط «تأكيد الدفع وإرسال لليثي».\n"
                          "الطلبات الموجودة ما تتغير. للإيقاف: /supplier_forward_off")
        else:
            return
    await message.reply_text(notice)


async def send_approved_supplier_order(bot, destination, oid, plan, duration):
    ref = subscription_order_ref(oid, plan)
    text = (f"📦 طلب تجهيز SA STORE | {ref}\n"
            f"{subscription_order_name(plan)}\nالمدة: {duration}\n"
            "الدفع مؤكد من سجاد.")
    outcome = "not_sent"
    try:
        group = await bot.get_chat(destination)
        if group.id == destination and group.type in ("group", "supergroup") and not group.username:
            # From this point a failed API call can be ambiguous. Never retry it automatically.
            outcome = "uncertain"
            await bot.send_message(chat_id=destination, text=text)
            outcome = "sent"
    except Exception as error:
        print("SA STORE SUPPLIER FORWARD:", type(error).__name__, flush=True)
    with sqlite3.connect(DB_FILE) as c:
        c.execute("UPDATE supplier_forward_receipts SET state=? WHERE order_id=? AND state='sending'", (outcome, oid))
    print("SA STORE SUPPLIER FORWARD RESULT:", outcome, flush=True)


def supplier_forward_receipt_note(oid):
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute("SELECT state FROM supplier_forward_receipts WHERE order_id=?", (oid,)).fetchone()
    if not row:
        return ""
    return {
        "sent": "\n✅ طلب التجهيز انرسل لكروب ليثي.",
        "not_sent": "\n⚠️ طلب التجهيز ما انرسل. راجع كروب ليثي وأرسله يدويًا إذا يلزم.",
        "uncertain": "\n⚠️ الإرسال مو مؤكد. راجع الكروب قبل ما تعيد الطلب.",
        "sending": "\n⏳ الإرسال بعده مو مؤكد. راجع الكروب قبل ما تعيد الطلب.",
    }[row[0]]


def manual_supplier_order_text(order):
    oid, _, plan, duration, _, state, _, _, _ = order
    if state != "preparing" or is_store_card(plan) or plan in MOBILE_TOPUP_PLANS or retired_ultimate_duration(plan, duration):
        return None
    if plan in (TRADE_GAMEPASS_PLAN, ULTIMATE_PROMO_PLAN):
        return (f"📦 طلب تجهيز SA STORE | {subscription_order_ref(oid, plan)}\n"
                f"Game Pass Ultimate — حساب جديد\nالمدة: {duration}\nدفعة الزبون مؤكدة من سجاد.")
    with sqlite3.connect(DB_FILE) as c:
        allowed = any(
            category not in STORE_CARD_CATEGORIES and (plan, duration) == (catalog_plan, catalog_duration)
            for _, catalog_plan, catalog_duration, _, category, _ in subscription_offers(conn=c).values()
        )
    if not allowed:
        return None
    return (f"📦 طلب تجهيز SA STORE | {subscription_order_ref(oid, plan)}\n"
            f"{subscription_order_name(plan)}\nالمدة: {duration}\n"
            "دفعة الزبون مؤكدة من سجاد.")


def game_pass_order_rows(order, admin=False):
    oid, uid, plan, duration, amount, state, method, proof, revision = order
    b = InlineKeyboardButton
    rows = []
    if admin:
        if state == "review":
            supplier = supplier_forward_available(order)
            approve_label = "✅ تأكيد الدفع وإرسال لليثي" if supplier else "✅ تأكيد الدفع"
            approve_action = "approve_supplier" if supplier else "approve"
            rows.extend([
                [b("📸 عرض إثبات الدفع", callback_data=f"gpord:proof:{oid}")],
                [b(approve_label, callback_data=f"gpord:{approve_action}:{oid}:{revision}"),
                 b("↩️ اطلب إثبات من جديد", callback_data=f"gpord:reject:{oid}:{revision}")],
            ])
        if state == "preparing":
            supplier_text = manual_supplier_order_text(order)
            if supplier_text and CopyTextButton is not None and len(supplier_text) <= 256:
                rows.append([b("📋 نسخ نص الطلب", copy_text=CopyTextButton(supplier_text))])
            if plan not in MOBILE_TOPUP_PLANS and not subscription_delivery_state(oid):
                send_label = "📨 أرسل الكود للزبون" if is_store_card(plan) else "📨 أرسل الاشتراك للزبون"
                rows.append([b(send_label, callback_data=f"subdeliver:write:{oid}:{revision}")])
            rows.extend([
                [b("💬 راسل الزبون", url=f"tg://user?id={uid}")],
                [b("✅ تم الشحن" if plan in MOBILE_TOPUP_PLANS else "📦 تأكيد التسليم اليدوي", callback_data=f"gpord:deliver_check:{oid}:{revision}")],
            ])
        if retired_ultimate_duration(plan, duration) and state == "review":
            rows.append([b("💬 راسل الزبون", url=f"tg://user?id={uid}")])
        rows.append([b("⬅️ رجوع للطلبات", callback_data="gpord:admin")])
    else:
        if state == "awaiting_payment":
            if retired_ultimate_duration(plan, duration):
                if method:
                    rows.append([b("📸 أرسل إثبات الدفع إذا حولت سابقاً", callback_data=f"payproof:gp:{oid}:{method}")])
                else:
                    rows.append([b("🔥 شوف العرض المصحح", callback_data="discounts:ultimate")])
                rows.append([b("💬 تواصل مع الإدارة", url=ORDER_URL)])
            else:
                rows.extend(payment_checkout_options("gp", oid)[1])
            if not method and not proof:
                rows.append([b("إلغاء الطلب", callback_data=f"gpord:cancel:{oid}")])
        if state in ("preparing", "delivered"):
            from urllib.parse import quote
            rows.append([b("💬 تواصل بخصوص الشحن" if plan in MOBILE_TOPUP_PLANS else "💬 تواصل مع الإدارة للاستلام", url=ORDER_URL + "?text=" + quote(f"السلام عليكم، بخصوص طلب {subscription_order_ref(oid, plan)}"))])
        rows.append([b("⬅️ طلباتي", callback_data="gpord:mine")])
    return rows


def game_pass_order_details(order, admin=False):
    oid, uid, plan, duration, amount, state, method, proof, revision = order
    variant = "الباقة" if plan in MOBILE_TOPUP_PLANS else "فئة البطاقة" if is_store_card(plan) else "المدة"
    text = f"🎮 طلب {subscription_order_ref(oid, plan)}\n{subscription_order_name(plan)}\n{variant}: {duration}\nالمبلغ: {amount:,} دينار عراقي\nالحالة: {sale_order_status(plan, state)}"
    if retired_ultimate_duration(plan, duration) and state in ("awaiting_payment", "review", "preparing"):
        text += ("\n⚠️ المدة الأصلية بالطلب غير مطابقة لتصحيح المورد (75 يوم). راجع الزبون قبل التجهيز."
                 if admin else "\n⚠️ تم تصحيح مدة العرض الجديد إلى 75 يوم. لا تحول لهذا الطلب القديم؛ إذا حولت سابقاً أرسل الإثبات أو تواصل مع الإدارة.")
    if plan in MOBILE_TOPUP_PLANS:
        text += f"\nآيدي اللاعب: {pubg_order_player(oid) or 'غير مسجل'}"
    if admin and method:
        text += "\nطريقة الدفع: " + RENTAL_PAYMENT_METHODS.get(method, (method,))[0]
    total = payment_method_amount("gp", oid, method, amount)
    if total != amount:
        label = "المبلغ المسجل برصيد آسيا" if retired_ultimate_duration(plan, duration) else "المطلوب تحويله برصيد آسيا"
        text += f"\n{label}: {total:,}\nفرق طريقة الدفع: {total - amount:,}"
    if admin and state == "preparing" and subscription_delivery_state(oid) in ("sending", "uncertain"):
        text += "\nأكو محاولة تسليم ما تأكدت؛ راجع ويه الزبون قبل ما تعتبر الطلب مسلّم."
    if admin:
        text += supplier_forward_receipt_note(oid)
        supplier_text = manual_supplier_order_text(order)
        if supplier_text and (CopyTextButton is None or len(supplier_text) > 256):
            text += "\n\nنص الطلب للنسخ:\n" + supplier_text
    if state == "preparing" and not admin:
        text += "\n" + sale_preparation_text(plan)
    return text


PUBG_TOPUP_PLAN = "شحن ببجي موبايل"
PUBG_TOPUP_PACKS = {48: 1000, 96: 2000, 144: 4000, 248: 6000, 500: 13000, 852: 21000}
LUDO_TOPUP_PLAN = "شحن يلا لودو"
LUDO_TOPUP_PACKS = {410: 1000, 830: 3000, 2320: 7000, 5150: 15000, 13580: 38000, 27640: 76000, 55800: 152000, 168860: 456000, 283460: 760000}
FREE_FIRE_TOPUP_PLAN = "شحن فري فاير"
FREE_FIRE_TOPUP_PACKS = {100: 1000, 210: 3000, 310: 4000, 530: 7000, 1080: 15000, 2200: 30000}
MOBILE_TOPUP_CATALOG = {
    "pubg": (PUBG_TOPUP_PLAN, "ببجي موبايل", "شدة", PUBG_TOPUP_PACKS),
    "ludo": (LUDO_TOPUP_PLAN, "يلا لودو", "جوهرة", LUDO_TOPUP_PACKS),
    "freefire": (FREE_FIRE_TOPUP_PLAN, "فري فاير", "جوهرة", FREE_FIRE_TOPUP_PACKS),
}
MOBILE_TOPUP_PLANS = {config[0] for config in MOBILE_TOPUP_CATALOG.values()}
MOBILE_TOPUP_ROUTES = {f"pubg:packs{'' if game == 'pubg' else ':' + game}": game
                       for game in MOBILE_TOPUP_CATALOG}


def mobile_topup_suffix(game):
    return "" if game == "pubg" else f":{game}"


def mobile_pack_label(game, pack):
    unit = MOBILE_TOPUP_CATALOG[game][2]
    return f"{pack:,} {unit}"


def pubg_order_player(oid):
    with sqlite3.connect(DB_FILE) as c:
        row = c.execute("SELECT player_id FROM pubg_topup_players WHERE order_id=?", (oid,)).fetchone()
    return row[0] if row else None


def create_mobile_topup_order(uid, game, pack, price, player_id):
    plan, _, _, packs = MOBILE_TOPUP_CATALOG[game]
    duration = mobile_pack_label(game, pack)
    if packs.get(pack) != price or not re.fullmatch(r"[0-9]{5,20}", player_id):
        raise ValueError("invalid mobile top-up order")
    with sqlite3.connect(DB_FILE) as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT o.id FROM game_pass_orders o JOIN pubg_topup_players p ON p.order_id=o.id "
            "WHERE o.uid=? AND o.plan=? AND o.duration=? AND o.price=? AND p.player_id=? "
            "AND o.state IN ('awaiting_payment','review','preparing') ORDER BY o.id DESC LIMIT 1",
            (uid, plan, duration, price, player_id),
        ).fetchone()
        if row:
            return row[0]
        oid = c.execute(
            "INSERT INTO game_pass_orders(uid,plan,duration,price,state) VALUES(?,?,?,?,'awaiting_payment')",
            (uid, plan, duration, price),
        ).lastrowid
        c.execute("INSERT INTO pubg_topup_players(order_id,player_id) VALUES(?,?)", (oid, player_id))
        return oid



CLASH_SKIN_HEROES = {
    "rc": "البطلة الملكية", "aq": "الملكة الرامية", "bk": "الملك البربري",
    "gw": "الحارس الكبير", "mp": "أمير المينيون",
}
CLASH_SKIN_SEED = (
    ("explorer", "البطلة المستكشفة"), ("journey", "البطلة الرحالة"),
    ("cursed", "البطلة الملعونة"), ("yeti", "بطلة اليتي"),
)


def clash_skin_db():
    c = sqlite3.connect(DB_FILE)
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS clash_skins (
            id INTEGER PRIMARY KEY, seed_key TEXT UNIQUE, hero TEXT NOT NULL,
            title TEXT NOT NULL, price INTEGER NOT NULL, image_id TEXT,
            orderable INTEGER NOT NULL DEFAULT 0, UNIQUE(hero, title)
        )""")
        c.executemany("""INSERT OR IGNORE INTO clash_skins(seed_key,hero,title,price)
                         VALUES(?,'rc',?,5000)""", CLASH_SKIN_SEED)
        c.commit()
    except Exception:
        c.close()
        raise
    return c


async def clash_skin_callback(query, context, data):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص.", show_alert=True)
        return
    owner = bool(ADMIN_CHAT_ID and str(query.from_user.id) == str(ADMIN_CHAT_ID))
    action, value = (data.split(":")[1:] + [""])[:2]
    b = InlineKeyboardButton
    if action == "home":
        with closing(clash_skin_db()) as c:
            available = {row[0] for row in c.execute("SELECT DISTINCT hero FROM clash_skins")}
        rows = [[b(label, callback_data=f"cskin:list:{hero}")]
                for hero, label in CLASH_SKIN_HEROES.items() if hero in available or owner]
        rows.append([b("⬅️ رجوع", callback_data="pubg:clash-info")])
        await show_rental_order_menu(query, "🎨 سكنات الأبطال\nاختار البطل:", rows)
        return
    if action == "list":
        hero, _, raw_page = value.partition("-")
        if hero not in CLASH_SKIN_HEROES or (raw_page and not re.fullmatch(r"[0-9]{1,6}", raw_page)):
            await query.answer("خيار غير متاح.", show_alert=True)
            return
        page = int(raw_page or 0)
        with closing(clash_skin_db()) as c:
            records = c.execute("SELECT id,title,price FROM clash_skins WHERE hero=? ORDER BY id LIMIT 9 OFFSET ?",
                                (hero, page * 8)).fetchall()
        rows = [[b(f"{title} • {price:,} دينار", callback_data=f"cskin:view:{sid}")]
                for sid, title, price in records[:8]]
        nav = []
        if page > 0:
            nav.append(b("السابق", callback_data=f"cskin:list:{hero}-{page-1}"))
        if len(records) > 8:
            nav.append(b("التالي", callback_data=f"cskin:list:{hero}-{page+1}"))
        if nav:
            rows.append(nav)
        if owner:
            rows.append([b("➕ إضافة سكن", callback_data=f"cskin:add:{hero}")])
        rows.append([b("⬅️ الأبطال", callback_data="cskin:home")])
        await show_rental_order_menu(query, f"🎨 {CLASH_SKIN_HEROES[hero]}" +
                                     ("" if records else "\nماكو سكنات هنا حاليا."), rows)
        return
    if action == "add" and owner and value in CLASH_SKIN_HEROES:
        prompt_hero, prompt_id = value, None
    elif action in ("view", "edit", "toggle") and re.fullmatch(r"[0-9]{1,12}", value):
        if action != "view" and not owner:
            await query.answer("غير مصرح.", show_alert=True)
            return
        sid = int(value)
        with closing(clash_skin_db()) as c, c:
            record = c.execute("SELECT hero,title,price,image_id,seed_key,orderable FROM clash_skins WHERE id=?",
                               (sid,)).fetchone()
            if record and action == "toggle":
                c.execute("UPDATE clash_skins SET orderable=? WHERE id=?", (int(not record[-1]), sid))
                record = (*record[:-1], int(not record[-1]))
        if not record:
            await query.answer("السكن مو موجود.", show_alert=True)
            return
        hero, title, price, photo, seed, orderable = record
        if action == "edit":
            prompt_hero, prompt_id = hero, sid
        else:
            rows = []
            caption = f"🎨 {title}\n{CLASH_SKIN_HEROES[hero]}\nالسعر: {price:,} دينار"
            if orderable:
                caption += "\nللطلب بالآيدي: تواصل معي"
                rows.append([b("💬 تواصل معي", url=ORDER_URL)])
            else:
                caption += "\nالطلب غير مفتوح حاليا."
            if owner:
                rows.append([b("✏️ تعديل السكن", callback_data=f"cskin:edit:{sid}")])
                rows.append([b("إيقاف الطلب" if orderable else "تفعيل الطلب بعد تأكيد الشحن بالآيدي",
                               callback_data=f"cskin:toggle:{sid}")])
            rows.append([b("⬅️ رجوع للسكنات", callback_data=f"cskin:list:{hero}")])
            if action == "toggle" and query.message.photo:
                await query.answer("تم تحديث حالة الطلب.")
                await query.edit_message_caption(caption, reply_markup=InlineKeyboardMarkup(rows))
                return
            if photo is None and seed:
                assets_path = os.path.join(os.path.dirname(__file__), "clash_skin_photos.json")
                with open(assets_path, encoding="utf-8") as f:
                    photo = base64.b64decode(json.load(f)[seed], validate=True)
            if photo:
                await query.answer()
                await query.message.reply_photo(photo=photo, caption=caption, reply_markup=InlineKeyboardMarkup(rows))
            else:
                await show_rental_order_menu(query, caption, rows)
            return
    else:
        await query.answer("خيار غير متاح.", show_alert=True)
        return

    await query.answer()
    prompt = await query.message.reply_text(
        "رد على هالرسالة بصورة السكن، واكتب بتعليق الصورة:\nاسم السكن | 5000",
        reply_markup=ForceReply(selective=True),
    )
    context.user_data["clash_skin_input"] = (prompt.message_id, prompt_hero, prompt_id, time.monotonic())


async def clash_skin_photo_input(update, context):
    pending = context.user_data.get("clash_skin_input")
    if (not pending or not ADMIN_CHAT_ID or
            str(update.effective_user.id) != str(ADMIN_CHAT_ID)):
        return False
    msg = update.effective_message
    prompt, hero, sid, started = pending
    if not is_reply_to_rental_prompt(msg, prompt):
        return False
    if time.monotonic() - started > 600:
        context.user_data.pop("clash_skin_input", None)
        await msg.reply_text("انتهى وقت التعديل. افتح إدارة السكن مرة ثانية.")
        return True
    name, sep, value = (msg.caption or "").rpartition("|")
    name, value = name.strip(), value.strip().replace(",", "").replace("٬", "")
    if (not sep or not 1 <= len(name) <= 58 or "|" in name or not name.isprintable()
            or not re.fullmatch(r"[0-9٠-٩۰-۹]{1,8}", value)
            or not 1000 <= int(value) <= 10000000 or int(value) % 1000):
        await msg.reply_text("رد على الرسالة الأصلية بصورة، واكتب بالتعليق: اسم السكن | 5000")
        return True
    try:
        with closing(clash_skin_db()) as c, c:
            if sid is None:
                sid = c.execute("INSERT INTO clash_skins(hero,title,price,image_id) VALUES(?,?,?,?)",
                                (hero, name, int(value), msg.photo[-1].file_id)).lastrowid
            else:
                c.execute("UPDATE clash_skins SET title=?,price=?,image_id=?,orderable=0 WHERE id=? AND hero=?",
                          (name, int(value), msg.photo[-1].file_id, sid, hero))
    except sqlite3.IntegrityError:
        await msg.reply_text("هالاسم موجود لهذا البطل. استخدم اسم ثاني.")
        return True
    context.user_data.pop("clash_skin_input", None)
    await msg.reply_text("انحفظ السكن. تقدر تفتح الطلب بعد ما تتأكد من الشحن بالآيدي.",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                             "عرض السكن", callback_data=f"cskin:view:{sid}")]]))
    return True


async def pubg_topup_callback(query, context, data):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالخاص حتى تطلب الشحن.", show_alert=True)
        return
    b = InlineKeyboardButton
    if data in MOBILE_TOPUP_ROUTES or data in ("pubg:menu", "pubg:clash-info"):
        context.user_data.pop("pubg_input", None)
        context.user_data.pop("pubg_confirmation", None)
        if data == "pubg:menu":
            rows = [[b("🎮 ببجي موبايل", callback_data="pubg:packs")],
                    [b("💎 يلا لودو", callback_data="pubg:packs:ludo")],
                    [b("🔥 فري فاير", callback_data="pubg:packs:freefire")],
                    [b("🏰 كلاش أوف كلانس", callback_data="pubg:clash-info")],
                    [b("📋 طلباتي", callback_data="gpord:mine")]]
            if ADMIN_CHAT_ID and str(query.from_user.id) == str(ADMIN_CHAT_ID):
                rows.append([b("⚙️ إدارة طلبات الشحن والمشتريات", callback_data="gpord:admin")])
            await show_rental_order_menu(query, "📱 شحن ألعاب الموبايل", rows)
        elif data == "pubg:clash-info":
            await show_rental_order_menu(
                query,
                "🏰 كلاش أوف كلانس\n🏆 Gold Pass: 5,000 دينار\nللطلب: تواصل معي",
                [[b("🎨 سكنات الأبطال", callback_data="cskin:home")],
                 [b("💬 تواصل معي", url=ORDER_URL)],
                 [b("⬅️ رجوع", callback_data="pubg:menu")]],
            )
        else:
            game = MOBILE_TOPUP_ROUTES[data]
            _, label, _, packs = MOBILE_TOPUP_CATALOG[game]
            suffix = mobile_topup_suffix(game)
            rows = [[b(f"{mobile_pack_label(game, pack)} • {price:,} دينار", callback_data=f"pubg:pick:{pack}:{price}{suffix}")]
                    for pack, price in packs.items()]
            rows.append([b("⬅️ رجوع", callback_data="pubg:menu")])
            await show_rental_order_menu(query, f"🎮 شحن {label}\nاختار الباقة:", rows)
        return
    if data.startswith("pubg:pick:"):
        game = data.rsplit(":", 1)[-1] if data.count(":") == 4 else "pubg"
        if game not in MOBILE_TOPUP_CATALOG:
            await query.answer("اختار الباقة من قائمة الشحن.", show_alert=True)
            return
        _, label, _, packs = MOBILE_TOPUP_CATALOG[game]
        suffix = mobile_topup_suffix(game)
        selected = next(((pack, price) for pack, price in packs.items()
                         if data == f"pubg:pick:{pack}:{price}{suffix}"), None)
        if not selected:
            await query.answer("الباقة تغيّرت. افتح قائمة الشحن من جديد.", show_alert=True)
            return
        context.user_data.pop("pubg_input", None)
        context.user_data.pop("pubg_confirmation", None)
        await query.answer()
        pack, price = selected
        prompt = await query.message.reply_text(
            f"🎮 {label}: {mobile_pack_label(game, pack)} • {price:,} دينار\nرد على هالرسالة بآيدي اللاعب الرقمي فقط. لا تدز كلمة سر.",
            reply_markup=ForceReply(),
        )
        context.user_data["pubg_input"] = (pack, price, prompt.message_id, time.monotonic() + 600, game)
        return
    if data.startswith("pubg:confirm:"):
        pending = context.user_data.get("pubg_confirmation")
        if not pending or data != f"pubg:confirm:{pending[0]}" or time.monotonic() > pending[4]:
            await query.answer("التأكيد قديم. اختار الباقة من جديد.", show_alert=True)
            return
        if not ADMIN_CHAT_ID or not any(key != "asia" for key in configured_rental_payments()):
            await query.answer("الدفع مو متاح هسه. تواصل ويه الإدارة.", show_alert=True)
            return
        _, pack, price, player_id, _, game = pending
        if MOBILE_TOPUP_CATALOG[game][3].get(pack) != price:
            await query.answer("سعر الباقة تغيّر. افتح القائمة من جديد.", show_alert=True)
            return
        oid = create_mobile_topup_order(query.from_user.id, game, pack, price, player_id)
        context.user_data.pop("pubg_confirmation", None)
        order = game_pass_order_get(oid, query.from_user.id)
        await show_rental_order_menu(query, game_pass_order_details(order), game_pass_order_rows(order))
        return
    await query.answer("الخيار غير صالح.", show_alert=True)


async def pubg_player_input(update, context):
    pending = context.user_data.get("pubg_input")
    if (not pending or update.effective_chat.type != "private"
            or not is_reply_to_rental_prompt(update.message, pending[2])):
        return
    pack, price, _, deadline, game = pending
    _, label, _, packs = MOBILE_TOPUP_CATALOG[game]
    if time.monotonic() > deadline or packs.get(pack) != price:
        context.user_data.pop("pubg_input", None)
        await update.message.reply_text("انتهت مهلة كتابة الآيدي. اختار الباقة من جديد.")
        raise ApplicationHandlerStop
    player_id = update.message.text.strip()
    if not re.fullmatch(r"[0-9]{5,20}", player_id):
        await update.message.reply_text("رد على رسالة طلب الآيدي بأرقام اللاعب فقط، مو اسم الحساب أو كلمة سر.")
        raise ApplicationHandlerStop
    from secrets import token_urlsafe
    nonce = token_urlsafe(12)
    context.user_data.pop("pubg_input", None)
    context.user_data["pubg_confirmation"] = (nonce, pack, price, player_id, time.monotonic() + 600, game)
    b = InlineKeyboardButton
    suffix = mobile_topup_suffix(game)
    await update.message.reply_text(
        f"🎮 {label}: {mobile_pack_label(game, pack)}\nالسعر: {price:,} دينار\nآيدي اللاعب: {player_id}\nتأكد من الآيدي قبل الدفع.",
        reply_markup=InlineKeyboardMarkup([
            [b("✅ أكد الآيدي وكمل للدفع", callback_data=f"pubg:confirm:{nonce}")],
            [b("✏️ عدل الآيدي", callback_data=f"pubg:pick:{pack}:{price}{suffix}")],
            [b("⬅️ رجوع", callback_data=f"pubg:packs{suffix}")],
        ]),
    )
    raise ApplicationHandlerStop


def game_pass_order_get(oid, uid=None):
    with sqlite3.connect(DB_FILE) as c:
        return c.execute(
            "SELECT id,uid,plan,duration,price,state,method,proof,revision FROM game_pass_orders "
            "WHERE id=? AND (? IS NULL OR uid=?)", (oid, uid, uid)
        ).fetchone()


STORE_ORDER_SECTIONS = (
    ("review", "📸 إثباتات تنتظر المراجعة"),
    ("preparing", "📦 جاري التجهيز"),
    ("awaiting_payment", "💳 بانتظار الدفع"),
    ("delivered", "✅ تم التسليم"),
    ("cancelled", "✖️ ملغية"),
)
STORE_ORDER_PAGE_SIZE = 8


async def show_store_order_list(query, uid, action, parts):
    admin = action == "admin"
    title = "📋 إدارة طلبات الاشتراكات والبطاقات" if admin else "📋 طلباتي — الاشتراكات والبطاقات وشحن الموبايل"
    root = f"gpord:{action}"
    sections = dict(STORE_ORDER_SECTIONS)
    state = page = None
    if len(parts) == 4 and parts[2] in sections and re.fullmatch(r"0|[1-9][0-9]{0,9}", parts[3]):
        state, page = parts[2], int(parts[3])
    elif len(parts) != 2:
        await query.answer("خيار غير صالح.", show_alert=True)
        return
    scope, args = ("1=1", ()) if admin else ("uid=?", (uid,))
    b = InlineKeyboardButton
    rows = []
    with sqlite3.connect(DB_FILE) as c:
        counts = dict(c.execute(f"SELECT state, COUNT(*) FROM game_pass_orders WHERE {scope} GROUP BY state", args))
        if state is None:
            rows = [[b(f"{label} ({counts.get(key, 0)})", callback_data=f"{root}:{key}:0")]
                    for key, label in STORE_ORDER_SECTIONS]
        else:
            total = counts.get(state, 0)
            last = max(0, (total - 1) // STORE_ORDER_PAGE_SIZE)
            page = min(page, last)
            direction = "ASC" if admin and state in ("review", "preparing") else "DESC"
            orders = c.execute(
                f"SELECT id, plan, duration FROM game_pass_orders WHERE {scope} AND state=? "
                f"ORDER BY id {direction} LIMIT ? OFFSET ?",
                (*args, state, STORE_ORDER_PAGE_SIZE, page * STORE_ORDER_PAGE_SIZE),
            ).fetchall()
            route = "review" if admin else "view"
            for oid, plan, duration in orders:
                ref = subscription_order_ref(oid, plan)
                name = subscription_order_name(plan)
                if is_store_card(plan):
                    name = "بطاقة Xbox" if ref.startswith("XB-") else "بطاقة PlayStation"
                rows.append([b(f"{ref} · {duration} · {name}", callback_data=f"gpord:{route}:{oid}")])
            nav = []
            if page:
                nav.append(b("⬅️ السابق", callback_data=f"{root}:{state}:{page - 1}"))
            if page < last:
                nav.append(b("التالي ➡️", callback_data=f"{root}:{state}:{page + 1}"))
            if nav:
                rows.append(nav)
    if state is None:
        title += "\nاختار حالة الطلب حتى تشوف التفاصيل."
        rows.append([b("⬅️ رجوع لاختيار المنصة", callback_data="platform:choose")] if admin else
                    [b("⬅️ طلباتي", callback_data="myord:home")])
    else:
        title += f"\n{sections[state]} ({total})"
        title += f"\nصفحة {page + 1} من {last + 1}" if total else "\nماكو طلبات بهالحالة."
        rows.append([b("⬅️ رجوع لحالات الطلبات", callback_data=root)])
    await show_rental_order_menu(query, title, rows)


async def game_pass_order_menu(query, context):
    if query.message.chat.type != "private":
        await query.answer("افتح البوت بالمحادثة الخاصة.", show_alert=True)
        return
    uid = query.from_user.id
    admin = bool(ADMIN_CHAT_ID and str(uid) == str(ADMIN_CHAT_ID))
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    admin_actions = {"admin", "review", "proof", "approve", "approve_supplier", "reject", "deliver_check", "deliver"}
    if action in admin_actions and not admin:
        await query.answer("غير مصرح", show_alert=True)
        return
    b = InlineKeyboardButton
    if action in ("mine", "admin"):
        await show_store_order_list(query, uid, action, parts)
        return
    if action == "buy" and len(parts) == 3:
        if not ADMIN_CHAT_ID or not configured_rental_payments():
            await query.answer("الدفع مو متاح هسه. تواصل ويه الإدارة.", show_alert=True)
            return
        with sqlite3.connect(DB_FILE) as c:
            c.execute("BEGIN IMMEDIATE")
            offer = next((entry for entry in subscription_offers(conn=c).values() if entry[0] == parts[2]), None)
            if not offer:
                c.rollback()
                await query.answer("هالسعر قديم أو الخيار مو متاح. افتح قائمة الأسعار من جديد.", show_alert=True)
                return
            _, plan, duration, price, _, _ = offer
            row = c.execute(
                "SELECT id FROM game_pass_orders WHERE uid=? AND plan=? AND duration=? AND "
                "(state IN ('review','preparing') OR (state='awaiting_payment' AND (price=? OR method IS NOT NULL))) "
                "ORDER BY id DESC LIMIT 1", (uid, plan, duration, price)
            ).fetchone()
            if row:
                oid = row[0]
            else:
                oid = c.execute(
                    "INSERT INTO game_pass_orders(uid,plan,duration,price,state) VALUES(?,?,?,?,'awaiting_payment')",
                    (uid, plan, duration, price)
                ).lastrowid
                c.execute("INSERT INTO store_asia_payment_quotes(order_id,asia_amount) VALUES(?,?)",
                          (oid, subscription_asia_amount(plan, duration, price)))
        order = game_pass_order_get(oid, uid)
        await show_rental_order_menu(query, game_pass_order_details(order), game_pass_order_rows(order))
        return
    if len(parts) not in (3, 4) or not re.fullmatch(r"[1-9][0-9]{0,17}", parts[2]):
        await query.answer("الطلب غير صالح", show_alert=True)
        return
    oid = int(parts[2])
    order = game_pass_order_get(oid, None if action in admin_actions else uid)
    if not order:
        await query.answer("الطلب مو متاح", show_alert=True)
        return
    ref = subscription_order_ref(oid, order[2])
    is_pubg = order[2] in MOBILE_TOPUP_PLANS
    item_label = "البطاقة" if is_store_card(order[2]) else "الاشتراك"
    if action in ("view", "review"):
        await show_rental_order_menu(query, game_pass_order_details(order, action == "review"), game_pass_order_rows(order, action == "review"))
        return
    if action == "proof":
        if order[5] != "review" or not order[7]:
            await query.answer("لا يوجد إثبات جديد لهذا الطلب.", show_alert=True)
            return
        await query.answer()
        await context.bot.send_photo(uid, order[7], caption=game_pass_order_details(order, True))
        return
    if action == "deliver_check" and len(parts) == 4 and order[5] == "preparing" and parts[3] == str(order[8]):
        await show_rental_order_menu(query, (f"شحنت {order[3]} على آيدي {pubg_order_player(oid)}؟ أكد فقط بعد الشحن. طلب {ref}." if is_pubg else f"كملت تسليم {item_label} للزبون بالخاص؟ أكد فقط إذا تم التسليم فعلاً. طلب {ref}."), [
            [b("✅ نعم، تم الشحن" if is_pubg else "✅ نعم، تم التسليم", callback_data=f"gpord:deliver:{oid}:{order[8]}")],
            [b("رجوع", callback_data=f"gpord:review:{oid}")],
        ])
        return
    if action == "cancel":
        with sqlite3.connect(DB_FILE) as c:
            ok = c.execute("UPDATE game_pass_orders SET state='cancelled' WHERE id=? AND uid=? AND state='awaiting_payment' AND method IS NULL AND proof IS NULL", (oid, uid)).rowcount
        if not ok:
            await query.answer("إذا اخترت طريقة الدفع، تواصل مع الإدارة للإلغاء.", show_alert=True)
            return
        await show_rental_order_menu(query, f"تم إلغاء طلب {ref}.", [[b("طلباتي", callback_data="gpord:mine")]])
        return
    transitions = {
        "approve": ("review", "preparing", f"✅ تم تأكيد دفعتك لطلب {ref}. {sale_preparation_text(order[2])}"),
        "reject": ("review", "awaiting_payment", f"نحتاج إثبات دفع أوضح لطلب {ref}. افتح «طلباتي» وأعد إرسال سكرين التحويل. لا تحوّل مرة ثانية."),
        "deliver": ("preparing", "delivered", f"✅ تم شحن {order[3]} على آيدي اللاعب بطلب {ref}." if is_pubg else f"✅ المتجر أكد تسليم طلب {item_label} {ref}. إذا ما وصلك بالخاص، تواصل ويه الإدارة."),
    }
    supplier_requested = action == "approve_supplier"
    if supplier_requested:
        action = "approve"
    if action not in transitions or len(parts) != 4 or parts[3] != str(order[8]):
        await query.answer("الزر قديم؛ افتح الطلب من جديد.", show_alert=True)
        return
    old_state, state, notice = transitions[action]
    destination = None
    with sqlite3.connect(DB_FILE) as c:
        if supplier_requested:
            c.execute("BEGIN IMMEDIATE")
            if order[5] == "review" and order[7]:
                destination = supplier_order_destination(c, oid, order[2], order[3])
            if destination is None:
                c.rollback()
                await query.answer("الإرسال لليثي غير متاح لهالطلب؛ افتحه من جديد.", show_alert=True)
                return
            if c.execute("SELECT 1 FROM supplier_forward_receipts WHERE order_id=?", (oid,)).fetchone():
                c.rollback()
                await query.answer("أكو محاولة إرسال مسجلة، راجع كروب ليثي.", show_alert=True)
                return
        ok = c.execute(
            "UPDATE game_pass_orders SET state=?, proof=NULL WHERE id=? AND state=? AND revision=? "
            "AND NOT EXISTS (SELECT 1 FROM subscription_deliveries d WHERE d.order_id=game_pass_orders.id "
            "AND d.state='sending' AND d.started_at > CAST(strftime('%s','now') AS INTEGER)-600)",
            (state, oid, old_state, order[8])
        ).rowcount
        if ok and destination is not None:
            c.execute("INSERT INTO supplier_forward_receipts(order_id,state) VALUES(?,'sending')", (oid,))
    if not ok:
        await query.answer("حالة الطلب تغيّرت؛ افتحه من القائمة.", show_alert=True)
        return
    customer = game_pass_order_get(oid)
    if destination is not None:
        await send_approved_supplier_order(context.bot, destination, oid, customer[2], customer[3])
    try:
        await context.bot.send_message(customer[1], notice, reply_markup=InlineKeyboardMarkup(
            [[b("📋 تفاصيل طلبي", callback_data=f"gpord:view:{oid}")]] +
            ([[b("💬 تواصل مع الإدارة", url=ORDER_URL)]] if action == "approve" else [])
        ))
        extra = ""
    except Exception as e:
        print("GAME PASS CUSTOMER NOTIFICATION:", type(e).__name__, flush=True)
        extra = "\nتحدّث الطلب، لكن تعذّر تنبيه الزبون بالبوت. تواصل وياه بالخاص."
    await show_rental_order_menu(query, game_pass_order_details(customer, True) + extra, game_pass_order_rows(customer, True))


def pubg_order_summary(package, order_ref, amount=None):
    price_line = f"\n💰 المبلغ: {amount:,} دينار" if amount is not None else ""
    return f"🎮 الباقة: {package}{price_line}\n🧾 رقم طلب الشحن: {order_ref}"


async def game_pass_payment_proof(update, context, oid):
    uid = update.effective_user.id
    photo = update.message.photo[-1].file_id
    method = chosen_payment_method("gp", oid, uid)
    order = game_pass_order_get(oid,uid)
    if method == "asia" and (pubg_order_player(oid) is not None or (order and gp_plan_without_asia(order[2]))):
        method = None
    with sqlite3.connect(DB_FILE) as c:
        changed = c.execute(
            "UPDATE game_pass_orders SET state='review',method=?,proof=?,revision=revision+1 "
            "WHERE id=? AND uid=? AND state='awaiting_payment' AND method=?",
            (method, photo, oid, uid, method)
        ).rowcount if method else 0
    if not changed:
        context.user_data.pop("payment_proof_input", None)
        await update.message.reply_text("الطلب مو بانتظار إثبات بهذه الطريقة. افتح «طلباتي» للتأكد.")
        return True
    context.user_data.pop("payment_proof_input", None)
    order = game_pass_order_get(oid, uid)
    ref = subscription_order_ref(oid, order[2])
    try:
        await context.bot.send_photo(
            ADMIN_CHAT_ID, photo, caption=game_pass_order_details(order, True),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مراجعة الطلب", callback_data=f"gpord:review:{oid}")]]),
        )
        response = ("وصل إثبات الدفع للإدارة. انتظر مراجعة الدفع." if order[2] == PUBG_TOPUP_PLAN
                    else f"وصل إثبات طلب {ref} للإدارة. انتظر مراجعة الدفع.")
    except Exception as e:
        print("GAME PASS PROOF NOTIFICATION:", type(e).__name__, flush=True)
        response = ("انحفظ إثبات الدفع بقائمة المراجعة. إذا تأخر الرد، تواصل ويه الإدارة واذكر رقم الطلب."
                    if order[2] == PUBG_TOPUP_PLAN else
                    f"انحفظ إثبات طلب {ref} بقائمة المراجعة. إذا تأخر الرد، تواصل ويه الإدارة واذكر رقم الطلب.")
    if order[2] == PUBG_TOPUP_PLAN:
        response += "\n" + pubg_order_summary(order[3], ref)
    await update.message.reply_text(response, reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("📋 تفاصيل طلبي", callback_data=f"gpord:view:{oid}")]]
    ))
    return True


async def payment_method_callback(query, context, data):
    parts = data.split(":")
    if len(parts) != 4:
        await query.answer("الطلب غير صالح", show_alert=True)
        return
    _, kind, raw_id, key = parts
    if query.message.chat.type != "private" or not re.fullmatch(r"[0-9]{1,18}", raw_id):
        await query.answer("الطلب غير صالح", show_alert=True)
        return
    order_id = int(raw_id)
    uid = query.from_user.id
    order = pending_payment_order(kind, order_id, uid)
    method = configured_rental_payments().get(key)
    if not order or not method or (kind == "gp" and gp_plan_without_asia(order[0]) and key == "asia"):
        await query.answer("الطلب أو طريقة الدفع مو متاحة حالياً", show_alert=True)
        return
    if kind == "gp" and retired_ultimate_duration(order[0], order[2]):
        await query.answer("تصححت مدة العرض إلى 75 يوم. لا تحول لهذا الطلب القديم. راجع طلباتي أو الإدارة.", show_alert=True)
        return
    label, number = method
    with sqlite3.connect(DB_FILE) as c:
        if kind == "gp" and order[0] == ULTIMATE_PROMO_PLAN:
            c.execute("BEGIN IMMEDIATE")
            freeze_unselected_promo_asia_quote(c, order_id, uid)
        active = kind != "gp" or c.execute(
            "UPDATE game_pass_orders SET method=? WHERE id=? AND uid=? AND state='awaiting_payment'",
            (key, order_id, uid)
        ).rowcount
        if active:
            c.execute("INSERT INTO rental_payment_choices VALUES(?,?,?,?) ON CONFLICT(kind,order_id,uid) DO UPDATE SET method=excluded.method", (kind, order_id, uid, key))
    if not active:
        await query.answer("الطلب مو بانتظار التحويل.", show_alert=True)
        return
    context.user_data.pop("payment_proof_input", None)
    await query.answer()
    rows = []
    if CopyTextButton is not None:
        rows.append([InlineKeyboardButton("📋 نسخ رقم التحويل", copy_text=CopyTextButton(number))])
    rows.append([InlineKeyboardButton("📸 أرسل إثبات الدفع", callback_data=f"payproof:{kind}:{order_id}:{key}")])
    order_ref = subscription_order_ref(order_id, order[0]) if kind == "gp" else f"#{order_id}"
    amount = payment_method_amount(kind, order_id, key, order[1])
    if amount != order[1]:
        subtotal = f"السعر الأساسي: {order[1]:,} دينار\nفرق طريقة الدفع: {amount - order[1]:,}\nتحوّل: {amount:,} رصيد آسيا"
    else:
        subtotal = f"المبلغ المطلوب: {amount:,} دينار"
    diamond_game = {LUDO_TOPUP_PLAN: "يلا لودو", FREE_FIRE_TOPUP_PLAN: "فري فاير"}.get(order[0]) if kind == "gp" else None
    diamond_info = f"💎 باقة {diamond_game}: {html.escape(order[2])}\n" if diamond_game else ""
    heading = (f"{pubg_order_summary(html.escape(order[2]), order_ref, amount)}\n💳 {html.escape(label)}"
               if kind == "gp" and order[0] == PUBG_TOPUP_PLAN
               else f"{diamond_info}💳 {html.escape(label)} | طلب {order_ref}\n{subtotal}")
    await query.message.reply_text(
        f"{heading}\nرقم التحويل:\n<code>{html.escape(number)}</code>\n"
        "<b>1.</b> انسخ رقم التحويل وحوّل المبلغ.\n"
        "<b>2.</b> اضغط «أرسل إثبات الدفع» ودز صورة التحويل.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
    )


def pending_payment_order(kind, order_id, uid):
    if kind == "gp":
        order = game_pass_order_get(order_id, uid)
        return (order[2], order[4], order[3]) if order and order[5] == "awaiting_payment" else None
    if kind not in ('cp', 'lo'):
        return None
    sql = (
        "SELECT game, price-discount FROM coupon_requests WHERE id=? AND uid=? AND status='pending'"
        if kind == 'cp' else
        "SELECT game, price FROM loyalty_orders WHERE id=? AND uid=? AND status='pending'"
    )
    with sqlite3.connect(DB_FILE) as c:
        return c.execute(sql, (order_id, uid)).fetchone()


async def payment_proof_prompt(query, context, data):
    parts = data.split(":")
    if len(parts) not in (3, 4):
        await query.answer('الطلب غير صالح', show_alert=True)
        return
    _, kind, raw_id = parts[:3]
    if query.message.chat.type != 'private' or not re.fullmatch(r"[0-9]{1,18}", raw_id):
        await query.answer('الطلب غير صالح', show_alert=True)
        return
    order_id = int(raw_id)
    uid = query.from_user.id
    order = pending_payment_order(kind, order_id, uid)
    if not order:
        await query.answer('هذا الطلب مو بانتظار الدفع', show_alert=True)
        return
    chosen = chosen_payment_method(kind, order_id, uid)
    key = parts[3] if len(parts) == 4 else None
    if kind == "gp" and retired_ultimate_duration(order[0], order[2]):
        if not chosen or (key is not None and key != chosen):
            await query.answer("الطلب قديم؛ لا تحول. تواصل مع الإدارة.", show_alert=True)
            return
        key = chosen
    if kind == "gp" and gp_plan_without_asia(order[0]) and (key == "asia" or chosen == "asia"):
        await query.answer("رصيد آسيا غير متاح لهالطلب.", show_alert=True)
        return
    if key is None and configured_rental_payments():
        _, rows = payment_checkout_options(kind, order_id)
        await query.answer()
        await query.message.reply_text('اختار طريقة الدفع أولاً:', reply_markup=InlineKeyboardMarkup(rows))
        return
    if key is not None and (not chosen or key != chosen):
        await query.answer("اختار آخر طريقة دفع حدّدتها لنفس الطلب", show_alert=True)
        return
    await query.answer()
    label = RENTAL_PAYMENT_METHODS[key][0] if key else None
    order_ref = subscription_order_ref(order_id, order[0]) if kind == "gp" else f"#{order_id}"
    amount = payment_method_amount(kind, order_id, key, order[1])
    unit = "رصيد آسيا" if amount != order[1] else "دينار"
    diamond_game = {LUDO_TOPUP_PLAN: "يلا لودو", FREE_FIRE_TOPUP_PLAN: "فري فاير"}.get(order[0]) if kind == "gp" else None
    diamond_info = f"💎 باقة {diamond_game}: {order[2]}\n" if diamond_game else ""
    heading = (pubg_order_summary(order[2], order_ref, amount)
               if kind == "gp" and order[0] == PUBG_TOPUP_PLAN
               else f"{diamond_info}📸 طلب {order_ref} | {amount:,} {unit}")
    prompt = await query.message.reply_text(
        f"{heading}\nدز صورة التحويل هسه. بعد الإرسال نراجع دفعتك.",
        reply_markup=ForceReply(),
    )
    context.user_data["payment_proof_input"] = (kind, order_id, prompt.message_id, label, key, time.monotonic() + 600)


def payment_proof_photo_route(message, pending, now, has_rental_qr):
    if is_reply_to_rental_prompt(message, pending[2]):
        return "proof"
    if getattr(message, "reply_to_message", None) or len(pending) != 6:
        return "other"
    if now > pending[5]:
        return "expired"
    return "reply_required" if has_rental_qr() else "proof"


async def submit_payment_proof(update, context):
    pending = context.user_data.get("payment_proof_input")
    if not pending:
        return False
    kind, order_id, _, method_label = pending[:4]
    uid = update.effective_user.id

    def awaiting_qr():
        with sqlite3.connect(DB_FILE) as c:
            return bool(c.execute(
                "SELECT 1 FROM rental_delivery d JOIN rentals r USING(game,slot) "
                "WHERE d.uid=? AND d.status IN ('waiting','sent') AND r.state='download' LIMIT 1",
                (uid,),
            ).fetchone())

    route = payment_proof_photo_route(update.message, pending, time.monotonic(), awaiting_qr)
    if route == "other":
        return False
    if route == "expired":
        context.user_data.pop("payment_proof_input", None)
        await update.message.reply_text("ما انرسلت الصورة. إذا هاي صورة التحويل، اضغط «أرسل إثبات الدفع» مرة ثانية. إذا هي باركود تسجيل الدخول، دزها من جديد.")
        return True
    if route == "reply_required":
        await update.message.reply_text("عندك طلب ينتظر باركود تسجيل الدخول هم. رد على رسالة «دز صورة التحويل» حتى تنحسب الصورة إثبات دفع للطلب الصحيح. إذا تريد ترسل الباركود بدالها، اكتب /start وبعدين دز الباركود.")
        return True
    order = pending_payment_order(kind, order_id, uid)
    method_changed = len(pending) == 6 and pending[4] is not None and pending[4] != chosen_payment_method(kind, order_id, uid)
    if not order or method_changed:
        context.user_data.pop('payment_proof_input', None)
        await update.message.reply_text("ما انرسلت الصورة. الطلب مو بانتظار الدفع بهالطريقة؛ ارجع للطلب وتأكد.")
        return True
    if kind == "gp":
        return await game_pass_payment_proof(update, context, order_id)
    game, amount = order
    label = 'كوبون' if kind == 'cp' else 'إيجار'
    try:
        await context.bot.copy_message(
            ADMIN_CHAT_ID, update.effective_chat.id, update.message.message_id,
            caption=f'📸 إثبات دفع — {label} #{order_id}\n{RENTALS[game][0]}\nالمبلغ المطلوب: {amount:,} دينار\nطريقة الدفع: {method_label or "مراجعة يدوية"}\nحساب الزبون: {uid}',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('مراجعة الطلب', callback_data=f'{kind}:review:{order_id}')]]),
        )
    except Exception as e:
        print('PAYMENT PROOF:', type(e).__name__)
        await update.message.reply_text('ما وصل الإثبات للإدارة. حاول ترد على طلب الصورة مرة ثانية.')
        return True
    context.user_data.pop('payment_proof_input', None)
    await update.message.reply_text(f'✅ وصل إثبات الدفع لطلب #{order_id}. هسه بانتظار مراجعة الإدارة؛ لا تحوّل مرة ثانية.')
    return True


async def rental_photo(update, context):
    if update.effective_chat.type != 'private': return
    if await clash_skin_photo_input(update, context): return
    if await submit_payment_proof(update, context): return
    uid=update.effective_user.id
    with sqlite3.connect(DB_FILE) as c:
        rows=c.execute("SELECT d.game,d.slot FROM rental_delivery d JOIN rentals r USING(game,slot) WHERE d.uid=? AND d.status IN ('waiting','sent') AND r.state='download'",(uid,)).fetchall()
    if not rows:
        await update.message.reply_text('لا يوجد طلب تسليم بانتظار الباركود.'); return
    if len(rows)>1:
        await update.message.reply_text('اختر الطلب الذي تخصه الصورة:',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(RENTALS[i][0]+' — '+slot,callback_data=f'rent:qrselect:{i}:{slot}:{update.message.message_id}')] for i,slot in rows])); return
    await rental_forward_qr(context,uid,*rows[0],update.message.message_id)
    await update.message.reply_text('تم إرسال الصورة للإدارة. انتظر تأكيد تسجيل الدخول.')

async def rental_forward_qr(context,uid,i,slot,message_id):
    with sqlite3.connect(DB_FILE) as c:
        row=c.execute("SELECT 1 FROM rental_delivery d JOIN rentals r USING(game,slot) WHERE d.game=? AND d.slot=? AND d.uid=? AND d.status IN ('waiting','sent') AND r.state='download'",(i,slot,uid)).fetchone()
    if not row: raise ValueError('Inactive delivery')
    await context.bot.copy_message(ADMIN_CHAT_ID,uid,message_id,caption=f'باركود تسجيل الدخول — {RENTALS[i][0]} / {slot} / {uid}',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('تم تسجيل الدخول',callback_data=f'rent:delivered:{i}:{slot}:{uid}')]]))
    with sqlite3.connect(DB_FILE) as c:
        c.execute("UPDATE rental_delivery SET status='sent' WHERE game=? AND slot=? AND uid=? AND status='waiting'",(i,slot,uid))

async def rental_backup_send(bot):
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        path=os.path.join(folder,'sa_store_backup.db')
        with sqlite3.connect(DB_FILE) as src, sqlite3.connect(path) as dst: src.backup(dst)
        with open(path,'rb') as f: await bot.send_document(ADMIN_CHAT_ID,f,caption='نسخة احتياطية خاصة — تحتوي بيانات الزبائن')

async def rental_extra_loop(application):
    while True:
        try:
            now=datetime.now(timezone.utc).timestamp()
            day=datetime.now(timezone(timedelta(hours=3))).date().isoformat()
            with sqlite3.connect(DB_FILE) as c:
                rows=c.execute("SELECT d.game,d.slot,d.uid,r.ends FROM rental_delivery d JOIN rentals r USING(game,slot) WHERE r.state='active' AND r.ends<=?",(now+86400,)).fetchall()
                backed=c.execute('SELECT 1 FROM rental_backup WHERE day=?',(day,)).fetchone()
            for i,slot,uid,ends in rows:
                kind=f'customer:{uid}:'+('end' if ends<=now else 'day')
                with sqlite3.connect(DB_FILE) as c:
                    if c.execute('SELECT 1 FROM rental_notices WHERE game=? AND slot=? AND ends=? AND kind=?',(i,slot,ends,kind)).fetchone(): continue
                try: await application.bot.send_message(uid,RENTALS[i][0]+' — '+('انتهى إيجارك.' if ends<=now else 'متبقي أقل من 24 ساعة على انتهاء إيجارك.')+' للتواصل: '+ORDER_URL)
                except Exception: continue
                with sqlite3.connect(DB_FILE) as c: c.execute('INSERT OR IGNORE INTO rental_notices VALUES(?,?,?,?)',(i,slot,ends,kind))
            if not backed:
                await rental_backup_send(application.bot)
                with sqlite3.connect(DB_FILE) as c: c.execute('INSERT OR IGNORE INTO rental_backup VALUES(?)',(day,))
        except Exception as e: print('RENTAL EXTRA:',type(e).__name__)
        await asyncio.sleep(60)


# Read-only owner dashboard: existing rental states remain the source of truth.
RENTAL_DASHBOARD_FILTERS = (
    ("active", "🔴 مؤجرة"),
    ("soon", "⏰ تنتهي خلال 24 ساعة"),
    ("download", "📥 جاري التحميل / الدخول"),
    ("expired", "⌛ انتهت وتنتظر التأكيد"),
    ("free", "🟢 متوفرة"),
    ("other", "🟡 محجوزة / غير متوفرة"),
)


def rental_dashboard_snapshot(c, now):
    states = {(g, s): (state, ends) for g, s, state, ends in
              c.execute("SELECT game,slot,state,ends FROM rentals")}
    customers = {(g, s): name for g, s, name in
                 c.execute("SELECT game,slot,customer FROM rental_customers")}
    deliveries = {(g, s): (uid, status) for g, s, uid, status in
                  c.execute("SELECT game,slot,uid,status FROM rental_delivery")}
    pending = {}
    for table in ("loyalty_orders", "coupon_requests"):
        for g, option, n in c.execute(
            f"SELECT game,option,COUNT(*) FROM {table} WHERE status='pending' GROUP BY game,option"
        ):
            key = (g, "s" if option == 2 else "p")
            pending[key] = pending.get(key, 0) + n

    result = []
    for i, row in enumerate(RENTALS):
        name, _, d1, p1, d2, p2, d3, p3 = row
        name = rental_account_label(i)
        hidden = i in HIDDEN_RENTALS
        for slot, configured in (("p", (d1 > 0 and p1 > 0) or (d2 > 0 and p2 > 0)),
                                 ("s", d3 > 0 and p3 > 0)):
            key = (i, slot)
            if not configured and key not in states and key not in customers and key not in deliveries and key not in pending:
                continue
            state, ends = states.get(key, (None, 0))
            ends = ends or 0
            count = pending.get(key, 0)
            uid, delivery_status = deliveries.get(key, (None, None))
            customer = " ".join((customers.get(key) or "").split())[:120]
            if not customer and uid:
                customer = f"ID: {uid}"
            if state == "active":
                category = "active" if ends > now else "expired"
                hours = max(0, math.ceil((ends-now)/3600))
                detail = (f"متبقي {hours//24} يوم و{hours%24} ساعة" if hours else
                          "انتهت المدة — بانتظار حذف الحساب وتأكيد التوفر")
            elif state == "download":
                category = "download"
                if delivery_status == "delivered" and not rental_is_bundle(i):
                    detail = "تم الدخول — جاري التحميل"
                elif delivery_status == "sent":
                    detail = "وصل الباركود — بانتظار تأكيد الدخول"
                else:
                    detail = "بانتظار تسجيل الدخول"
            elif state == "free" and configured and not hidden and not (count and (rental_is_bundle(i) or rental_is_multi(i))) and not customer and not uid:
                category, detail = "free", "متوفر"
            else:
                category = "other"
                if state == "free" and count and (rental_is_bundle(i) or rental_is_multi(i)):
                    detail = "بانتظار مراجعة طلب"
                elif state == "hold" or customer or uid:
                    detail = "محجوز / غير متوفر"
                elif hidden:
                    detail = "مخفي من الكتالوج"
                else:
                    detail = "بانتظار تأكيد التوفر"
            result.append(dict(game=i, slot=slot, name=name, customer=customer,
                               category=category, ends=ends, detail=detail,
                               hidden=hidden, pending=count))
    return result


def rental_dashboard_page(entries, filter_key, page, now):
    filters = dict(RENTAL_DASHBOARD_FILTERS)
    filter_key = filter_key if filter_key in filters else "active"
    def matches(entry, key):
        return (entry["category"] == "active" and entry["ends"] <= now + 86400
                if key == "soon" else entry["category"] == key)
    counts = {key: sum(matches(entry,key) for entry in entries) for key in filters}
    selected = [entry for entry in entries if matches(entry,filter_key)]
    if filter_key in ("active", "soon", "expired"):
        selected.sort(key=lambda e: (e["ends"], e["name"].casefold(), e["slot"]))
    else:
        selected.sort(key=lambda e: (e["name"].casefold(), e["slot"]))
    size = 6
    pages = max(1, (len(selected)+size-1)//size)
    page = min(max(page, 0), pages-1)
    lines = ["📊 لوحة الإيجارات — الإدارة فقط", f"إجمالي الحسابات: {len(entries)}",
             f"🔴 مؤجرة: {counts['active']} (منها {counts['soon']} تنتهي خلال 24 ساعة)",
             f"📥 تحميل / دخول: {counts['download']} | ⌛ انتهت: {counts['expired']}",
             f"🟢 متوفرة: {counts['free']} | 🟡 محجوزة / غير متوفرة: {counts['other']}",
             "", f"{filters[filter_key]} — {page+1}/{pages}"]
    buttons = [[InlineKeyboardButton(f"{label} ({counts[key]})",
                                      callback_data=f"rent:dash:{key}:0")]
               for key, label in RENTAL_DASHBOARD_FILTERS]
    for n, entry in enumerate(selected[page*size:(page+1)*size], 1+page*size):
        label = "أساسي" if entry["slot"] == "p" else "ثانوي"
        name = " ".join(str(entry["name"]).split())[:135]
        lines.extend(["", f"{n}. {name} — {label}" + (" (مخفية)" if entry["hidden"] else ""),
                      entry["detail"]])
        if entry["category"] != "free":
            lines.append("👤 الزبون: " + (entry["customer"] or "غير مسجل"))
        if entry["pending"]:
            lines.append(f"📋 طلبات بانتظار المراجعة: {entry['pending']}")
        buttons.append([InlineKeyboardButton(f"{n}. إدارة {name[:45]} — {label}",
                                             callback_data=f"rent:manage:{entry['game']}")])
    if not selected:
        lines.append("ماكو حسابات بهالقائمة حالياً.")
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"rent:dash:{filter_key}:{page-1}"))
    if page+1 < pages:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"rent:dash:{filter_key}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.extend([[InlineKeyboardButton("🔄 تحديث اللوحة", callback_data=f"rent:dash:{filter_key}:{page}")],
                    [InlineKeyboardButton("⬅️ إدارة التأجير", callback_data="rent:admin:0")]])
    return "\n".join(lines), buttons


async def rental_handler(query, data, context):
    admin = bool(ADMIN_CHAT_ID and str(query.from_user.id)==str(ADMIN_CHAT_ID))
    parts=data.split(':'); action=parts[1]
    if action in ('admin','manage','set','confirm','customer','clearcustomer','stats','backup','delivered','days','campaign','saleon','saleoff') and not admin:
        await query.answer('غير مصرح',show_alert=True); return
    def b(t,d): return [[InlineKeyboardButton(t,callback_data=d)]]
    if action == 'search':
        if not query.message or query.message.chat.type != "private":
            await query.answer("افتح البوت بالخاص", show_alert=True)
            return
        await query.answer()
        prompt = await query.message.reply_text(
            "🔎 اكتب اسم اللعبة اللي تريد تستأجرها (مثلاً Wolverine أو سبايدرمان).\nللإلغاء اضغط رجوع بالقائمة أو /start.",
            reply_markup=ForceReply(selective=True),
        )
        context.user_data["rental_search_prompt"] = (query.message.chat.id, prompt.message_id, time.monotonic() + 300)
        return
    if action == 'dash':
        if not admin or not query.message or query.message.chat.type != 'private':
            await query.answer('اللوحة متاحة للإدارة في المحادثة الخاصة فقط.', show_alert=True)
            return
        filter_key = parts[2] if len(parts) > 2 else 'active'
        try:
            page = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            page = 0
        now = datetime.now(timezone.utc).timestamp()
        with sqlite3.connect(DB_FILE) as c:
            c.execute("BEGIN")
            entries = rental_dashboard_snapshot(c, now)
        msg, rows = rental_dashboard_page(entries, filter_key, page, now)
        try:
            await show_rental_order_menu(query, msg, rows)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                raise
        return
    if action=='qrselect':
        await rental_forward_qr(context,query.from_user.id,int(parts[2]),parts[3],int(parts[4]))
        await query.answer('تم إرسال الصورة'); return
    if action=='delivered':
        i,slot,uid=int(parts[2]),parts[3],int(parts[4])
        with sqlite3.connect(DB_FILE) as c:
            if rental_is_bundle(i):
                c.execute("BEGIN IMMEDIATE")
                state=c.execute("SELECT state FROM rentals WHERE game=? AND slot=?",(i,slot)).fetchone()
                if not state or state[0] != 'download':
                    await query.answer('الطلب غير فعال',show_alert=True); return
            changed=c.execute("UPDATE rental_delivery SET status='delivered' WHERE game=? AND slot=? AND uid=? AND status='sent'",(i,slot,uid)).rowcount
            if changed and rental_is_bundle(i):
                ends = datetime.now(timezone.utc).timestamp() + 30*86400
                c.execute("UPDATE rentals SET state='active',ends=? WHERE game=? AND slot=? AND state='download'",(ends,i,slot))
        await query.answer('تم التأكيد' if changed else 'الطلب غير فعال')
        if changed:
            await query.edit_message_reply_markup(reply_markup=None)
            await context.bot.send_message(uid,'تم تسجيل الدخول وبدأ إيجار البكج لمدة 30 يوم.' if rental_is_bundle(i) else 'تم تسجيل الدخول. حمّل اللعبة وأبلغ الإدارة عند اكتمال التحميل.')
        return
    if action=='backup':
        await query.answer('جاري إرسال النسخة'); await rental_backup_send(context.bot); return
    if action=='stats':
        with sqlite3.connect(DB_FILE) as c:
            rows=c.execute("SELECT game,COUNT(*) n FROM (SELECT game FROM loyalty_orders WHERE status='approved' UNION ALL SELECT game FROM coupon_requests WHERE status='approved') GROUP BY game ORDER BY n DESC,game LIMIT 20").fetchall()
        await query.answer(); await query.edit_message_text('الألعاب الأكثر طلباً — الطلبات المقبولة عبر البوت\n'+('\n'.join(f'{j+1}. {RENTALS[i][0]} — {n}' for j,(i,n) in enumerate(rows) if 0<=i<len(RENTALS)) or 'لا توجد طلبات بعد'),reply_markup=InlineKeyboardMarkup(b('رجوع','rent:admin:0'))); return
    with coupon_db() as c:
        if action == "saleon" and rental_sale_expired():
            action = "campaign"
        if action in ('saleon','saleoff'):
            c.execute("INSERT INTO rental_sale_state(campaign,enabled) VALUES(?,?) ON CONFLICT(campaign) DO UPDATE SET enabled=excluded.enabled", (RENTAL_SALE_CAMPAIGN, int(action=='saleon')))
            action='campaign'
        sale_enabled = rental_sale_enabled(c)
    if action=='campaign':
        expired = rental_sale_expired()
        state_label = 'انتهت' if expired else 'مفعّلة' if sale_enabled else 'متوقفة'
        msg = f'🔥 خصومات ألعاب الإيجار: {state_label}\n{RENTAL_SALE_END_LABEL}'
        rows = [] if expired else b('إيقاف الخصومات' if sale_enabled else 'تشغيل الخصومات', 'rent:saleoff' if sale_enabled else 'rent:saleon')
        rows += b('معاينة الخصومات', 'rent:sale:0') + b('رجوع', 'rent:admin:0')
        await show_rental_order_menu(query, msg, rows)
        return
    if action=='sale':
        ids = [i for i in rental_public_ids() if any(has_rental_sale(k, sale_enabled) for k in rental_group_members(i))]
        page = max(0, min(int(parts[2]), (len(ids)-1)//10))
        rows = []
        for i in ids[page*10:page*10+10]:
            status = rental_group_status(i)
            rows += b(f'{status} {RENTALS[i][0]}', f'rent:game:{i}')
        if page: rows += b('السابق',f'rent:sale:{page-1}')
        if (page+1)*10 < len(ids): rows += b('التالي',f'rent:sale:{page+1}')
        title = '🔥 خصومات ألعاب الإيجار\n' + RENTAL_SALE_END_LABEL if ids else 'انتهت خصومات الإيجار.' if rental_sale_expired() else 'ماكو خصومات حالياً.'
        await show_rental_order_menu(query, title, rows + b('رجوع','rent:list:0'))
        return
    if action in ('list','admin'):
        all_ids = list(range(len(RENTALS))) if action == "admin" else rental_public_ids()
        # Bundles remain first, with each logical game shown once to customers.
        all_ids = [i for i in all_ids if rental_is_bundle(i)] + [i for i in all_ids if not rental_is_bundle(i)]
        page=max(0,min(int(parts[2]),max(0,(len(all_ids)-1)//10))); start=page*10
        rows=[]
        for i in all_ids[start:start+10]:
            if action=="admin":
                a=rental_state(i,'p'); s=rental_state(i,'s')
                status = '🟢' if a.startswith('🟢') and s.startswith('🟢') else '🟡' if a.startswith('🟢') or s.startswith('🟢') else '🔴'
                label = rental_account_label(i) + (' (مخفية)' if i in HIDDEN_RENTALS else '')
            else:
                status = rental_group_status(i)
                label = rental_group_name(i)
            rows+=b(f'{status} {label}',f'rent:{"manage" if action=="admin" else "game"}:{i}')
        nav=[]
        if page: nav.append(InlineKeyboardButton('⬅️ السابق',callback_data=f'rent:{action}:{page-1}'))
        if start+10<len(all_ids): nav.append(InlineKeyboardButton('التالي ➡️',callback_data=f'rent:{action}:{page+1}'))
        if nav: rows.append(nav)
        if action=='admin' and query.message.chat.type == 'private': rows.insert(0, b('📊 لوحة الإيجارات','rent:dash:active:0')[0])
        if action=='admin': rows+=b('➕ إضافة لعبة','cat:add'); rows+=b('📢 إعلان جماعي','cat:broadcast'); rows+=b('📊 الألعاب الأكثر طلباً','rent:stats'); rows+=b('💳 طرق الدفع','paycfg:menu'); rows+=b('💾 نسخة احتياطية','rent:backup')
        if action=='admin': rows+=b('🔥 إدارة خصومات الإيجار','rent:campaign')
        if action=='list' and sale_enabled: rows.insert(0, b('🔥 خصومات الإيجار','rent:sale:0')[0])
        if action=='list': rows.insert(0, b('🔎 بحث عن لعبة للإيجار','rent:search')[0])
        if action=='list': rows+=b('🎟️ كوبوناتي','cp:mine'); rows+=b('🎁 مكافآتي','lo:mine'); rows.append([store_help_button()])
        if admin and action=='list' and query.message.chat.type == 'private': rows.insert(0, b('📊 لوحة الإيجارات','rent:dash:active:0')[0])
        if admin and action=='list': rows+=b('⚙️ إدارة التأجير','rent:admin:0'); rows+=b('🎟️ إدارة الكوبونات','cp:admin'); rows+=b('📋 طلبات الإيجار','lo:admin')
        rows+=b('رجوع','platform:playstation')
        msg=f'🎮 {"إدارة التأجير" if action=="admin" else "تأجير ألعاب PlayStation"}\nالصفحة {page+1} من {max(1,(len(all_ids)+9)//10)}\n🟢 كلاهما متاح | 🟡 أحدهما متاح | 🔴 غير متاح'
    else:
        i=int(parts[2]);
        if not 0 <= i < len(RENTALS):
            await query.answer("اللعبة غير متاحة",show_alert=True); return
        if action in ("copy", "copyok"):
            if not admin or not query.message or query.message.chat.type != "private" or rental_is_bundle(i):
                await query.answer("غير مصرح", show_alert=True); return
            root = rental_group_root(i)
            count = int(parts[3])
            if count != len(rental_group_members(root, visible=False)):
                await show_rental_order_menu(query, "القائمة تغيّرت. حدّثها.", b("رجوع", f"rent:manage:{root}")); return
            if action == "copy":
                await show_rental_order_menu(query, f"إضافة حساب {count+1} لـ {rental_group_name(root)}؟\n"
                    "إذا موجود حساب إضافي بالاسم المطابق، ينربط مع اللعبة مع حفظ حالته. الحساب الجديد يبقى غير متوفر حتى تفعّله.",
                    b("✅ تأكيد إضافة الحساب", f"rent:copyok:{root}:{count}") + b("إلغاء", f"rent:manage:{root}")); return
            result = rental_copy_add(root, count)
            if result is None:
                await show_rental_order_menu(query, "تعذر إضافة الحساب بدون تعارض. ارجع للإدارة وراجع القائمة.", b("رجوع", f"rent:manage:{root}")); return
            copy, linked = result
            await show_rental_order_menu(query, ("تم ربط الحساب الموجود مع حفظ حالته." if linked else "✅ انضاف الحساب الجديد. الأساسي والثانوي غير متوفرين حتى تفعّلهم."),
                b("إدارة الحساب الإضافي", f"rent:manage:{copy}") + b("رجوع للحساب الأول", f"rent:manage:{root}")); return
        if action == "game" and rental_is_multi(i):
            root = rental_group_root(i)
            members = rental_group_members(root)
            if not members:
                await query.answer("اللعبة غير متاحة",show_alert=True); return
            platform = RENTALS[root][1]
            opts = rental_group_offers(root, sale_enabled)
            all_prices = rental_group_offers(root, sale_enabled, available_only=False)
            lines = [f"🎮 {rental_group_name(root)}", "PS4 | PS5" if platform=="45" else "PS5", ""]
            rows = []
            for slot, label in (("p","الأساسي"),("s","الثانوي")):
                count = sum(rental_state(k,slot).startswith("🟢") and
                            any(s == slot and days > 0 and price > 0 for s,days,price in (coupon_price(k,o) for o in range(3)))
                            for k in members)
                lines.append(f"{label}: " + (f"🟢 متوفر ({count})" if count else "🔴 غير متوفر"))
                if not count:
                    with sqlite3.connect(DB_FILE) as c:
                        future = [ends for k in members for (ends,) in c.execute(
                            "SELECT ends FROM rentals WHERE game=? AND slot=? AND state='active' AND ends>?",
                            (k,slot,datetime.now(timezone.utc).timestamp()))]
                    if future:
                        hours = max(1, math.ceil((min(future)-datetime.now(timezone.utc).timestamp())/3600))
                        lines.append(f"التوفر المتوقع بعد {hours//24} يوم و{hours%24} ساعة")
                prices = [(days, original, price) for _, _, opt_slot, days, original, price in all_prices if opt_slot == slot]
                for days, original, price in prices:
                    lines.append(f"{days} يوم — {rental_price_label(original, price)}")
                if not count:
                    rows += b(f"🔔 نبهني عند توفر {label}", f"rent:watch:{root}:{slot}")
                lines.append("")
            lines.append("⚠️ أيام التحميل لا تحتسب من مدة الإيجار.")
            if opts:
                rows = b("🛒 اطلب التأجير", f"lo:options:{root}") + rows
            if any(original > price for _, _, _, _, original, price in all_prices):
                lines.append(RENTAL_SALE_END_LABEL)
            rows += b("🔄 تحديث الحالة", f"rent:game:{root}") + b("رجوع للقائمة", f"rent:list:{rental_public_page(root)}")
            await show_rental_order_menu(query, "\n".join(lines), rows); return
        if i in HIDDEN_RENTALS and not admin and not (action == "watch" and rental_group_members(i)):
            await query.answer("اللعبة غير متاحة",show_alert=True); return
        name,platform,d1,p1,d2,p2,d3,p3=RENTALS[i]
        if action=='bundle_games':
            if not rental_is_bundle(i): await query.answer('خيار غير صالح',show_alert=True); return
            games = RENTAL_BUNDLE_TITLES[name]
            title = '🎮 ألعاب البكج ٢' if name == RENTAL_BUNDLE_2_NAME else '🎮 ألعاب البكج'
            await show_rental_order_menu(query, title+'\nبعض الألعاب خاصة بـPS5.\n\n'+'\n'.join('• '+game for game in games), b('رجوع',f'rent:game:{i}'))
            return
        if action=='days':
            slot=parts[3]
            if slot not in ('p','s'):
                await query.answer('خيار غير صالح'); return
            await query.answer()
            prompt = await query.message.reply_text(f'ردّ على هالرسالة بعدد الأيام المتبقية لـ {name} — {"أساسي" if slot=="p" else "ثانوي"}. صفر يبقي الحساب محجوزاً. للإلغاء اضغط أي زر بالقائمة أو اكتب /start.',reply_markup=ForceReply())
            context.user_data['rental_days_input']=(i,slot,prompt.message_id)
            return
        if action in ('customer','clearcustomer'):
            slot=parts[3]
            if slot not in ('p','s'):
                await query.answer('خيار غير صالح'); return
            if action=='customer':
                await query.answer()
                prompt = await query.message.reply_text(f'ردّ على هالرسالة باسم أو رابط الزبون — {name} / {"أساسي" if slot=="p" else "ثانوي"}. حفظ الزبون يحجز الحساب إذا كان متاحاً. للإلغاء اضغط أي زر بالقائمة أو اكتب /start.',reply_markup=ForceReply())
                context.user_data['rental_customer_input']=(i,slot,prompt.message_id)
                return
            with sqlite3.connect(DB_FILE) as c:
                c.execute('DELETE FROM rental_customers WHERE game=? AND slot=?',(i,slot))
            action='manage'
        if action == 'watch':
            slot=parts[3]
            if slot not in ('p','s'):
                await query.answer('خيار غير صالح'); return
            if rental_group_available(i,slot):
                await query.answer('الحساب متوفر الآن',show_alert=True); return
            with sqlite3.connect(DB_FILE) as c:
                c.execute('INSERT OR IGNORE INTO rental_watch VALUES(?,?,?)',(rental_group_root(i),slot,query.from_user.id))
            await query.answer('تم تسجيل التنبيه، نراسلك عند التوفر',show_alert=True); return
        if action in ('set','confirm'):
            slot,state=parts[3:5]; days=int(parts[5])
            if slot not in ('p','s') or state not in ('free','active','hold') or (state=='active' and days not in ((d1,d2) if slot=='p' else (d3,))):
                await query.answer('خيار غير صالح',show_alert=True); return
            if action=='set':
                await query.answer(); await query.edit_message_text(f'تأكيد تغيير حالة {name} — {"أساسي" if slot=="p" else "ثانوي"} إلى {dict(free="متوفر",download="جاري التحميل",active=f"تأجير {days} يوم",hold="غير متوفر")[state]}؟',reply_markup=InlineKeyboardMarkup([*b('تأكيد',f'rent:confirm:{i}:{slot}:{state}:{days}'),*b('إلغاء',f'rent:manage:{i}')])) ; return
            rental_set(i,slot,state,days); action='manage'
        price_lines = []
        for o in range(3):
            _, days, original, current = rental_offer_price(i, o, sale_enabled)
            price_lines.append(f'{days} يوم — {rental_price_label(original, current)}')
        if rental_is_bundle(i):
            msg=f'🎮 {name}\nPS4 | PS5\nبعض الألعاب خاصة بـPS5.\n\nالأساسي: {rental_state(i,"p")}\n{price_lines[0]}\n\nالثانوي: {rental_state(i,"s")}\n{price_lines[2]}\n\nيبدي الشهر من تأكيد تسجيل الدخول.'
        else:
            msg=f'🎮 {name}\n{"PS4 | PS5" if platform=="45" else "PS5"}\n\nالأساسي: {rental_state(i,"p")}\n{price_lines[0]}\n{price_lines[1]}\n\nالثانوي: {rental_state(i,"s")}\n{price_lines[2]}\n\n⚠️ أيام التحميل لا تحتسب من مدة الإيجار.'
        if has_rental_sale(i, sale_enabled):
            msg += '\n\n' + RENTAL_SALE_END_LABEL
        rows=[]
        if action=='manage':
            if not rental_is_bundle(i):
                root = rental_group_root(i)
                count = len(rental_group_members(root, visible=False))
                rows+=b('✏️ تعديل الأسعار والمدد',f'cat:edit:{i}')
                if query.message.chat.type == 'private':
                    if count < 20:
                        rows+=b('➕ إضافة حساب إضافي',f'rent:copy:{root}:{count}')
                    for member in rental_group_members(root, visible=False):
                        if member != i:
                            rows+=b(f'إدارة {rental_account_label(member)}',f'rent:manage:{member}')
                if rental_is_multi(i):
                    msg += f'\n\n📦 {rental_account_label(i)} | عدد الحسابات: {count}'
            rows+=b('إعادة إظهار اللعبة' if i in HIDDEN_RENTALS else 'حذف اللعبة',f'cat:{"restore" if i in HIDDEN_RENTALS else "delete"}:{i}')
            msg += '\n\n👤 الزبون الأساسي: '+rental_customer(i,'p')+'\n👤 الزبون الثانوي: '+rental_customer(i,'s')
            for slot,label,options in [('p','أساسي',(d1,d2)),('s','ثانوي',(d3,))]:
                rows+=b(f'📅 {label}: تعديل الأيام المتبقية',f'rent:days:{i}:{slot}')
                rows+=b(f'✏️ {label}: إضافة / تعديل الزبون',f'rent:customer:{i}:{slot}')
                rows+=b(f'🗑 {label}: حذف الزبون',f'rent:clearcustomer:{i}:{slot}')
                for state,title in [('free','متوفر'),('hold','غير متوفر')]: rows+=b(f'{label}: {title}',f'rent:set:{i}:{slot}:{state}:0')
                for days in options:
                    if days > 0: rows+=b(f'{label}: بدء {days} يوم',f'rent:set:{i}:{slot}:active:{days}')
        elif any(rental_state(i,s).startswith('🟢') for s in ('p','s')):
            rows+=b('🛒 اطلب التأجير',f'lo:options:{i}')
        if action=='game':
            if rental_is_bundle(i): rows+=b('🎮 شوف ألعاب البكج',f'rent:bundle_games:{i}')
            for slot,label in [('p','الأساسي'),('s','الثانوي')]:
                if not rental_state(i,slot).startswith('🟢'): rows+=b(f'🔔 نبهني عند توفر {label}',f'rent:watch:{i}:{slot}')
            rows+=b('🔄 تحديث الحالة',f'rent:game:{i}')
        rows+=b('رجوع للقائمة',f'rent:{"admin" if action=="manage" else "list"}:{0 if rental_is_bundle(i) or action=="manage" else rental_public_page(i)}')
    await query.answer()
    try:
        await query.edit_message_text(msg,reply_markup=InlineKeyboardMarkup(rows))
    except Exception as e:
        if "message is not modified" not in str(e).lower(): raise


async def button_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    query = update.callback_query

    if not query:
        return

    data = query.data or ""
    if not data.startswith("trade:"):
        trade_clear(context)
    context.user_data.pop("clash_skin_input", None)
    if data.startswith("cskin:"):
        await clash_skin_callback(query, context, data)
        return
    context.user_data.pop("steam_catalog_input", None)
    if not data.startswith("subdeliver:"):
        context.user_data.pop("subscription_delivery_input", None)
        context.user_data.pop("subscription_delivery_confirm", None)
    if not data.startswith("subprice:"):
        context.user_data.pop("subscription_price_input", None)
        context.user_data.pop("subscription_price_confirm", None)
    context.user_data.pop("store_help_prompt",None)
    context.user_data.pop("payment_config_input", None)
    context.user_data.pop("rental_customer_input", None)
    context.user_data.pop("rental_days_input", None)
    context.user_data.pop("rental_search_prompt", None)

    user = query.from_user
    user_id = user.id

    if data.startswith("pubg:"):
        context.user_data.pop("catalog_input", None)
        await pubg_topup_callback(query, context, data)
        return
    context.user_data.pop("pubg_input", None)
    context.user_data.pop("pubg_confirmation", None)

    if data.startswith("trade:"):
        context.user_data.pop("catalog_input", None)
        context.user_data.pop("broadcast_draft", None)
        context.user_data.pop("payment_proof_input", None)
        await trade_callback(query, context, data)
        return

    if data.startswith("steam:"):
        await steam_catalog_callback(query, context, data)
        return

    if data.startswith("cinv:"):
        await channel_invite_callback(query, context, data)
        return

    if data.startswith("give:"):
        await contest_callback(update, context)
        return

    if data.startswith("cat:"):
        await catalog_callback(query,context)
        return
    context.user_data.pop("catalog_input",None)
    if data.startswith("lo:"):
        await loyalty_handler(query, context)
        return

    if data.startswith("cp:"):
        await coupon_handler(query, context)
        return

    if data.startswith("paycfg:"):
        await payment_admin_callback(query, context, data)
        return

    if data.startswith("paymethod:"):
        await payment_method_callback(query, context, data)
        return

    if data.startswith("payproof:"):
        await payment_proof_prompt(query, context, data)
        return

    if data.startswith("help:"):
        await store_help_callback(query, context, data)
        return

    if data.startswith("rent:"):
        await rental_handler(query, data, context)
        return

    # =====================================================
    # اختيار المنصة
    # =====================================================
    if data == "platform:choose":
        await query.answer()
        await query.edit_message_text(
            "🎮 <b>SA STORE</b>\n\nاختار المنصة:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎮 PlayStation", callback_data="platform:playstation")],
                [InlineKeyboardButton("🟢 Xbox", callback_data="platform:xbox")],
                [steam_nav_button()],
                *ultimate_promo_nav_rows(query.message.chat.type),
                *trade_nav_rows(query.from_user.id, query.message.chat.type),
            ])
        )
        return

    if data.startswith("platform:"):
        platform = data.split(":", 1)[1]
        if platform not in ("xbox", "playstation"):
            await query.answer("منصة غير معروفة", show_alert=True)
            return
        context.user_data["platform"] = platform
        await query.answer("تم اختيار المنصة")
        if platform == "playstation":
            message = (
                "🎮 <b>SA STORE — PlayStation</b>\n\n"
                "اختار الخدمة اللي تريدها:"
            )
            buttons = [
                [InlineKeyboardButton("🔎 أسعار الألعاب", callback_data="psprice:search")],
                [InlineKeyboardButton("🛒 اشتراكات PlayStation Plus", callback_data="psplus_menu")],
                [InlineKeyboardButton("🇹🇷 أسعار البطاقات التركية", callback_data="pscards:tr")],
                [InlineKeyboardButton("🎮 تأجير الألعاب", callback_data="rent:list:0")],
                *([[InlineKeyboardButton("📊 لوحة الإيجارات", callback_data="rent:dash:active:0")]] if ADMIN_CHAT_ID and str(query.from_user.id) == str(ADMIN_CHAT_ID) and query.message.chat.type == "private" else []),
                [store_help_button()],
                [InlineKeyboardButton("🔄 تغيير المنصة", callback_data="platform:choose")],
            ]
        else:
            message = (
                "🟢 <b>SA STORE — Xbox</b>\n\n"
                "اختار الخدمة اللي تريدها:"
            )
            buttons = [
                [InlineKeyboardButton("🔎 أسعار الألعاب", callback_data="xbprice:search")],
                *ultimate_promo_nav_rows(query.message.chat.type),
                [InlineKeyboardButton("🛒 اشتراكات Game Pass", callback_data="gpass_menu")],
                *([[InlineKeyboardButton("🇹🇷 أسعار بطاقات Xbox التركية", callback_data="xbcards:tr")]] if XBOX_TURKISH_CARDS else []),
                [store_help_button()],
                [InlineKeyboardButton("🔄 تغيير المنصة", callback_data="platform:choose")],
            ]
        await query.edit_message_text(
            message, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    # =====================================================
    # نتائج PlayStation
    # =====================================================
    if data in ("psprice:search", "xbprice:search"):
        platform, label = ("playstation", "PlayStation") if data == "psprice:search" else ("xbox", "Xbox")
        context.user_data["platform"] = platform
        await query.answer()
        await query.edit_message_text(
            f"🔎 <b>أسعار ألعاب {label}</b>\n\n"
            f"اكتب اسم اللعبة أو أرسل رابطها من {label} Store هنا.\n"
            "🇹🇷 الأسعار من الستور التركي.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"⬅️ رجوع إلى {label}", callback_data=f"platform:{platform}")],
            ]),
        )
        return

    if data.startswith(("psregion:", "psregionpick:")):
        await query.answer("تم إلغاء اختيار الريجن؛ افتح قسم PlayStation من القائمة مجدداً.", show_alert=True)
        return
    if data in STORE_CARD_CATEGORIES:
        platform, label = ("xbox", "Xbox") if data == "xbcards:tr" else ("playstation", "PlayStation")
        offers = subscription_offers(data)
        if not offers:
            await query.answer("بطاقات هالستور مو متوفرة هسه.", show_alert=True)
            return
        lines = [f"🇹🇷 <b>أسعار بطاقات {label} التركية</b>", ""]
        lines.extend(f"▫️ {amount} — {price:,} دينار عراقي" for _, _, amount, price, _, _ in offers.values())
        lines += ["", "اختار فئة البطاقة حتى تطلبها من البوت:"]
        await query.answer()
        await query.edit_message_text(
            "\n".join(lines), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                *subscription_checkout_buttons(offers),
                *subscription_orders_menu_buttons(query),
                [InlineKeyboardButton(f"⬅️ رجوع إلى {label}", callback_data=f"platform:{platform}")],
            ]),
        )
        return

    if data == "subscriptions:all":
        if query.message.chat.type != "private":
            await query.answer("افتح البوت بالخاص.", show_alert=True)
            return
        await show_rental_order_menu(query, SUBSCRIPTIONS_MENU_TEXT, subscriptions_menu_rows())
        return

    if data == "psplus_menu":
        await query.answer()
        await query.edit_message_text(
            "🎮 <b>اشتراكات PlayStation Plus</b>\n\n"
            "🇺🇦 ريجن أوكراني\nاختار نوع الاشتراك:",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔵 بلس عادي — Essential", callback_data="psplus:essential")],
                [InlineKeyboardButton("🟡 بلس اكسترا — Extra", callback_data="psplus:extra")],
                [InlineKeyboardButton("🟣 بلس ديلوكس — Deluxe", callback_data="psplus:deluxe")],
                *subscription_orders_menu_buttons(query),
                [InlineKeyboardButton("⬅️ رجوع", callback_data="platform:playstation")],
            ])
        )
        return

    if data.startswith("psplus:"):
        key = data.split(":", 1)[1]
        plan = PS_PLUS_PLANS.get(key)
        if not plan:
            await query.answer("الاشتراك غير متوفر", show_alert=True)
            return
        title = plan[0]
        offers = subscription_offers(f"psplus:{key}")
        prices = "".join(f"▫️ {duration} — <b>{amount:,} دينار</b>\n" for _, _, duration, amount, _, _ in offers.values())
        message = (
            f"🎮 <b>{title}</b>\n🇺🇦 ريجن أوكراني\n\n"
            f"{prices}\n"
            "✅ شراء رسمي 100%\n"
            "✅ حساب قابل للتجديد عند انتهاء الاشتراك\n"
            "✅ تقدر تغير جميع معلومات الحساب بعد الاستلام\n"
            "✅ لغة المتجر روسية والألعاب إنكليزية وبعضها يدعم العربية\n"
            "🛡 ضمان طوال مدة الاشتراك"
        )
        await query.answer()
        await query.edit_message_text(message, parse_mode="HTML", reply_markup=InlineKeyboardMarkup([
            *subscription_checkout_buttons(offers),
            [InlineKeyboardButton("⬅️ رجوع لاشتراكات PlayStation", callback_data="psplus_menu")],
            [InlineKeyboardButton("🛒 كل الاشتراكات", callback_data="subscriptions:all")],
        ]))
        return

    if data.startswith("psselect:"):
        product_id = data.split(":", 1)[1]
        await query.answer("⏳ جاري جلب السعر...")
        try:
            info = PS_SEARCH_CACHE.get(product_id)
            if not info:
                choices = PS_SELECTIONS.get(user_id, [])
                selected = next((x for x in choices if x.get("id") == product_id), None)
                info = await asyncio.to_thread(
                    get_playstation_game_info,
                    product_id,
                    selected.get("name") if selected else None,
                    selected.get("url") if selected else None,
                )
                PS_SEARCH_CACHE[product_id] = info
            message, keyboard = create_playstation_result(info)
            await query.edit_message_text(message, parse_mode="HTML", reply_markup=keyboard)
        except Exception as error:
            print("PS SELECT ERROR:", product_id, repr(error))
            await query.edit_message_text("❌ ماكدرت أجيب سعر اللعبة. جرّب البحث مرة ثانية.")
        return

    # =====================================================
    # متجر اشتراكات Game Pass
    # =====================================================
    if data.startswith("subdeliver:"):
        await subscription_delivery_callback(query, context)
        return

    if data.startswith("subprice:"):
        await subscription_price_callback(query, context)
        return

    if data.startswith("myord:"):
        await customer_orders_callback(query)
        return
    if data.startswith("gpord:"):
        await game_pass_order_menu(query, context)
        return

    if data == "discounts:ultimate":
        if query.message.chat.type != "private":
            await query.answer("افتح البوت بالخاص.", show_alert=True)
            return
        offers = subscription_offers(ULTIMATE_PROMO_CATEGORY)
        back = [[InlineKeyboardButton("⬅️ رجوع إلى Xbox", callback_data="platform:xbox")]]
        if not offers:
            await show_rental_order_menu(query, "انتهى عرض Game Pass Ultimate.", back)
            return
        await show_rental_order_menu(query,
            "🔥 Game Pass Ultimate Xbox\nعروض لمدة أسبوعين — حساب جديد", [
                *subscription_checkout_buttons(offers),
                [InlineKeyboardButton("📋 طلباتي", callback_data="gpord:mine")],
                *back,
            ])
        return

    if data == "gpass_menu":
        buttons = [
            *ultimate_promo_nav_rows(query.message.chat.type),
            [InlineKeyboardButton("🎮 Game Pass Ultimate XBOX", callback_data="gpass:ultimate")],
            [InlineKeyboardButton("💻 Game Pass PC", callback_data="gpass:pc")],
            [InlineKeyboardButton("🎮 Game Pass Core XBOX", callback_data="gpass:core")],
            *subscription_orders_menu_buttons(query),
        ]
        await query.answer()
        await query.edit_message_text(
            "🛒 <b>اشتراكات Game Pass</b>\n\nاختار الاشتراك اللي تريده:",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if data.startswith("gpass:"):
        key = data.split(":", 1)[1]
        product = GAME_PASS_PRODUCTS.get(key)
        if not product:
            await query.answer("المنتج غير متوفر", show_alert=True)
            return
        offers = subscription_offers(key)
        lines = [f"<b>{product['title']}</b>", ""]
        for section_label, renewal in (("🆕 حساب جديد", False), ("🔄 تجديد Game Pass", True)):
            prices = [(duration, amount) for _, plan, duration, amount, _, _ in offers.values()
                      if plan.endswith(" — تجديد") == renewal]
            if prices:
                lines.append(f"<b>{section_label}</b>")
                lines.extend(f"▫️ {duration} — {amount:,} دينار" for duration, amount in prices)
                lines.append("")
        lines.append("اختار المدة حتى تطلب الاشتراك من البوت:")
        buttons = subscription_checkout_buttons(offers)
        buttons.append([InlineKeyboardButton("⬅️ رجوع لاشتراكات Game Pass", callback_data="gpass_menu")])
        buttons.append([InlineKeyboardButton("🛒 كل الاشتراكات", callback_data="subscriptions:all")])
        await query.answer()
        await query.edit_message_text(
            "\n".join(lines).strip(), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    # =====================================================
    # آخر عمليات البحث
    # =====================================================
    if data == "recentlist":
        rows = get_recent_searches(user_id, 10)
        if not rows:
            await query.answer("ما عندك عمليات بحث سابقة", show_alert=True)
            return
        buttons = []
        for product_id, game_name, url, price in rows:
            buttons.append([InlineKeyboardButton(
                f"🎮 {game_name[:38]} — {format_store_price(price)}",
                callback_data=f"recent:{product_id}"
            )])
        buttons.append([InlineKeyboardButton("🏠 رجوع", callback_data="recentback")])
        await query.answer()
        await query.edit_message_text(
            "🕘 <b>آخر 10 ألعاب بحثت عنها:</b>\n\nاختار لعبة لعرض سعرها من جديد.",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if data == "recentback":
        await query.answer("اكتب اسم اللعبة للبحث عنها")
        return

    if data.startswith("recent:") or data.startswith("refresh:"):
        product_id = data.split(":", 1)[1]
        is_refresh = data.startswith("refresh:")
        try:
            info = await asyncio.to_thread(get_game_info_by_product_id, product_id)
            refreshed_id, game_name, turkey_price, original_price, end_date = info
            last = get_last_request(user_id, refreshed_id)
            url = last[1] if last else f"https://www.xbox.com/tr-TR/games/store/{refreshed_id}"
            message, keyboard = create_game_result(
                update, refreshed_id, game_name, turkey_price, original_price,
                end_date, url
            )
            await query.answer("✅ تم تحديث السعر" if is_refresh else "✅ تم فتح اللعبة")
            await query.edit_message_text(message, parse_mode="HTML", reply_markup=keyboard)
        except Exception as error:
            print("REFRESH/RECENT ERROR:", repr(error))
            await query.answer("❌ ماكدرت أجيب السعر حاليًا، جرّب بعدين", show_alert=True)
        return

    # =====================================================
    # سجل الطلبات - للأدمن فقط
    # =====================================================

    if data == "adminorders":

        if not ADMIN_CHAT_ID or str(user_id) != str(ADMIN_CHAT_ID):
            await query.answer(
                "❌ هذا القسم للأدمن فقط",
                show_alert=True
            )
            return

        orders = get_orders(50)

        if not orders:
            await query.answer()
            await query.edit_message_text(
                "🧾 <b>سجل الطلبات</b>\n\n"
                "ماكو طلبات مسجلة حالياً.",
                parse_mode="HTML"
            )
            return

        lines = ["🧾 <b>سجل الطلبات</b>", ""]

        for order_id, customer_name, game_name, price, created_at in orders:
            price_text = (
                format_store_price(price)
                if price is not None
                else "غير معروف"
            )
            lines.append(
                f"<b>#{order_id}</b> 🎮 {game_name[:45]}\n"
                f"👤 {customer_name}\n"
                f"💰 {price_text} 🇮🇶\n"
                f"🕐 {created_at}"
            )
            lines.append("────────────")

        lines.append("\n📌 آخر 50 طلب فقط")

        await query.answer()
        await query.edit_message_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🔄 تحديث",
                        callback_data="adminorders"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🏠 الرئيسية",
                        callback_data="adminhome"
                    )
                ]
            ])
        )
        return

    # =====================================================
    # الرئيسية
    # =====================================================

    if data == "home":
        await query.answer()

        buttons = []
        if ADMIN_CHAT_ID and str(user_id) == str(ADMIN_CHAT_ID):
            buttons.append([
                InlineKeyboardButton(
                    "🧾 سجل الطلبات",
                    callback_data="adminorders"
                )
            ])

        buttons.extend([
            [InlineKeyboardButton("🎮 PlayStation", callback_data="platform:playstation")],
            [InlineKeyboardButton("🟢 Xbox", callback_data="platform:xbox")],
        ])
        await query.edit_message_text(
            "🎮 <b>SA STORE</b>\n\nاختار المنصة للبحث عن الألعاب والأسعار:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    # =====================================================
    # الرئيسية - للأدمن
    # =====================================================

    if data == "adminhome":

        if not ADMIN_CHAT_ID or str(user_id) != str(ADMIN_CHAT_ID):
            await query.answer(
                "❌ هذا القسم للأدمن فقط",
                show_alert=True
            )
            return

        await query.answer()
        await query.edit_message_text(
            "🎮 <b>SA STORE</b>\n\nاختار المنصة للبحث:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎮 PlayStation", callback_data="platform:playstation")],
                [InlineKeyboardButton("🟢 Xbox", callback_data="platform:xbox")],
                [InlineKeyboardButton("🧾 سجل الطلبات", callback_data="adminorders")],
            ])
        )
        return

    # =====================================================
    # اختيار نتيجة البحث
    # =====================================================

    if (
        data.startswith("searchselect:")
        or data.startswith("suggestsearch:")
    ):

        is_suggestion = data.startswith(
            "suggestsearch:"
        )

        product_id = data.split(
            ":",
            1
        )[1].upper()

        await query.answer(
            "⏳ جاري جلب السعر..."
            if not is_suggestion
            else "⏳ جاري جلب اللعبة المقترحة..."
        )

        try:

            # نستخدم الكاش أولاً، وإذا البوت أعاد التشغيل
            # نستخدم Product ID مباشرة.
            info = SEARCH_RESULT_CACHE.get(
                product_id
            )

            if info is None:

                info = await asyncio.to_thread(
                    get_game_info_by_product_id,
                    product_id
                )

                SEARCH_RESULT_CACHE[product_id] = info

            (
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date
            ) = info

            message, keyboard = create_game_result(
                query,
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date,
                f"xboxid:{resolved_product_id}",
                show_back=(
                    True
                    if not is_suggestion
                    else user_id in SEARCH_SELECTIONS
                )
            )

            await query.edit_message_text(
                message,
                parse_mode="HTML",
                reply_markup=keyboard
            )

        except Exception as error:

            print(
                "SEARCH SELECT ERROR:",
                product_id,
                repr(error)
            )

            await query.edit_message_text(
                "❌ ماكدرت أجيب سعر اللعبة، "
                "حاول مرة ثانية."
            )

        return

    # =====================================================
    # الرجوع إلى قائمة إصدارات اللعبة
    # =====================================================

    if data == "backsearch":

        results = SEARCH_SELECTIONS.get(
            user_id
        )

        if not results:

            await query.answer(
                "❌ قائمة الإصدارات غير متوفرة، ابحث عن اللعبة مرة ثانية.",
                show_alert=True
            )

            return

        buttons = []

        for result_product_id, result_name in results:

            display_name = normalize_edition_name(
                result_name
            )

            buttons.append(
                [
                    InlineKeyboardButton(
                        f"🎮 {display_name[:50]}",
                        callback_data=(
                            f"searchselect:{result_product_id}"
                        )
                    )
                ]
            )

        await query.answer(
            "🔙 رجعناك لقائمة الإصدارات"
        )

        await query.edit_message_text(
            "🔍 <b>لكيت أكثر من نتيجة:</b>\n\n"
            "اختار اللعبة المطلوبة 👇",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                buttons
            )
        )

        return

    # =====================================================
    # نسخ السعر / معلومات اللعبة
    # =====================================================

    if data.startswith("copy:"):

        product_id = data.split(":", 1)[1]
        last_request = get_last_request(user_id, product_id)

        if not last_request:
            await query.answer(
                "❌ معلومات اللعبة غير متوفرة، ابحث عنها مرة ثانية.",
                show_alert=True
            )
            return

        game_name, url, current_price = last_request

        copy_text = (
            f"🎮 {game_name}\n"
            f"💰 السعر: {format_store_price(current_price)} 🇮🇶\n"
            f"🔗 رابط اللعبة: {url}"
        )

        try:
            info = await asyncio.to_thread(
                get_game_info_by_product_id,
                product_id
            )

            _, _, turkey_price, original_price, _ = info

            if (
                original_price is not None
                and original_price > turkey_price
            ):
                discount_percent = round(
                    ((original_price - turkey_price) / original_price) * 100
                )
                copy_text += f"\n📉 الخصم: {discount_percent}%"
        except Exception:
            pass

        await query.answer("📋 تم تجهيز معلومات اللعبة")
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=copy_text
        )
        return

    # =====================================================
    # إضافة للمفضلة
    # =====================================================

    if data.startswith("favadd:"):

        product_id = data.split(":", 1)[1]
        last_request = get_last_request(user_id, product_id)

        if not last_request:
            await query.answer(
                "❌ ابحث عن اللعبة مرة ثانية.",
                show_alert=True
            )
            return

        game_name, url, current_price = last_request
        add_favorite(user_id, product_id, game_name, url, current_price)

        has_discount = False

        try:
            info = await asyncio.to_thread(
                get_game_info_by_product_id,
                product_id
            )
            _, _, turkey_price, original_price, _ = info
            has_discount = (
                original_price is not None
                and original_price > turkey_price
            )
        except Exception:
            pass

        await query.answer("⭐ تمت إضافة اللعبة للمفضلة")

        await query.edit_message_reply_markup(
            reply_markup=get_game_keyboard(
                product_id,
                alert_exists(user_id, product_id),
                show_back=user_id in SEARCH_SELECTIONS,
                has_discount=has_discount,
                is_favorite=True,
                game_name=(last_request[0] if last_request else None)
            )
        )
        return

    # =====================================================
    # إزالة من المفضلة
    # =====================================================

    if data.startswith("favremove:"):

        product_id = data.split(":", 1)[1]
        remove_favorite(user_id, product_id)

        await query.answer("💔 تمت إزالة اللعبة من المفضلة")

        # نعيد جلب معلومات آخر طلب حتى نعرف هل عليها تخفيض أم لا.
        last_request = get_last_request(user_id, product_id)
        has_discount = False

        if last_request:
            try:
                info = await asyncio.to_thread(
                    get_game_info_by_product_id,
                    product_id
                )
                _, _, turkey_price, original_price, _ = info
                has_discount = (
                    original_price is not None
                    and original_price > turkey_price
                )
            except Exception:
                pass

        await query.edit_message_reply_markup(
            reply_markup=get_game_keyboard(
                product_id,
                alert_exists(user_id, product_id),
                show_back=user_id in SEARCH_SELECTIONS,
                has_discount=has_discount,
                is_favorite=False,
                game_name=(last_request[0] if last_request else None)
            )
        )
        return

    # =====================================================
    # قائمة المفضلة
    # =====================================================

    if data == "favlist":

        favorites = get_favorites(user_id)

        if not favorites:
            await query.answer(
                "⭐ ما عندك ألعاب بالمفضلة حالياً.",
                show_alert=True
            )
            return

        buttons = []

        for product_id, game_name, url, current_price in favorites:
            buttons.append([
                InlineKeyboardButton(
                    f"⭐ {game_name[:50]}",
                    callback_data=f"favopen:{product_id}"
                )
            ])

        await query.answer()
        await query.edit_message_text(
            "⭐ <b>ألعابك المفضلة:</b>\n\n"
            "اختار لعبة حتى تشوف سعرها الحالي 👇",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    # =====================================================
    # فتح لعبة من المفضلة
    # =====================================================

    if data.startswith("favopen:"):

        product_id = data.split(":", 1)[1]

        await query.answer("⏳ جاري تحديث السعر...")

        try:
            info = await asyncio.to_thread(
                get_game_info_by_product_id,
                product_id
            )

            (
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date
            ) = info

            message, keyboard = create_game_result(
                query,
                resolved_product_id,
                game_name,
                turkey_price,
                original_price,
                end_date,
                f"xboxid:{resolved_product_id}",
                show_back=False
            )

            await query.edit_message_text(
                message,
                parse_mode="HTML",
                reply_markup=keyboard
            )

        except Exception as error:
            print("FAVORITE OPEN ERROR:", product_id, repr(error))
            await query.edit_message_text(
                "❌ ماكدرت أحدث سعر اللعبة، حاول مرة ثانية."
            )

        return

    # =====================================================
    # تفعيل التنبيه
    # =====================================================

    if data.startswith(
        "alert:"
    ):

        product_id = data.split(
            ":",
            1
        )[1]

        last_request = get_last_request(
            user_id,
            product_id
        )

        if not last_request:

            await query.answer(
                "❌ ابحث عن اللعبة مرة ثانية",
                show_alert=True
            )

            return

        (
            game_name,
            url,
            current_price
        ) = last_request

        added = add_alert(
            user_id,
            query.message.chat_id,
            product_id,
            game_name,
            url,
            current_price
        )

        if not added:

            await query.answer(
                "🔔 التنبيه مفعّل مسبقاً",
                show_alert=True
            )

            return

        await query.answer(
            "🔔 تم تفعيل التنبيه!",
            show_alert=True
        )

        await query.edit_message_reply_markup(
            reply_markup=get_game_keyboard(
                product_id,
                True,
                show_back=user_id in SEARCH_SELECTIONS,
                has_discount=False,
                is_favorite=favorite_exists(user_id, product_id),
                game_name=game_name
            )
        )

        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=(
                "🔔 <b>تم تفعيل تنبيه انخفاض السعر</b>\n\n"
                f"🎮 {game_name}\n"
                f"💰 السعر الحالي: "
                f"<b>{format_store_price(current_price)}</b> 🇮🇶\n\n"
                "راح أنبهك إذا نزل السعر."
            ),
            parse_mode="HTML"
        )

        return

    # =====================================================
    # إلغاء التنبيه
    # =====================================================

    if data.startswith(
        "cancel:"
    ):

        product_id = data.split(
            ":",
            1
        )[1]

        cancelled = cancel_alert(
            user_id,
            product_id
        )

        if cancelled:

            await query.answer(
                "🔕 تم إلغاء التنبيه",
                show_alert=True
            )

            last_request = get_last_request(user_id, product_id)
            game_name_for_keyboard = (
                last_request[0] if last_request else None
            )

            await query.edit_message_reply_markup(
                reply_markup=get_game_keyboard(
                    product_id,
                    False,
                    show_back=True,
                    has_discount=False,
                    is_favorite=favorite_exists(user_id, product_id),
                    game_name=game_name_for_keyboard
                )
            )

        else:

            await query.answer(
                "ماكو تنبيه فعال لهذه اللعبة",
                show_alert=True
            )

        return

    # =====================================================
    # بدء الطلب: عرض تأكيد قبل تسجيله وإرساله للأدمن
    # =====================================================

    if data.startswith("order:"):

        product_id = data.split(":", 1)[1].upper()
        last_request = get_last_request(user_id, product_id)

        if not last_request:
            await query.answer(
                "ما لكيت معلومات اللعبة. ابحث عنها مرة ثانية.",
                show_alert=True
            )
            return

        game_name, game_url, current_price = last_request
        context.user_data["pending_order"] = {
            "product_id": product_id,
            "game_name": game_name,
            "price": current_price,
        }

        price_text = (
            format_store_price(current_price)
            if current_price is not None
            else "غير متوفر"
        )

        confirm_keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "✅ تأكيد الطلب",
                    callback_data=f"confirmorder:{product_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ إلغاء",
                    callback_data=f"cancelorder:{product_id}"
                )
            ]
        ])

        await query.answer()
        await query.message.reply_text(
            "🛒 <b>تأكيد طلب الشراء</b>\n\n"
            f"🎮 اللعبة: <b>{game_name}</b>\n"
            f"💰 السعر: <b>{price_text}</b> 🇮🇶\n\n"
            "تأكد من اسم اللعبة والسعر، وبعدها اضغط «تأكيد الطلب».",
            parse_mode="HTML",
            reply_markup=confirm_keyboard
        )
        return

    # =====================================================
    # تأكيد الطلب: يسجّل الطلب ويرسله للأدمن بعد موافقة الزبون
    # =====================================================

    if data.startswith("confirmorder:"):

        product_id = data.split(":", 1)[1].upper()
        pending = context.user_data.get("pending_order")

        if not pending or pending.get("product_id") != product_id:
            await query.answer(
                "انتهت صلاحية التأكيد. اضغط «اطلب الآن» من جديد.",
                show_alert=True
            )
            return

        game_name = pending.get("game_name") or "لعبة Xbox"
        current_price = pending.get("price")
        customer_name = f"@{user.username}" if user.username else (user.full_name or "بدون اسم")

        save_order(
            user_id,
            customer_name,
            game_name,
            product_id,
            current_price
        )

        price_text = (
            f"\n💰 السعر: <b>{format_store_price(current_price)}</b> 🇮🇶"
            if current_price is not None
            else "\n💰 السعر: <b>غير متوفر</b>"
        )

        admin_message = (
            "🛒 <b>طلب شراء مؤكّد!</b>\n\n"
            f"🎮 اللعبة: <b>{game_name}</b>\n"
            f"👤 الزبون: <b>{customer_name}</b>\n"
            f"🆔 ID: <code>{user_id}</code>"
            f"{price_text}"
        )

        admin_sent = False
        if not ADMIN_CHAT_ID:
            print(
                "ADMIN ERROR: ADMIN_CHAT_ID is empty. "
                "Set it in Railway Variables to the admin's numeric Telegram ID."
            )
        else:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_CHAT_ID,
                    text=admin_message,
                    parse_mode="HTML"
                )
                admin_sent = True
            except Exception as error:
                # Keep the full exception in Railway logs to diagnose bad ID,
                # blocked bot, or an admin chat that has not started the bot.
                print(
                    "ADMIN ERROR: send_message failed. "
                    f"ADMIN_CHAT_ID={ADMIN_CHAT_ID!r}; "
                    f"error_type={type(error).__name__}; error={error!r}"
                )

        context.user_data.pop("pending_order", None)
        customer_keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 تواصل مع @Sijadsa", url=ORDER_URL)]
        ])

        await query.answer("✅ تم تأكيد الطلب")
        await query.edit_message_text(
            "✅ <b>تم تأكيد طلبك</b>\n\n"
            f"🎮 اللعبة: <b>{game_name}</b>\n"
            f"💰 السعر: <b>{format_store_price(current_price) if current_price is not None else 'غير متوفر'}</b> 🇮🇶\n\n"
            + ("وصل طلبك للمتجر، وتكدر تتواصل ويانا لإكمال الشراء." if admin_sent else "تم تسجيل الطلب، لكن تعذّر إرساله للمتجر حالياً. تواصل ويانا لإكمال الشراء."),
            parse_mode="HTML",
            reply_markup=customer_keyboard
        )
        return

    # =====================================================
    # إلغاء الطلب قبل التأكيد
    # =====================================================

    if data.startswith("cancelorder:"):
        product_id = data.split(":", 1)[1].upper()
        pending = context.user_data.get("pending_order")
        if pending and pending.get("product_id") == product_id:
            context.user_data.pop("pending_order", None)
        await query.answer("تم إلغاء الطلب")
        await query.edit_message_text("❌ تم إلغاء طلب الشراء. ما تم إرسال أي طلب للمتجر.")
        return


# =========================================================
# POST INIT
# =========================================================

RAILWAY_STORAGE_ENABLED = bool(os.getenv("RAILWAY_ENVIRONMENT_ID") or os.getenv("RAILWAY_PROJECT_ID"))
RESTORE_LIMIT = 20 * 1024 * 1024
RESTORE_TABLES = {
    "rentals": {"game", "slot", "state", "ends"},
    "rental_customers": {"game", "slot", "customer"},
    "rental_delivery": {"game", "slot", "uid", "status"},
    "loyalty_orders": {"id", "uid", "game", "option", "price", "status"},
    "coupon_requests": {"id", "code", "uid", "game", "option", "price", "discount", "status"},
    "coupons": {"code", "uid", "kind", "value", "status"},
    "orders": {"id", "user_id", "customer_name", "game_name", "product_id"},
}


def verified_storage_mount():
    if not VOLUME_PATH or not os.path.ismount(VOLUME_PATH):
        return False
    root = os.path.realpath(VOLUME_PATH)
    target = os.path.realpath(DB_FILE)
    return target != root and os.path.commonpath([root, target]) == root


def install_rental_backup(source_name):
    from pathlib import Path
    if not verified_storage_mount() or os.path.exists(DB_FILE):
        raise ValueError("Target storage is not empty and mounted")
    source = Path(source_name).resolve()
    if not 16 <= source.stat().st_size <= RESTORE_LIMIT:
        raise ValueError("Invalid backup size")
    with source.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError("Invalid SQLite header")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=VOLUME_PATH) as tmp:
        candidate = os.path.join(tmp, "validated.db")
        with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
            original.execute("PRAGMA trusted_schema=OFF")
            if original.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view') OR (type='table' AND upper(sql) LIKE 'CREATE VIRTUAL TABLE%')").fetchone():
                raise ValueError("Unsupported database objects")
            for table, required_columns in RESTORE_TABLES.items():
                if not original.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    raise ValueError("Missing table")
                columns = {row[1] for row in original.execute(f'PRAGMA table_info("{table}")')}
                if not required_columns.issubset(columns):
                    raise ValueError("Invalid table layout")
            if original.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Backup integrity check failed")
            with sqlite3.connect(candidate) as clean:
                original.backup(clean)
        os.chmod(candidate, 0o600)
        # Atomically install, and never overwrite an existing database.
        os.link(candidate, DB_FILE)


async def require_restored_storage(update, context):
    if context.application.bot_data.get("storage_ready"):
        return
    message = update.message
    query = update.callback_query
    is_admin = bool(message and update.effective_chat.type == "private" and str(update.effective_user.id) == str(ADMIN_CHAT_ID))
    if query:
        await query.answer("البوت مؤقتاً قيد صيانة التخزين. جرّب لاحقاً.", show_alert=True)
    elif is_admin and message.text and message.text.split()[0].split("@")[0] == "/restore_backup":
        if not verified_storage_mount():
            await message.reply_text("التخزين الدائم بعده مو مربوط. لا ترسل الملف هسه.")
        elif os.path.exists(DB_FILE):
            await message.reply_text("قاعدة البيانات موجودة. ما راح أستبدلها.")
        else:
            prompt = await message.reply_text("ردّ على هالرسالة بملف النسخة الاحتياطية sa_store_backup.db كمستند. لا ترسله كصورة.", reply_markup=ForceReply())
            context.user_data["storage_restore_prompt"] = prompt.message_id
    elif is_admin and message.document and context.user_data.get("storage_restore_prompt") is not None and is_reply_to_rental_prompt(message, context.user_data["storage_restore_prompt"]):
        if not verified_storage_mount() or os.path.exists(DB_FILE):
            await message.reply_text("الاسترجاع غير متاح حالياً. ما تغيّر أي ملف.")
        elif message.document.file_size is not None and message.document.file_size > RESTORE_LIMIT:
            await message.reply_text("ملف النسخة أكبر من الحجم المسموح. ما تغيّر أي ملف.")
        else:
            installed = False
            try:
                with tempfile.TemporaryDirectory(prefix=".incoming-", dir=VOLUME_PATH) as tmp:
                    incoming = os.path.join(tmp, "backup.db")
                    telegram_file = await context.bot.get_file(message.document.file_id)
                    await telegram_file.download_to_drive(incoming)
                    install_rental_backup(incoming)
                    installed = True
                await start_store_runtime(context.application)
            except Exception as error:
                print("SA STORE STORAGE RESTORE:", type(error).__name__, flush=True)
                if installed:
                    await message.reply_text("النسخة انحفظت بس تشغيل قاعدة البيانات توقف. لا تعيد الرفع؛ خبر الإدارة.")
                else:
                    await message.reply_text("ما تم استرجاع الملف. تأكد إنها النسخة الصحيحة من البوت وحاول ترد على رسالة الاسترجاع من جديد.")
            else:
                context.user_data.pop("storage_restore_prompt", None)
                await message.reply_text("✅ استرجعت قاعدة البيانات على التخزين الدائم وفتحت الطلبات من جديد.")
    elif message and message.text and message.text.startswith("/start"):
        await message.reply_text("البوت مؤقتاً قيد صيانة التخزين. جرّب لاحقاً." + (" للإدارة: /restore_backup" if is_admin else ""))
    raise ApplicationHandlerStop


async def post_init(application: Application):
    if RAILWAY_STORAGE_ENABLED and not (verified_storage_mount() and os.path.isfile(DB_FILE)):
        print("SA STORE STORAGE: waiting for verified volume and admin backup", flush=True)
        return
    await start_store_runtime(application)
    await configure_customer_orders_command(application.bot)


def enable_unconfirmed_rental_inventory():
    # One-time owner-authorized availability activation on the durable database.
    migration = "enable-unconfirmed-rentals-2026-12-15"
    with sqlite3.connect(DB_FILE, timeout=15) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS store_migrations (name TEXT PRIMARY KEY)")
        if c.execute("SELECT 1 FROM store_migrations WHERE name=?", (migration,)).fetchone():
            return None
        protected = set(c.execute("SELECT game,slot FROM rental_customers UNION SELECT game,slot FROM rental_delivery"))
        for table in ("loyalty_orders", "coupon_requests"):
            for game, option in c.execute(f"SELECT game,option FROM {table} WHERE status='pending'"):
                slots = ("p", "s") if option not in (0, 1, 2) else ("s" if option == 2 else "p",)
                protected.update((game, slot) for slot in slots)
        opened = set()
        opened_slots = 0
        for game, row in enumerate(RENTALS):
            if game in HIDDEN_RENTALS:
                continue
            _, _, d1, p1, d2, p2, d3, p3 = row
            supported = (("p", (d1 > 0 and p1 > 0) or (d2 > 0 and p2 > 0)), ("s", d3 > 0 and p3 > 0))
            for slot, enabled in supported:
                if enabled and (game, slot) not in protected:
                    created = c.execute("INSERT OR IGNORE INTO rentals(game,slot,state,ends) VALUES(?,?,'free',0)", (game, slot)).rowcount
                    if created:
                        opened.add(game)
                        opened_slots += 1
        c.execute("INSERT INTO store_migrations VALUES(?)", (migration,))
        return len(opened), opened_slots


def apply_ps_card_prices_dec24():
    # Owner-approved prices, including any existing overrides. Preserve later edits.
    from hashlib import sha256
    migration = "ps-turkish-card-prices-2026-12-24"
    with sqlite3.connect(DB_FILE, timeout=15) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS store_migrations (name TEXT PRIMARY KEY)")
        if c.execute("SELECT 1 FROM store_migrations WHERE name=?", (migration,)).fetchone():
            return
        for amount_try, price_iqd in PS_TURKISH_CARDS:
            duration = f"{amount_try:,} ليرة تركية"
            offer = sha256(f"pscards:tr|TR|{duration}".encode()).hexdigest()[:16]
            c.execute("UPDATE subscription_prices SET price=? WHERE offer=?", (price_iqd, offer))
        c.execute("INSERT INTO store_migrations VALUES(?)", (migration,))
    print("SA STORE PS TURKISH CARD PRICES: approved Dec 24 prices applied", flush=True)


async def start_store_runtime(application: Application):
    if application.bot_data.get("storage_ready"):
        return
    init_database()
    apply_ps_card_prices_dec24()
    contest_init()
    with sqlite3.connect(DB_FILE) as c:
        channel_invite_init(c)
    catalog_load()
    if RAILWAY_STORAGE_ENABLED and verified_storage_mount():
        install_rental_bundle()
        install_rental_bundle(RENTAL_BUNDLE_2_ROW, 'rental-bundle-2-listing-2026-12-17', 2)
    with sqlite3.connect(DB_FILE) as c:
        c.execute("""INSERT INTO rentals(game,slot,state,ends)
            SELECT game,slot,'hold',0 FROM (SELECT game,slot FROM rental_customers UNION SELECT game,slot FROM rental_delivery) WHERE 1
            ON CONFLICT(game,slot) DO UPDATE SET state='hold',ends=0 WHERE rentals.state='free'""")

    if RAILWAY_STORAGE_ENABLED and verified_storage_mount():
        activated = enable_unconfirmed_rental_inventory()
        if activated is not None:
            print(f"SA STORE RENTAL AVAILABILITY: {activated[0]} games, {activated[1]} slots opened", flush=True)

    with sqlite3.connect(DB_FILE) as c:
        inventory = {}
        for game, slot, state in c.execute("SELECT game,slot,state FROM rentals"):
            if 0 <= game < len(RENTALS) and game not in HIDDEN_RENTALS and slot in ("p", "s"):
                inventory[(game, slot)] = state
        campaign_enabled = rental_sale_enabled(c)
    available = {game for (game, _), state in inventory.items() if state == "free"}
    visible = [i for i in range(len(RENTALS)) if i not in HIDDEN_RENTALS]
    promoted = sum(has_rental_sale(i, campaign_enabled) for i in visible)
    print(f"SA STORE RENTAL OFFERS: {promoted}/{len(visible)} visible games on sale", flush=True)
    methods = configured_rental_payments()
    present = sum(bool(os.getenv(env)) for _, env in RENTAL_PAYMENT_METHODS.values())
    print(f"SA STORE HEALTH: {len(available)} games available; {len(inventory)} rental status rows; {len(methods)} methods enabled; {present} payment variables loaded", flush=True)

    with sqlite3.connect(DB_FILE) as c:
        linked = c.execute("SELECT chat_id FROM supplier_group_test_state WHERE singleton=1").fetchone()
    if linked:
        application.bot_data["supplier_test_chat"] = linked[0]
    application.bot_data["storage_ready"] = True
    application.create_task(rental_notice_loop(application))
    application.create_task(rental_extra_loop(application))
    if RAILWAY_STORAGE_ENABLED and verified_storage_mount():
        from rental_bundle_announcement import send_rental_bundle_announcement
        application.create_task(send_rental_bundle_announcement(application, DB_FILE))

    application.create_task(
        alert_loop(
            application
        )
    )

    print(
        "SA STORE BOT IS RUNNING..."
    )


# =========================================================
# MAIN
# =========================================================

async def supplier_group_test(update, context):
    chat, user, message = update.effective_chat, update.effective_user, update.message
    if not (chat and chat.type in ("group", "supergroup") and chat.id < 0 and
            not getattr(chat, "username", None) and user and not user.is_bot and
            ADMIN_CHAT_ID and str(user.id) == str(ADMIN_CHAT_ID) and message and
            not getattr(message, "sender_chat", None)):
        raise ApplicationHandlerStop
    data = context.application.bot_data
    if not data.get("storage_ready"):
        raise ApplicationHandlerStop
    with sqlite3.connect(DB_FILE, timeout=5) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO supplier_group_test_state (singleton, chat_id, sent) VALUES (1, ?, 0)", (chat.id,)
        )
        bound_chat, sent = connection.execute(
            "SELECT chat_id, sent FROM supplier_group_test_state WHERE singleton=1"
        ).fetchone()
    data["supplier_test_chat"] = bound_chat
    if bound_chat != chat.id or sent:
        raise ApplicationHandlerStop
    try:
        await message.reply_text(
            "🧪 اختبار ربط SA STORE — لا تنفّذ.\n"
            "مثال وهمي: TEST-001 | PS Plus Essential | شهر.\n"
            "هذا مو طلب شراء، وما يحتاج تجهيز أو تحويل."
        )
    except TelegramError:
        print("SA STORE SUPPLIER TEST: Telegram delivery not confirmed", flush=True)
        raise ApplicationHandlerStop
    with sqlite3.connect(DB_FILE, timeout=5) as connection:
        connection.execute(
            "UPDATE supplier_group_test_state SET sent=1 WHERE singleton=1 AND chat_id=?", (chat.id,)
        )
    print("SA STORE SUPPLIER TEST: dummy message delivered", flush=True)
    raise ApplicationHandlerStop


async def isolate_supplier_group(update, context):
    chat = update.effective_chat
    if chat and chat.id == context.application.bot_data.get("supplier_test_chat"):
        if update.callback_query:
            await update.callback_query.answer()
        raise ApplicationHandlerStop


def main():

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start
        )
    )

    application.add_handler(
        CommandHandler(
            "id",
            my_id
        )
    )

    application.add_handler(
        CommandHandler(
            ["orders", "myorders"],
            customer_orders_command
        )
    )

    application.add_handler(CommandHandler("supplier_test", supplier_group_test), group=-7)
    application.add_handler(TypeHandler(Update, isolate_supplier_group), group=-6)
    application.add_handler(MessageHandler(filters.ALL, require_restored_storage), group=-5)
    application.add_handler(CallbackQueryHandler(require_restored_storage), group=-5)
    application.add_handler(MessageHandler(filters.ALL, audience_track), group=-3)
    application.add_handler(CallbackQueryHandler(audience_track), group=-3)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, store_admin_text_inputs), group=-4)
    application.add_handler(MessageHandler(filters.PHOTO, trade_board_input), group=-4)
    application.add_handler(CommandHandler("subs", subscriptions_command))
    application.add_handler(CommandHandler("payment_methods", payment_admin_command))
    application.add_handler(CommandHandler(["supplier_forward_on", "supplier_forward_off"], supplier_forward_control))
    application.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO, catalog_input), group=-2)
    application.add_handler(CommandHandler("giveaway_create", contest_create))
    application.add_handler(CommandHandler("channel_invite_create", channel_invite_create))
    application.add_handler(ChatMemberHandler(channel_invite_event, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(CommandHandler("coupon", coupon_create))
    application.add_handler(MessageHandler(filters.PHOTO, rental_photo))
    application.add_handler(
        CallbackQueryHandler(
            button_handler
        )
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_message
        )
    )

    application.run_polling(
        drop_pending_updates=not channel_invite_keep_pending(),
        allowed_updates=[Update.MESSAGE, Update.EDITED_MESSAGE, Update.CHANNEL_POST, Update.EDITED_CHANNEL_POST,
                         Update.CALLBACK_QUERY, Update.MY_CHAT_MEMBER, Update.CHAT_MEMBER],
    )


# =========================================================
# RUN
# =========================================================

if __name__ == "__main__":
    main()
