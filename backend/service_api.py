"""A read-only door for Werner's other systems (29 Nov 2026).

The Fenix HQ dashboard in RIPS and the morning WhatsApp report read one summary
per node from here: what was made and sold, and where the money stands. Nothing
on this door writes, and it shows only totals a partner admin already sees on
their own dashboard.

It is a machine, not a person, that knocks: the caller sends the shared key in
the X-Service-Key header, set as SERVICE_KEY on this service. With no key set
the door stays shut.
"""
from __future__ import annotations

import asyncio
import hmac
import os
from datetime import date as date_cls, timedelta

from fastapi import APIRouter, Header, HTTPException

import board
import commerce
import db
import recon
import reports

router = APIRouter(prefix="/api/service", tags=["service"])


def _check_key(given: str | None) -> None:
    want = os.environ.get("SERVICE_KEY", "")
    if not want:
        raise HTTPException(503, "The service door is not set up (SERVICE_KEY)")
    if not given or not hmac.compare_digest(given.encode(), want.encode()):
        raise HTTPException(401, "Wrong service key")


def _sum_days(days: list[dict]) -> dict:
    """Add up day rows of reports.node_daily into one period."""
    by_type: dict = {}
    for d in days:
        for t in d["tanks_by_type"]:
            b = by_type.setdefault(t["tank_type"], {"tank_type": t["tank_type"], "name": t["name"],
                                                    "a": 0, "b": 0, "reject": 0, "total": 0})
            for f in ("a", "b", "reject", "total"):
                b[f] += t[f]
    return {
        "tanks_by_type": sorted(by_type.values(), key=lambda t: -t["total"]),
        "produced": sum(d["total_produced"] for d in days),
        "sold": sum(d["total_sold"] for d in days),
        "material_kg": round(sum(d["total_material_kg"] for d in days), 1),
        "days_with_production": sum(1 for d in days if d["total_produced"] > 0),
    }


async def production(node_id: str, cfg: dict, today: str) -> dict:
    """Tanks made and sold: the last day anything was made, this week (Monday
    to today) and this month so far. A week that starts in the previous month
    is still a whole week here."""
    t = date_cls.fromisoformat(today)
    monday = t - timedelta(days=t.weekday())
    prev_month = (t.replace(day=1) - timedelta(days=1)).isoformat()[:7]
    days: list[dict] = []
    for rep in await asyncio.gather(*(reports.node_daily(node_id, cfg, m, include_cost=False)
                                      for m in (prev_month, today[:7]))):
        for w in rep["weeks"]:
            days.extend(w["days"])
    days = [d for d in days if d["date"] <= today]
    made = [d for d in days if d["total_produced"] > 0]
    last = made[-1] if made else None
    week = [d for d in days if d["date"] >= monday.isoformat()]
    month_days = [d for d in days if d["date"][:7] == today[:7]]
    return {
        "last_day": ({"date": last["date"], "weekday": last["weekday"], **_sum_days([last])} if last else None),
        "week": {"from": monday.isoformat(), "to": today, **_sum_days(week)},
        "month": {"from": today[:8] + "01", "to": today, **_sum_days(month_days)},
    }


async def stock(node_id: str, cfg: dict) -> dict:
    """Finished tanks in the store today: what was booked in and has not gone out,
    the same count as "on hand" on the partner Stock page, added up over every
    type and colour. Tanks still on the factory floor are not in it."""
    by_grade: dict = {}
    for key, qty in (await recon.fg_warehouse(node_id, cfg=cfg)).items():
        by_grade[key[-1]] = by_grade.get(key[-1], 0) + qty
    return {"tanks": sum(by_grade.values()), "a": by_grade.get("A", 0), "b": by_grade.get("B", 0)}


@router.get("/nodes/{slug}/summary")
async def node_summary(slug: str, x_service_key: str | None = Header(default=None)):
    _check_key(x_service_key)
    node = await db.nodes().find_one({"slug": slug})
    if not node:
        raise HTTPException(404, "No such node")
    node_id = node["node_id"]
    today = commerce.today()
    cfg = await db.node_config().find_one({"node_id": node_id})
    if not cfg:
        raise HTTPException(404, "The node has no configuration")

    async def money(period: str) -> dict:
        t = await board.tiles(node_id, board.period_range(period), include_cash=False, include_fenix=False)
        return {
            "from": t["period"]["from"], "to": t["period"]["to"],
            "invoiced": t["invoices"]["invoiced"],
            "received": t["payments"]["received"],
            "received_by_method": t["payments"]["by_method"],
            "delivered": t["deliveries"].get("delivered"),
            "_tiles": t,
        }

    # The three parts do not depend on each other, and each is a string of
    # database reads: run them side by side so the caller waits once, not three times.
    week_m, month_m, last_m, prod, in_stock = await asyncio.gather(
        money("week"), money("month"), money("last_month"), production(node_id, cfg, today), stock(node_id, cfg))
    now = month_m.pop("_tiles")
    week_m.pop("_tiles")
    last_m.pop("_tiles")
    return {
        "node": {"slug": slug, "node_id": node_id, "name": node.get("name")},
        "as_of": today,
        "production": prod,
        # last_month is the whole of last month, for the morning report to set this month against
        "money": {"week": week_m, "month": month_m, "last_month": last_m},
        "stock": in_stock,
        # Standing positions, the same whatever the period.
        "open": {
            "quotes": now["quotes"],
            "to_deliver": now["to_deliver"],
            "deliveries": now["deliveries"],
            "outstanding": now["invoices"]["outstanding"],
            "overdue": now["invoices"]["overdue"],
            "aging": now["invoices"]["aging"],
            "pay_links_unpaid": now["payments"]["pay_links_unpaid"],
            "cod_outstanding": now["payments"]["cod_outstanding"],
        },
    }
