"""Regression tests for multiple rental accounts; never open production storage."""
import ast
import asyncio
import math
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).with_name("bot.py")
FUNCTIONS = {
    "rental_is_bundle", "rental_bundle_pending", "catalog_load", "catalog_save",
    "rental_group_root", "rental_group_members", "rental_is_multi",
    "rental_public_ids", "rental_public_page", "rental_account_label",
    "rental_group_name", "rental_copy_add", "rental_multi_pending",
    "rental_group_available", "rental_group_status", "rental_group_offers",
    "rental_state", "rental_set", "coupon_price", "rental_offer_price",
    "rental_duration_options", "rental_dashboard_snapshot", "rental_handler",
    "loyalty_handler", "coupon_handler", "coupon_db", "rental_price_label",
    "has_rental_sale", "coupon_discount",
}

class MultipleRentalAccounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name)/"test.db")
        self.base = [
            ("Phantom Blade Zero", "5", 10,13,15,17,15,12),
            ("Wolverine", "5", 10,9,20,13,15,9),
            ("Onimusha: Way of the Sword","5",10,9,20,13,15,9),
        ]
        self.ns = dict(RENTALS=self.base[:], HIDDEN_RENTALS=set(),
            RENTAL_ACCOUNT_PARENTS={}, RENTAL_BUNDLE_TITLES={}, DB_FILE=self.path,
            sqlite3=sqlite3, datetime=datetime, timezone=timezone, math=math,
            ADMIN_CHAT_ID=1, RENTAL_SALE_PRICES={}, RENTAL_SALE_END_LABEL="",
            rental_sale_enabled=lambda c: False)
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in FUNCTIONS],type_ignores=[]),str(SOURCE),"exec"),self.ns)
        with sqlite3.connect(self.path) as c:
            c.executescript("""
                CREATE TABLE rentals(game INTEGER, slot TEXT, state TEXT, ends REAL, PRIMARY KEY(game,slot));
                CREATE TABLE rental_delivery(game INTEGER,slot TEXT,uid INTEGER,status TEXT,PRIMARY KEY(game,slot));
                CREATE TABLE rental_customers(game INTEGER,slot TEXT,customer TEXT,PRIMARY KEY(game,slot));
                CREATE TABLE loyalty_orders(id INTEGER PRIMARY KEY,uid INTEGER,game INTEGER,option INTEGER,price INTEGER,status TEXT);
                CREATE TABLE coupon_requests(id INTEGER PRIMARY KEY,code TEXT,uid INTEGER,game INTEGER,option INTEGER,price INTEGER,discount INTEGER,status TEXT);
                CREATE TABLE coupons(code TEXT PRIMARY KEY,uid INTEGER,kind TEXT,value INTEGER,status TEXT);
                CREATE TABLE rental_watch(game INTEGER,slot TEXT,user INTEGER);
                CREATE TABLE rental_notices(game INTEGER,slot TEXT,ends REAL,kind TEXT);
            """)
            c.execute("INSERT INTO rentals VALUES(0,'p','active',9999999999)")
            c.execute("INSERT INTO rental_customers VALUES(0,'p','@existing')")
            c.execute("INSERT INTO rental_delivery VALUES(0,'p',42,'delivered')")
            c.execute("INSERT INTO loyalty_orders VALUES(1,42,0,0,13000,'approved')")
            c.execute("INSERT INTO rentals VALUES(0,'s','free',0)")
        self.call("catalog_load")

    def call(self, name, *args, **kwargs):
        return self.ns[name](*args, **kwargs)

    def test_create_and_restart_without_disturbing_existing_rents(self):
        i, linked = self.call("rental_copy_add",0,1)
        self.assertEqual((i,linked),(3,False))
        self.assertEqual(self.call("rental_public_ids"),[0,1,2])
        self.assertEqual(self.call("rental_group_members",0),[0,3])
        self.assertEqual(self.call("rental_copy_add",0,1),None)
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT state,ends FROM rentals WHERE game=0 AND slot='p'").fetchone(),("active",9999999999))
            self.assertEqual(c.execute("SELECT customer FROM rental_customers WHERE game=0 AND slot='p'").fetchone(),("@existing",))
            self.assertEqual(c.execute("SELECT game,price,status FROM loyalty_orders WHERE id=1").fetchone(),(0,13000,"approved"))
            self.assertEqual(c.execute("SELECT state FROM rentals WHERE game=3 ORDER BY slot").fetchall(),[("hold",),("hold",)])
        self.ns["RENTALS"] = self.base[:]
        self.ns["HIDDEN_RENTALS"].clear()
        self.call("catalog_load")
        self.assertEqual(self.call("rental_group_members",3),[0,3])

    def test_offer_routing_reservation_hidden_and_dashboard(self):
        i,_ = self.call("rental_copy_add",0,1)
        self.call("rental_set",i,"p","free")
        self.call("rental_set",i,"s","free")
        offers = self.call("rental_group_offers",0)
        self.assertEqual([(k,slot,days,price) for k,_,slot,days,_,price in offers],[(3,"p",10,13000),(3,"p",15,17000),(0,"s",15,12000)])
        self.assertEqual(self.call("rental_group_status",0),"🟢")
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO loyalty_orders VALUES(2,77,3,0,13000,'pending')")
            self.assertTrue(self.call("rental_multi_pending",c,3,"p"))
            self.assertFalse(self.call("rental_multi_pending",c,3,"s"))
            dashboard = self.call("rental_dashboard_snapshot",c,datetime.now(timezone.utc).timestamp())
        self.assertEqual(self.call("rental_group_status",0),"🟡")
        self.assertEqual({o[2] for o in self.call("rental_group_offers",0)},{"s"})
        self.assertTrue(any(e["game"]==3 and e["slot"]=="p" and e["category"]=="other" for e in dashboard))
        self.assertTrue(any(e["game"]==0 and e["slot"]=="p" and e["customer"]=="@existing" for e in dashboard))
        self.ns["HIDDEN_RENTALS"].add(0)
        self.assertIn(0,self.call("rental_public_ids"))
        self.assertEqual(self.call("rental_group_members",0),[3])

    def test_link_existing_without_changing_state(self):
        self.call("catalog_save",3,("Phantom Blade Zero - حساب 2",*self.base[0][1:]))
        self.call("rental_set",3,"p","active",4)
        with sqlite3.connect(self.path) as c:
            before=c.execute("SELECT * FROM rentals WHERE game=3").fetchall()
        self.assertEqual(self.call("rental_copy_add",0,1),(3,True))
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT * FROM rentals WHERE game=3").fetchall(),before)

    def test_customer_and_owner_entry_points(self):
        self.call("rental_copy_add",0,1)
        self.call("rental_set",3,"p","free")
        captured=[]
        class Btn:
            def __init__(self,text,callback_data=None,**kwargs):
                self.text,self.callback_data=text,callback_data
        async def show(query,msg,rows):
            captured.append((msg,rows))
        self.ns.update(InlineKeyboardButton=Btn, InlineKeyboardMarkup=lambda rows: rows,
                       show_rental_order_menu=show, save_rental_order_customer=lambda *args: None,
                       payment_checkout_options=lambda *args: ("", []))
        class Query:
            def __init__(self,uid,data):
                self.from_user=SimpleNamespace(id=uid)
                self.message=SimpleNamespace(chat=SimpleNamespace(type="private"))
                self.data=data
            async def answer(self,*args,**kwargs):
                captured.append((args,kwargs))
        async def send_message(*args,**kwargs): pass
        ctx=SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        asyncio.run(self.call("rental_handler",Query(2,"rent:game:0"),"rent:game:0",ctx))
        self.assertIn("متوفر (1)",captured[-1][0])
        asyncio.run(self.call("loyalty_handler",Query(2,"lo:options:0"),ctx))
        self.assertTrue(any("lo:request:3:0:" in b.callback_data for row in captured[-1][1] for b in row))
        # Checkout is bound to the actual second copy, not the group parent.
        asyncio.run(self.call("loyalty_handler",Query(2,"lo:request:3:0:10:13000"),ctx))
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT uid,game,option,price FROM loyalty_orders WHERE status='pending'").fetchall(),[(2,3,0,13000)])
            c.execute("INSERT INTO coupons VALUES('TEST',3,'percent',10,'available')")
        asyncio.run(self.call("loyalty_handler",Query(3,"lo:request:3:1:15:17000"),ctx))
        self.assertIn("قيد المراجعة",captured[-1][0][0])
        asyncio.run(self.call("coupon_handler",Query(3,"cp:request:TEST:3:0"),ctx))
        self.assertIn("قيد المراجعة",captured[-1][0][0])
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM loyalty_orders WHERE status='pending'").fetchone(),(1,))
            self.assertEqual(c.execute("SELECT status FROM coupons WHERE code='TEST'").fetchone(),("available",))
        asyncio.run(self.call("coupon_handler",Query(3,"cp:options:TEST:0"),ctx))
        self.assertTrue(any("cp:request:TEST:0:2" == b.callback_data for row in captured[-1][1] for b in row))
        count=len(self.ns["RENTALS"])
        asyncio.run(self.call("rental_handler",Query(2,"rent:copyok:0:2"),"rent:copyok:0:2",ctx))
        self.assertEqual(len(self.ns["RENTALS"]),count)
        self.assertEqual(captured[-1][0],("غير مصرح",))
        asyncio.run(self.call("rental_handler",Query(1,"rent:copyok:1:1"),"rent:copyok:1:1",ctx))
        self.assertEqual(len(self.ns["RENTALS"]),count+1)

if __name__ == "__main__":
    unittest.main()
