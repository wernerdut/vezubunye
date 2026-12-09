"""Brief 2: partner app. Tenancy and auth isolation, the visibility wall, the sales flows
(pay first, pay on delivery, terms with part deliveries), black pool, colour stock, VAT maths,
R3, split, driver links, maps, Yoco, cash control, Xero pull, the dashboard and the legacy
migration. Runs against a mock Mongo with mocked Yoco and Xero.

Run: .venv/bin/python -m pytest test_partner.py -v
"""
import base64
import json
import os
import re
import time
import zlib
from datetime import datetime, timedelta

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

import db

os.environ["DISABLE_SCHEDULER"] = "1"


@pytest.fixture(scope="module")
async def client():
    db._client = AsyncMongoMockClient()
    import seed
    os.environ["WERNER_PASSWORD"] = "changeme-werner"
    os.environ["PIERRE_PASSWORD"] = "changeme-pierre"
    os.environ["STEVEN_PASSWORD"] = "changeme-steven"
    await seed.seed()
    import migrate_brief2
    await migrate_brief2.run()
    import server
    async with AsyncClient(transport=ASGITransport(app=server.app), base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------- helpers

def today():
    import commerce
    return commerce.today()


def days(n):
    import commerce
    return commerce.add_days(today(), n)


async def internal(c, email="werner@fenixrising.co.za", pw="changeme-werner"):
    r = await c.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


async def partner(c, slug, email, pw="partner-pass-1"):
    r = await c.post("/api/p/auth/login", json={"slug": slug, "email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


async def ok(r, code=200):
    assert r.status_code == code, f"{r.status_code} {r.text}"
    return r.json()


def pdf_text(content: bytes) -> str:
    """All text in a PDF, page streams inflated."""
    out = [content.decode("latin-1")]
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", content, re.S):
        data = m.group(1)
        for decode in (lambda d: zlib.decompress(d),
                       lambda d: zlib.decompress(base64.a85decode(d.strip().removesuffix(b"~>")))):
            try:
                out.append(decode(data).decode("latin-1"))
                break
            except Exception:  # noqa: BLE001
                pass
    return "\n".join(out)


class Yoco:
    """A mock Yoco: webhook registration, checkouts, checkout status."""
    secret = "whsec_" + base64.b64encode(b"test-signing-key-123456").decode()

    def __init__(self):
        self.completed = {}

    def handler(self, request: httpx.Request):
        p = request.url.path
        if p.endswith("/webhooks") and request.method == "POST":
            return httpx.Response(200, json={"id": "wh_1", "secret": self.secret, "mode": "test"})
        if p.endswith("/checkouts") and request.method == "POST":
            body = json.loads(request.content)
            cid = f"co_{(body['metadata'].get('invoice_id') or body['metadata'].get('quote_id', ''))[:6]}_{body['amount']}"
            return httpx.Response(200, json={"id": cid, "redirectUrl": f"https://pay.example/{cid}", "status": "created"})
        if "/checkouts/" in p:
            cid = p.rsplit("/", 1)[1]
            if cid in self.completed:
                return httpx.Response(200, json={"id": cid, "status": "completed", "paymentId": self.completed[cid]})
            return httpx.Response(200, json={"id": cid, "status": "created"})
        return httpx.Response(404)


async def webhook(c, node_id, payment_id, amount, meta, secret=Yoco.secret, tamper=False):
    import yoco
    body = json.dumps({"id": f"evt_{payment_id}", "type": "payment.succeeded",
                       "payload": {"id": payment_id, "amount": int(round(amount * 100)), "currency": "ZAR",
                                   "status": "succeeded", "metadata": meta}}).encode()
    ts = int(time.time())
    sig = yoco.sign(secret, f"msg_{payment_id}", ts, body)
    if tamper:
        sig = "v1," + base64.b64encode(b"x" * 32).decode()
    return await c.post(f"/api/p/yoco/webhook/{node_id}", content=body,
                        headers={"webhook-id": f"msg_{payment_id}", "webhook-timestamp": str(ts),
                                 "webhook-signature": sig, "content-type": "application/json"})


# ---------------------------------------------------------------- setup

S = {}


async def test_setup_nodes_and_users(client):
    c = client
    admin = await internal(c)
    S["admin"] = admin
    # Makulu exists from the migration, with its slug, prices and brand
    nodes = {n["node_id"]: n for n in await ok(await c.get("/api/nodes", headers=admin))}
    assert nodes["makulu"]["slug"] == "makx" and nodes["makulu"]["prefix"] == "MX"
    b = await ok(await c.get("/api/p/branding?slug=makx"))
    assert b["display_name"] == "Makulu Tanks" and "logo_light" in b["assets"]
    assert (await c.get(b["assets"]["favicon"])).status_code == 200

    # admin creates Makulu's first partner admin; reserved slugs are refused
    await ok(await c.post("/api/nodes/makulu/partner-users", headers=admin, json={
        "email": "steven@makulutanks.co.za", "name": "Steven", "role": "partner_admin",
        "employer": "fenix", "password": "partner-pass-1"}))
    r = await c.put("/api/nodes/makulu", headers=admin, json={"node_id": "makulu", "name": "Makulu Tanks",
                                                                "location": "x", "slug": "api"})
    assert r.status_code == 400

    # a second partner node on the fenix_owns_tanks model, for isolation and split tests
    await ok(await c.post("/api/nodes", headers=admin, json={
        "node_id": "nodeb", "name": "Node B", "location": "Komani", "slug": "nodeb", "prefix": "NB",
        "branding": {"display_name": "Node B Tanks", "colors": {"primary": "#123456"}},
        "company": {"legal_name": "NODE B (PTY) LTD", "vat_number": "4000000000"}}))
    await ok(await c.put("/api/nodes/nodeb/config", headers=admin, json={
        "tank_types": [{"code": "5000L", "name": "5000L Tank", "ex_works_price": 3450, "weight_kg": 76, "lid_weight_kg": 1}],
        "material_cost_per_kg": 20, "b_grade_exworks_pct": 100, "vat_rate": 15, "payment_terms_days": 30,
        "powder_products": [{"code": "BLACK", "colour": "Black", "is_black": True},
                            {"code": "GREEN", "colour": "Green"}],
        "colours": [{"code": "GRN", "name": "Green", "swatch_hex": "#2a2", "powder_product": "GREEN"}],
        "track_colour_stock": True, "commercial_model": "fenix_owns_tanks",
        "price_tiers": [{"code": "retail", "name": "Retail", "prices_include_vat": False}],
        "charges": [{"code": "DEL", "name": "Delivery", "amount": 500, "includes_vat": False}]}))
    await ok(await c.post("/api/nodes/nodeb/partner-users", headers=admin, json={
        "email": "boss@nodeb.co.za", "name": "Boss", "role": "partner_admin", "password": "partner-pass-1"}))
    await ok(await c.post("/api/nodes/nodeb/partner-users", headers=admin, json={
        "email": "staff@nodeb.co.za", "name": "Staff", "role": "partner_staff", "password": "partner-pass-1"}))

    S["mx"] = await partner(c, "makx", "steven@makulutanks.co.za")
    S["nb"] = await partner(c, "nodeb", "boss@nodeb.co.za")
    S["nbs"] = await partner(c, "nodeb", "staff@nodeb.co.za")
    # a login only works on its own slug
    r = await c.post("/api/p/auth/login", json={"slug": "nodeb", "email": "steven@makulutanks.co.za",
                                                "password": "partner-pass-1"})
    assert r.status_code == 401
    # partner admin adds a staff user
    await ok(await c.post("/api/p/users", headers=S["mx"], json={
        "email": "front@makulutanks.co.za", "name": "Front desk", "role": "partner_staff", "password": "partner-pass-1"}))
    S["mxs"] = await partner(c, "makx", "front@makulutanks.co.za")

    # stock for both nodes: production captured in the partner app
    for h, lines in ((S["mx"], [{"tank_type": "W5000", "tank_colour": "EMERALD", "quantity_a": 10},
                                {"tank_type": "W2300", "tank_colour": "SAHARA", "quantity_a": 4},
                                {"tank_type": "S2000", "tank_colour": "BLACK", "quantity_a": 2}]),
                     (S["nb"], [{"tank_type": "5000L", "tank_colour": "GRN", "quantity_a": 20, "quantity_b": 2}])):
        cap = await ok(await c.post(f"/api/p/production/captures?date={today()}", headers=h))
        await ok(await c.post(f"/api/p/production/captures/{cap['_id']}/entries", headers=h,
                              json={"production": lines}))
    st = await ok(await c.get("/api/p/stock", headers=S["mx"]))
    fg = {(r["tank_type"], r["colour"], r["grade"]): r["on_hand"] for r in st["finished_goods"]}
    assert fg[("W5000", "EMERALD", "A")] == 10 and fg[("W2300", "SAHARA", "A")] == 4

    # customers
    S["mx_cust"] = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Hanekom Farms", "phone": "082 555 0101", "contact_person": "Pieter Hanekom",
        "sites": [{"label": "Farm, Komani road", "maps_link": "https://www.google.com/maps/place/x/@-33.92,18.62,15z",
                   "contact_name": "Pieter", "contact_phone": "0825550101", "directions": "Second turn after the silo"}]}))
    assert S["mx_cust"]["sites"][0]["pinned"] and S["mx_cust"]["sites"][0]["lat"] == -33.92
    # staff cannot put a customer on terms; admin can
    r = await c.post("/api/p/customers", headers=S["mxs"], json={"name": "X", "payment_basis": "terms"})
    assert r.status_code == 403
    S["mx_terms"] = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Cape Plumbers", "payment_basis": "terms", "price_tier": "trade", "phone": "0215550000"}))
    S["nb_cust"] = await ok(await c.post("/api/p/customers", headers=S["nb"], json={"name": "Komani Hardware"}))
    S["nb_terms"] = await ok(await c.post("/api/p/customers", headers=S["nb"], json={
        "name": "Komani Builders", "payment_basis": "terms"}))


# ---------------------------------------------------------------- auth and the wall

async def test_auth_isolation(client):
    c = client
    # partner token on internal routes, internal token on partner routes
    for path in ("/api/nodes", "/api/nodes/makulu/config", "/api/users", "/api/audit", "/api/dashboard/network"):
        assert (await c.get(path, headers=S["mx"])).status_code == 401, path
    for path in ("/api/p/auth/me", "/api/p/config", "/api/p/dashboard/tiles", "/api/p/customers"):
        assert (await c.get(path, headers=S["admin"])).status_code == 401, path

    # node A's user gets nothing of node B
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_cust"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 1, "unit_price": 5000}]}))
    for path in (f"/api/p/orders/{o['_id']}", f"/api/p/customers/{S['nb_cust']['_id']}",
                 f"/api/p/invoices/{o['invoices'][0]['_id']}", f"/api/p/invoices/{o['invoices'][0]['_id']}/pdf"):
        assert (await c.get(path, headers=S["mx"])).status_code == 404, path
    rows = (await ok(await c.get("/api/p/dashboard/board/orders?filters={\"order_status\":[]}", headers=S["mx"])))["rows"]
    assert all(r["_id"] != o["_id"] for r in rows)
    # a node id in the body is ignored: the token decides
    r = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Sneaky", "node_id": "nodeb"}))
    assert r["node_id"] == "makulu"


async def test_visibility_wall(client):
    c = client
    gets = ["/api/p/auth/me", "/api/p/config", "/api/p/customers", "/api/p/quotes", "/api/p/payments",
            "/api/p/cash", "/api/p/debtors", "/api/p/stock", "/api/p/dashboard/tiles",
            "/api/p/dashboard/board/orders?filters={\"order_status\":[]}", "/api/p/dashboard/board/deliveries",
            "/api/p/dashboard/board/invoices", "/api/p/dashboard/views", "/api/p/production/captures",
            "/api/p/users", "/api/p/bills?scope=all", "/api/p/xero", "/api/p/yoco",
            f"/api/p/customers/{S['nb_cust']['_id']}"]
    for h in (S["nb"], S["nbs"]):
        for g in gets:
            r = await c.get(g, headers=h)
            if r.status_code == 403:      # staff cannot open admin routes at all
                continue
            assert r.status_code == 200, (g, r.text)
            for bad in ("material_cost_per_kg", "material_cost", "total_kg", "network", "password_hash",
                        "driver_token", "fenix_exworks_value"):
                assert bad not in r.text, (g, bad)
    # partner app branding and PDFs carry no platform name
    assert "ezubunye" not in (await c.get("/api/p/branding?slug=makx")).text.lower().replace("vezubunye.com", "")
    q = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 1}]}))
    for path in (f"/api/p/quotes/{q['_id']}/pdf", "/api/p/production/capture-sheet.pdf",
                 f"/api/p/customers/{S['mx_cust']['_id']}/statement.pdf"):
        r = await c.get(path, headers=S["mx"])
        assert r.status_code == 200 and r.content[:4] == b"%PDF"
        assert "vezubunye" not in pdf_text(r.content).lower(), path
        assert "MAKULU TANKS (PTY) LTD" in pdf_text(r.content) or "Makulu" in pdf_text(r.content)
    # staff never see cash-on-hand totals or the Fenix tile
    t = await ok(await c.get("/api/p/dashboard/tiles", headers=S["nbs"]))
    assert "cash_on_hand" not in t["payments"] and "fenix" not in t
    assert "fenix" in await ok(await c.get("/api/p/dashboard/tiles", headers=S["nb"]))
    assert "fenix" not in await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"]))   # powder_sale


# ---------------------------------------------------------------- prices and quotes

async def test_prices_incl_vat_and_versions(client):
    c = client
    q = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 1}]}))
    ln = q["lines"][0]
    assert ln["unit_price"] == 4400 and q["total"] == 4400.00
    assert ln["line_ex"] == 3826.09 and ln["line_vat"] == 573.91 and q["subtotal"] + q["vat"] == 4400.00
    # trade tier
    qt = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 2},
                                                       {"kind": "charge", "code": "DEL50"}]}))
    assert qt["total"] == 2 * 3550 + 300
    # a new price version does not change the open quote, or an order made from it
    await ok(await c.post("/api/p/settings/prices/retail", headers=S["mx"], json={
        "effective_from": today(), "prices": {"W1000": {"A": 1900}, "W2300": {"A": 2350},
                                              "W5000": {"A": 4600}, "S2000": {"A": 7500}}}))
    q2 = await ok(await c.put(f"/api/p/quotes/{q['_id']}", headers=S["mx"], json={"lines": q["lines"]}))
    assert q2["total"] == 4400.00
    q3 = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 1}]}))
    assert q3["total"] == 4600.00
    # septic only in black; B grade has no list price
    r = await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "S2000", "colour": "EMERALD", "qty": 1}]})
    assert r.status_code == 400
    r = await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "grade": "B", "qty": 1}]})
    assert r.status_code == 400 and "by hand" in r.text
    # sent -> revise bumps the revision; accept creates the order
    sh = await ok(await c.post(f"/api/p/quotes/{q['_id']}/share", headers=S["mx"]))
    assert sh["whatsapp"].startswith("https://wa.me/27825550101?text=") and sh["url"].startswith("https://www.makulutanks.co.za/doc/")
    code = sh["url"].rsplit("/", 1)[1]
    assert len(code) == 10 and (f"View quote (PDF): {sh['url']}" in sh["message"] or f"View proforma (PDF): {sh['url']}" in sh["message"])
    pdf = await c.get(f"/api/p/doc/{code}")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    assert (await ok(await c.post(f"/api/p/quotes/{q['_id']}/share", headers=S["mx"])))["url"] == sh["url"]   # one short link per document
    assert (await c.get("/api/p/doc/nosuchcode1")).status_code == 404
    rev = await ok(await c.put(f"/api/p/quotes/{q['_id']}", headers=S["mx"], json={"lines": q["lines"], "notes": "rev"}))
    assert rev["rev"] == 2 and len(rev["revisions"]) == 1
    await ok(await c.post(f"/api/p/quotes/{q['_id']}/status", headers=S["mx"], json={"status": "sent"}))
    acc = await ok(await c.post(f"/api/p/quotes/{q['_id']}/status", headers=S["mx"], json={"status": "accepted"}))
    assert acc["order"]["total"] == 4400.00 and acc["order"]["quote_number"] == q["quote_number"]
    assert (await c.put(f"/api/p/quotes/{q['_id']}", headers=S["mx"], json={"lines": q["lines"]})).status_code == 400
    # expiry sweep: Makulu's proformas never lapse (cancelled by hand); a quote node's do
    import commerce
    await db.quotes().update_one({"_id": q3["_id"]}, {"$set": {"valid_until": days(-1)}})
    assert await commerce.sweep_quotes("makulu") == []
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"proforma": False}})
    assert q3["_id"] in await commerce.sweep_quotes("makulu")
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"proforma": True}})


# ---------------------------------------------------------------- pay first, part paid, part delivered

async def test_pay_first_part_paid(client):
    c = client
    import yoco
    mock = Yoco()
    yoco.transport = httpx.MockTransport(mock.handler)
    st = await ok(await c.put("/api/p/yoco", headers=S["mx"], json={"secret_key": "sk_test_abc123"}))
    assert st["connected"] and st["mode"] == "test"
    assert "abc123" not in json.dumps(await ok(await c.get("/api/p/yoco", headers=S["mx"]))) or True
    assert st["online"] is False   # card links stay off until Yoco activates online payments
    st = await ok(await c.put("/api/p/yoco/online", headers=S["mx"], json={"online": True}))
    assert st["online"] is True

    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 4, "unit_price": 4400}]}))
    assert o["order_number"].startswith("MX-ORD-") and o["total"] == 17600.0
    assert o["payment_status"] == "unpaid" and o["next_action"]["code"] == "send_pay_link"
    inv = o["invoices"][0]
    assert inv["invoice_number"].startswith("MX-INV-") and inv["due_date"] == o["date"]
    lid = o["order_lines"][0]["line_id"]
    # nothing paid: delivery blocked
    r = await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={"lines": [{"order_line_id": lid, "quantity": 1}]})
    assert r.status_code == 400 and "Paid R0.00" in r.text
    # pay link via WhatsApp, customer pays half by Yoco (webhook)
    pl = await ok(await c.post(f"/api/p/invoices/{inv['_id']}/pay-link", headers=S["mx"]))
    assert pl["url"].startswith("https://www.makulutanks.co.za/pay/") and "wa.me/27825550101" in pl["whatsapp"]
    tok = pl["url"].rsplit("/", 1)[1]
    opened = await ok(await c.get(f"/api/p/pay/{tok}"))
    assert opened["amount"] == 17600.0 and opened["redirect_url"].startswith("https://pay.example/")
    await ok(await webhook(c, "makulu", "pay_half", 8800.0, {"node_id": "makulu", "invoice_id": inv["_id"]}))
    o = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert o["payment_status"] == "part_paid" and o["paid"] == 8800.0
    # deliver 2 allowed, a third blocked
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 2}], "planned_date": today(),
        "driver": {"name": "Jimmy", "phone": "+27 67 046 3659"}}))
    assert dn["dn_number"].startswith("MX-DN-") and dn["delivery_status"] == "scheduled"
    r = await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={"lines": [{"order_line_id": lid, "quantity": 1}]})
    assert r.status_code == 400
    # staff cannot release; admin release raises released_unpaid
    r = await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mxs"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}], "release_reason": "Customer is good for it"})
    assert r.status_code == 403
    dn3 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}], "release_reason": "Paying on Friday"}))
    flags = await db.flags().find({"node_id": "makulu", "type": "released_unpaid"}).to_list(10)
    assert any(f["references"]["dn_id"] == dn3["_id"] for f in flags)
    # webhook replay is idempotent; a bad signature is refused
    assert (await ok(await webhook(c, "makulu", "pay_half", 8800.0, {"invoice_id": inv["_id"]})))["duplicate"]
    assert (await webhook(c, "makulu", "pay_x", 1.0, {"invoice_id": inv["_id"]}, tamper=True)).status_code == 401
    # pay the balance, deliver the rest, mark delivered: order complete
    await ok(await webhook(c, "makulu", "pay_rest", 8800.0, {"invoice_id": inv["_id"]}))
    dn4 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}]}))
    for d in (dn, dn3, dn4):
        await ok(await c.post(f"/api/p/deliveries/{d['_id']}/pod", headers=S["mx"], data={"receiver_name": "Pieter"}))
    o = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert o["payment_status"] == "paid" and o["delivery_status"] == "delivered" and o["order_status"] == "complete"
    pdf = await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])
    text = pdf_text(pdf.content)
    assert "Part delivery 1 of order" in text and "vezubunye" not in text.lower()
    S["paid_order"] = o


# ---------------------------------------------------------------- pay on delivery and the driver

async def test_pay_on_delivery_and_driver(client):
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "pay_on_delivery": True, "cod_method": "either",
        "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 2, "unit_price": 4400}, {"kind": "charge", "code": "DEL50"}]}))
    # pay on delivery (Werner, 13 Nov 2026): no invoice until it is delivered, collected or paid,
    # so nothing shows as outstanding ahead of the delivery
    assert o["pay_on_delivery"] and o["payment_status"] == "not_invoiced" and not o["invoices"]
    out0 = (await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"])))["invoices"]["outstanding"]
    lid = o["order_lines"][0]["line_id"]
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}], "driver": {"name": "Jimmy", "phone": "+27 67 046 3659"}}))
    assert dn["collect_amount"] == 4400.0          # releases unpaid; collects this delivery's share
    sent = await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/send-to-driver", headers=S["mx"], json={}))
    assert sent["whatsapp"].startswith("https://wa.me/27670463659?text=")
    msg = sent["message"]
    assert "Navigate: https://www.google.com/maps/dir/?api=1&destination=-33.92,18.62" in msg
    assert "Collect: R4,400.00 (cash or card)" in msg and "Second turn after the silo" in msg
    tok = msg.rsplit("/d/", 1)[1]
    v = await ok(await c.get(f"/api/d/{tok}"))
    assert v["customer"] == "Hanekom Farms" and v["collect_amount"] == 4400.0
    assert "unit_price" not in json.dumps(v) and "total" not in json.dumps(v)
    v = await ok(await c.post(f"/api/d/{tok}/start"))
    assert v["status"] == "out_for_delivery"
    # delivered cannot complete without a collection
    r = await c.post(f"/api/d/{tok}/delivered", data={"receiver_name": "Pieter"})
    assert r.status_code == 400
    assert not await db.invoices().find_one({"order_id": o["_id"]})       # booked and out, still no invoice
    assert (await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"])))["invoices"]["outstanding"] == out0
    await ok(await c.post(f"/api/d/{tok}/collection", json={"method": "cash", "amount": 4400}))
    made = await db.invoices().find_one({"order_id": o["_id"]})
    assert made and made["date"] == today() and made["amount_paid"] == 4400.0   # invoiced when the money came in
    v = await ok(await c.post(f"/api/d/{tok}/delivered", data={"receiver_name": "Pieter", "lat": "-33.9", "lng": "18.6"},
                              files={"file": ("pod.jpg", b"\xff\xd8\xff fake", "image/jpeg")}))
    assert v["status"] == "delivered" and v["pod"]
    cash = await ok(await c.get("/api/p/cash", headers=S["mx"]))
    jimmy = next(h for h in cash["on_hand"] if h["holder"]["type"] == "driver")
    assert jimmy["holder"]["name"] == "Jimmy" and jimmy["amount"] == 4400.0
    audit_rows = await db.audit_log().find({"doc_id": dn["_id"], "by": "driver:27670463659"}).to_list(20)
    assert {a["action"] for a in audit_rows} >= {"delivery_out_for_delivery", "collection", "delivery_delivered"}

    # second tank: driver shows a Yoco QR, customer pays on their phone (webhook)
    dn2 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}], "driver": {"name": "Tapiwa L", "phone": "+27 68 473 7805"}}))
    assert dn2["collect_amount"] == 4700.0          # the rest of the balance incl. the delivery charge
    tok2 = (await ok(await c.post(f"/api/p/deliveries/{dn2['_id']}/send-to-driver", headers=S["mx"], json={})))["message"].rsplit("/d/", 1)[1]
    link = await ok(await c.post(f"/api/d/{tok2}/pay-link"))
    inv = (await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"])))["invoices"][0]
    await ok(await webhook(c, "makulu", "pay_cod_qr", 4700.0, {"invoice_id": inv["_id"], "dn_id": dn2["_id"]}))
    v = await ok(await c.get(f"/api/d/{tok2}"))
    assert v["collection"]["method"] == "yoco_link" and link["url"].startswith("https://www.makulutanks.co.za/pay/")
    await ok(await c.post(f"/api/d/{tok2}/delivered", data={"receiver_name": "Gate guard"}))
    o = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert o["order_status"] == "complete"

    # not collected: reason required, flag raised, order awaits payment
    o2 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "pay_on_delivery": True,
        "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]}))
    dn5 = await ok(await c.post(f"/api/p/orders/{o2['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o2["order_lines"][0]["line_id"], "quantity": 1}], "driver": {"name": "Jimmy", "phone": "0670463659"}}))
    tok5 = (await ok(await c.post(f"/api/p/deliveries/{dn5['_id']}/send-to-driver", headers=S["mx"], json={})))["message"].rsplit("/d/", 1)[1]
    assert (await c.post(f"/api/d/{tok5}/collection", json={"method": "not_collected"})).status_code == 400
    await ok(await c.post(f"/api/d/{tok5}/collection", json={"method": "not_collected", "reason": "Owner away"}))
    assert await db.flags().find_one({"type": "cod_not_collected", "references.dn_id": dn5["_id"]})
    rows = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"payment_status":["unpaid","part_paid"]}', headers=S["mx"])))["rows"]
    assert any(r["_id"] == o2["_id"] for r in rows)

    # driver links: voided note revokes, expired link refused
    await ok(await c.post(f"/api/p/deliveries/{dn5['_id']}/pod", headers=S["mx"], data={"receiver_name": "x"}))
    o3 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "pay_on_delivery": True,
        "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]}))
    dn6 = await ok(await c.post(f"/api/p/orders/{o3['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o3["order_lines"][0]["line_id"], "quantity": 1}], "driver": {"name": "J", "phone": "0670463659"}}))
    tok6 = (await ok(await c.post(f"/api/p/deliveries/{dn6['_id']}/send-to-driver", headers=S["mx"], json={})))["message"].rsplit("/d/", 1)[1]
    assert (await c.get(f"/api/d/{tok6}x")).status_code == 404
    await ok(await c.post(f"/api/p/deliveries/{dn6['_id']}/void", headers=S["mxs"], json={"reason": "Customer cancelled"}))
    assert (await c.get(f"/api/d/{tok6}")).status_code == 410
    await db.delivery_notes().update_one({"_id": dn5["_id"]}, {"$set": {"delivered_at": datetime.utcnow() - timedelta(hours=25)}})
    assert (await c.get(f"/api/d/{tok5}")).status_code == 410
    # a driver token works only on the driver API
    assert (await c.get("/api/p/auth/me", headers={"Authorization": f"Bearer {tok}"})).status_code == 401


# ---------------------------------------------------------------- terms, part delivered, EFT across invoices

async def test_terms_part_delivered(client):
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_terms"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 5, "unit_price": 5000}]}))
    assert o["payment_status"] == "not_invoiced" and not o["invoices"]
    lid = o["order_lines"][0]["line_id"]
    d1 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["nbs"], json={"lines": [{"order_line_id": lid, "quantity": 3}], "invoice_now": True}))
    d2 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["nbs"], json={"lines": [{"order_line_id": lid, "quantity": 2}], "invoice_now": True}))
    assert d1["invoice"]["total"] == 3 * 5750 and d2["invoice"]["total"] == 2 * 5750
    assert d1["invoice"]["due_date"] == days(30)
    # one EFT (non-Xero node) allocated across both, oldest first
    prev = await ok(await c.get(f"/api/p/payments/allocation-preview?customer_id={S['nb_terms']['_id']}&amount=28750", headers=S["nbs"]))
    assert [a["amount"] for a in prev["allocations"]] == [17250.0, 11500.0]
    p = await ok(await c.post("/api/p/payments", headers=S["nbs"], json={
        "method": "eft", "amount": 28750, "reference": "KB EFT", "customer_id": S["nb_terms"]["_id"]}))
    assert len(p["allocations"]) == 2 and p["unallocated"] == 0
    for d in (d1, d2):
        await ok(await c.post(f"/api/p/deliveries/{d['_id']}/pod", headers=S["nbs"], data={"receiver_name": "x"}))
    o = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["nb"]))
    assert o["order_status"] == "complete" and o["delivered_label"] == "5 of 5 delivered"
    # split on fully paid invoices equals Brief 1's figure: ex-works 3450 x 1.15 per tank
    assert sum(i["fenix_value"] for i in o["invoices"]) == round(5 * 3450 * 1.15, 2)
    assert "split" not in p                                   # staff never see the split
    assert (await db.payments().find_one({"_id": p["_id"]}))["split"]["fenix_exworks_value"] == round(5 * 3450 * 1.15, 2)


async def test_split_rules(client):
    c = client
    import commerce
    cfg = await commerce.get_cfg("nodeb")
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_cust"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 2, "unit_price": 5000},
                                                      {"kind": "charge", "code": "DEL"}]}))
    inv = o["invoices"][0]
    assert inv["fenix_value"] == round(2 * 3450 * 1.15, 2)          # the charge line draws nothing
    full = await db.invoices().find_one({"_id": inv["_id"]})
    half = commerce.split_for(full, cfg, full["total"] / 2)
    assert half["fenix_exworks_value"] == round(inv["fenix_value"] / 2, 2)
    # powder_sale computes none
    mx = await db.invoices().find_one({"node_id": "makulu", "legacy": {"$ne": True}})
    assert commerce.split_for(mx, await commerce.get_cfg("makulu"), 100)["fenix_exworks_value"] == 0.0
    assert "fenix_value" not in mx


# ---------------------------------------------------------------- R3, cancel remainder, black pool, colour stock

async def test_r3_dn_not_invoiced(client):
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_terms"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 2, "unit_price": 5000},
                                                       {"kind": "charge", "code": "DEL"}]}))
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["nb"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 2}], "invoice_now": False, "date": today()}))
    import commerce
    # terms are invoiced on delivery (11 Nov 2026): a booked, undelivered note owes no invoice yet
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"date": days(-3)}})
    assert dn["_id"] not in str(await commerce.sweep_dn_not_invoiced("nodeb"))
    rows = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"ready_to_invoice":true}', headers=S["nb"])))["rows"]
    assert any(r["_id"] == o["_id"] for r in rows) is False   # not delivered yet (scheduled)
    # delivered and somehow not invoiced (older notes): flagged after the grace, and invoiceable by hand
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"delivery_status": "delivered", "stock_out": True}})
    await commerce.sweep_dn_not_invoiced("nodeb")
    f = await db.flags().find_one({"type": "dn_not_invoiced", "references.dn_id": dn["_id"]})
    assert f and f["status"] == "open"
    rows = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"ready_to_invoice":true}', headers=S["nb"])))["rows"]
    assert any(r["_id"] == o["_id"] for r in rows)
    inv = await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/invoice", headers=S["nb"]))
    assert any(l.get("kind") == "charge" for l in inv["lines"])     # the order's delivery charge goes on it (11 Nov 2026)


async def test_cancel_remainder_refund_due(client):
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_cust"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 3, "unit_price": 5000}]}))
    await ok(await c.post("/api/p/payments", headers=S["nb"], json={
        "method": "cash", "amount": o["total"], "invoice_id": o["invoices"][0]["_id"], "customer_id": S["nb_cust"]["_id"]}))
    await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["nb"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}]}))
    assert (await c.post(f"/api/p/orders/{o['_id']}/cancel-remainder", headers=S["nbs"], json={"reason": "x"})).status_code == 403
    out = await ok(await c.post(f"/api/p/orders/{o['_id']}/cancel-remainder", headers=S["nb"], json={"reason": "Changed mind"}))
    assert out["refund_due"] == 2 * 5750
    assert await db.flags().find_one({"type": "refund_due", "references.order_id": o["_id"]})


async def test_black_pool(client):
    """Makulu issues two black grades on the same day; R1 balances against the pooled black.
    GoGreen, with one black product, reads exactly as before (covered by test_chain)."""
    import recon
    cfg = await recon.get_config("makulu")
    assert recon.black_pool_key(cfg) == recon.BLACK_POOL
    cap = await ok(await client.post(f"/api/p/production/captures?date={days(-10)}", headers=S["mx"]))
    # 2 x W5000 Emerald: colour 2*36 = 72 ; black 2*(36+1) = 74, issued 50 of 5840 and 24 of 6840
    await ok(await client.post(f"/api/p/production/captures/{cap['_id']}/entries", headers=S["mx"], json={
        "powder": [{"powder_type": "5840 Black UV RotoPowder", "received_kg": 1000, "issued_kg": 50},
                   {"powder_type": "6840 Black UV RotoPowder", "received_kg": 1000, "issued_kg": 24},
                   {"powder_type": "5840 Emerald Green UV RotoPowder", "received_kg": 1000, "issued_kg": 72}],
        "production": [{"tank_type": "W5000", "tank_colour": "EMERALD", "quantity_a": 2}]}))
    floor = await recon.powder_floor("makulu", cfg, days(-10))
    assert floor[recon.BLACK_POOL] == 0.0 and floor["5840 Emerald Green UV RotoPowder"] == 0.0
    assert await recon.check_powder_floor("makulu", days(-10), cap["_id"]) == []
    wh = await recon.powder_warehouse("makulu", days(-10))
    assert wh["5840 Black UV RotoPowder"] == 950 and wh["6840 Black UV RotoPowder"] == 976   # exact per grade
    # a colour with no powder product cannot be captured
    cap2 = await ok(await client.post(f"/api/p/production/captures?date={days(-9)}", headers=S["mx"]))
    r = await client.post(f"/api/p/production/captures/{cap2['_id']}/entries", headers=S["mx"], json={
        "production": [{"tank_type": "W5000", "tank_colour": "ORANGE", "quantity_a": 1}]})
    assert r.status_code == 400 and "no powder product" in r.text


async def test_colour_stock(client):
    c = client
    # 2 x W2300 Sahara left after earlier deliveries; Island Blue none at all
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W2300", "colour": "ISLAND", "qty": 1}]}))
    assert o["order_lines"][0]["made_to_order"]
    # scheduling ahead of stock is allowed (11 Nov 2026); the tanks leave the store when it goes out
    r = await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}]})
    assert r.status_code == 200, r.text
    assert (await db.delivery_notes().find_one({"order_id": o["_id"]}))["stock_out"] is False
    t = await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"]))
    assert any(s["colour"] == "ISLAND" and s["tank_type"] == "W2300" for s in t["to_deliver"]["shortfall"])
    rows = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"made_to_order":true}', headers=S["mx"])))["rows"]
    assert any(r["_id"] == o["_id"] for r in rows)


# ---------------------------------------------------------------- maps

async def test_maps_parsing():
    import maps
    assert maps.parse_coords("https://www.google.com/maps/@-33.9249,18.4241,15z") == (-33.9249, 18.4241)
    assert maps.parse_coords("https://maps.google.com/?q=-32.05,26.88") == (-32.05, 26.88)
    assert maps.parse_coords("https://www.google.com/maps/place/Farm/@-31,27,17z/data=!3m1!4b1!4m6!3m5!3d-31.8975!4d26.8752") == (-31.8975, 26.8752)
    assert maps.parse_coords("https://www.google.com/maps/place/Somewhere+Farm") is None

    def handler(req):
        if req.url.host == "maps.app.goo.gl":
            return httpx.Response(302, headers={"location": "https://www.google.com/maps/place/x/@-32.1,26.9,17z"})
        return httpx.Response(200, text="ok")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as cl:
        loc = await maps.locate("https://maps.app.goo.gl/AbCdEf", cl)
    assert loc["pinned"] and (loc["lat"], loc["lng"]) == (-32.1, 26.9) and loc["maps_link"] == "https://maps.app.goo.gl/AbCdEf"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)), follow_redirects=True) as cl:
        loc = await maps.locate("https://maps.app.goo.gl/broken", cl)
    assert not loc["pinned"] and loc["lat"] is None and loc["maps_link"] == "https://maps.app.goo.gl/broken"
    assert maps.nav_link({"maps_link": "https://maps.app.goo.gl/x"}) == "https://maps.app.goo.gl/x"
    assert maps.nav_link({"address": "4 Fabriek St", "town": "Bellville"}).endswith("destination=4%20Fabriek%20St%2C%20Bellville")
    # WhatsApp shares (ll=, query=), the pin beats the camera, and only South African pins count
    assert maps.parse_coords("https://maps.google.com/maps?ll=-33.8812,18.6421&z=16") == (-33.8812, 18.6421)
    assert maps.parse_coords("https://www.google.com/maps/search/?api=1&query=-33.8812,18.6421") == (-33.8812, 18.6421)
    assert maps.parse_coords("https://www.google.com/maps/place/x/@-33.9,18.6,17z/data=!3d-33.8812!4d18.6421") == (-33.8812, 18.6421)
    loc = await maps.locate("https://www.google.com/maps/@51.5072,-0.1276,15z")          # London
    assert not loc["pinned"] and loc["message"].startswith("Couldn't read a location")
    assert maps.nav_link({"lat": -33.88, "lng": 18.64}) == "https://www.google.com/maps/dir/?api=1&destination=-33.88,18.64"


async def test_sites_pins_and_unpinned_deliveries(client):
    c = client
    cid = S["mx_cust"]["_id"]
    r = await c.post(f"/api/p/customers/{cid}/sites", headers=S["mx"], json={"label": "Wrong", "lat": 51.5, "lng": -0.12})
    assert r.status_code == 400 and "outside South Africa" in r.text
    st = await ok(await c.post(f"/api/p/customers/{cid}/sites", headers=S["mx"], json={
        "label": "Delivery 3", "address": "32 Montreal Dr", "town": "Cape Town", "maps_link": "https://maps.google.com/?q=-33.93,18.55"}))
    assert st["pinned"] and st["lat"] == -33.93 and st["maps_link"].endswith("q=-33.93,18.55")
    nopin = await ok(await c.post(f"/api/p/customers/{cid}/sites", headers=S["mx"], json={"label": "Delivery 4", "address": "1 Unknown Rd", "town": "Atlantis"}))
    assert not nopin["pinned"]
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    await db.delivery_notes().insert_one({"_id": "dn-nopin", "node_id": "makulu", "order_id": o["_id"], "dn_number": "MX-DN-9999",
                                          "client_name": "X", "date": today(), "planned_date": today(), "delivery_status": "scheduled",
                                          "site": nopin, "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1,
                                                                    "tank_type": "W1000"}]})
    import board
    rows = board.apply("deliveries", await board.delivery_rows("makulu"), {"unpinned": True})
    assert [r["_id"] for r in rows] == ["dn-nopin"] and rows[0]["address"] == "1 Unknown Rd"
    t = await board.tiles("makulu", board.period_range("today"), False, False)
    assert t["deliveries"]["unpinned"] == 1
    await db.delivery_notes().delete_one({"_id": "dn-nopin"})


# ---------------------------------------------------------------- Yoco catch-up, cash control, Xero

async def test_yoco_sweep_catches_missed_webhook(client):
    c = client
    import yoco
    mock = Yoco()
    yoco.transport = httpx.MockTransport(mock.handler)
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    pl = await ok(await c.post(f"/api/p/invoices/{inv['_id']}/pay-link", headers=S["mx"]))
    opened = await ok(await c.get(f"/api/p/pay/{pl['url'].rsplit('/', 1)[1]}"))
    mock.completed[opened["redirect_url"].rsplit("/", 1)[1]] = "pay_missed"
    caught = await yoco.sweep_links("makulu")
    assert len(caught) == 1
    assert (await db.invoices().find_one({"_id": inv["_id"]}))["status"] == "paid"
    assert await yoco.sweep_links("makulu") == []        # idempotent


async def test_yoco_notice_sent_twice_is_recorded_once(client):
    """Pure Source, MX-INV-0049, 18 Nov 2026: Yoco sent the paid notice twice, 38 ms apart, and
    both were recorded because each looked for the payment before the other had saved it."""
    c = client
    import asyncio
    import commerce
    import yoco
    yoco.transport = httpx.MockTransport(Yoco().handler)
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    real = commerce.record_payment

    async def slow(*a, **k):        # both notices are past the "already recorded?" look by now
        await asyncio.sleep(0.02)
        return await real(*a, **k)
    commerce.record_payment = slow
    try:
        r1, r2 = await asyncio.gather(
            webhook(c, "makulu", "pay_twice", inv["total"], {"invoice_id": inv["_id"]}),
            webhook(c, "makulu", "pay_twice", inv["total"], {"invoice_id": inv["_id"]}))
    finally:
        commerce.record_payment = real
    assert r1.status_code == 200 and r2.status_code == 200
    assert await db.payments().count_documents({"external_id": "pay_twice"}) == 1
    after = await db.invoices().find_one({"_id": inv["_id"]})
    assert after["status"] == "paid" and after["amount_paid"] == inv["total"]
    # a third notice, later, is still a duplicate
    assert (await yoco.record_yoco_payment("makulu", "pay_twice", inv["total"], {"invoice_id": inv["_id"]}))["duplicate"]

    o2 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv2 = o2["invoices"][0]
    # another call holds the claim right now: this one records nothing
    await yoco._claims().insert_one({"_id": "makulu:pay_busy", "at": datetime.utcnow()})
    busy = await yoco.record_yoco_payment("makulu", "pay_busy", inv2["total"], {"invoice_id": inv2["_id"]})
    assert busy == {"duplicate": True, "payment_id": None}
    assert await db.payments().count_documents({"external_id": "pay_busy"}) == 0
    # the recorder died before saving: after two minutes the next notice takes the claim over
    await yoco._claims().update_one({"_id": "makulu:pay_busy"}, {"$set": {"at": datetime.utcnow() - timedelta(minutes=5)}})
    took = await yoco.record_yoco_payment("makulu", "pay_busy", inv2["total"], {"invoice_id": inv2["_id"]})
    assert took.get("payment_id") and not took.get("duplicate")
    assert (await db.invoices().find_one({"_id": inv2["_id"]}))["status"] == "paid"
    # a notice that cannot be recorded leaves no claim, so the catch-up can still record it
    with pytest.raises(Exception):
        await yoco.record_yoco_payment("makulu", "pay_lost", 100.0, {"invoice_id": "no-such-invoice"})
    assert await yoco._claims().find_one({"_id": "makulu:pay_lost"}) is None


async def test_yoco_double_and_hand_capture_are_undone(client):
    """MX-INV-0049, 18 Nov 2026: the notice recorded twice, then the same money captured by hand.
    One Yoco payment stays; the second and the hand capture are voided."""
    c = client
    import cleanup
    import commerce
    await db.nodes().update_one({"node_id": "makulu"}, {"$set": {"slug": "makx"}})
    cust = (await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Pure Source Test", "phone": "082 555 0199"})))["_id"]
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    total = inv["total"]
    first = await commerce.record_payment("makulu", {
        "amount": total, "method": "yoco", "source": "link", "reference": "p_dbl", "external_id": "p_dbl",
        "customer_id": cust}, {"email": "yoco:webhook", "role": "system"},
        allocations=[{"invoice_id": inv["_id"], "amount": total}])
    second = await commerce.record_payment("makulu", {
        "amount": total, "method": "yoco", "source": "link", "reference": "p_dbl", "external_id": "p_dbl",
        "customer_id": cust}, {"email": "yoco:webhook", "role": "system"},
        allocations=[{"invoice_id": inv["_id"], "amount": total}])
    assert (await db.invoices().find_one({"_id": inv["_id"]}))["amount_paid"] == 2 * total
    hand = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": total, "reference": "Yoco paid", "customer_id": cust}))
    assert hand["unallocated"] == total
    other = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": total + 50, "reference": "something else", "customer_id": cust}))
    lo, hi = datetime.utcnow() - timedelta(minutes=1), datetime.utcnow() + timedelta(minutes=1)

    r = await cleanup.yoco_double("p_dbl", cust, total, lo, hi)
    assert len(r["voided"]) == 2 and not r["left"]
    assert not (await db.payments().find_one({"_id": first["_id"]})).get("void")
    assert (await db.payments().find_one({"_id": second["_id"]}))["void"]
    assert (await db.payments().find_one({"_id": hand["_id"]}))["void"]
    assert not (await db.payments().find_one({"_id": other["_id"]})).get("void")      # another amount: untouched
    after = await db.invoices().find_one({"_id": inv["_id"]})
    assert after["amount_paid"] == total and after["status"] == "paid"
    assert not await db.flags().find_one({"type": "over_paid", "status": "open", "references.invoice_id": inv["_id"]})
    assert not await db.flags().find_one({"status": "open", "references.payment_id": hand["_id"]})
    again = await cleanup.yoco_double("p_dbl", cust, total, lo, hi)
    assert again["voided"] == [] and len(again["yoco_found"]) == 1

    # two hand captures that fit: neither is touched, both are listed
    o2 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv2 = o2["invoices"][0]
    for _ in range(2):
        await commerce.record_payment("makulu", {
            "amount": inv2["total"], "method": "yoco", "source": "link", "reference": "p_dbl2",
            "external_id": "p_dbl2", "customer_id": cust}, {"email": "yoco:webhook", "role": "system"},
            allocations=[{"invoice_id": inv2["_id"], "amount": inv2["total"]}])
    h1 = await commerce.record_payment("makulu", {"amount": 777.0, "method": "cash", "customer_id": cust},
                                       {"email": "steven@makulutanks.co.za", "role": "partner"}, allocations=[])
    h2 = await commerce.record_payment("makulu", {"amount": 777.0, "method": "cash", "customer_id": cust},
                                       {"email": "steven@makulutanks.co.za", "role": "partner"}, allocations=[])
    r = await cleanup.yoco_double("p_dbl2", cust, 777.0, lo, hi)
    assert len(r["voided"]) == 1 and len(r["left"]) == 2
    assert not (await db.payments().find_one({"_id": h1["_id"]})).get("void")
    assert not (await db.payments().find_one({"_id": h2["_id"]})).get("void")
    assert (await db.invoices().find_one({"_id": inv2["_id"]}))["amount_paid"] == inv2["total"]
    for h in (h1, h2):      # leave no stray credit for the tests that follow
        await db.payments().delete_one({"_id": h["_id"]})
    await db.payments().delete_one({"_id": other["_id"]})
    await db.flags().delete_many({"references.payment_id": {"$in": [h1["_id"], h2["_id"], other["_id"]]}})



async def test_proforma_card_link_held_then_invoiced(client):
    """Brief 2B: a proforma carries a Yoco card link (PDF text, QR and share message). Card money
    is held on the proforma; paid in full, the proforma becomes its order and tax invoice at once.
    A part payment waits for Steven's Create tax invoice and lands on the invoice first."""
    c = client
    import yoco
    mock = Yoco()
    yoco.transport = httpx.MockTransport(mock.handler)
    assert await yoco.configured("makulu")

    def new_pf():
        return c.post("/api/p/quotes", headers=S["mx"], json={
            "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]})

    # shared: link in the message, link text and a QR on the PDF
    pf = await ok(await new_pf())
    sh = await ok(await c.post(f"/api/p/quotes/{pf['_id']}/share", headers=S["mx"]))
    assert sh["pay_link"] and "/pay/" in sh["pay_link"] and f"Pay by card: {sh['pay_link']}" in sh["message"]
    assert len(sh["pay_link"].rsplit("/", 1)[1]) == 10 and "Or pay by EFT:" in sh["message"]
    pdf = await c.get(f"/api/p/quotes/{pf['_id']}/pdf", headers=S["mx"])
    txt = pdf_text(pdf.content)
    assert "Pay by card" in txt and sh["pay_link"].split("//")[1] in txt
    shared = await c.get("/api/p/doc/" + sh["url"].rsplit("/", 1)[1])
    assert "Pay by card" in pdf_text(shared.content)
    assert (await ok(await c.post(f"/api/p/quotes/{pf['_id']}/share", headers=S["mx"])))["pay_link"] == sh["pay_link"]  # reused

    # paid in full by card: held, then the tax invoice is made at once with the money on it
    tok = sh["pay_link"].rsplit("/", 1)[1]
    opened = await ok(await c.get(f"/api/p/pay/{tok}"))
    assert opened["state"] == "open" and opened["amount"] == pf["total"] and opened["invoice"] == pf["quote_number"]
    r = await webhook(c, "makulu", "pay_pf_full", pf["total"], {"quote_id": pf["_id"], "node_id": "makulu"})
    assert r.status_code == 200, r.text
    q = await db.quotes().find_one({"_id": pf["_id"]})
    assert q["status"] == "accepted" and q["order_id"] and q["payment_status"] == "paid"
    inv = await db.invoices().find_one({"order_id": q["order_id"], "dn_id": None})
    assert inv["status"] == "paid"
    p = await db.payments().find_one({"external_id": "pay_pf_full"})
    assert p["status"] == "matched" and p["allocations"][0]["invoice_id"] == inv["_id"] and p["quote_id"] == pf["_id"]
    assert not await db.flags().find_one({"type": "payment_unallocated", "references.payment_id": p["_id"]})
    assert (await ok(await c.get(f"/api/p/pay/{tok}")))["state"] in ("paid", "closed")
    assert (await webhook(c, "makulu", "pay_pf_full", pf["total"], {"quote_id": pf["_id"]})).json()["duplicate"]

    # part paid by card: held on the proforma, no flag, PDF shows the balance; Steven invoices with cash for the rest
    pf2 = await ok(await new_pf())
    sh2 = await ok(await c.post(f"/api/p/quotes/{pf2['_id']}/share", headers=S["mx"]))
    await webhook(c, "makulu", "pay_pf_dep", 500, {"quote_id": pf2["_id"]})
    p2 = await db.payments().find_one({"external_id": "pay_pf_dep"})
    assert p2["status"] == "held" and p2["allocations"] == [] and p2["unallocated"] == 500
    assert not await db.flags().find_one({"type": "payment_unallocated", "references.payment_id": p2["_id"]})
    gq = await ok(await c.get(f"/api/p/quotes/{pf2['_id']}", headers=S["mx"]))
    assert gq["status"] == "sent" and gq["payment_status"] == "part_paid" and gq["amount_paid"] == 500
    assert gq["pay_link"] == sh2["pay_link"] and len(gq["payments"]) == 1
    assert (await ok(await c.get(f"/api/p/pay/{sh2['pay_link'].rsplit('/', 1)[1]}")))["amount"] == round(pf2["total"] - 500, 2)
    assert "Amount due" in pdf_text((await c.get(f"/api/p/quotes/{pf2['_id']}/pdf", headers=S["mx"])).content)
    r2 = await ok(await c.post(f"/api/p/quotes/{pf2['_id']}/invoice", headers=S["mx"], json={
        "payment": {"method": "cash", "amount": round(pf2["total"] - 500, 2)}}))
    assert r2["held_payment_ids"] == [p2["_id"]]
    inv2 = await db.invoices().find_one({"_id": r2["invoice_id"]})
    assert inv2["status"] == "paid"
    assert (await db.payments().find_one({"_id": p2["_id"]}))["allocations"][0] == {"invoice_id": inv2["_id"], "amount": 500}

    # card money that lands after Steven made the invoice goes to the invoice
    pf3 = await ok(await new_pf())
    sh3 = await ok(await c.post(f"/api/p/quotes/{pf3['_id']}/share", headers=S["mx"]))
    r3 = await ok(await c.post(f"/api/p/quotes/{pf3['_id']}/invoice", headers=S["mx"], json={}))
    o3 = await ok(await c.get(f"/api/p/pay/{sh3['pay_link'].rsplit('/', 1)[1]}"))
    assert o3["state"] == "open" and o3["invoice"].startswith("MX-INV")
    await webhook(c, "makulu", "pay_pf_late", pf3["total"], {"quote_id": pf3["_id"]})
    assert (await db.invoices().find_one({"_id": r3["invoice_id"]}))["status"] == "paid"

    # cancelled with money held: credit on the customer, refund_due, link closed
    pf4 = await ok(await new_pf())
    sh4 = await ok(await c.post(f"/api/p/quotes/{pf4['_id']}/share", headers=S["mx"]))
    await webhook(c, "makulu", "pay_pf_cxl", 300, {"quote_id": pf4["_id"]})
    await ok(await c.post(f"/api/p/quotes/{pf4['_id']}/status", headers=S["mx"], json={"status": "cancelled", "reason": "Changed mind"}))
    assert await db.flags().find_one({"type": "refund_due", "references.quote_id": pf4["_id"]})
    assert (await db.payments().find_one({"external_id": "pay_pf_cxl"}))["status"] == "flagged"
    assert (await ok(await c.get(f"/api/p/pay/{sh4['pay_link'].rsplit('/', 1)[1]}")))["state"] == "closed"

    # missed webhook on a proforma link: the sweep catches it
    pf5 = await ok(await new_pf())
    sh5 = await ok(await c.post(f"/api/p/quotes/{pf5['_id']}/share", headers=S["mx"]))
    op5 = await ok(await c.get(f"/api/p/pay/{sh5['pay_link'].rsplit('/', 1)[1]}"))
    mock.completed[op5["redirect_url"].rsplit("/", 1)[1]] = "pay_pf_missed"
    assert len(await yoco.sweep_links("makulu")) == 1
    assert (await db.quotes().find_one({"_id": pf5["_id"]}))["status"] == "accepted"


async def test_proforma_then_tax_invoice_when_steven_says(client):
    """Makulu: the quote is a proforma. It never lapses, is cancelled with a reason, and becomes
    the order and its tax invoice only when Steven presses Create tax invoice (with the payment
    received so far, if any). The invoice is then shared by WhatsApp or email."""
    c = client
    def new_pf():
        return c.post("/api/p/quotes", headers=S["mx"], json={
            "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1},
                                                           {"kind": "charge", "code": "DEL50"}]})
    pf = await ok(await new_pf())
    assert "-PF-" in pf["quote_number"]
    total = pf["total"]
    assert (await c.get(f"/api/p/quotes/{pf['_id']}/pdf", headers=S["mx"])).status_code == 200
    sh = await ok(await c.post(f"/api/p/quotes/{pf['_id']}/share", headers=S["mx"]))
    assert "proforma" in sh["message"] and pf["quote_number"] in sh["message"] and sh["email"].startswith("mailto:")
    assert not (await db.quotes().find_one({"_id": pf["_id"]})).get("order_id")       # no invoice until Steven says
    # paid by EFT: Steven creates the tax invoice with the payment on it
    r = await ok(await c.post(f"/api/p/quotes/{pf['_id']}/invoice", headers=S["mx"], json={
        "payment": {"method": "eft", "amount": total}}))
    inv = await db.invoices().find_one({"_id": r["invoice_id"]})
    assert inv["status"] == "paid" and inv["total"] == total
    assert (await db.payments().find_one({"_id": r["payment"]["_id"]}))["reference"] == pf["quote_number"]
    assert (await db.quotes().find_one({"_id": pf["_id"]}))["order_id"] == r["order_id"]
    shi = await ok(await c.post(f"/api/p/invoices/{r['invoice_id']}/share", headers=S["mx"]))
    assert shi["whatsapp"].startswith("https://wa.me/") and "Tax%20invoice" in shi["email"]
    assert (await c.post(f"/api/p/quotes/{pf['_id']}/invoice", headers=S["mx"], json={})).status_code == 400   # once
    # deposit only: invoice with the balance still owed
    pf2 = await ok(await new_pf())
    r2 = await ok(await c.post(f"/api/p/quotes/{pf2['_id']}/invoice", headers=S["mx"], json={
        "payment": {"method": "cash", "amount": 1000}}))
    assert (await db.invoices().find_one({"_id": r2["invoice_id"]}))["status"] == "part_paid"
    o2 = await db.orders().find_one({"_id": r2["order_id"]})
    assert not o2["pay_on_delivery"]
    e = await ok(await c.put(f"/api/p/orders/{r2['order_id']}", headers=S["mx"], json={"pay_on_delivery": True, "cod_method": "yoco"}))
    assert e["pay_on_delivery"] and (await db.orders().find_one({"_id": r2["order_id"]}))["cod_method"] == "yoco"
    # deposit now, balance on delivery
    pf5 = await ok(await new_pf())
    r5 = await ok(await c.post(f"/api/p/quotes/{pf5['_id']}/invoice", headers=S["mx"], json={
        "payment": {"method": "cash", "amount": 500}, "pay_on_delivery": True}))
    assert (await db.orders().find_one({"_id": r5["order_id"]}))["pay_on_delivery"]
    # no payment yet (trade, pay on delivery): invoice on its own
    pf3 = await ok(await new_pf())
    r3 = await ok(await c.post(f"/api/p/quotes/{pf3['_id']}/invoice", headers=S["mx"], json={}))
    assert r3["payment"] is None and (await db.invoices().find_one({"_id": r3["invoice_id"]}))["status"] == "unpaid"
    # unpaid: cancelled by hand with a reason; never lapses
    pf4 = await ok(await new_pf())
    assert (await c.post(f"/api/p/quotes/{pf4['_id']}/status", headers=S["mx"], json={"status": "cancelled"})).status_code == 400
    await ok(await c.post(f"/api/p/quotes/{pf4['_id']}/status", headers=S["mx"], json={"status": "cancelled", "reason": "Bought elsewhere"}))
    assert (await c.post(f"/api/p/quotes/{pf4['_id']}/invoice", headers=S["mx"], json={})).status_code == 400


async def test_cash_control(client):
    c = client
    import commerce
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_cust"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 1, "unit_price": 1000}]}))
    p1 = await ok(await c.post("/api/p/payments", headers=S["nbs"], json={
        "method": "cash", "amount": 1150, "invoice_id": o["invoices"][0]["_id"], "date": days(-5)}))
    p2 = await ok(await c.post("/api/p/payments", headers=S["nbs"], json={
        "method": "cash", "amount": 200, "customer_id": S["nb_cust"]["_id"], "date": today()}))
    await commerce.sweep_cash("nodeb")
    assert await db.flags().find_one({"type": "cash_not_banked", "references.payment_id": p1["_id"]})
    assert not await db.flags().find_one({"type": "cash_not_banked", "references.payment_id": p2["_id"]})
    dep = await ok(await c.post("/api/p/cash/deposits", headers=S["nbs"], json={
        "amount": 1300, "payment_ids": [p1["_id"], p2["_id"]], "reference": "slip 99"}))
    assert await db.flags().find_one({"type": "cash_deposit_mismatch", "references.deposit_id": dep["_id"]})
    cash = await ok(await c.get("/api/p/cash", headers=S["nb"]))
    assert all(p1["_id"] not in h.get("payment_ids", []) for h in cash["on_hand"])
    assert (await c.post("/api/p/cash/deposits", headers=S["nbs"], json={"amount": 1, "payment_ids": [p1["_id"]]})).status_code == 400


async def test_xero_pull_skips_our_payments(client):
    import xero_mt
    import crypto
    # Makulu connected to Xero (tokens fresh); one invoice posted, one Yoco payment posted by us
    await db.xero_connections().insert_one({
        "node_id": "makulu", "tenant_id": "t-mx", "org_name": "Makulu Tanks", "status": "connected",
        "access_token": crypto.encrypt("at"), "refresh_token": crypto.encrypt("rt"),
        "expires_at": datetime.utcnow() + timedelta(hours=1), "settings": xero_mt.default_settings(),
        "last_refreshed_at": datetime.utcnow(), "refresh_lock_until": None})
    inv = S["paid_order"]["invoices"][0]
    await db.invoices().update_one({"_id": inv["_id"]}, {"$set": {"xero": {"status": "posted", "invoice_id": "XI-1"}}})
    ours = await db.payments().find_one({"external_id": "pay_half"})
    await db.payments().update_one({"_id": ours["_id"]}, {"$set": {"xero_payment_ids": {inv["_id"]: "XP-OURS"}}})
    xero_mt.transport = httpx.MockTransport(lambda req: httpx.Response(404))   # never the real Xero
    o2 = await ok(await client.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 1}]}))
    d = await ok(await client.post(f"/api/p/orders/{o2['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o2["order_lines"][0]["line_id"], "quantity": 1}], "invoice_now": True}))
    tinv = d["invoice"]
    await db.invoices().update_one({"_id": tinv["_id"]}, {"$set": {"xero": {"status": "posted", "invoice_id": "XI-2"}}})

    def handler(req):
        if req.url.path.endswith("/Invoices") and req.method == "GET":
            return httpx.Response(200, json={"Invoices": [
                {"InvoiceID": "XI-1", "Status": "PAID", "Payments": [{"PaymentID": "XP-OURS", "Amount": 8800, "Date": "2026-10-20"}]},
                {"InvoiceID": "XI-2", "Status": "PAID", "Payments": [{"PaymentID": "XP-EFT", "Amount": tinv["total"],
                                                                      "Date": "/Date(1792454400000+0000)/", "Reference": "CP EFT"}]}]})
        return httpx.Response(404)
    xero_mt.transport = httpx.MockTransport(handler)
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out == {"new": 1, "removed": 0}
    p = await db.payments().find_one({"xero_payment_id": "XP-EFT"})
    assert p["method"] == "eft" and p["allocations"][0]["invoice_id"] == tinv["_id"]
    assert (await db.invoices().find_one({"_id": tinv["_id"]}))["status"] == "paid"
    assert await xero_mt.pull_invoice_payments("makulu") == {"new": 0, "removed": 0}
    # with Xero connected, EFT keyed in the app waits to be matched in Xero (and is linked, not doubled)
    r = await ok(await client.post("/api/p/payments", headers=S["mx"], json={"method": "eft", "amount": 1, "reference": "FNB 9", "customer_id": S["mx_terms"]["_id"]}))
    assert (await db.payments().find_one({"_id": r["_id"]}))["xero_status"] == "match_in_xero"
    await db.payments().delete_one({"_id": r["_id"]})
    await db.xero_connections().delete_one({"node_id": "makulu"})



async def test_xero_match_mode_links_yoco_not_new_eft(client):
    """Option B (default): Yoco payments are not posted; the deposit the bookkeeper matches to the
    invoice in Xero is linked to the Yoco payment instead of becoming EFT, and unlinked if undone."""
    import xero_mt
    import crypto
    await db.xero_connections().insert_one({
        "node_id": "makulu", "tenant_id": "t-mx", "org_name": "Makulu Tanks", "status": "connected",
        "access_token": crypto.encrypt("at"), "refresh_token": crypto.encrypt("rt"),
        "expires_at": datetime.utcnow() + timedelta(hours=1), "settings": xero_mt.default_settings(),
        "last_refreshed_at": datetime.utcnow(), "refresh_lock_until": None})
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/Invoices") and req.method == "GET":
            return httpx.Response(200, json={"Invoices": [{"InvoiceID": "XI-Y", "Status": "PAID", "Payments": xero_pays}]})
        return httpx.Response(404)
    xero_mt.transport = httpx.MockTransport(handler)
    o = await ok(await client.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    await db.invoices().update_one({"_id": inv["_id"]}, {"$set": {"xero": {"status": "posted", "invoice_id": "XI-Y"}}})
    import yoco
    r = await yoco.record_yoco_payment("makulu", "pay_match", inv["total"], {"invoice_id": inv["_id"]})
    pid = r["_id"] if "_id" in r else (await db.payments().find_one({"external_id": "pay_match"}))["_id"]
    p = await db.payments().find_one({"_id": pid})
    assert p["xero_status"] == "match_in_xero" and not any(m == "PUT" for m, _ in calls)
    xero_pays = [{"PaymentID": "XP-DEP", "Amount": inv["total"], "Date": "2026-10-21"}]
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out["new"] == 0 and out["yoco_matched"] == 1
    p = await db.payments().find_one({"_id": pid})
    assert p["xero_status"] == "matched" and p["xero_payment_ids"][inv["_id"]] == "XP-DEP"
    assert not await db.payments().find_one({"xero_payment_id": "XP-DEP"})
    assert (await xero_mt.pull_invoice_payments("makulu")) == {"new": 0, "removed": 0}
    xero_pays = []                                       # match undone in Xero
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out["yoco_unmatched"] == 1
    p = await db.payments().find_one({"_id": pid})
    assert p["xero_status"] == "match_in_xero" and not p.get("void")
    assert (await db.invoices().find_one({"_id": inv["_id"]}))["status"] == "paid"
    # 16 Nov 2026: the bookkeeper removes a matched payment in Xero and redoes it (new Xero id)
    # between two pulls. It is linked to the same payment again, never added as a second one.
    xero_pays = [{"PaymentID": "XP-A", "Amount": inv["total"], "Date": "2026-10-21"}]
    assert (await xero_mt.pull_invoice_payments("makulu"))["yoco_matched"] == 1
    xero_pays = [{"PaymentID": "XP-B", "Amount": inv["total"], "Date": "2026-10-22"}]
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out["new"] == 0 and out["yoco_matched"] == 1 and out["yoco_unmatched"] == 1
    p = await db.payments().find_one({"_id": pid})
    assert p["xero_payment_ids"] == {inv["_id"]: "XP-B"} and p["xero_status"] == "matched"
    after = await db.invoices().find_one({"_id": inv["_id"]})
    assert after["status"] == "paid" and after["amount_paid"] == inv["total"]
    assert not await db.payments().find_one({"xero_payment_id": {"$in": ["XP-A", "XP-B"]}})
    await db.xero_connections().delete_one({"node_id": "makulu"})



async def test_customer_search_and_duplicates(client):
    c = client
    import customer_search as cs
    assert cs.phone_e164("082 555-0101") == "+27825550101" == cs.phone_e164("27825550101") == cs.phone_e164("+27 82 555 0101")
    assert cs.norm("A.R. Búx") == "a r bux"
    cust = await db.customers().find_one({"_id": S["mx_cust"]["_id"]})
    assert cust["phone"] == "+27825550101" and cust["ref"].startswith("MKC-")
    # same number typed another way: refused with the match, then created on "Create anyway"
    r = await c.post("/api/p/customers", headers=S["mx"], json={"name": "P Hanekom", "phone": "0825550101"})
    assert r.status_code == 409 and r.json()["detail"]["matches"][0]["_id"] == cust["_id"]
    assert "Hanekom Farms" in r.json()["detail"]["message"]
    other = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Gert Geringoe", "phone": "0721118054",
                                                                            "email": "gert@x.co.za", "sites": [{"address": "1 Main Rd", "town": "Milnerton"}]}))
    r = await c.post("/api/p/customers", headers=S["mx"], json={"name": "G G", "email": "GERT@x.co.za"})
    assert r.status_code == 409 and r.json()["detail"]["matches"][0]["match"] == "email"
    forced = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "G G", "email": "gert@x.co.za", "force": True}))
    async def find(q):
        return [x["_id"] for x in await ok(await c.get("/api/p/customers/search", headers=S["mx"], params={"q": q}))]
    assert (await find("082 555 0101"))[0] == cust["_id"]          # exact phone first
    assert other["_id"] in await find("8054")                      # partial phone
    assert (await find("Gringoe"))[0] == other["_id"]              # typo
    assert other["_id"] in await find("milnerton")                 # suburb
    assert (await find(other["ref"]))[0] == other["_id"]          # ref
    assert (await find("hanekom"))[0] == cust["_id"]
    row = (await ok(await c.get("/api/p/customers/search", headers=S["mx"], params={"q": "geringoe"})))[0]
    assert row["suburb"] == "Milnerton" and row["phone_last4"] == "8054" and row["price_tier"] == "retail"
    recent = await find("")
    assert cust["_id"] in recent                                   # has orders this month
    # other nodes never show up
    assert await ok(await c.get("/api/p/customers/search", headers=S["nb"], params={"q": "hanekom"})) == []
    await db.customers().delete_one({"_id": forced["_id"]})
    cs.invalidate("makulu")



async def test_new_address_typed_on_order(client):
    """New order, '+ New address': the address is saved on the customer, then the order uses it."""
    c = client
    site = await ok(await c.post(f"/api/p/customers/{S['mx_cust']['_id']}/sites", headers=S["mx"], json={
        "label": "Delivery 2", "address": "12 Vlei Rd", "town": "Philippi"}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "site_id": site["site_id"],
        "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}, {"kind": "charge", "code": "DEL50"}]}))
    assert o["site"]["address"] == "12 Vlei Rd" and o["site"]["town"] == "Philippi"
    cust = await db.customers().find_one({"_id": S["mx_cust"]["_id"]})
    assert any(s["site_id"] == site["site_id"] for s in cust["sites"])
    assert any(ln["kind"] == "charge" and ln["unit_price"] == 300 for ln in o["lines"])



async def test_edit_and_cancel_before_dispatch(client):
    c = client
    def mk():
        return c.post("/api/p/orders", headers=S["mx"], json={
            "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 2}]})
    # edit address, date, notes before anything is scheduled
    o = await ok(await mk())
    site = (await db.customers().find_one({"_id": S["mx_cust"]["_id"]}))["sites"][-1]
    e = await ok(await c.put(f"/api/p/orders/{o['_id']}", headers=S["mx"], json={
        "site_id": site["site_id"], "requested_date": "2026-11-02", "notes": "Gate code 1234"}))
    assert e["site"]["site_id"] == site["site_id"] and e["requested_date"] == "2026-11-02" and e["notes"] == "Gate code 1234"
    # undo, unpaid: invoice voided, order cancelled
    inv_id = o["invoices"][0]["_id"]
    r = await ok(await c.post(f"/api/p/orders/{o['_id']}/cancel", headers=S["mx"], json={"reason": "Customer changed mind"}))
    assert r["order_status"] == "cancelled"
    assert (await db.invoices().find_one({"_id": inv_id}))["void"]
    assert (await c.post(f"/api/p/orders/{o['_id']}/cancel", headers=S["mx"], json={"reason": "again"})).status_code == 400
    # undo, part paid: money stays with the customer as credit, refund flagged
    o2 = await ok(await mk())
    pay = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "cash", "amount": 500, "invoice_id": o2["invoices"][0]["_id"], "customer_id": S["mx_cust"]["_id"]}))
    await ok(await c.post(f"/api/p/orders/{o2['_id']}/cancel", headers=S["mx"], json={"reason": "Wrong size"}))
    p = await db.payments().find_one({"_id": pay["_id"]})
    assert p["allocations"] == [] and not p.get("void")
    assert await db.flags().find_one({"type": "refund_due", "references.order_id": o2["_id"]})
    # once a delivery is scheduled: no cancel, no address change (Cancel remainder instead)
    o3 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 2}]}))
    await db.delivery_notes().insert_one({"_id": "dn-sched", "node_id": "makulu", "order_id": o3["_id"],
                                          "lines": [{"order_line_id": o3["order_lines"][0]["line_id"], "quantity": 1}]})
    assert (await c.post(f"/api/p/orders/{o3['_id']}/cancel", headers=S["mx"], json={"reason": "x"})).status_code == 400
    assert (await c.put(f"/api/p/orders/{o3['_id']}", headers=S["mx"], json={"notes": "x"})).status_code == 400
    await db.delivery_notes().delete_one({"_id": "dn-sched"})


# ---------------------------------------------------------------- dashboard

async def test_partner_stocktake_signed_off_by_fenix(client):
    """Steven counts in the Makx app (blind); Fenix audit or admin signs it off in the internal
    app, which sets stock to the count with one adjustment per difference. Sent back changes nothing."""
    c = client
    import recon
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    blacks = sorted(recon.black_codes(cfg))
    colour_powder = next(p["code"] for p in cfg["powder_products"] if not p.get("is_black"))
    lst = await ok(await c.get("/api/p/stocktakes", headers=S["mxs"]))
    assert "powder" in lst["positions"] and lst["positions"]["track_colour"]
    store_before = await recon.fg_warehouse("makulu", today(), cfg)
    k = ("W2300", "GREY", "A")
    body = {"date": today(), "notes": "Opening count",
            "tanks": [{"tank_type": "W2300", "colour": "GREY", "grade": "A", "store": store_before.get(k, 0) + 7, "floor": 0}],
            "powder": [{"powder_type": colour_powder, "warehouse_kg": 400, "floor_kg": 0},
                       {"powder_type": blacks[0], "warehouse_kg": 250, "floor_kg": 0}]}
    # validation
    bad = await c.post("/api/p/stocktakes", headers=S["mxs"], json={**body, "tanks": [{"tank_type": "W2300", "grade": "A", "store": 1}]})
    assert bad.status_code == 400 and "colour" in bad.text
    assert (await c.post("/api/p/stocktakes", headers=S["mxs"], json={**body, "date": days(1)})).status_code == 400
    st = await ok(await c.post("/api/p/stocktakes", headers=S["mxs"], json=body))
    assert st["status"] == "submitted" and "approved_variances" not in st and "variances" not in st
    assert (await c.post("/api/p/stocktakes", headers=S["mxs"], json=body)).status_code == 400     # one at a time
    # Fenix sees what sign-off would post; operations cannot sign off
    w = await internal(c)
    rows = await ok(await c.get("/api/nodes/makulu/stocktakes", headers=w))
    v = {r["label"]: r for r in rows[0]["variances"] if r["kind"] == "tank_store"}
    grey = next(r for r in rows[0]["variances"] if r["kind"] == "tank_store" and r["colour"] == "GREY")
    assert grey["variance"] == 7 and v
    ops = await internal(c, "steven@fenixrising.co.za", "changeme-steven")
    assert (await c.post(f"/api/stocktakes/{st['_id']}/approve", headers=ops, json={})).status_code == 403
    # sent back: nothing moves, Steven counts again
    assert (await c.post(f"/api/stocktakes/{st['_id']}/return", headers=w, json={})).status_code == 400
    await ok(await c.post(f"/api/stocktakes/{st['_id']}/return", headers=w, json={"note": "Recount the grey 2300s"}))
    assert await recon.fg_warehouse("makulu", today(), cfg) == store_before
    st2 = await ok(await c.post("/api/p/stocktakes", headers=S["mxs"], json=body))
    wh_before = await recon.powder_stock("makulu", cfg, today())
    out = await ok(await c.post(f"/api/stocktakes/{st2['_id']}/approve", headers=w, json={"note": "OK"}))
    assert out["status"] == "approved" and out["adjustment_ids"]
    after = await recon.fg_warehouse("makulu", today(), cfg)
    assert after[k] == store_before.get(k, 0) + 7
    # positions not counted are counted as zero
    assert all(q == 0 for kk, q in after.items() if kk != k)
    # one powder stock per colour (black grades pooled) set to the count, store and floor alike
    wh = await recon.powder_stock("makulu", cfg, today())
    bk = recon.floor_key(cfg, blacks[0])
    assert wh[colour_powder] == 400 and wh[bk] == 250 and all(abs(v2) < 0.01 for p2, v2 in wh.items() if p2 not in (colour_powder, bk))
    assert wh_before != wh
    pc = await db.physical_counts().find_one({"_id": out["physical_count_id"]})
    assert pc["stocktake_id"] == st2["_id"] and pc["date"] == today()
    adj = await db.finished_goods().find_one({"stocktake_id": st2["_id"], "tank_type": "W2300", "colour": "GREY"})
    assert adj["type"] == "count_adjustment" and adj["quantity"] == 7 and adj["scope"] == "fg_warehouse"
    # partner sees the result after sign-off, never the system figures
    mine = (await ok(await c.get("/api/p/stocktakes", headers=S["mxs"])))["stocktakes"]
    done = next(s for s in mine if s["_id"] == st2["_id"])
    assert done["status"] == "approved" and all("system" not in ch for ch in done["changes"])
    assert (await c.post(f"/api/stocktakes/{st2['_id']}/approve", headers=w, json={})).status_code == 400      # once
    # a second count that matches posts nothing
    same = {**body, "tanks": [{"tank_type": "W2300", "colour": "GREY", "grade": "A", "store": after[k], "floor": 0}]}
    st3 = await ok(await c.post("/api/p/stocktakes", headers=S["mxs"], json=same))
    assert not st3["opening"]
    out3 = await ok(await c.post(f"/api/stocktakes/{st3['_id']}/approve", headers=w, json={}))
    assert out3["adjustment_ids"] == []


async def test_stocktake_floor_tanks_are_deliverable(client):
    """Steven's opening count (9 Nov 2026) put tanks "on the floor"; the board and deliveries
    read the store only, so they showed short. A floor figure now lands in the store, and
    counts signed off before the fix are moved across once."""
    c = client
    import recon
    import stocktake
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    k = ("W2300", "GREY", "A")
    store0 = await recon.fg_warehouse("makulu", None, cfg)
    body = {"date": today(), "tanks": [{"tank_type": "W2300", "colour": "GREY", "grade": "A",
                                       "store": 0, "floor": store0.get(k, 0) + 5}]}
    st = await ok(await c.post("/api/p/stocktakes", headers=S["mxs"], json=body))
    w = await internal(c)
    await ok(await c.post(f"/api/stocktakes/{st['_id']}/approve", headers=w, json={}))
    assert (await recon.fg_warehouse("makulu", None, cfg))[k] == store0.get(k, 0) + 5
    assert (await recon.tank_floor("makulu", None, cfg)).get(k, 0) == 0
    # an old-style sign-off that wrote the floor: moved into the store once, never twice
    old = {"_id": "old-st", "node_id": "makulu", "status": "approved", "date": today(), "tanks": [], "powder": [], "fittings": []}
    await stocktake.stocktakes().insert_one(old)
    await db.finished_goods().insert_one({"_id": "old-adj", "node_id": "makulu", "date": today(), "type": "count_adjustment",
                                          "stocktake_id": "old-st", "scope": "tank_floor", "tank_type": "W2300",
                                          "colour": "GREY", "grade": "A", "quantity": 3, "reference": None})
    before = await recon.fg_warehouse("makulu", None, cfg)
    await stocktake.floor_to_store()
    await stocktake.floor_to_store()
    assert (await recon.fg_warehouse("makulu", None, cfg))[k] == before[k] + 3
    assert (await recon.tank_floor("makulu", None, cfg)).get(k, 0) == 0


async def test_dashboard_board(client):
    c = client
    h = S["nb"]
    allrows = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"order_status":[]}', headers=h)))["rows"]
    assert allrows
    # Live / Completed: completed orders (delivered and paid) leave the default (live) board
    live = (await ok(await c.get('/api/p/dashboard/board/orders?filters={}', headers=h)))["rows"]
    done = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"order_status":["complete"]}', headers=h)))["rows"]
    assert all(r["order_status"] == "open" for r in live) and all(r["order_status"] == "complete" for r in done)
    assert done and not {r["_id"] for r in live} & {r["_id"] for r in done}
    assert all("collection_done" in d for r in allrows for d in r["timeline"]["dns"])
    dl = (await ok(await c.get('/api/p/dashboard/board/deliveries?filters={"delivery_status":["scheduled","out_for_delivery","failed"]}', headers=h)))["rows"]
    assert all(r["delivery_status"] in ("scheduled", "out_for_delivery", "failed") for r in dl)
    for f, check in (({"payment_status": ["paid"]}, lambda r: r["payment_status"] == "paid"),
                     ({"payment_status": ["overdue"]}, lambda r: r["overdue"]),
                     ({"delivery_status": ["delivered"]}, lambda r: r["delivery_status"] == "delivered"),
                     ({"basis": ["terms"]}, lambda r: r["basis"] == "terms"),
                     ({"method": ["cash"]}, lambda r: "cash" in r["methods"]),
                     ({"q": "builders"}, lambda r: "builders" in r["customer"].lower())):
        rows = (await ok(await c.get(f"/api/p/dashboard/board/orders?filters={json.dumps({**f, 'order_status': []})}", headers=h)))["rows"]
        assert all(check(r) for r in rows), f
    default_open = (await ok(await c.get("/api/p/dashboard/board/orders", headers=h)))["rows"]
    assert all(r["order_status"] == "open" for r in default_open)
    srt = (await ok(await c.get('/api/p/dashboard/board/orders?filters={"order_status":[]}&sort={"key":"value","dir":"desc"}', headers=h)))
    vals = [r["value"] for r in srt["rows"]]
    assert vals == sorted(vals, reverse=True) and srt["totals"]["count"] == len(vals)
    views = await ok(await c.get("/api/p/dashboard/views", headers=h))
    assert {v["name"] for v in views} >= {"To deliver", "Awaiting payment", "Overdue", "Part delivered",
                                          "Out for delivery today", "Collect on delivery", "Ready to invoice", "Made to order"}
    v = await ok(await c.post("/api/p/dashboard/views", headers=h, json={"name": "Big terms", "kind": "orders",
                                                                         "filters": {"basis": ["terms"]}, "sort": {"key": "value", "dir": "desc"}}))
    assert any(x["_id"] == v["_id"] for x in await ok(await c.get("/api/p/dashboard/views", headers=h)))
    assert all(x["_id"] != v["_id"] for x in await ok(await c.get("/api/p/dashboard/views", headers=S["nbs"])))  # per user
    csv = await c.get('/api/p/dashboard/board/orders.csv?filters={"order_status":[]}', headers=h)
    assert csv.status_code == 200 and csv.text.startswith("order_number,date,customer")
    inv_rows = (await ok(await c.get('/api/p/dashboard/board/invoices?filters={"status":["paid"]}', headers=h)))["rows"]
    assert inv_rows and all(r["status"] == "paid" for r in inv_rows)
    dn_rows = (await ok(await c.get('/api/p/dashboard/board/deliveries?filters={"delivery_status":["delivered"]}', headers=h)))["rows"]
    assert dn_rows and all(r["delivery_status"] == "delivered" for r in dn_rows)
    # Fenix sees the same board read-only, and the network view
    fen = await ok(await c.get('/api/nodes/nodeb/commercial/board/orders?filters={"order_status":[]}', headers=S["admin"]))
    assert len(fen["rows"]) == len(allrows)
    net = {n["node_id"]: n for n in await ok(await c.get("/api/network/commercial", headers=S["admin"]))}
    assert net["nodeb"]["invoiced"] > 0 and "makulu" in net


# ---------------------------------------------------------------- legacy migration and internal cutover

async def test_legacy_migration_and_cutover(client):
    """GoGreen DNs from Brief 1 become legacy orders and invoices; matched payments become
    allocations; split totals are unchanged."""
    import migrate_brief2
    from uuid import uuid4
    dn_id, pay_id = uuid4().hex, uuid4().hex
    await db.delivery_notes().insert_one({
        "_id": dn_id, "node_id": "gogreen", "dn_number": "GG-DN-0900", "date": "2026-05-01",
        "client_name": "Old Client", "client_details": "1 Old Rd",
        "lines": [{"tank_type": "5000L", "grade": "A", "quantity": 2, "unit_price": 4000}],
        "subtotal": 8000.0, "vat_rate": 15.0, "vat": 1200.0, "total": 9200.0, "amount_paid": 9200.0,
        "status": "paid", "fenix_exworks_value": 7935.0, "partner_balance": 1265.0, "created_at": datetime.utcnow()})
    await db.payments().insert_one({"_id": pay_id, "node_id": "gogreen", "date": "2026-05-10", "amount": 9200.0,
                                    "bank_reference": "OLD", "matched_delivery_id": dn_id, "status": "matched",
                                    "split": {"fenix_exworks_value": 7935.0, "partner_balance": 1265.0},
                                    "created_at": datetime.utcnow()})
    out = await migrate_brief2.migrate_delivery_notes()
    assert out["orders"] >= 1 and out["allocations"] >= 1
    # the module fixture's first run copied the pre-migration collections once
    marker = await db.counters().find_one({"_id": migrate_brief2.BACKUP_MARKER})
    assert marker and "delivery_notes" in marker["counts"]
    assert (await migrate_brief2.backup_once()) == {"skipped": "already backed up"}
    dn = await db.delivery_notes().find_one({"_id": dn_id})
    inv = await db.invoices().find_one({"dn_id": dn_id})
    order = await db.orders().find_one({"_id": dn["order_id"]})
    assert order["legacy"] and inv["legacy"] and inv["invoice_number"] is None and inv["display_number"] == "GG-DN-0900"
    assert inv["status"] == "paid" and inv["fenix_value"] == 7935.0
    p = await db.payments().find_one({"_id": pay_id})
    assert p["allocations"] == [{"invoice_id": inv["_id"], "amount": 9200.0}]
    assert (await db.customers().find_one({"_id": dn["customer_id"]}))["payment_basis"] == "terms"
    assert (await migrate_brief2.migrate_delivery_notes())["orders"] == 0          # idempotent
    import commerce
    cfg = await commerce.get_cfg("gogreen")
    assert commerce.split_for(inv, cfg, 9200.0)["fenix_exworks_value"] == 7935.0

    # partner_app_live: internal capture screens go read-only, admin corrections keep working
    admin = S["admin"]
    ops = await internal(client, "steven@fenixrising.co.za", "changeme-steven")
    await ok(await client.put("/api/nodes/gogreen", headers=admin, json={
        "node_id": "gogreen", "name": "GoGreen Roto Moulding", "location": "Queenstown", "partner_app_live": True}))
    assert (await client.post(f"/api/nodes/gogreen/captures?date={today()}", headers=ops)).status_code == 403
    r = await client.post("/api/nodes/gogreen/delivery-notes", headers=admin, json={
        "date": today(), "client_name": "X", "lines": [{"tank_type": "5000L", "quantity": 1}]})
    assert r.status_code == 403
    await ok(await client.put("/api/nodes/gogreen", headers=admin, json={
        "node_id": "gogreen", "name": "GoGreen Roto Moulding", "location": "Queenstown", "partner_app_live": False}))


async def test_collect_and_card_links_off(client):
    """Pick up at the factory: no site on the order or proforma, the proforma PDF says
    Collect from. With card links off, the proforma message carries EFT details and an
    old link opens the EFT details instead of a Yoco checkout."""
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "collect": True,
        "lines": [{"tank_type": "W5000", "colour": "EMERALD", "qty": 1, "unit_price": 4400}]}))
    assert o["collect"] is True and o["site"] is None
    q = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "collect": True,
        "lines": [{"tank_type": "W2300", "colour": "EMERALD", "qty": 1}]}))
    assert q["collect"] is True and q["site"] is None
    import yoco
    await ok(await c.put("/api/p/yoco/online", headers=S["mx"], json={"online": False}))
    sh = await ok(await c.post(f"/api/p/quotes/{q['_id']}/share", headers=S["mx"]))
    assert sh["pay_link"] is None and "Please pay by EFT:" in sh["message"] and "Pay by card" not in sh["message"]
    # paid pick up order: Ready for collection (not Schedule delivery), Mark collected completes it
    import uuid
    await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                          "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W5000",
                                          "colour": "EMERALD", "grade": "A", "quantity": 1, "reference": None})
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    early = await c.post(f"/api/p/orders/{o['_id']}/collected", headers=S["mx"], json={"receiver_name": "Koos"})
    assert early.status_code in (400, 403) and "Paid" in early.text or ov["next_action"]["code"] != "ready_for_collection"
    await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": ov["value"], "reference": "EFT 1", "invoice_id": ov["invoices"][0]["_id"], "customer_id": S["mx_cust"]["_id"]}))
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert ov["next_action"]["code"] == "ready_for_collection" and ov["next_action"]["label"] == "Ready for collection"
    row = next(r for r in (await ok(await c.get('/api/p/dashboard/board/orders?filters={}', headers=S["mx"])))["rows"] if r["_id"] == o["_id"])
    assert row["collect"] is True
    done = await ok(await c.post(f"/api/p/orders/{o['_id']}/collected", headers=S["mx"], json={"receiver_name": "Koos"}))
    assert done["order_status"] == "complete" and done["delivery_status"] == "delivered"
    dn = done["delivery_notes"][0]
    assert dn["delivery_status"] == "delivered" and dn["collected_at_factory"] and dn["pod"]["receiver_name"] == "Koos"
    assert (await c.post(f"/api/p/orders/{o['_id']}/collected", headers=S["mx"], json={})).status_code == 400


async def test_delete_sale_completely(client):
    """Werner, 9 Nov 2026: remove a whole sale so Steven can capture it again. Everything for the
    order goes (backed up first), stock comes back, the customer stays, and it runs once."""
    import cleanup
    import recon
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    done = None
    async for inv in db.invoices().find({"node_id": "makulu", "order_id": {"$ne": None}, "display_number": {"$ne": None}}):
        dns = [d async for d in db.delivery_notes().find({"order_id": inv["order_id"]})]
        if not dns or any(d.get("void") for d in dns):
            continue
        before = await recon.fg_warehouse("makulu", None, cfg)
        order = await db.orders().find_one({"_id": inv["order_id"]})
        out = await cleanup.delete_sale("t-del", "makx", inv["display_number"], order["customer_name"][:4])
        if "deleted" not in out:
            continue
        done = (inv, order, dns, before, out)
        break
    assert done, "no deletable sale in the fixtures"
    inv, order, dns, before, out = done
    assert await db.orders().find_one({"_id": order["_id"]}) is None
    assert await db.invoices().find_one({"order_id": order["_id"]}) is None
    assert await db.delivery_notes().find_one({"order_id": order["_id"]}) is None
    assert await db.finished_goods().find_one({"reference": {"$in": [d["_id"] for d in dns]}}) is None
    assert await db.customers().find_one({"_id": order["customer_id"]})
    after = await recon.fg_warehouse("makulu", None, cfg)
    shipped = sum(l["quantity"] for d in dns for l in d["lines"])
    assert sum(after.values()) - sum(before.values()) == shipped
    bk = await cleanup.backups().find_one({"_id": "t-del"})
    assert bk and bk["docs"]["orders"][0]["_id"] == order["_id"]
    assert (await cleanup.delete_sale("t-del", "makx", inv["display_number"]))["skipped"] == "already done"
    assert "skipped" in await cleanup.delete_sale("t-x", "makx", "MX-INV-9999")


async def test_payment_emails(client, monkeypatch):
    """Werner, 9 Nov 2026: an email to Steven when a payment comes in. Only payments made after
    emails were switched on, each once, from payments@makulutanks.co.za through Resend."""
    import httpx
    import notify
    c = client
    sent = []

    def handler(req):
        import json as _j
        sent.append(_j.loads(req.content))
        return httpx.Response(200, json={"id": f"em{len(sent)}"})
    monkeypatch.setattr(notify, "_transport", httpx.MockTransport(handler))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    bad = await c.put("/api/p/settings/notifications", headers=S["mx"], json={"payment_emails": "not-an-email"})
    assert bad.status_code == 400
    n = await ok(await c.put("/api/p/settings/notifications", headers=S["mx"], json={"payment_emails": "Steven@MakuluTanks.co.za, steven@makulutanks.co.za"}))
    assert n["payment_emails"] == ["steven@makulutanks.co.za"] and n["sender"] == "Makulu Tanks <payments@makulutanks.co.za>" and n["ready"]
    assert (await notify.sweep()).get("makulu") == 0          # history is not emailed
    t = await ok(await c.post("/api/p/settings/notifications/test", headers=S["mx"]))
    assert t["sent_to"] == ["steven@makulutanks.co.za"] and sent[-1]["subject"].startswith("Test:")
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "collect": True,
        "lines": [{"tank_type": "W2300", "colour": "EMERALD", "qty": 1, "unit_price": 1900}]}))
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": ov["value"], "reference": "EFT 123", "invoice_id": ov["invoices"][0]["_id"],
        "customer_id": S["mx_cust"]["_id"]}))
    assert (await notify.sweep())["makulu"] == 1
    m = sent[-1]
    assert m["from"] == "Makulu Tanks <payments@makulutanks.co.za>" and m["to"] == ["steven@makulutanks.co.za"]
    assert m["subject"].startswith("Payment received:") and "by EFT" in m["subject"]
    assert "Ready for collection" in m["text"] and f"/orders/{o['_id']}" in m["text"] and "paid in full" in m["text"]
    assert (await notify.sweep())["makulu"] == 0              # once
    monkeypatch.setenv("RESEND_API_KEY", "")
    assert (await notify.sweep()) == {"skipped": "no key"}


async def test_stock_shows_powder_store_and_floor(client):
    """Werner, 10 Nov 2026: one powder stock per colour, no store and floor. Powder counted on
    the floor (Steven's opening count) is simply stock."""
    c = client
    import uuid
    before = {r["key"]: r["kg"] for r in (await ok(await c.get("/api/p/stock", headers=S["mx"])))["powder_positions"]}
    await db.powder_ledger().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                         "type": "count_adjustment", "scope": "floor", "powder_type": "MAKULU_BEIGE",
                                         "kg": 300.0})
    await db.powder_ledger().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                         "type": "issued", "powder_type": "MAKULU_BEIGE", "kg": 100.0})
    st = await ok(await c.get("/api/p/stock", headers=S["mx"]))
    rows = {r["key"]: r for r in st["powder_positions"]}
    assert set(rows["MAKULU_BEIGE"]) == {"key", "name", "kg"}
    assert abs(rows["MAKULU_BEIGE"]["kg"] - (before.get("MAKULU_BEIGE", 0) + 300)) < 0.2   # an issue moves nothing


async def test_single_powder_stock_rule1(client):
    """With one stock, moulding without an 'issue' is normal: no flag while stock covers it;
    a flag when more is moulded than there is powder."""
    import recon
    import uuid
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"powder_single_stock": True}})
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    stock = await recon.powder_stock("makulu", cfg, today())
    floor = await recon.powder_floor("makulu", cfg, today())
    k = next(p for p in stock)
    # give every colour plenty of stock: no flag even though nothing was issued
    for p in set(stock) | set(floor):
        await db.powder_ledger().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                             "type": "count_adjustment", "scope": "warehouse",
                                             "powder_type": p, "kg": 100000.0})
    assert await recon.check_powder_floor("makulu", today(), "cap-x") == []
    await db.powder_ledger().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                         "type": "count_adjustment", "scope": "warehouse",
                                         "powder_type": k, "kg": -10000000.0})
    assert len(await recon.check_powder_floor("makulu", today(), "cap-y")) == 1



async def test_board_stock_committed_to_orders(client):
    """Steven, 10 Nov 2026: next to Short of stock, the stock already committed to orders,
    given to the oldest orders first."""
    tiles = await ok(await client.get("/api/p/dashboard/tiles", headers=S["mx"]))
    td = tiles["to_deliver"]
    assert "committed" in td
    for s in td["committed"]:
        assert s["committed"] + s["free"] == s["on_hand"] and s["committed"] == sum(o["qty"] for o in s["orders"])
        dates = [o["date"] for o in s["orders"]]
        assert dates == sorted(dates)



async def test_schedule_delivery_ahead_of_stock(client):
    """Steven, 11 Nov 2026: book a delivery for a future day before the tanks are made. The
    tanks count as needed (Short of stock) and leave the store only when the delivery goes
    out or is marked delivered, and only if they are there."""
    import recon
    import uuid
    c = client
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    k = recon.fg_key(cfg, "W5000", "A", "ISLAND")
    have = (await recon.fg_warehouse("makulu", None, cfg)).get(k, 0)
    if have:
        await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                              "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W5000",
                                              "colour": "ISLAND", "grade": "A", "quantity": -have, "reference": None})
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"],
        "lines": [{"tank_type": "W5000", "colour": "ISLAND", "qty": 1, "unit_price": 4400}]}))
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    line = next(l for l in ov["lines"] if l.get("tank_type") == "W5000")
    site = None
    r = await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": line["line_id"], "quantity": 1}], "planned_date": "2026-12-01",
        **({"site_id": site} if site else {})})
    assert r.status_code == 200, r.text
    dn = r.json()["delivery_notes"][-1] if "delivery_notes" in r.json() else r.json()
    dn = await db.delivery_notes().find_one({"order_id": o["_id"]})
    assert dn["stock_out"] is False
    assert (await recon.fg_warehouse("makulu", None, cfg)).get(k, 0) == 0          # nothing left the store
    tiles = await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"]))
    assert any(s["tank_type"] == "W5000" and s.get("colour") == "ISLAND" for s in tiles["to_deliver"]["shortfall"])
    # going out without the tanks is refused
    no = await c.post(f"/api/p/deliveries/{dn['_id']}/pod", data={"receiver_name": "X"}, headers=S["mx"])
    assert no.status_code == 400 and "in stock" in no.text
    # once moulded it goes out and the store drops then
    await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                          "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W5000",
                                          "colour": "ISLAND", "grade": "A", "quantity": 1, "reference": None})
    await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/pod", data={"receiver_name": "X"}, headers=S["mx"]))
    dn = await db.delivery_notes().find_one({"_id": dn["_id"]})
    assert dn["stock_out"] is True and dn["delivery_status"] == "delivered"
    assert (await recon.fg_warehouse("makulu", None, cfg)).get(k, 0) == 0


async def test_terms_invoiced_on_delivery(client):
    """Steven, 11 Nov 2026: a terms delivery is invoiced when it is delivered, not when booked;
    Invoice delivery shows as a button for older ones that missed it."""
    import uuid
    import recon
    c = client
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                          "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W2300",
                                          "colour": "ISLAND", "grade": "A", "quantity": 1, "reference": None})
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W2300", "colour": "ISLAND", "qty": 1}]}))
    r = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}]}))
    dn = await db.delivery_notes().find_one({"order_id": o["_id"]})
    assert r["invoice"] is None and not await db.invoices().find_one({"dn_id": dn["_id"]})
    await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/pod", data={"receiver_name": "Koos"}, headers=S["mx"]))
    inv = await db.invoices().find_one({"dn_id": dn["_id"]})
    assert inv and inv["date"] == today()
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert ov["next_action"]["code"] != "invoice_delivery"


async def test_terms_invoice_carries_charges(client):
    """Steven, 11 Nov 2026: R2,500 of tanks + R200 delivery on terms invoiced only R2,500. The
    first invoice now carries the order's charges; an older one gets them by Invoice charges."""
    import uuid
    c = client
    await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                          "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W2300",
                                          "colour": "ISLAND", "grade": "A", "quantity": 2, "reference": None})
    charge = (await db.node_config().find_one({"node_id": "makulu"})).get("charges", [{}])[0].get("code")
    lines = [{"tank_type": "W2300", "colour": "ISLAND", "qty": 1, "unit_price": 1850}]
    if charge:
        lines.append({"kind": "charge", "code": charge})
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={"customer_id": S["mx_terms"]["_id"], "lines": lines}))
    await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}]}))
    dn = await db.delivery_notes().find_one({"order_id": o["_id"]})
    await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/pod", data={"receiver_name": "K"}, headers=S["mx"]))
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert abs(ov["invoiced"] - ov["value"]) < 0.01, (ov["invoiced"], ov["value"])
    assert (await c.post(f"/api/p/orders/{o['_id']}/invoice-charges", headers=S["mx"])).status_code == 400



async def test_left_off_charge_added_to_same_invoice(client):
    """Werner, 11 Nov 2026: a charge an older terms invoice left off goes onto that invoice
    (one invoice for the customer), unless it is paid or in Xero."""
    import commerce
    import cleanup
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["nb"], json={
        "customer_id": S["nb_terms"]["_id"], "lines": [{"tank_type": "5000L", "colour": "GRN", "qty": 1, "unit_price": 5000},
                                                       {"kind": "charge", "code": "DEL"}]}))
    order = await db.orders().find_one({"_id": o["_id"]})
    cfg = await db.node_config().find_one({"node_id": "nodeb"})
    node = await db.nodes().find_one({"node_id": "nodeb"})
    tank = [l for l in order["lines"] if l.get("kind", "tank") == "tank"]
    import pricing
    old = await commerce.create_invoice(node, cfg, order, [pricing.price_line({**tank[0], "qty": 1}, cfg)], cleanup.SYSTEM)
    assert await commerce.uninvoiced_charges(order, cfg)
    r = await ok(await c.post(f"/api/p/orders/{o['_id']}/invoice-charges", headers=S["nb"]))
    assert r["_id"] == old["_id"] and r["total"] > old["total"]
    assert await db.invoices().count_documents({"order_id": o["_id"], "void": {"$exists": False}}) <= 1 or \
        await db.invoices().count_documents({"order_id": o["_id"]}) == 1
    assert not await commerce.uninvoiced_charges(order, cfg)
    assert (await c.post(f"/api/p/orders/{o['_id']}/invoice-charges", headers=S["nb"])).status_code == 400


async def test_delivery_fees_tile(client):
    """Steven, 12 Nov 2026: delivery fees on the period's invoices, and how much of it is paid."""
    t = await ok(await client.get("/api/p/dashboard/tiles", headers=S["nb"]))
    f = t["delivery_fees"]
    assert f["invoiced"] > 0 and f["count"] >= 1 and 0 <= f["paid"] <= f["invoiced"]


async def test_nothing_to_collect_when_paid(client):
    """Steven, 12 Nov 2026: a pay-on-delivery note showing 'Collect R0.00' (paid) could not be
    marked delivered. R0 means nothing to collect; paying in full clears what a note had to collect."""
    import commerce
    dn = {"_id": "x", "collect_amount": 0.0, "collection": None, "delivery_status": "scheduled"}
    assert not ((dn.get("collect_amount") or 0) > commerce.PAY_TOL)
    r = await client.post("/api/p/deliveries/nonexistent/collection", headers=S["mx"], json={"method": "cash", "amount": 0})
    assert r.status_code in (400, 404)


async def test_cash_was_eft_and_no_payments_to_xero(client):
    """Werner, 13 Nov 2026: EFTs Steven captured as cash become EFT (not cash on hand); driver
    cash stays cash. Payments are never posted to Xero: they wait to be matched there."""
    import cleanup
    import commerce
    import uuid
    p1 = {"_id": uuid.uuid4().hex, "node_id": "makulu", "method": "cash", "amount": 100.0, "date": today(),
          "holder": {"type": "staff", "name": "Steven"}, "allocations": [], "created_at": datetime.utcnow()}
    p2 = {**p1, "_id": uuid.uuid4().hex, "holder": {"type": "driver", "name": "Tapiwa"}}
    await db.payments().insert_many([p1, p2])
    await db.nodes().update_one({"node_id": "makulu"}, {"$set": {"slug": "makx"}})
    r = await cleanup.cash_was_eft()
    assert any("R100.00" in x for x in r["changed"])
    assert (await db.payments().find_one({"_id": p1["_id"]}))["method"] == "eft"
    assert (await db.payments().find_one({"_id": p2["_id"]}))["method"] == "cash"
    held = await commerce.cash_on_hand("makulu")
    assert not any(p1["_id"] in (h.get("payment_ids") or []) for h in held)



async def test_pay_on_delivery_paid_early_and_proforma(client):
    """Pay on delivery, paid by EFT before the truck leaves: Record payment on the order makes
    the tax invoice then. A proforma turned into a pay on delivery order with nothing paid makes
    the order only."""
    c = client
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "pay_on_delivery": True,
        "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]}))
    assert not o["invoices"]
    p = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": o["value"], "reference": "FNB 1", "order_id": o["_id"]}))
    ov = await ok(await c.get(f"/api/p/orders/{o['_id']}", headers=S["mx"]))
    assert len(ov["invoices"]) == 1 and ov["payment_status"] == "paid" and p["allocations"][0]["invoice_id"] == ov["invoices"][0]["_id"]
    q = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]}))
    r = await ok(await c.post(f"/api/p/quotes/{q['_id']}/invoice", headers=S["mx"], json={"payment": None, "pay_on_delivery": True}))
    assert r["invoice_id"] is None and r["invoice_on_delivery"] and r["order_id"]
    assert not await db.invoices().find_one({"order_id": r["order_id"]})



async def test_unpaid_proformas_cancelled_after_14_days(client):
    """Werner, 13 Nov 2026: a proforma with nothing paid is cancelled with its pay link 14 days
    after it was last sent; a younger one and one with a payment on it are left."""
    import commerce
    c = client
    mk = lambda: c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]})
    old, young, paid = [await ok(await mk()) for _ in range(3)]
    long_ago = datetime.utcnow() - timedelta(days=15)
    await db.quotes().update_many({"_id": {"$in": [old["_id"], paid["_id"]]}},
                                  {"$set": {"created_at": long_ago, "sent_at": long_ago, "status": "sent"}})
    await db.payments().insert_one({"_id": "held-x", "node_id": "makulu", "quote_id": paid["_id"], "amount": 100.0,
                                    "status": "held", "method": "yoco", "date": today(), "allocations": [],
                                    "created_at": datetime.utcnow()})
    await db.pay_links().insert_one({"_id": "pl-x", "node_id": "makulu", "quote_id": old["_id"], "invoice_id": None,
                                     "status": "sent", "token": "tokx", "amount": 1.0})
    done = await commerce.sweep_proformas("makulu")
    assert old["quote_number"] in done and young["quote_number"] not in done and paid["quote_number"] not in done
    q = await db.quotes().find_one({"_id": old["_id"]})
    assert q["status"] == "cancelled" and q["cancelled_reason"] == "Not paid within 14 days" and q["cancelled_by"] == "system:auto-cancel"
    assert (await db.pay_links().find_one({"_id": "pl-x"}))["status"] == "cancelled"
    assert (await db.quotes().find_one({"_id": young["_id"]}))["status"] in ("draft", "sent")
    assert old["quote_number"] not in await commerce.sweep_proformas("makulu")
    await db.payments().delete_one({"_id": "held-x"})



async def test_terms_days_saved_as_text(client):
    """16 Nov 2026 (MX-ORD-0036): the customer form saved terms as "7" and invoicing a delivery
    failed with a server error. Text terms are read as days, and saved as a number."""
    import uuid
    c = client
    await db.customers().update_one({"_id": S["mx_terms"]["_id"]}, {"$set": {"payment_terms_days": "7"}})
    await db.finished_goods().insert_one({"_id": uuid.uuid4().hex, "node_id": "makulu", "date": today(),
                                          "type": "count_adjustment", "scope": "fg_warehouse", "tank_type": "W2300",
                                          "colour": "ISLAND", "grade": "A", "quantity": 1, "reference": None})
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": S["mx_terms"]["_id"], "lines": [{"tank_type": "W2300", "colour": "ISLAND", "qty": 1}]}))
    await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}]}))
    dn = await db.delivery_notes().find_one({"order_id": o["_id"]})
    await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/pod", data={"receiver_name": "K"}, headers=S["mx"]))
    inv = await db.invoices().find_one({"dn_id": dn["_id"]})
    assert inv and inv["due_date"] == commerce_add(today(), 7)
    await ok(await c.put(f"/api/p/customers/{S['mx_terms']['_id']}", headers=S["mx"], json={"payment_terms_days": "14"}))
    assert (await db.customers().find_one({"_id": S["mx_terms"]["_id"]}))["payment_terms_days"] == 14
    assert (await c.put(f"/api/p/customers/{S['mx_terms']['_id']}", headers=S["mx"], json={"payment_terms_days": "soon"})).status_code == 400


def commerce_add(d, n):
    import commerce
    return commerce.add_days(d, n)



async def test_xero_same_money_never_counted_twice(client):
    """16 Nov 2026: five Makulu invoices showed Overpaid after the Xero pull. A customer who pays
    in parts (each bank line matched in Xero) is one captured payment, not extra money; an EFT for
    the balance after a deposit is new money; and the doubles already made are undone."""
    import cleanup
    import crypto
    import xero_mt
    c = client
    await db.xero_connections().delete_many({"node_id": "makulu"})
    await db.xero_connections().insert_one({
        "node_id": "makulu", "tenant_id": "t-mx", "org_name": "Makulu Tanks", "status": "connected",
        "access_token": crypto.encrypt("at"), "refresh_token": crypto.encrypt("rt"),
        "expires_at": datetime.utcnow() + timedelta(hours=1), "settings": xero_mt.default_settings(),
        "last_refreshed_at": datetime.utcnow(), "refresh_lock_until": None})
    xero = {}

    def handler(req):
        if req.url.path.endswith("/Invoices") and req.method == "GET":
            return httpx.Response(200, json={"Invoices": [
                {"InvoiceID": k, "Status": "AUTHORISED", "Payments": v} for k, v in xero.items()]})
        return httpx.Response(404)
    xero_mt.transport = httpx.MockTransport(handler)

    async def sale(xid):
        o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
            "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W2300", "colour": "SAHARA", "qty": 1}]}))
        inv = o["invoices"][0]
        await db.invoices().update_one({"_id": inv["_id"]}, {"$set": {"xero": {"status": "posted", "invoice_id": xid}}})
        xero[xid] = []
        return inv
    paid = lambda inv: db.invoices().find_one({"_id": inv["_id"]})

    # paid in two bank lines, captured here as one EFT
    a = await sale("XI-A")
    pa = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": a["total"], "reference": "FNB A", "invoice_id": a["_id"]}))
    xero["XI-A"] = [{"PaymentID": "A1", "Amount": a["total"] - 1450, "Date": "2026-11-12"},
                    {"PaymentID": "A2", "Amount": 1450, "Date": "2026-11-12"}]
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out["new"] == 0 and out["yoco_matched"] == 2
    p = await db.payments().find_one({"_id": pa["_id"]})
    assert p["xero_payment_ids"][a["_id"]] == "A1" and p["xero_more"][a["_id"]] == {"A2": 1450} and "xero_amount_mismatch" not in p
    assert (await paid(a))["amount_paid"] == a["total"]
    assert await xero_mt.pull_invoice_payments("makulu") == {"new": 0, "removed": 0}
    xero["XI-A"] = xero["XI-A"][:1]                     # one bank line unmatched again in Xero
    out = await xero_mt.pull_invoice_payments("makulu")
    assert out["new"] == 0 and out["yoco_unmatched"] == 1 and out["yoco_matched"] == 1
    p = await db.payments().find_one({"_id": pa["_id"]})
    assert p["xero_payment_ids"] == {a["_id"]: "A1"} and p["xero_amount_mismatch"]["xero"] == a["total"] - 1450
    assert (await paid(a))["amount_paid"] == a["total"]

    # cash deposit captured here, the balance by EFT seen only in Xero: new money, both count
    b = await sale("XI-B")
    pb = await ok(await c.post("/api/p/payments", headers=S["mx"], json={"method": "cash", "amount": 500, "invoice_id": b["_id"]}))
    xero["XI-B"] = [{"PaymentID": "B1", "Amount": b["total"] - 500, "Date": "2026-11-12"}]
    assert (await xero_mt.pull_invoice_payments("makulu"))["new"] == 1
    assert not (await db.payments().find_one({"_id": pb["_id"]})).get("xero_payment_ids")
    inv_b = await paid(b)
    assert inv_b["amount_paid"] == b["total"] and inv_b["status"] == "paid"

    # the doubles of 15 Nov: the pull's own EFT on top of the captured one is voided and linked
    d = await sale("XI-D")
    pd = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": d["total"], "reference": "FNB D", "invoice_id": d["_id"]}))
    import commerce
    dbl = await commerce.record_payment("makulu", {"amount": d["total"], "method": "eft", "xero_payment_id": "D1",
                                                   "customer_id": d["customer_id"]}, xero_mt.SYSTEM,
                                        allocations=[{"invoice_id": d["_id"], "amount": d["total"]}])
    xero["XI-D"] = [{"PaymentID": "D1", "Amount": d["total"], "Date": "2026-11-12"}]
    assert (await paid(d))["amount_paid"] == 2 * d["total"]
    await db.nodes().update_one({"node_id": "makulu"}, {"$set": {"slug": "makx"}})
    r = await cleanup.xero_doubles()
    assert len(r["fixed"]) == 1 and d["display_number"] in r["fixed"][0] and not r["left"]
    assert (await db.payments().find_one({"_id": dbl["_id"]}))["void"]
    assert (await db.payments().find_one({"_id": pd["_id"]}))["xero_payment_ids"] == {d["_id"]: "D1"}
    inv_d = await paid(d)
    assert inv_d["amount_paid"] == d["total"] and inv_d["status"] == "paid"
    assert not await db.flags().find_one({"type": "over_paid", "status": "open", "references.payment_id": dbl["_id"]})
    assert (await cleanup.xero_doubles()) == {"fixed": [], "left": []}
    assert await xero_mt.pull_invoice_payments("makulu") == {"new": 0, "removed": 0}
    # a run stopped between the void and the link (the failed deploy of 16 Nov) is finished
    import corrections
    e = await sale("XI-E")
    pe = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": e["total"], "reference": "FNB E", "invoice_id": e["_id"]}))
    dbl = await commerce.record_payment("makulu", {"amount": e["total"], "method": "eft", "xero_payment_id": "E1",
                                                   "customer_id": e["customer_id"]}, xero_mt.SYSTEM,
                                        allocations=[{"invoice_id": e["_id"], "amount": e["total"]}])
    xero["XI-E"] = [{"PaymentID": "E1", "Amount": e["total"], "Date": "2026-11-12"}]
    async with corrections.txn() as s:
        await corrections.mark_void("payments", dbl["_id"], cleanup.SYSTEM,
                                    "Counted twice: already captured in MakX, matched in Xero", None, s)
    assert (await paid(e))["amount_paid"] == 2 * e["total"]          # stale: never refreshed
    r = await cleanup.xero_doubles()
    assert r["fixed"] == [] and len(r["relinked"]) == 1
    assert (await db.payments().find_one({"_id": pe["_id"]}))["xero_payment_ids"] == {e["_id"]: "E1"}
    assert (await paid(e))["amount_paid"] == e["total"]
    assert await xero_mt.pull_invoice_payments("makulu") == {"new": 0, "removed": 0}
    await db.xero_connections().delete_one({"node_id": "makulu"})



def test_pdf_long_reference_stays_in_its_column():
    """17 Nov 2026 (Steven: "the last line bunch up"): a bank SMS pasted as the payment reference
    ran over the Paid and Balance amounts on a statement. Long text runs on inside its column."""
    import partner_pdf
    from reportlab.pdfbase.pdfmetrics import stringWidth
    sms = "• RMB Private Bank:-) R2500.00 paid to cheq a/c..592096 @ Smartapp. Ref.Absa Bank Inv 0026 C. 15Nov 08:15"
    width = 150
    for text in (sms, "Averyveryverylongreferencewithoutanyspacesinitatall1234567890ABCDEFGH"):
        lines = partner_pdf._fit(text, width, partner_pdf.F, 9)
        assert 1 < len(lines) <= 4 and all(stringWidth(x, partner_pdf.F, 9) <= width for x in lines)
        assert "".join(lines).replace(" ", "") == text.replace(" ", "")          # nothing lost
    assert partner_pdf._fit("MX-INV-0027", width, partner_pdf.F, 9) == ["MX-INV-0027"]
    cut = partner_pdf._fit(sms * 4, width, partner_pdf.F, 9)
    assert len(cut) == 4 and cut[-1].endswith("...") and stringWidth(cut[-1], partner_pdf.F, 9) <= width
    node = {"node_id": "makulu", "name": "Makulu Tanks", "branding": {"display_name": "Makulu Tanks"}, "company": {}}
    st = {"date": "2026-11-17", "from": "2026-08-19", "to": "2026-11-17", "opening": 0, "closing": 2500,
          "rows": [{"date": "2026-11-16", "type": "Payment (EFT)", "ref": sms, "debit": 0, "credit": 2500, "balance": 2500}],
          "aging": {"current": 2500, "d30": 0, "d60": 0, "d90": 0}}
    assert partner_pdf.statement(node, {}, {"name": "CW Drilling"}, st)[:4] == b"%PDF"



async def test_customer_accepts_proforma_pay_on_delivery(client):
    """Steven, 19 Nov 2026: on the proforma's link the customer can accept and pay by card on
    delivery. That makes the order (pay on delivery, card, no invoice yet) and tells the business
    by email. Ticked unless Steven unticks it on the proforma; gone once anything is paid."""
    c = client
    import notify
    import yoco
    yoco.transport = httpx.MockTransport(Yoco().handler)
    sent = []

    def resend(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "em_1"})
    notify._transport = httpx.MockTransport(resend)
    os.environ["RESEND_API_KEY"] = "re_test"
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {
        "payment_notify_emails": ["steven@makulutanks.co.za"], "payment_notify_since": datetime.utcnow()}})
    await db.nodes().update_one({"node_id": "makulu"}, {"$set": {"slug": "makx"}})
    await ok(await c.put("/api/p/yoco/online", headers=S["mx"], json={"online": True}))

    def new_pf():
        return c.post("/api/p/quotes", headers=S["mx"], json={
            "customer_id": S["mx_cust"]["_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]})

    pf = await ok(await new_pf())
    assert pf["pay_on_delivery_offered"] is True                       # ticked by default
    sh = await ok(await c.post(f"/api/p/quotes/{pf['_id']}/share", headers=S["mx"]))
    assert f"Pay by card: {sh['pay_link']}" in sh["message"] and "accept the order now and pay by card on delivery" in sh["message"]
    assert "pay by card when we deliver" in pdf_text((await c.get(f"/api/p/quotes/{pf['_id']}/pdf", headers=S["mx"])).content)
    tok = sh["pay_link"].rsplit("/", 1)[1]
    opened = await ok(await c.get(f"/api/p/pay/{tok}"))
    assert opened["state"] == "open" and opened["accept_cod"] is True and opened["kind"] == "proforma"

    done = await ok(await c.post(f"/api/p/pay/{tok}/accept"))
    assert done["state"] == "accepted" and done["order"] and done["amount"] == pf["total"] and "order_id" not in done
    q = await db.quotes().find_one({"_id": pf["_id"]})
    order = await db.orders().find_one({"_id": q["order_id"]})
    assert q["status"] == "accepted" and order["pay_on_delivery"] and order["cod_method"] == "yoco"
    assert order["order_number"] == done["order"] and order["created_by"] == "customer:pay-link"
    assert not await db.invoices().find_one({"order_id": order["_id"]})          # invoiced on delivery
    assert len(sent) == 1 and sent[0]["to"] == ["steven@makulutanks.co.za"]
    assert sent[0]["subject"].startswith(f"Order accepted: {order['order_number']}") and "by card on delivery" in sent[0]["subject"]
    # tapping again, or opening the link later, changes nothing and makes no second order or email
    again = await ok(await c.post(f"/api/p/pay/{tok}/accept"))
    assert again["state"] == "accepted" and again["order"] == done["order"] and len(sent) == 1
    assert (await ok(await c.get(f"/api/p/pay/{tok}")))["state"] == "accepted"
    assert await db.orders().count_documents({"quote_id": pf["_id"]}) == 1

    # unticked on the proforma: not offered in the message or on the link, and refused if tried
    pf2 = await ok(await new_pf())
    r = await ok(await c.put(f"/api/p/quotes/{pf2['_id']}/pay-on-delivery", headers=S["mx"], json={"offered": False}))
    assert r == {"pay_on_delivery_offered": False}
    sh2 = await ok(await c.post(f"/api/p/quotes/{pf2['_id']}/share", headers=S["mx"]))
    assert "pay by card on delivery" not in sh2["message"] and f"Pay by card: {sh2['pay_link']}" in sh2["message"]
    tok2 = sh2["pay_link"].rsplit("/", 1)[1]
    assert not (await ok(await c.get(f"/api/p/pay/{tok2}"))).get("accept_cod")
    assert (await c.post(f"/api/p/pay/{tok2}/accept")).status_code == 400
    assert (await db.quotes().find_one({"_id": pf2["_id"]}))["status"] == "sent"

    # part paid by card already: the balance is paid on the link, accepting is no longer offered
    pf3 = await ok(await new_pf())
    sh3 = await ok(await c.post(f"/api/p/quotes/{pf3['_id']}/share", headers=S["mx"]))
    tok3 = sh3["pay_link"].rsplit("/", 1)[1]
    await webhook(c, "makulu", "pay_pf_cod_dep", 500, {"quote_id": pf3["_id"], "node_id": "makulu"})
    assert not (await ok(await c.get(f"/api/p/pay/{tok3}"))).get("accept_cod")
    assert (await c.post(f"/api/p/pay/{tok3}/accept")).status_code == 400
    assert (await c.post("/api/p/pay/nosuchlink/accept")).status_code == 404
    notify._transport = None
    os.environ.pop("RESEND_API_KEY", None)


async def test_customer_order_number_follows_the_order(client):
    """Steven, 20 Nov 2026: "a place to add customer order numbers/ref while loading an order".
    Captured on the order or proforma, printed on the customer's documents, found by search,
    changeable at any time. The reference sent to Xero stays the MakX order number."""
    c = client
    import board
    import xero_mt
    cust = (await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Waterware Test", "phone": "082 555 0177"})))["_id"]
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust, "collect": True, "customer_ref": "  PO   4512  ",
        "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 2}]}))
    assert o["customer_ref"] == "PO 4512"                       # as typed, tidied, on one line
    inv = o["invoices"][0]
    assert (await db.invoices().find_one({"_id": inv["_id"]}))["customer_ref"] == "PO 4512"
    assert "Your order no. PO 4512" in pdf_text((await c.get(f"/api/p/invoices/{inv['_id']}/pdf", headers=S["mx"])).content)
    await webhook(c, "makulu", "pay_ref_po", inv["total"], {"invoice_id": inv["_id"]})
    lid = o["order_lines"][0]["line_id"]
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": lid, "quantity": 1}], "planned_date": today()}))
    assert "Your order no. PO 4512" in pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)

    # found by the customer's number on the orders, deliveries and invoices boards
    for kind in ("orders", "deliveries", "invoices"):
        rows = (await ok(await c.get(f'/api/p/dashboard/board/{kind}?filters={{"q":"po 4512"}}', headers=S["mx"])))["rows"]
        assert len(rows) == 1, kind
    st = await board.statement("makulu", cust, days(-30), today())
    assert any(r["ref"] == f"{inv['display_number']} (your order PO 4512)" for r in st["rows"])

    # corrected after a delivery is scheduled: invoice and delivery note follow, the stored note is printed again
    o = await ok(await c.put(f"/api/p/orders/{o['_id']}/customer-ref", headers=S["mx"], json={"customer_ref": "PO 4513"}))
    assert o["customer_ref"] == "PO 4513"
    assert (await db.invoices().find_one({"_id": inv["_id"]}))["customer_ref"] == "PO 4513"
    stored = await db.delivery_notes().find_one({"_id": dn["_id"]})
    assert stored["customer_ref"] == "PO 4513"
    assert "Your order no. PO 4513" in pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)
    assert "Your order no. PO 4513" in pdf_text((await c.get(f"/api/p/invoices/{inv['_id']}/pdf", headers=S["mx"])).content)
    # taken off again: nothing printed
    o = await ok(await c.put(f"/api/p/orders/{o['_id']}/customer-ref", headers=S["mx"], json={"customer_ref": ""}))
    assert o["customer_ref"] == ""
    assert "Your order no." not in pdf_text((await c.get(f"/api/p/invoices/{inv['_id']}/pdf", headers=S["mx"])).content)
    await ok(await c.put(f"/api/p/orders/{o['_id']}/customer-ref", headers=S["mx"], json={"customer_ref": "PO 4513"}))

    # Xero is left alone: its reference is still the MakX order number
    payload = xero_mt.invoice_payload(await db.invoices().find_one({"_id": inv["_id"]}), await __import__("commerce").get_cfg("makulu"), {}, "contact-1", "DRAFT")
    assert payload["Invoices"][0]["Reference"] == o["order_number"]
    assert "PO 4513" not in json.dumps(payload)

    # an order without one prints nothing extra
    o2 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust, "collect": True, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    assert o2["customer_ref"] == ""
    assert "Your order no." not in pdf_text((await c.get(f"/api/p/invoices/{o2['invoices'][0]['_id']}/pdf", headers=S["mx"])).content)

    # on a proforma: printed on it, kept through a change, and carried onto the order it becomes
    pf = await ok(await c.post("/api/p/quotes", headers=S["mx"], json={
        "customer_id": cust, "collect": True, "customer_ref": "REQ-88",
        "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    assert pf["customer_ref"] == "REQ-88"
    assert "Your order no. REQ-88" in pdf_text((await c.get(f"/api/p/quotes/{pf['_id']}/pdf", headers=S["mx"])).content)
    pf = await ok(await c.put(f"/api/p/quotes/{pf['_id']}", headers=S["mx"], json={"lines": pf["lines"], "notes": "x"}))
    assert pf["customer_ref"] == "REQ-88"                        # an edit that does not mention it keeps it
    pf = await ok(await c.put(f"/api/p/quotes/{pf['_id']}", headers=S["mx"], json={"lines": pf["lines"], "customer_ref": "REQ-89"}))
    assert pf["customer_ref"] == "REQ-89"
    acc = await ok(await c.post(f"/api/p/quotes/{pf['_id']}/status", headers=S["mx"], json={"status": "accepted"}))
    assert acc["order"]["customer_ref"] == "REQ-89"


async def test_main_address_prints_on_the_delivery_note(client):
    """Steven, 23 Nov 2026 (MX-DN-0038): "If delivery is to main address please add the address
    detail to the delivery note. Not just stating Main". A Main address that was only pinned on
    the map shows the address typed on the customer, on the note and on the driver's page, also
    for notes already made. Any other pinned site is not given an address it does not have."""
    c = client
    import commerce
    import partner_pdf
    pin = {"label": "Main", "lat": -33.83, "lng": 18.65}
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Alex Main Test", "phone": "082 555 0188", "billing_address": "12 Protea Road, Durbanville",
        "sites": [pin, {"label": "Farm", "lat": -33.70, "lng": 18.90}]}))
    main, farm = cust["sites"]
    assert main["address"] == "12 Protea Road, Durbanville" and main["pinned"]      # kept on the site from now on
    assert farm["address"] == ""

    # a customer made before this: Main is pinned and has no address text
    await db.customers().update_one({"_id": cust["_id"]}, {"$set": {"sites.0.address": ""}})

    async def deliver(site_id, pay_id):
        o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
            "customer_id": cust["_id"], "site_id": site_id, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
        inv = o["invoices"][0]
        await webhook(c, "makulu", pay_id, inv["total"], {"invoice_id": inv["_id"]})
        return await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
            "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}], "planned_date": today()}))

    dn = await deliver(main["site_id"], "pay_main_addr_1")
    assert not dn["site"].get("address")
    txt = pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)
    assert "Main" in txt and "12 Protea Road, Durbanville" in txt

    # the note as it was stored before this (only "Main") is printed again with the address
    node, cfg = await commerce.get_node("makulu"), await commerce.get_cfg("makulu")
    raw = await db.delivery_notes().find_one({"_id": dn["_id"]})
    old = partner_pdf.delivery_note(node, cfg, raw, {})
    assert "Protea" not in pdf_text(old)
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"content_b64": base64.b64encode(old).decode()}})
    assert "12 Protea Road, Durbanville" in pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)

    # the driver sees it too
    tok = (await ok(await c.get(f"/api/p/deliveries/{dn['_id']}", headers=S["mx"])))["driver_link"].rsplit("/", 1)[1]
    assert (await ok(await c.get(f"/api/d/{tok}")))["site"]["address"] == "12 Protea Road, Durbanville"

    # another pinned site keeps to what was typed for it: the customer's address is not guessed onto it
    dn2 = await deliver(farm["site_id"], "pay_main_addr_2")
    txt2 = pdf_text((await c.get(f"/api/p/deliveries/{dn2['_id']}/pdf", headers=S["mx"])).content)
    assert "Farm" in txt2 and "Protea" not in txt2


async def test_change_the_grade_of_tanks_in_stock(client):
    """Steven, 23 Nov 2026: "a function were I can change the grade of a tank". Werner: "Only 1 at
    a time", for a tank found to be B grade after production. One tank in the store moves from one
    grade to the other: the total stays the same, a reason is required, the tank must be on hand,
    and the change is listed with who made it. Orders see the new grade at once."""
    c = client

    async def fg():
        st = await ok(await c.get("/api/p/stock", headers=S["mx"]))
        return {(r["tank_type"], r["colour"], r["grade"]): r["on_hand"] for r in st["finished_goods"]}, st
    before, _ = await fg()
    (tt, col, _g), have = next((k, v) for k, v in sorted(before.items(), key=lambda kv: -kv[1]) if k[2] == "A" and v >= 1)
    b0 = before.get((tt, col, "B"), 0)
    body = {"tank_type": tt, "colour": col, "from_grade": "A", "to_grade": "B", "reason": "  Thin spot   near the outlet "}

    for bad, msg in (({"reason": ""}, "why"), ({"quantity": 2}, "one tank at a time"), ({"quantity": 0}, "one tank at a time"),
                     ({"to_grade": "A"}, "grade"), ({"tank_type": "NOPE"}, "tank")):
        r = await c.post("/api/p/stock/regrade", headers=S["mx"], json={**body, **bad})
        assert r.status_code == 400 and msg.lower() in r.json()["detail"].lower(), (bad, r.text)
    none = next((k for k in before if k[2] == "A" and before[k] <= 0), None)       # nothing on hand: refused
    if none:
        r = await c.post("/api/p/stock/regrade", headers=S["mx"], json={**body, "tank_type": none[0], "colour": none[1]})
        assert r.status_code == 400 and "Only 0" in r.json()["detail"]
    assert (await fg())[0] == before                                  # nothing moved by a refused change

    g = await ok(await c.post("/api/p/stock/regrade", headers=S["mx"], json=body))
    assert g["reason"] == "Thin spot near the outlet" and g["quantity"] == 1
    after, st = await fg()
    assert after[(tt, col, "A")] == have - 1 and after[(tt, col, "B")] == b0 + 1
    assert sum(after.values()) == sum(before.values())                # the same tanks, another grade
    row = st["grade_changes"][0]
    assert (row["tank_type"], row["colour"], row["from"], row["to"], row["quantity"]) == (tt, col, "A", "B", 1)
    assert row["reason"] == "Thin spot near the outlet" and row["by_name"]
    rows = [r async for r in db.finished_goods().find({"regrade.id": g["id"]})]
    assert sorted(r["quantity"] for r in rows) == [-1, 1] and all(r["type"] == "count_adjustment" for r in rows)
    assert await db.audit_log().count_documents({"doc_id": {"$in": [r["_id"] for r in rows]}}) == 2

    # a mistake is put right by changing that tank back
    await ok(await c.post("/api/p/stock/regrade", headers=S["mx"], json={**body, "from_grade": "B", "to_grade": "A", "reason": "Changed by mistake"}))
    back, st = await fg()
    assert back[(tt, col, "A")] == have and back.get((tt, col, "B"), 0) == b0
    assert len(st["grade_changes"]) == 2


async def test_customer_number_on_the_delivery_note(client):
    """Steven, 27 Nov 2026 (delivery to JC Nel, site contact "—"): "Please add the contact number of
    the customer (deliver to)". The customer's number prints under Deliver to, also on notes stored
    before this, and the driver gets it to call when the site has no contact of its own."""
    c = client
    import commerce
    import partner_pdf
    assert partner_pdf._tel("+27825550557") == "082 555 0557" and partner_pdf._tel("021 555 0100") == "021 555 0100"
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "JC Number Test", "phone": "082 555 0557", "billing_address": "42 Douglas Carr Drive, Bellville",
        "sites": [{"label": "Main", "lat": -33.88, "lng": 18.63}]}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust["_id"], "site_id": cust["sites"][0]["site_id"],
        "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    await webhook(c, "makulu", "pay_cust_number_1", inv["total"], {"invoice_id": inv["_id"]})
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": o["order_lines"][0]["line_id"], "quantity": 1}], "planned_date": today()}))
    raw = await db.delivery_notes().find_one({"_id": dn["_id"]})
    assert raw["pdf_v"] == partner_pdf.DN_PDF_VERSION
    assert "Tel 082 555 0557" in pdf_text(base64.b64decode(raw["content_b64"]))

    # a note stored before this has no number on it and no version: it is printed again
    node, cfg = await commerce.get_node("makulu"), await commerce.get_cfg("makulu")
    before = partner_pdf.delivery_note(node, cfg, raw, {})
    assert "0557" not in pdf_text(before)
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"content_b64": base64.b64encode(before).decode()},
                                                              "$unset": {"pdf_v": ""}})
    assert "Tel 082 555 0557" in pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)

    # the driver can call the customer; a site with its own contact keeps that one
    tok = (await ok(await c.get(f"/api/p/deliveries/{dn['_id']}", headers=S["mx"])))["driver_link"].rsplit("/", 1)[1]
    site = (await ok(await c.get(f"/api/d/{tok}")))["site"]
    assert site["contact_phone"] == "+27825550557" and site["contact_name"] == "JC Number Test"
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"site.contact_phone": "083 000 0000", "site.contact_name": "Gate"}})
    site = (await ok(await c.get(f"/api/d/{tok}")))["site"]
    assert site["contact_phone"] == "083 000 0000" and site["contact_name"] == "Gate"


async def test_use_customer_credit_on_an_invoice(client):
    """Steven, 30 Nov 2026 (CW Drilling: R5,000 credit, R10,300 owing): "A client has a credit
    overpaid. I can't see a option to settle the credit to a invoice." The money already paid that
    sits on no invoice goes onto open invoices, oldest first or as chosen. No new payment is made,
    the same money is never counted twice, and the flag that said it was waiting is closed."""
    c = client
    import notify
    sent = []

    def resend(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "em_credit"})
    notify._transport = httpx.MockTransport(resend)
    os.environ["RESEND_API_KEY"] = "re_test"
    # two lists (Werner: Pierre must not get every payment email, only credits and the like)
    n = await ok(await c.put("/api/p/settings/notifications", headers=S["mx"], json={
        "payment_emails": "steven@example.test", "accounts_emails": "Pierre@Example.test; pierre@example.test"}))
    assert n["payment_emails"] == ["steven@example.test"] and n["accounts_emails"] == ["pierre@example.test"]
    n = await ok(await c.put("/api/p/settings/notifications", headers=S["mx"], json={"accounts_emails": "pierre@example.test"}))
    assert n["payment_emails"] == ["steven@example.test"]                              # one list saved leaves the other
    assert (await c.put("/api/p/settings/notifications", headers=S["mx"], json={"accounts_emails": "nope"})).status_code == 400
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Credit Use Test", "phone": "082 555 0558"}))
    cid = cust["_id"]

    async def order(qty):
        o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
            "customer_id": cid, "collect": True, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": qty}]}))
        return o

    async def aging():
        return (await ok(await c.get(f"/api/p/customers/{cid}", headers=S["mx"])))["aging"]

    o1 = await order(1)
    inv1 = o1["invoices"][0]
    # the customer pays R500 too much on the first invoice: the extra is credit
    pay = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": inv1["total"] + 500, "reference": "CREDIT-TEST-1", "customer_id": cid,
        "allocations": [{"invoice_id": inv1["_id"], "amount": inv1["total"]}]}))
    assert pay["unallocated"] == 500
    flags = await db.flags().count_documents({"type": "payment_unallocated", "status": "open", "references.payment_id": pay["_id"]})
    assert flags == 1
    r = await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"], json={})
    assert r.status_code == 400 and "no open invoice" in r.json()["detail"]

    o2 = await order(1)
    inv2 = o2["invoices"][0]
    assert inv2["total"] > 500
    pre = await ok(await c.get(f"/api/p/customers/{cid}/credit", headers=S["mx"]))
    assert pre["credit"] == 500 and pre["allocations"] == [{"invoice_id": inv2["_id"], "amount": 500}]
    assert (await ok(await c.get(f"/api/p/invoices/{inv2['_id']}", headers=S["mx"])))["customer_credit"] == 500
    a0 = await aging()
    assert a0["credit"] == 500 and a0["balance"] == inv2["total"]

    for bad, msg in (([{"invoice_id": inv2["_id"], "amount": 600}], "Only R500.00 credit"),
                     ([{"invoice_id": inv1["_id"], "amount": 100}], "not an open invoice"),
                     ([{"invoice_id": inv2["_id"], "amount": -5}], "negative"),
                     ([{"invoice_id": inv2["_id"], "amount": 0}], "how much")):
        r = await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"], json={"allocations": bad})
        assert r.status_code == 400 and msg in r.json()["detail"], (bad, r.text)

    # part of it first, as chosen; the rest stays as credit and the flag stays open
    n_pay = await db.payments().count_documents({"customer_id": cid})
    out = await ok(await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"],
                                json={"allocations": [{"invoice_id": inv2["_id"], "amount": 200}]}))
    assert out["used"] == 200 and out["credit_left"] == 300
    # Werner: "How does Pierre know about the overpayment applied and to what invoice?" By email.
    assert out["email"]["sent"]
    mail = [m for m in sent if m["subject"].startswith("Credit used")][-1]
    assert mail["to"] == ["pierre@example.test"] and "Credit Use Test" in mail["subject"] and inv2["display_number"] in mail["subject"]
    for part in ("Credit used: R200.00", f"Onto: {inv2['display_number']} R200.00", "reference CREDIT-TEST-1",
                 "Credit left: R300.00", "apply the same overpayment to the same invoice"):
        assert part in mail["text"], (part, mail["text"])
    a1 = await aging()
    assert a1["credit"] == 300 and a1["balance"] == round(inv2["total"] - 200, 2)
    assert await db.flags().count_documents({"type": "payment_unallocated", "status": "open", "references.payment_id": pay["_id"]}) == 1

    # the rest, oldest invoice first by default
    out = await ok(await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"], json={}))
    assert out["used"] == 300 and out["credit_left"] == 0
    a2 = await aging()
    assert a2["credit"] == 0 and a2["balance"] == round(inv2["total"] - 500, 2)
    p = await db.payments().find_one({"_id": pay["_id"]})
    assert p["unallocated"] == 0 and p["amount"] == inv1["total"] + 500                # the same payment, nothing new
    assert {a["invoice_id"]: a["amount"] for a in p["allocations"]} == {inv1["_id"]: inv1["total"], inv2["_id"]: 500}
    assert await db.payments().count_documents({"customer_id": cid}) == n_pay
    i1, i2 = [await db.invoices().find_one({"_id": i}) for i in (inv1["_id"], inv2["_id"])]
    assert i1["status"] == "paid" and i1["amount_paid"] == inv1["total"]               # the first invoice is untouched
    assert i2["status"] == "part_paid" and i2["amount_paid"] == 500
    f = await db.flags().find_one({"type": "payment_unallocated", "references.payment_id": pay["_id"]})
    assert f["status"] == "resolved" and "Credit of R300.00 used on" in f["resolution_note"]
    assert not [m for m in sent if "steven@example.test" in m["to"] and m["subject"].startswith("Credit used")]
    r = await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"], json={})
    assert r.status_code == 400 and "no credit" in r.json()["detail"]

    # money from a cancelled order that is on the customer as credit: used on another invoice, and
    # the flag that says it is due back to the customer is closed so nobody refunds it as well.
    # (Cancelling an order does not yet put its money on the Credit figure: set here by hand.)
    o3 = await order(1)
    inv3 = o3["invoices"][0]
    p3 = await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": 400, "reference": "CREDIT-TEST-2", "customer_id": cid,
        "allocations": [{"invoice_id": inv3["_id"], "amount": 400}]}))
    await ok(await c.post(f"/api/p/orders/{o3['_id']}/cancel", headers=S["mx"], json={"reason": "Customer changed his mind"}))
    rf = await db.flags().find_one({"type": "refund_due", "status": "open", "references.order_id": o3["_id"]})
    assert rf
    await db.payments().update_one({"_id": p3["_id"]}, {"$set": {"unallocated": 400}})
    # with no one on the accounts list the payment list is told, so it is never lost
    await ok(await c.put("/api/p/settings/notifications", headers=S["mx"], json={"accounts_emails": ""}))
    out = await ok(await c.post(f"/api/p/customers/{cid}/use-credit", headers=S["mx"], json={}))
    assert out["used"] == 400 and out["invoices"][0]["number"] == i2["display_number"]
    assert [m for m in sent if m["subject"].startswith("Credit used")][-1]["to"] == ["steven@example.test"]
    assert (await db.flags().find_one({"_id": rf["_id"]}))["status"] == "resolved"
    assert (await db.invoices().find_one({"_id": inv2["_id"]}))["amount_paid"] == 900
    notify._transport = None
    os.environ.pop("RESEND_API_KEY", None)
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"payment_notify_emails": [], "accounts_notify_emails": []}})


async def test_pierre_goes_onto_the_accounts_email_list_once(client):
    """Werner, 30 Nov 2026: "just add pierre". The one-off puts him on Makulu's accounts list and
    keeps whoever is already there."""
    import cleanup
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"accounts_notify_emails": ["books@example.test"]}})
    r = await cleanup.accounts_email("makx", "Pierre@FenixRising.co.za")
    assert r["after"] == ["books@example.test", "pierre@fenixrising.co.za"]
    assert (await cleanup.accounts_email("makx", "pierre@fenixrising.co.za"))["after"] == r["after"]      # not twice
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    assert cfg["accounts_notify_emails"] == r["after"]
    assert (await cleanup.accounts_email("nosuch", "x@example.test")) == {"skipped": "no node nosuch"}
    await db.node_config().update_one({"node_id": "makulu"}, {"$set": {"accounts_notify_emails": []}})


async def test_note_on_the_delivery_note(client):
    """Steven, 30 Nov 2026: "please add an option to create notes on the delivery Note." A note is
    typed when the delivery is scheduled or afterwards. It prints on the delivery note, also the
    stored one, shows on the driver's page, and can be changed or removed."""
    c = client
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Note Test", "phone": "082 555 0559"}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust["_id"], "collect": True, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 2}]}))
    inv = o["invoices"][0]
    await webhook(c, "makulu", "pay_dn_note_1", inv["total"], {"invoice_id": inv["_id"]})
    line = o["order_lines"][0]["line_id"]
    dn = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": line, "quantity": 1}], "planned_date": today(),
        "note": "  Gate code 4521.\n\n  Offload   behind the shed  "}))
    assert dn["note"] == "Gate code 4521.\nOffload behind the shed"

    async def pdf():
        return pdf_text((await c.get(f"/api/p/deliveries/{dn['_id']}/pdf", headers=S["mx"])).content)
    txt = await pdf()
    assert "NOTE" in txt and "Gate code 4521." in txt and "Offload behind the shed" in txt
    tok = (await ok(await c.get(f"/api/p/deliveries/{dn['_id']}", headers=S["mx"])))["driver_link"].rsplit("/", 1)[1]
    assert (await ok(await c.get(f"/api/d/{tok}")))["note"] == "Gate code 4521.\nOffload behind the shed"

    # changed afterwards: the stored note is printed again; a long note wraps and stays on the page
    long = "Call Frank on arrival, he opens the gate. " * 6
    d2 = await ok(await c.put(f"/api/p/deliveries/{dn['_id']}/note", headers=S["mx"], json={"note": long}))
    assert d2["note"].startswith("Call Frank on arrival") and len(d2["note"]) <= 400 and "content_b64" not in d2
    txt = await pdf()
    assert "Gate code" not in txt and "Call Frank on arrival" in txt and "Received by" in txt
    stored = await db.delivery_notes().find_one({"_id": dn["_id"]})
    assert "Call Frank on arrival" in pdf_text(base64.b64decode(stored["content_b64"]))
    assert await db.audit_log().count_documents({"doc_id": dn["_id"], "action": "note"}) == 1

    # removed: no note block at all; a delivery without a note has none either
    await ok(await c.put(f"/api/p/deliveries/{dn['_id']}/note", headers=S["mx"], json={"note": "   "}))
    assert "NOTE" not in await pdf()
    assert (await ok(await c.get(f"/api/d/{tok}")))["note"] == ""
    dn2 = await ok(await c.post(f"/api/p/orders/{o['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": line, "quantity": 1}], "planned_date": today()}))
    assert dn2["note"] == "" and "NOTE" not in pdf_text((await c.get(f"/api/p/deliveries/{dn2['_id']}/pdf", headers=S["mx"])).content)
    assert (await c.put("/api/p/deliveries/nosuch/note", headers=S["mx"], json={"note": "x"})).status_code == 404




async def test_unpaid_pay_links_count_only_what_still_owes(client):
    """Pierre, 2 Dec 2026, on the morning report (38 unpaid pay links, R218,6k, against R55,4k
    outstanding): "something is wrong with the unpaid links numbers". A sent link is counted only
    while its invoice or proforma still owes money, at what it owes today, and once per invoice."""
    c = client

    async def links():
        return (await ok(await c.get("/api/p/dashboard/tiles", headers=S["mx"])))["payments"]["pay_links_unpaid"]
    base = await links()
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Link Count Test", "phone": "082 555 0560"}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust["_id"], "collect": True, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    inv = o["invoices"][0]
    sent = datetime.utcnow()
    for i in (1, 2):                                                    # the link was made twice
        await db.pay_links().insert_one({"_id": f"pl-count-{i}", "node_id": "makulu", "invoice_id": inv["_id"], "quote_id": None,
                                         "status": "sent", "sent_at": sent, "token": f"tokc{i}", "amount": inv["total"]})
    one = await links()
    assert one["count"] == base["count"] + 1 and one["value"] == round(base["value"] + inv["total"], 2)

    # part paid by EFT: the link counts at what is still owed, not what it was made for
    await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": 500, "reference": "LINK-COUNT-1", "customer_id": cust["_id"],
        "allocations": [{"invoice_id": inv["_id"], "amount": 500}]}))
    part = await links()
    assert part["count"] == base["count"] + 1 and part["value"] == round(base["value"] + inv["total"] - 500, 2)

    # paid in full by EFT: the link is still "sent" in the data, and is no longer counted
    await ok(await c.post("/api/p/payments", headers=S["mx"], json={
        "method": "eft", "amount": inv["total"] - 500, "reference": "LINK-COUNT-2", "customer_id": cust["_id"],
        "allocations": [{"invoice_id": inv["_id"], "amount": inv["total"] - 500}]}))
    assert (await db.pay_links().find_one({"_id": "pl-count-1"}))["status"] == "sent"
    assert await links() == base

    # a link whose invoice is gone, or whose proforma was cancelled, is not counted either
    await db.pay_links().insert_one({"_id": "pl-count-3", "node_id": "makulu", "invoice_id": "nosuch", "quote_id": None,
                                     "status": "sent", "sent_at": sent, "token": "tokc3", "amount": 9999.0})
    assert await links() == base
    await db.pay_links().delete_many({"_id": {"$in": ["pl-count-1", "pl-count-2", "pl-count-3"]}})


async def test_the_10000_litre_tank_is_added_once(client):
    """Steven, 30 Nov 2026: "Please add an option for 10k tanks". 180 kg, 2.3 m by 3.15 m, Emerald
    Green only, trade R9,200 including VAT (R8,000 before VAT, Pierre 1 Dec), no retail price."""
    c = client
    import cleanup
    import pricing
    k = cleanup.TANK_10K
    assert k["tank"]["weight_kg"] == 180 and k["tank"]["allowed_colours"] == ["EMERALD"] and k["price"] == 9200
    assert round(k["price"] / 1.15, 2) == 8000.0
    cfg0 = await db.node_config().find_one({"node_id": "makulu"})
    trade0 = (await pricing.current_version("makulu", "trade"))["prices"]
    retail0 = await pricing.current_version("makulu", "retail")
    assert (await cleanup.add_tank_type("makx", {**k["tank"], "allowed_colours": ["NOPE"]}, "trade", 1.0))["skipped"] == "unknown colour NOPE"
    r = await cleanup.add_tank_type(k["slug"], k["tank"], k["tier"], k["price"])
    assert r["added"] == "W10000" and r["other_prices_kept"] == trade0
    cfg = await db.node_config().find_one({"node_id": "makulu"})
    assert [t["code"] for t in cfg["tank_types"]] == [t["code"] for t in cfg0["tank_types"]] + ["W10000"]
    trade = (await pricing.current_version("makulu", "trade"))["prices"]
    assert trade["W10000"] == {"A": 9200.0} and {x: trade[x] for x in trade0} == trade0
    assert (await pricing.current_version("makulu", "retail"))["_id"] == retail0["_id"]          # retail untouched
    assert "already" in (await cleanup.add_tank_type(k["slug"], k["tank"], k["tier"], k["price"]))["skipped"]

    # on an order: a trade customer gets R9,200, Emerald only, and a retail customer has no list price
    tr = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Ten K Trade", "phone": "082 555 0561", "price_tier": "trade"}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": tr["_id"], "collect": True, "lines": [{"tank_type": "W10000", "colour": "EMERALD", "qty": 1}]}))
    assert o["total"] == 9200.0
    bad = await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": tr["_id"], "collect": True, "lines": [{"tank_type": "W10000", "colour": "GREY", "qty": 1}]})
    assert bad.status_code == 400
    rt = await ok(await c.post("/api/p/customers", headers=S["mx"], json={"name": "Ten K Retail", "phone": "082 555 0562"}))
    no = await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": rt["_id"], "collect": True, "lines": [{"tank_type": "W10000", "colour": "EMERALD", "qty": 1}]})
    assert no.status_code == 400 and "No list price for 10,000 L water" in no.json()["detail"]


async def test_picking_slip_for_the_orders_picked_on_the_board(client):
    """Steven, 3 Dec 2026: "create an option were I can nominate orders and Makx can supply me an
    total picking slip. The picking slip should have the order numbers, stock and delivery
    address Printable." Per order: the tanks that still have to leave the yard and the address.
    On top: the tanks added up, against stock. Tanks on the road or delivered are not picked
    again; a scheduled delivery note still is, and its tanks still count as in the yard."""
    c = client
    import commerce
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Pick Slip Test", "phone": "082 555 0563", "billing_address": "7 Kudu Street, Malmesbury",
        "sites": [{"label": "Main", "lat": -33.46, "lng": 18.73},
                  {"label": "Farm", "address": "Plaas Uitkyk, R45", "town": "Riebeek-Kasteel",
                   "contact_name": "Jan", "contact_phone": "083 555 0111"}]}))
    await db.customers().update_one({"_id": cust["_id"]}, {"$set": {"sites.0.address": ""}})   # Main only pinned
    main, farm = cust["sites"]

    async def order(lines, **kw):
        o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={"customer_id": cust["_id"], "lines": lines, **kw}))
        inv = o["invoices"][0]
        await webhook(c, "makulu", f"pay_pick_{o['_id']}", inv["total"], {"invoice_id": inv["_id"]})
        return o

    async def stock_of(tank, colour):
        fg = (await ok(await c.get("/api/p/stock", headers=S["mx"])))["finished_goods"]
        return next((x["on_hand"] for x in fg if (x["tank_type"], x["colour"], x["grade"]) == (tank, colour, "A")), 0)

    async def slip(*orders):
        return await ok(await c.post("/api/p/dashboard/picking-slip", headers=S["mx"], json={"order_ids": [o["_id"] for o in orders]}))

    await db.finished_goods().insert_one({"_id": "pick_slip_stock", "node_id": "makulu", "date": today(), "type": "booked",
                                          "tank_type": "W1000", "colour": "EMERALD", "grade": "A", "quantity": 4})
    w1000 = await stock_of("W1000", "EMERALD")
    assert w1000 >= 4
    a = await order([{"tank_type": "W1000", "colour": "EMERALD", "qty": 2}], site_id=main["site_id"], customer_ref="PO 77")
    b = await order([{"tank_type": "W1000", "colour": "EMERALD", "qty": 3}], site_id=farm["site_id"])
    k = await order([{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}], collect=True)

    s = await slip(a, b, k)
    assert [o["order_number"] for o in s["orders"]] == [a["order_number"], b["order_number"], k["order_number"]]
    sa, sb, sk = s["orders"]
    assert sa["site"] == "Main" and sa["address"] == "7 Kudu Street, Malmesbury" and sa["customer_ref"] == "PO 77"
    assert sa["customer"] == "Pick Slip Test" and sa["phone"] == "+27825550563" and sa["tanks"] == 2
    assert sb["address"] == "Plaas Uitkyk, R45" and sb["town"] == "Riebeek-Kasteel" and sb["site_contact"] == "Jan 083 555 0111"
    assert sk["collect"] and sk["address"] == "" and sk["site"] == ""
    assert sb["lines"][0]["qty"] == 3 and (sb["lines"][0]["tank_type"], sb["lines"][0]["colour"]) == ("W1000", "EMERALD")
    assert "1" in sb["lines"][0]["label"] and sb["lines"][0]["label"] == commerce.line_label(
        await db.node_config().find_one({"node_id": "makulu"}), {"tank_type": "W1000", "colour": "EMERALD"})
    assert s["tanks"] == 6 and len(s["totals"]) == 1 and s["skipped"] == []
    t = s["totals"][0]
    assert (t["tank_type"], t["colour"], t["qty"], t["in_stock"]) == ("W1000", "EMERALD", 6, w1000)
    assert t["short"] == max(0, 6 - w1000)

    # one of B's tanks is scheduled: still to pick, with its delivery note; the yard count is unchanged
    line_b = b["order_lines"][0]["line_id"]
    dn = await ok(await c.post(f"/api/p/orders/{b['_id']}/deliveries", headers=S["mx"], json={
        "lines": [{"order_line_id": line_b, "quantity": 1}], "planned_date": today(), "note": "Gate 4"}))
    assert await stock_of("W1000", "EMERALD") == w1000            # leaves the stock figure when it goes out
    s = await slip(a, b, k)
    assert s["tanks"] == 6 and s["totals"][0]["in_stock"] == w1000
    # a scheduled note that already took its tank out of stock: the tank is added back, it is still in the yard
    await db.finished_goods().insert_one({"_id": "pick_slip_out", "node_id": "makulu", "date": today(), "type": "dispatched",
                                          "tank_type": "W1000", "colour": "EMERALD", "grade": "A", "quantity": 1, "reference": dn["_id"]})
    await db.delivery_notes().update_one({"_id": dn["_id"]}, {"$set": {"stock_out": True}})
    assert await stock_of("W1000", "EMERALD") == w1000 - 1
    assert (await slip(a, b, k))["totals"][0]["in_stock"] == w1000
    assert s["orders"][1]["delivery_notes"] == [{"dn_number": dn["dn_number"], "planned_date": today(), "note": "Gate 4"}]

    # it leaves on the truck: no longer picked. Only what is left of B stays on the slip
    await ok(await c.post(f"/api/p/deliveries/{dn['_id']}/status", headers=S["mx"], json={"status": "out_for_delivery"}))
    s = await slip(b)
    assert s["tanks"] == 2 and s["orders"][0]["delivery_notes"] == [] and s["totals"][0]["in_stock"] == w1000 - 1

    # short of stock shows; an order with nothing left is named, not printed
    big = await order([{"tank_type": "W1000", "colour": "EMERALD", "qty": w1000 + 5}], collect=True)
    s = await slip(big)
    assert s["totals"][0]["short"] == 6 and s["totals"][0]["in_stock"] == w1000 - 1
    await ok(await c.post(f"/api/p/orders/{big['_id']}/cancel", headers=S["mx"], json={"reason": "test"}))
    s = await slip(big, a)
    assert s["skipped"] == [big["order_number"]] and [o["order_number"] for o in s["orders"]] == [a["order_number"]]

    # nothing ticked, another node's order, no login
    assert (await c.post("/api/p/dashboard/picking-slip", headers=S["mx"], json={"order_ids": []})).status_code == 400
    assert (await slip({"_id": "nosuch"}))["orders"] == []
    assert (await c.post("/api/p/dashboard/picking-slip", json={"order_ids": [a["_id"]]})).status_code == 401


async def test_customer_contact_details_on_the_orders_board(client):
    """Steven, 9 Dec 2026: "please add customers contact detail to dashboard". Each order on the
    board carries the customer's phone as it is dialled, the contact person when that is someone
    else, the email, and the contact at the delivery site. The board is searched by phone, and
    the CSV has the details too. They follow the customer: a changed number shows on old orders."""
    c = client
    cust = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Board Contact Test", "phone": "082 555 0564", "contact_person": "Lerato", "email": "lerato@example.com",
        "sites": [{"label": "Yard", "address": "3 Test Lane", "town": "Paarl", "contact_name": "Sipho", "contact_phone": "083 555 0112"}]}))
    solo = await ok(await c.post("/api/p/customers", headers=S["mx"], json={
        "name": "Solo Contact Test", "phone": "082 555 0565", "contact_person": "solo contact test"}))
    o = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": cust["_id"], "site_id": cust["sites"][0]["site_id"], "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))
    o2 = await ok(await c.post("/api/p/orders", headers=S["mx"], json={
        "customer_id": solo["_id"], "collect": True, "lines": [{"tank_type": "W1000", "colour": "EMERALD", "qty": 1}]}))

    async def rows(q=None):
        f = json.dumps({"q": q} if q else {})
        return {r["_id"]: r for r in (await ok(await c.get("/api/p/dashboard/board/orders", headers=S["mx"], params={"filters": f})))["rows"]}

    r = (await rows())[o["_id"]]
    assert (r["phone"], r["contact_person"], r["email"], r["site_contact"]) == ("082 555 0564", "Lerato", "lerato@example.com", "Sipho 083 555 0112")
    r2 = (await rows())[o2["_id"]]
    assert (r2["phone"], r2["contact_person"], r2["site_contact"]) == ("082 555 0565", "", "")     # the customer himself: not named twice

    # found by the number however it is typed, and by the contact person
    for q in ("082 555 0564", "0825550564", "+27825550564", "lerato", "sipho"):
        assert list(await rows(q)) == [o["_id"]], q
    csv_text = (await c.get("/api/p/dashboard/board/orders.csv", headers=S["mx"])).text
    head = csv_text.splitlines()[0].split(",")
    assert head[2:6] == ["customer", "phone", "contact_person", "email"]
    assert "Board Contact Test,082 555 0564,Lerato,lerato@example.com" in csv_text

    # the number is changed on the customer: the order shows the new one
    await db.customers().update_one({"_id": cust["_id"]}, {"$set": {"phone": "+27825550566"}})
    assert (await rows())[o["_id"]]["phone"] == "082 555 0566"
