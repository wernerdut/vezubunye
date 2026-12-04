"""The read-only service door: shut without a key, shut with the wrong key, and
with the right key one summary of a node's production and money.

Run: .venv/bin/python -m pytest test_service.py -v
"""
import os

import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

import db

os.environ["DISABLE_SCHEDULER"] = "1"
URL = "/api/service/nodes/makx/summary"


@pytest.fixture(scope="module")
async def client():
    db._client = AsyncMongoMockClient()
    import seed
    for who in ("WERNER", "PIERRE", "STEVEN"):
        os.environ[f"{who}_PASSWORD"] = f"changeme-{who.lower()}"
    await seed.seed()
    import migrate_brief2
    await migrate_brief2.run()
    import server
    async with AsyncClient(transport=ASGITransport(app=server.app), base_url="http://test") as c:
        yield c


async def test_shut_without_a_key_on_the_server(client):
    os.environ.pop("SERVICE_KEY", None)
    assert (await client.get(URL, headers={"X-Service-Key": "anything"})).status_code == 503


async def test_wrong_or_missing_key(client):
    os.environ["SERVICE_KEY"] = "right-key"
    assert (await client.get(URL)).status_code == 401
    assert (await client.get(URL, headers={"X-Service-Key": "wrong"})).status_code == 401
    # a signed-in person's token is not the key
    assert (await client.get(URL, headers={"Authorization": "Bearer x"})).status_code == 401


async def test_summary(client):
    os.environ["SERVICE_KEY"] = "right-key"
    r = await client.get(URL, headers={"X-Service-Key": "right-key"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["node"]["slug"] == "makx"
    for period in ("week", "month"):
        p = d["production"][period]
        assert {"from", "to", "produced", "sold", "material_kg", "tanks_by_type"} <= set(p)
        m = d["money"][period]
        assert {"invoiced", "received", "received_by_method"} <= set(m)
    assert d["production"]["week"]["from"] <= d["as_of"] == d["production"]["week"]["to"]
    # the whole of last month, to set this month against
    last = d["money"]["last_month"]
    assert {"invoiced", "received"} <= set(last) and "_tiles" not in last
    assert last["from"][8:] == "01" and last["to"] < d["money"]["month"]["from"]
    # finished tanks in the store today, the same count as the partner Stock page
    assert set(d["stock"]) == {"tanks", "a", "b"}
    assert d["stock"]["tanks"] == d["stock"]["a"] + d["stock"]["b"]
    assert {"quotes", "to_deliver", "outstanding", "overdue", "aging", "pay_links_unpaid", "cod_outstanding"} <= set(d["open"])
    assert "_tiles" not in d["money"]["month"]


async def test_unknown_node(client):
    os.environ["SERVICE_KEY"] = "right-key"
    assert (await client.get("/api/service/nodes/nope/summary", headers={"X-Service-Key": "right-key"})).status_code == 404


async def test_the_door_only_reads(client):
    os.environ["SERVICE_KEY"] = "right-key"
    for method in ("post", "put", "patch", "delete"):
        r = await getattr(client, method)(URL, headers={"X-Service-Key": "right-key"})
        assert r.status_code == 405
