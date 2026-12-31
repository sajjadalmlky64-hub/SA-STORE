import asyncio
import os
import sqlite3
import tempfile
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "123:TEST")
os.environ.setdefault("ADMIN_CHAT_ID", "999")
import bot as b

def query(data, uid=123, chat_type="private"):
    message = NS(chat=NS(type=chat_type), text="menu", reply_text=AsyncMock(return_value=NS(message_id=91)))
    return NS(data=data, from_user=NS(id=uid), message=message, answer=AsyncMock(), edit_message_text=AsyncMock())

def buttons(markup):
    return [x.callback_data for row in markup.inline_keyboard for x in row if x.callback_data]

async def click(data, context, uid=123, chat_type="private"):
    q=query(data, uid, chat_type)
    await b.button_handler(NS(callback_query=q), context)
    return q

async def run():
    with tempfile.TemporaryDirectory() as temp, patch.object(b,"DB_FILE",temp+"/orders.db"), patch.object(b,"ADMIN_CHAT_ID",999), patch.dict(os.environ,{"SA_PAY_ZAIN_CASH":"07700000000", "SA_PAY_ASIACELL":"07800000000", "SA_PAY_QI_CARD":"1234567890", "SA_PAY_FIB":"07711111111"}):
        b.init_database()
        ctx=NS(user_data={}, bot=NS(send_message=AsyncMock(), send_photo=AsyncMock()))
        with patch.object(b, "ULTIMATE_PROMO_END_UTC", datetime.now(timezone.utc)+timedelta(days=14)):
            # Public menus and fixed price offers, separate from regular subscriptions.
            q=await click("platform:xbox",ctx)
            assert "discounts:ultimate" in buttons(q.edit_message_text.await_args.kwargs["reply_markup"])
            q=await click("discounts:ultimate",ctx)
            assert q.edit_message_text.await_args.args[0]=="🔥 Game Pass Ultimate Xbox\nعروض لمدة أسبوعين — حساب جديد"
            owner=await click("discounts:ultimate",ctx,uid=999)
            assert buttons(owner.edit_message_text.await_args.kwargs["reply_markup"])==buttons(q.edit_message_text.await_args.kwargs["reply_markup"])
            assert len(buttons(q.edit_message_text.await_args.kwargs["reply_markup"]))==5
            buy=buttons(q.edit_message_text.await_args.kwargs["reply_markup"])
            offers=list(b.subscription_offers(b.ULTIMATE_PROMO_CATEGORY).values())
            assert [(x[2],x[3]) for x in offers]==[("شهرين",20000),("75 يوم",24000),("3 أشهر",28000)]
            assert len({x[0] for x in offers})==3
            assert all("gpord:buy:"+x[0] in buy for x in offers)
            assert dict((x[2],x[3]) for x in b.subscription_offers("ultimate").values())["شهرين"]==22000
            assert dict((x[2],x[3]) for x in b.subscription_offers("ultimate").values())["3 أشهر"]==32000
            qg=await click("discounts:ultimate",ctx,chat_type="group")
            assert not qg.edit_message_text.await_count
            for x in offers:
                q=await click("gpord:buy:"+x[0],ctx)
                assert "طريقة" not in q.answer.await_args.kwargs
                assert f"{x[3]:,}" in q.edit_message_text.await_args.args[0]
                assert any("paymethod:gp:" in s for s in buttons(q.edit_message_text.await_args.kwargs["reply_markup"]))
            with sqlite3.connect(b.DB_FILE) as db:
                rows=db.execute("SELECT id, duration, price FROM game_pass_orders ORDER BY id").fetchall()
                assert [(d,p) for _,d,p in rows]==[(x[2],x[3]) for x in offers]
                oid=rows[1][0]
                assert [b.store_asia_quote("gp",row[0]) for row in rows]==[22000,25000,30000]
            # All Asia checkout amounts, independently verified from actual payment prompts.
            for (order_id, _, _), amount in zip(rows, (22000,25000,30000)):
                aq=await click(f"paymethod:gp:{order_id}:asia",ctx)
                assert f"تحوّل: {amount:,} رصيد آسيا" in aq.message.reply_text.await_args.args[0]
                assert b.store_asia_quote("gp",order_id)==amount
            # Existing selected quote is preserved, regardless of subsequent catalog changes.
            with patch.dict(b.ULTIMATE_PROMO_ASIA_PRICES, {"شهرين":21000}):
                aq=await click(f"paymethod:gp:{rows[0][0]}:asia",ctx)
                assert "تحوّل: 22,000 رصيد آسيا" in aq.message.reply_text.await_args.args[0]
            # Ordinary Ultimate uses the original rounded conversion.
            normal=next(x for x in b.subscription_offers("ultimate").values() if x[2]=="شهرين")
            award=await click("gpord:buy:"+normal[0],ctx,uid=222)
            with sqlite3.connect(b.DB_FILE) as db:
                regular_id=db.execute("SELECT id FROM game_pass_orders WHERE uid=222").fetchone()[0]
            assert b.store_asia_quote("gp",regular_id)==25000
            # Duplicate click uses existing order; exact amount, proof, and manual review.
            await click("gpord:buy:"+offers[1][0],ctx)
            with sqlite3.connect(b.DB_FILE) as db: assert db.execute("SELECT COUNT(*) FROM game_pass_orders WHERE uid=123").fetchone()[0]==3
            q=await click(f"paymethod:gp:{oid}:zain",ctx)
            assert "24,000" in q.message.reply_text.await_args.args[0]
            q=await click(f"payproof:gp:{oid}:zain",ctx)
            assert ctx.user_data["payment_proof_input"][:2]==("gp",oid)
            u=NS(effective_user=NS(id=123),message=NS(photo=[NS(file_id="mock-proof")],reply_text=AsyncMock()))
            await b.game_pass_payment_proof(u,ctx,oid)
            assert b.game_pass_order_get(oid)[5:8]==("review","zain","mock-proof")
            assert ctx.bot.send_photo.await_args.args[:2]==(999,"mock-proof")
            rev=b.game_pass_order_get(oid)[8]
            await click(f"gpord:approve:{oid}:{rev}",ctx,uid=999)
            assert b.game_pass_order_get(oid)[5]=="preparing"
            assert "75 يوم" in b.manual_supplier_order_text(b.game_pass_order_get(oid))
            assert b.supplier_order_destination(None,oid,b.ULTIMATE_PROMO_PLAN,"75 يوم") is None
            assert b.game_pass_order_get(oid,uid=321) is None
        with patch.object(b,"ULTIMATE_PROMO_END_UTC",datetime.now(timezone.utc)-timedelta(seconds=1)):
            assert not b.ultimate_promo_nav_rows("private")
            assert not b.subscription_offers(b.ULTIMATE_PROMO_CATEGORY)
            q=await click("discounts:ultimate",ctx)
            assert "انتهى" in q.edit_message_text.await_args.args[0]
            q=await click("gpord:buy:"+offers[0][0],ctx,uid=777)
            assert q.answer.await_args.kwargs["show_alert"]
            assert b.game_pass_order_get(oid)[5]=="preparing"
            assert b.manual_supplier_order_text(b.game_pass_order_get(oid))
            assert len(b.subscription_offers("ultimate"))==9
        # Simulate quotes saved before the Asia update; no bulk migration.
        with sqlite3.connect(b.DB_FILE) as db:
            ids = {}
            for label, plan, duration, price, state, method, proof, prior_quote in (
                ("unselected", b.ULTIMATE_PROMO_PLAN, "3 أشهر", 28000, "awaiting_payment", None, None, 32000),
                ("selected", b.ULTIMATE_PROMO_PLAN, "3 أشهر", 28000, "awaiting_payment", "asia", None, 32000),
                ("review", b.ULTIMATE_PROMO_PLAN, "3 أشهر", 28000, "review", "asia", "proof", 32000),
                ("delivered", b.ULTIMATE_PROMO_PLAN, "3 أشهر", 28000, "delivered", "asia", None, 32000),
                ("regular", "Game Pass Ultimate", "3 أشهر", 32000, "awaiting_payment", None, None, 36000),
                ("prior_choice", b.ULTIMATE_PROMO_PLAN, "3 أشهر", 28000, "awaiting_payment", None, None, 32000),
            ):
                new_id = db.execute("INSERT INTO game_pass_orders(uid,plan,duration,price,state,method,proof) VALUES(?,?,?,?,?,?,?)",
                                    (432,plan,duration,price,state,method,proof)).lastrowid
                db.execute("INSERT INTO store_asia_payment_quotes VALUES(?,?)",(new_id,prior_quote))
                ids[label]=new_id
            db.execute("INSERT INTO rental_payment_choices VALUES(?,?,?,?)",("gp",ids["prior_choice"],432,"asia"))
        assert b.store_asia_quote("gp",ids["unselected"])==30000
        with sqlite3.connect(b.DB_FILE) as db:
            assert db.execute("SELECT asia_amount FROM store_asia_payment_quotes WHERE order_id=?",(ids["unselected"],)).fetchone()[0]==32000
        for label in ("selected","review","delivered","prior_choice"):
            assert b.store_asia_quote("gp",ids[label])==32000
        assert b.store_asia_quote("gp",ids["regular"])==36000
        q=await click(f"gpord:view:{ids['unselected']}",ctx,uid=432)
        assert any("30,000" in btn.text for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard for btn in row)
        q=await click(f"paymethod:gp:{ids['unselected']}:asia",ctx,uid=432)
        assert "تحوّل: 30,000 رصيد آسيا" in q.message.reply_text.await_args.args[0]
        with sqlite3.connect(b.DB_FILE) as db:
            assert db.execute("SELECT asia_amount FROM store_asia_payment_quotes WHERE order_id=?",(ids["unselected"],)).fetchone()[0]==30000
        # Old incorrect duration is preserved, but cannot initiate another transfer.
        from hashlib import sha256
        with sqlite3.connect(b.DB_FILE) as db:
            retired_ids = {}
            for label, method in (("untouched", None), ("selected", "asia")):
                old_id = db.execute("INSERT INTO game_pass_orders(uid,plan,duration,price,state,method) VALUES(?,?,?,?,?,?)",
                                    (443,b.ULTIMATE_PROMO_PLAN,"شهرين و50 يوم",24000,"awaiting_payment",method)).lastrowid
                db.execute("INSERT INTO store_asia_payment_quotes VALUES(?,?)",(old_id,25000))
                retired_ids[label]=old_id
                if method: db.execute("INSERT INTO rental_payment_choices VALUES(?,?,?,?)",("gp",old_id,443,method))
        for label, old_id in retired_ids.items():
            q=await click(f"gpord:view:{old_id}",ctx,uid=443)
            assert "75 يوم" in q.edit_message_text.await_args.args[0]
            assert not any(s.startswith("paymethod:") for s in buttons(q.edit_message_text.await_args.kwargs["reply_markup"]))
            q=await click(f"paymethod:gp:{old_id}:asia",ctx,uid=443)
            assert q.answer.await_args.kwargs["show_alert"]
            assert not q.message.reply_text.await_count
            assert b.game_pass_order_get(old_id)[3]=="شهرين و50 يوم"
        selected=retired_ids["selected"]
        q=await click(f"payproof:gp:{selected}:asia",ctx,uid=443)
        assert ctx.user_data["payment_proof_input"][:2]==("gp",selected)
        u=NS(effective_user=NS(id=443),message=NS(photo=[NS(file_id="old-order-proof")],reply_text=AsyncMock()))
        await b.game_pass_payment_proof(u,ctx,selected)
        assert b.game_pass_order_get(selected)[5]=="review"
        assert "75 يوم" in b.game_pass_order_details(b.game_pass_order_get(selected),True)
        assert b.game_pass_order_get(selected)[3]=="شهرين و50 يوم"
        with patch.object(b,"ULTIMATE_PROMO_END_UTC",datetime.now(timezone.utc)+timedelta(days=14)):
            stale=sha256(f"{b.ULTIMATE_PROMO_CATEGORY}|شهرين و50 يوم|24000".encode()).hexdigest()[:16]
            q=await click("gpord:buy:"+stale,ctx,uid=777)
            assert q.answer.await_args.kwargs["show_alert"]
        print("PASS: public menus, 3 exact prices, regular prices, full checkout, duplicate click, payment proof/admin review, expiry, stale callbacks, existing orders.")

def test_ultimate_promo():
    asyncio.run(run())

if __name__ == '__main__':
    test_ultimate_promo()
