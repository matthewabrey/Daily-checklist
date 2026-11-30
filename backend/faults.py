"""Faults (v7.9): urgency, the workshop login banner, Seen + plan, and off-road.

Builds on the existing Repairs Needed flow. A "repair" is still an unsatisfactory item on a
check (id "<checklist id>-<item index>") or a GENERAL REPAIR record ("<checklist id>-general"),
and its state still lives in db.repair_status. This adds to that record:

  urgency      on the check item itself: "urgent" | "middle" | "low" (set by whoever reports it)
  off_road     on the check item when reported; repair_status.off_road overrides it once set
  seen_by / seen_at / plan / plan_note / due_date    written when someone with Workshop
               access marks it seen (this also sets the existing `acknowledged` flag, so the
               repair moves to Repairs Due exactly as before)
  back_on_road_by / back_on_road_at    written when the repair is completed with a photo

Banner: shown to everyone with Workshop Control = yes (or admin) while there are faults nobody
has marked seen. Each person's Acknowledge (db.fault_banner_acks) hides it for them until a
newer fault arrives.
"""
import re
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import workshop as ws_api  # who() and pretty(); `ws` is openpyxl elsewhere, so not that name

router = APIRouter(prefix="/api/faults")
_db = None
_on_change = None

URGENCY = {"urgent": "Urgent", "middle": "Middle", "low": "Not urgent"}
URG_ORDER = {"urgent": 0, "middle": 1, "low": 2}
PLANS = {"off": "Fix before it goes out", "date": "Fix by a date", "service": "At next service"}
BANNER_DAYS = 30
NO_PHOTOS = {"_id": 0, "checklist_items.photos": 0, "workshop_photos": 0}


def init(db, on_change=None):
    global _db, _on_change
    _db = db
    _on_change = on_change


def now_iso():
    return datetime.now(timezone.utc).isoformat()


async def _changed():
    if _on_change:
        try:
            await _on_change()
        except Exception:
            pass


def general_urgency(notes: str) -> str:
    t = (notes or "").lower()
    if "stopped machine" in t:
        return "urgent"
    if "asap" in t:
        return "middle"
    if "not urgent" in t:
        return "low"
    return "middle"


def general_text(notes: str) -> str:
    t = re.sub(r"Urgency Level:\s*[^\n]+\n?", "", notes or "")
    t = t.replace("GENERAL REPAIR REPORT:", "")
    if "Problem Description:" in t:
        t = t.split("Problem Description:", 1)[1]
    return " ".join(t.split()).strip()


def _off(item_flag, status: dict) -> bool:
    if status.get("completed"):
        return False
    if "off_road" in status:
        return bool(status["off_road"])
    return bool(item_flag)


def _row(c: dict, rid: str, item: str, notes: str, urgency: str, item_off, st: dict, mtype: str = "") -> dict:
    return {
        "id": rid,
        "machine_type": mtype,
        "machine": f"{c.get('machine_make', '')} {c.get('machine_model', '')}".strip(),
        "machine_make": c.get("machine_make"),
        "machine_model": c.get("machine_model"),
        "item": item,
        "notes": notes or "",
        "urgency": urgency if urgency in URGENCY else "middle",
        "urgency_label": URGENCY.get(urgency, "Middle"),
        "off_road": _off(item_off, st),
        "reported_by": ws_api.pretty(c.get("staff_name")),
        "reported_at": str(c.get("completed_at") or ""),
        "acknowledged": bool(st.get("acknowledged")),
        "completed": bool(st.get("completed")),
        "seen_by": st.get("seen_by"),
        "plan": st.get("plan"),
        "plan_label": PLANS.get(st.get("plan") or ""),
        "plan_note": st.get("plan_note"),
        "due_date": st.get("due_date"),
    }


async def _type_finder():
    """Machine type (AssetList check type, e.g. "Irrigator") for a check's make + name."""
    by_make = {}
    for a in await ws_api.active_assets():
        by_make.setdefault((a.get("make") or "").strip().lower(), []).append(a)
    cache = {}

    def find(make, model):
        k = (make or "", model or "")
        if k not in cache:
            a = ws_api.match_asset(make, model, by_make)
            cache[k] = ws_api.group_key(a) if a else (make or "Other").strip()
        return cache[k]
    return find


async def faults_from(query: dict, limit=3000) -> list:
    docs = await _db.checklists.find(query, NO_PHOTOS).sort("completed_at", -1).to_list(length=limit)
    statuses = {s["repair_id"]: s for s in await _db.repair_status.find({}, {"_id": 0}).to_list(length=50000)}
    type_of = await _type_finder()
    out = []
    for c in docs:
        mtype = type_of(c.get("machine_make"), c.get("machine_model"))
        if c.get("check_type") == "GENERAL REPAIR":
            rid = f"{c['id']}-general"
            notes = c.get("workshop_notes") or ""
            out.append(_row(c, rid, "General Equipment Issue", general_text(notes), general_urgency(notes),
                            False, statuses.get(rid, {}), mtype))
            continue
        for i, it in enumerate(c.get("checklist_items") or []):
            if it.get("status") != "unsatisfactory":
                continue
            rid = f"{c['id']}-{i}"
            out.append(_row(c, rid, it.get("item"), it.get("notes"), it.get("urgency") or "middle",
                            it.get("off_road"), statuses.get(rid, {}), mtype))
    return out


def _fault_query(since_iso: Optional[str] = None) -> dict:
    q = {"$or": [{"check_type": "GENERAL REPAIR"}, {"checklist_items.status": "unsatisfactory"}]}
    if since_iso:
        # completed_at is an ISO STRING on every checklist: compare strings, never datetimes
        q = {"$and": [q, {"completed_at": {"$gte": since_iso}}]}
    return q


def _sort(rows):
    """Urgent first, newest first within each urgency."""
    rows = sorted(rows, key=lambda r: r["reported_at"] or "", reverse=True)
    return sorted(rows, key=lambda r: URG_ORDER.get(r["urgency"], 1))


async def repair_off_road(repair_id: str) -> bool:
    """Is this repair currently keeping its machine off the road?"""
    st = await _db.repair_status.find_one({"repair_id": repair_id}, {"_id": 0}) or {}
    if st.get("completed"):
        return False
    if "off_road" in st:
        return bool(st["off_road"])
    cid, _, idx = repair_id.rpartition("-")
    if idx == "general" or not idx.isdigit():
        return False
    c = await _db.checklists.find_one({"id": cid}, {"_id": 0, "checklist_items.off_road": 1})
    items = (c or {}).get("checklist_items") or []
    i = int(idx)
    return bool(i < len(items) and items[i].get("off_road"))


async def mark_back_on_road(repair_id: str, employee_number: Optional[str]):
    name = None
    if employee_number:
        s = await _db.staff.find_one({"employee_number": str(employee_number).strip()}, {"_id": 0, "name": 1})
        name = ws_api.pretty((s or {}).get("name")) or None
    await _db.repair_status.update_one(
        {"repair_id": repair_id},
        {"$set": {"off_road": False, "back_on_road_at": now_iso(), "back_on_road_by": name}},
        upsert=True)


# ---------------------------------------------------------------- banner
@router.get("/banner")
async def banner(employee_number: str):
    s = await _db.staff.find_one({"employee_number": str(employee_number or "").strip()}, {"_id": 0})
    if not s or not ((s.get("workshop_control") or "").lower() == "yes" or (s.get("admin_control") or "").lower() == "yes"):
        return {"show": False, "items": []}
    since = (datetime.now(timezone.utc) - timedelta(days=BANNER_DAYS)).isoformat()
    rows = [r for r in await faults_from(_fault_query(since)) if not r["acknowledged"] and not r["completed"]]
    ack = await _db.fault_banner_acks.find_one({"employee_number": s["employee_number"]}, {"_id": 0}) or {}
    acked_at = ack.get("acked_at") or ""
    newest = max((r["reported_at"] for r in rows), default="")
    rows = _sort(rows)
    return {
        "show": bool(rows) and newest > acked_at,
        "count": len(rows),
        "urgent": sum(1 for r in rows if r["urgency"] == "urgent"),
        "off_road": sum(1 for r in rows if r["off_road"]),
        "items": rows[:8],
    }


class EmpIn(BaseModel):
    employee_number: str


@router.post("/banner/ack")
async def banner_ack(body: EmpIn):
    me = await ws_api.who(body.employee_number)
    await _db.fault_banner_acks.update_one(
        {"employee_number": me["employee_number"]},
        {"$set": {"employee_number": me["employee_number"], "name": me["name"], "acked_at": now_iso()}},
        upsert=True)
    return {"ok": True}


# ---------------------------------------------------------------- seen + plan
class SeenIn(BaseModel):
    repair_id: str
    employee_number: str
    plan: str
    note: str
    due_date: Optional[str] = None


@router.post("/seen")
async def seen(body: SeenIn):
    me = await ws_api.who(body.employee_number)
    note = (body.note or "").strip()
    if not note:
        raise HTTPException(400, "Say what you're going to do.")
    if body.plan not in PLANS:
        raise HTTPException(400, "Pick when it will be fixed.")
    text = f"Seen: {PLANS[body.plan]}"
    if body.plan == "date" and body.due_date:
        text += f" (by {body.due_date})"
    text += f". {note}"
    await _db.repair_status.update_one(
        {"repair_id": body.repair_id},
        {"$set": {"repair_id": body.repair_id, "acknowledged": True, "acknowledged_at": now_iso(),
                  "seen_by": me["name"], "seen_at": now_iso(), "plan": body.plan, "plan_note": note,
                  "due_date": body.due_date if body.plan == "date" else None},
         "$push": {"progress_notes": {"text": text, "author": me["name"], "date": now_iso()}},
         "$setOnInsert": {"completed": False}},
        upsert=True)
    await _changed()
    return {"ok": True, "seen_by": me["name"]}


# ---------------------------------------------------------------- off-road
class OffRoadIn(BaseModel):
    repair_id: str
    employee_number: str


@router.post("/off-road")
async def take_off_road(body: OffRoadIn):
    """Anyone can take a machine off the road."""
    me = await ws_api.who(body.employee_number, need_workshop=False)
    await _db.repair_status.update_one(
        {"repair_id": body.repair_id},
        {"$set": {"repair_id": body.repair_id, "off_road": True, "off_road_by": me["name"], "off_road_at": now_iso()},
         "$push": {"progress_notes": {"text": "Taken off the road", "author": me["name"], "date": now_iso()}},
         "$setOnInsert": {"acknowledged": False, "completed": False}},
        upsert=True)
    await _changed()
    return {"ok": True}


@router.get("/off-road")
async def off_road(make: Optional[str] = None, model: Optional[str] = None):
    """Machines currently off the road (optionally just one machine, for the daily check)."""
    q = _fault_query()
    if make and model:
        q = {"$and": [q, {"machine_make": make, "machine_model": model}]}
    rows = [r for r in await faults_from(q) if r["off_road"]]
    return {"items": _sort(rows)}


# ---------------------------------------------------------------- Workshop "Today" board (v8.0)
BOARD_DAYS = 365


@router.get("/board")
async def board():
    """Every open fault, grouped the way the Workshop Today board shows them."""
    since = (datetime.now(timezone.utc) - timedelta(days=BOARD_DAYS)).isoformat()
    rows = [r for r in await faults_from(_fault_query(since), limit=5000) if not r["completed"]]
    groups = {"new": [], "off": [], "date": [], "service": [], "older": []}
    for r in rows:
        if r["off_road"]:
            groups["off"].append(r)
        elif not r["acknowledged"]:
            groups["new"].append(r)
        elif r["plan"] in ("date", "service"):
            groups[r["plan"]].append(r)
        elif r["plan"] == "off":
            groups["off"].append(r)   # planned as "before it goes out" though not flagged off-road
        else:
            groups["older"].append(r)  # acknowledged before v7.9, or cleared as backlog: no plan
    for k in ("new", "off", "service", "older"):
        groups[k] = _sort(groups[k])
    groups["date"] = sorted(groups["date"], key=lambda r: r.get("due_date") or "9999")
    return {
        "counts": {k: len(v) for k, v in groups.items()},
        "groups": groups,
        "types": sorted({r["machine_type"] for r in rows if r["machine_type"]}),
    }


class PlanBulkIn(BaseModel):
    employee_number: str
    repair_ids: list
    plan: str
    note: Optional[str] = ""
    due_date: Optional[str] = None


@router.post("/plan-bulk")
async def plan_bulk(body: PlanBulkIn):
    """Set the same plan on many faults at once (e.g. every irrigator: fix by 15 Mar).
    Marks them seen too. Off-road faults are left alone: they need fixing first."""
    me = await ws_api.who(body.employee_number)
    if body.plan not in PLANS:
        raise HTTPException(400, "Pick when they will be fixed.")
    if body.plan == "date" and not body.due_date:
        raise HTTPException(400, "Pick the date they will be fixed by.")
    ids = [str(i) for i in body.repair_ids if i][:2000]
    skipped = 0
    stamp = now_iso()
    note = (body.note or "").strip()
    text = f"Planned: {PLANS[body.plan]}" + (f" (by {body.due_date})" if body.plan == "date" else "") + (f". {note}" if note else "")
    done = 0
    for rid in ids:
        if await repair_off_road(rid):
            skipped += 1
            continue
        await _db.repair_status.update_one(
            {"repair_id": rid},
            {"$set": {"repair_id": rid, "acknowledged": True, "seen_by": me["name"], "seen_at": stamp,
                      "plan": body.plan, "plan_note": note or None,
                      "due_date": body.due_date if body.plan == "date" else None},
             "$push": {"progress_notes": {"text": text, "author": me["name"], "date": stamp}},
             "$setOnInsert": {"completed": False, "acknowledged_at": stamp}},
            upsert=True)
        done += 1
    await _changed()
    return {"ok": True, "updated": done, "skipped_off_road": skipped}


class BacklogIn(BaseModel):
    employee_number: str


@router.post("/clear-backlog")
async def clear_backlog(body: BacklogIn):
    """One-off (admin): mark every unseen fault reported before today as seen, so the
    banner starts fresh. They stay open in Repairs Due to be completed."""
    s = await _db.staff.find_one({"employee_number": str(body.employee_number or "").strip()}, {"_id": 0})
    if not s or (s.get("admin_control") or "").lower() != "yes":
        raise HTTPException(403, "Admin access is needed to clear the backlog.")
    name = ws_api.pretty(s.get("name"))
    try:
        from zoneinfo import ZoneInfo
        uk_midnight = datetime.now(ZoneInfo("Europe/London")).replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = uk_midnight.astimezone(timezone.utc).isoformat()
    except Exception:
        cutoff = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    rows = [r for r in await faults_from(_fault_query(), limit=20000)
            if not r["acknowledged"] and not r["completed"] and (r["reported_at"] or "") < cutoff]
    stamp = now_iso()
    label = datetime.now(timezone.utc).strftime("%d %b %Y")
    for r in rows:
        await _db.repair_status.update_one(
            {"repair_id": r["id"]},
            {"$set": {"repair_id": r["id"], "acknowledged": True, "acknowledged_at": stamp,
                      "seen_by": name, "seen_at": stamp, "backlog_cleared": True},
             "$push": {"progress_notes": {"text": f"Backlog cleared on {label} (reported before the new fault system)",
                                          "author": name, "date": stamp}},
             "$setOnInsert": {"completed": False}},
            upsert=True)
    await _changed()
    return {"ok": True, "cleared": len(rows)}
