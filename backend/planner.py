"""Yearly workshop planner (v8.2).

One row per group of machines (an AssetList check type, e.g. "Irrigator") or a single
machine: the month they're needed, how many months of workshop time before that, the lead
mechanic and the main jobs. The workshop window is worked back from the month needed.
Machines only ever come from the AssetList, so the planner links to faults, parts and
servicing. Rows are edited by anyone with Workshop access.

  workshop_plan  {id, target_kind: group|machine, target (check type or asset id), label,
                  lead, need_month "YYYY-MM", months (1-6), jobs, updated_by, updated_at}
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import workshop as ws_api

router = APIRouter(prefix="/api/planner")
_db = None


def init(db):
    global _db
    _db = db


def _ym(y, m):
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


def _add(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return _ym(y, m + n)


def _valid_ym(s: str) -> bool:
    try:
        datetime.strptime(s or "", "%Y-%m")
        return True
    except ValueError:
        return False


@router.get("")
async def get_plan():
    now = datetime.now(timezone.utc)
    this = _ym(now.year, now.month)
    months = [_add(this, i) for i in range(12)]
    assets = await ws_api.active_assets()
    groups = {}
    for a in assets:
        g = ws_api.group_key(a)
        groups[g] = groups.get(g, 0) + 1
    machines = sorted(
        [{"id": a.get("id"), "label": f"{a.get('make', '')} {a.get('name', '')}".strip(), "type": ws_api.group_key(a)}
         for a in assets if a.get("id")], key=lambda r: (r["type"].lower(), r["label"].lower()))
    rows = await _db.workshop_plan.find({}, {"_id": 0}).to_list(length=1000)
    for r in rows:
        r["start_month"] = _add(r["need_month"], -int(r.get("months") or 1))
        # due a walk-round: the workshop window opens within the next two months (or has opened)
        r["walkround_due"] = r["start_month"] <= _add(this, 2) and r["need_month"] >= this
        if r.get("target_kind") == "group":
            r["machine_count"] = groups.get(r.get("target"), 0)
        else:
            r["machine_count"] = 1
    rows.sort(key=lambda r: (r["start_month"], r.get("label", "")))
    return {
        "months": months,
        "rows": rows,
        "groups": [{"name": k, "count": v} for k, v in sorted(groups.items(), key=lambda kv: kv[0].lower())],
        "machines": machines,
        "mechanics": [s["name"] for s in await ws_api.workshop_staff()],
    }


class RowIn(BaseModel):
    employee_number: str
    id: Optional[str] = None
    target_kind: str
    target: str
    lead: Optional[str] = ""
    need_month: str
    months: int = 2
    jobs: Optional[str] = ""


@router.post("/rows")
async def save_row(body: RowIn):
    me = await ws_api.who(body.employee_number)
    if body.target_kind not in ("group", "machine"):
        raise HTTPException(400, "Pick a group of machines or one machine.")
    if not _valid_ym(body.need_month):
        raise HTTPException(400, "Pick the month the machines are needed.")
    months = max(1, min(6, int(body.months or 1)))
    if body.target_kind == "group":
        assets = await ws_api.active_assets()
        if not any(ws_api.group_key(a) == body.target for a in assets):
            raise HTTPException(400, "That machine type isn't in the AssetList.")
        label = body.target
    else:
        a = await _db.assets.find_one({"id": body.target, "retired": {"$ne": True}}, {"_id": 0})
        if not a:
            raise HTTPException(400, "That machine isn't in the AssetList.")
        label = f"{a.get('make', '')} {a.get('name', '')}".strip()
    row = {"target_kind": body.target_kind, "target": body.target, "label": label,
           "lead": (body.lead or "").strip(), "need_month": body.need_month, "months": months,
           "jobs": (body.jobs or "").strip(), "updated_by": me["name"],
           "updated_at": datetime.now(timezone.utc).isoformat()}
    rid = body.id or str(uuid.uuid4())
    await _db.workshop_plan.update_one({"id": rid}, {"$set": row, "$setOnInsert": {"id": rid}}, upsert=True)
    return {"ok": True, "id": rid}


@router.delete("/rows/{row_id}")
async def delete_row(row_id: str, employee_number: str):
    await ws_api.who(employee_number)
    await _db.workshop_plan.delete_one({"id": row_id})
    return {"ok": True}
