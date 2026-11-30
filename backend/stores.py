"""Stores (v8.2): parts, QR shelf labels, scan-to-take, usage review.

  parts         {id, name, part_no, bin, qty, min_qty, active, created_at, created_by}
  stock_moves   {id, part_id, part_name, part_no, kind: take|receive|adjust, qty (+ in, - out),
                 asset_id, machine, machine_make, machine_model, machine_type,
                 employee_number, who, at, note}

A part's shelf label is a QR code reading PART:<id>. Scanning it anywhere in the app (home
page, daily check or Workshop) opens "Take a part": how many, which machine (AssetList only),
booked to whoever is signed in. Anyone signed in can take; adding parts, booking stock in
and editing needs Workshop access.
"""
import io
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

import qrcode
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import workshop as ws_api

router = APIRouter(prefix="/api/stores")
_db = None
USAGE_DAYS = 90


def init(db):
    global _db
    _db = db


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


async def _usage(since_iso: str) -> dict:
    """Units taken per part since a date."""
    out = {}
    async for m in _db.stock_moves.find({"kind": "take", "at": {"$gte": since_iso}}, {"_id": 0, "part_id": 1, "qty": 1}):
        out[m["part_id"]] = out.get(m["part_id"], 0) + abs(_int(m.get("qty")))
    return out


def _decorate(p: dict, used: int) -> dict:
    per_week = used / (USAGE_DAYS / 7)
    qty, mn = _int(p.get("qty")), _int(p.get("min_qty"))
    weeks = None if per_week <= 0 else round(qty / per_week, 1)
    if qty <= mn:
        status = "reorder"
    elif weeks is not None and weeks <= 6:
        status = "low"
    else:
        status = "ok"
    return {**p, "qty": qty, "min_qty": mn, "used_90": used, "per_week": round(per_week, 2),
            "weeks_left": weeks, "status": status}


# ---------------------------------------------------------------- parts
@router.get("/parts")
async def list_parts():
    since = (datetime.now(timezone.utc) - timedelta(days=USAGE_DAYS)).isoformat()
    used = await _usage(since)
    parts = await _db.parts.find({"active": {"$ne": False}}, {"_id": 0}).to_list(length=20000)
    rows = [_decorate(p, used.get(p["id"], 0)) for p in parts]
    order = {"reorder": 0, "low": 1, "ok": 2}
    rows.sort(key=lambda r: (order[r["status"]], (r.get("name") or "").lower()))
    return {"parts": rows, "counts": {k: sum(1 for r in rows if r["status"] == k) for k in order}}


@router.get("/parts/{part_id}")
async def get_part(part_id: str):
    p = await _db.parts.find_one({"id": part_id}, {"_id": 0})
    if not p or p.get("active") is False:
        raise HTTPException(404, "That part isn't in stores (it may have been removed)")
    since = (datetime.now(timezone.utc) - timedelta(days=USAGE_DAYS)).isoformat()
    used = (await _usage(since)).get(part_id, 0)
    moves = await _db.stock_moves.find({"part_id": part_id}, {"_id": 0}).sort("at", -1).to_list(length=50)
    return {"part": _decorate(p, used), "moves": moves}


class PartIn(BaseModel):
    employee_number: str
    name: str
    part_no: Optional[str] = ""
    bin: Optional[str] = ""
    qty: Optional[float] = 0
    min_qty: Optional[float] = 0


@router.post("/parts")
async def add_part(body: PartIn):
    me = await ws_api.who(body.employee_number)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "Give the part a name.")
    if not (body.bin or "").strip():
        raise HTTPException(400, "Say which shelf or bin it lives in.")
    p = {"id": str(uuid.uuid4())[:8], "name": name, "part_no": (body.part_no or "").strip(),
         "bin": body.bin.strip(), "qty": max(0, _int(body.qty)), "min_qty": max(0, _int(body.min_qty)),
         "active": True, "created_at": now_iso(), "created_by": me["name"]}
    while await _db.parts.find_one({"id": p["id"]}):
        p["id"] = str(uuid.uuid4())[:8]
    await _db.parts.insert_one(dict(p))
    if p["qty"]:
        await _move(p, "receive", p["qty"], me, note="Opening stock")
    return {"part": p}


class PartEdit(BaseModel):
    employee_number: str
    name: Optional[str] = None
    part_no: Optional[str] = None
    bin: Optional[str] = None
    min_qty: Optional[float] = None
    active: Optional[bool] = None


@router.put("/parts/{part_id}")
async def edit_part(part_id: str, body: PartEdit):
    await ws_api.who(body.employee_number)
    upd = {}
    for k in ("name", "part_no", "bin"):
        v = getattr(body, k)
        if v is not None:
            upd[k] = v.strip()
    if body.min_qty is not None:
        upd["min_qty"] = max(0, _int(body.min_qty))
    if body.active is not None:
        upd["active"] = bool(body.active)
    if upd.get("name") == "":
        raise HTTPException(400, "A part needs a name.")
    r = await _db.parts.update_one({"id": part_id}, {"$set": upd})
    if not r.matched_count:
        raise HTTPException(404, "Part not found")
    return {"ok": True}


class QtyIn(BaseModel):
    employee_number: str
    qty: float
    note: Optional[str] = ""


@router.post("/parts/{part_id}/receive")
async def receive(part_id: str, body: QtyIn):
    """Book stock in (a delivery arrived)."""
    me = await ws_api.who(body.employee_number)
    q = _int(body.qty)
    if q < 1:
        raise HTTPException(400, "How many came in?")
    p = await _db.parts.find_one({"id": part_id}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Part not found")
    await _db.parts.update_one({"id": part_id}, {"$inc": {"qty": q}})
    await _move(p, "receive", q, me, note=body.note)
    return {"ok": True, "qty": _int(p.get("qty")) + q}


@router.post("/parts/{part_id}/count")
async def stock_count(part_id: str, body: QtyIn):
    """Set the stock to what's actually on the shelf (stocktake). Logged as an adjustment."""
    me = await ws_api.who(body.employee_number)
    q = max(0, _int(body.qty))
    p = await _db.parts.find_one({"id": part_id}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Part not found")
    diff = q - _int(p.get("qty"))
    await _db.parts.update_one({"id": part_id}, {"$set": {"qty": q}})
    if diff:
        await _move(p, "adjust", diff, me, note=body.note or "Stock count")
    return {"ok": True, "qty": q}


async def _move(p: dict, kind: str, qty: int, me: dict, asset: Optional[dict] = None, note: str = ""):
    m = {"id": str(uuid.uuid4()), "part_id": p["id"], "part_name": p.get("name"), "part_no": p.get("part_no"),
         "kind": kind, "qty": qty, "employee_number": me.get("employee_number"), "who": me.get("name"),
         "at": now_iso(), "note": (note or "").strip()}
    if asset:
        m.update({"asset_id": asset.get("id"), "machine": f"{asset.get('make', '')} {asset.get('name', '')}".strip(),
                  "machine_make": asset.get("make"), "machine_model": asset.get("name"),
                  "machine_type": ws_api.group_key(asset)})
    await _db.stock_moves.insert_one(dict(m))
    return m


class TakeIn(BaseModel):
    employee_number: str
    part_id: str
    qty: float
    asset_id: str
    note: Optional[str] = ""


@router.post("/take")
async def take(body: TakeIn):
    """Anyone signed in: took N of a part for a machine."""
    me = await ws_api.who(body.employee_number, need_workshop=False)
    q = _int(body.qty)
    if q < 1:
        raise HTTPException(400, "How many did you take?")
    p = await _db.parts.find_one({"id": body.part_id}, {"_id": 0})
    if not p or p.get("active") is False:
        raise HTTPException(404, "That part isn't in stores")
    asset = await _db.assets.find_one({"id": body.asset_id, "retired": {"$ne": True}}, {"_id": 0})
    if not asset:
        raise HTTPException(400, "Pick the machine it's going on (from the AssetList).")
    left = _int(p.get("qty")) - q
    await _db.parts.update_one({"id": p["id"]}, {"$set": {"qty": max(0, left)}})
    await _move(p, "take", -q, me, asset=asset, note=body.note)
    return {"ok": True, "left": max(0, left), "short": left < 0,
            "machine": f"{asset.get('make', '')} {asset.get('name', '')}".strip()}


@router.get("/label/{part_id}.png")
async def label_png(part_id: str):
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(f"PART:{part_id}")
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@router.get("/machines")
async def machines():
    """AssetList machines to book parts to."""
    rows = [{"id": a.get("id"), "make": a.get("make"), "name": a.get("name"), "type": ws_api.group_key(a)}
            for a in await ws_api.active_assets() if a.get("id")]
    return sorted(rows, key=lambda r: (r["type"].lower(), (r["make"] or "").lower(), (r["name"] or "").lower()))


@router.get("/shortages")
async def shortages():
    data = await list_parts()
    return [p for p in data["parts"] if p["status"] == "reorder"]


# ---------------------------------------------------------------- review
@router.get("/review")
async def review(asset_id: Optional[str] = None, days: int = 365):
    """Parts taken, by machine. Without asset_id: the list of machines with totals."""
    since = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).isoformat()
    q = {"kind": "take", "at": {"$gte": since}}
    if asset_id:
        q["asset_id"] = asset_id
        moves = await _db.stock_moves.find(q, {"_id": 0}).sort("at", -1).to_list(length=5000)
        totals = {}
        for m in moves:
            k = m.get("part_id")
            t = totals.setdefault(k, {"part_id": k, "part_name": m.get("part_name"), "part_no": m.get("part_no"), "qty": 0})
            t["qty"] += abs(_int(m.get("qty")))
        return {"moves": moves, "totals": sorted(totals.values(), key=lambda t: -t["qty"]),
                "units": sum(t["qty"] for t in totals.values())}
    out = {}
    async for m in _db.stock_moves.find(q, {"_id": 0}):
        k = m.get("asset_id")
        r = out.setdefault(k, {"asset_id": k, "machine": m.get("machine"), "machine_type": m.get("machine_type"),
                               "units": 0, "takes": 0, "last": ""})
        r["units"] += abs(_int(m.get("qty")))
        r["takes"] += 1
        r["last"] = max(r["last"], m.get("at") or "")
    return {"machines": sorted(out.values(), key=lambda r: r["last"], reverse=True)}
