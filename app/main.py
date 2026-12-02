"""续绣 API：绣框色段录入、机台领针、断线作废与核针续绣。

针号约定：每个绣框的针迹按缝制顺序编为全局针号 1..N，
confirmed_pos 表示"已确认绣好的最后一针"，起绣前为 0，续绣从 confirmed_pos + 1 开始。
"""
from __future__ import annotations

import os
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from .db import connect, init_db, transaction

DEFAULT_DB_PATH = os.environ.get("EMB_DB_PATH", "data/embroidery.db")

# 结算状态（按批）：在绣/待核 → 待结算；完工或核针后 → 已结算；旧批无锁价 → 未计价
SETTLED_STATUSES = ("completed", "verified")


# ---------- 请求模型 ----------

class SegmentIn(BaseModel):
    color: str = Field(min_length=1, description="线色")
    stitch_count: int = Field(gt=0, description="本段针数")


class FrameCreate(BaseModel):
    name: str = Field(min_length=1, description="绣框名称")
    segments: list[SegmentIn] = Field(default_factory=list, description="按缝制顺序排列的色段")


class SegmentsAppend(BaseModel):
    segments: list[SegmentIn] = Field(min_length=1, description="按缝制顺序追加的色段")


class ClaimRequest(BaseModel):
    request_id: str = Field(min_length=1, description="机台请求号（幂等键，重发返回原批）")
    max_stitches: int = Field(gt=0, description="机台单次可绣针数上限")
    machine_id: str | None = Field(default=None, description="机台编号")


class VerifyRequest(BaseModel):
    confirmed_stitch: int = Field(ge=0, description="工人核定的最后绣好的一针；"
                                                  "可填本批内针位或领批前已确认针位")


class PriceEntryIn(BaseModel):
    color: str = Field(min_length=1, description="线色")
    price_li: int = Field(ge=0, description="每针工价，单位厘（非负整数）")


class PriceListCreate(BaseModel):
    entries: list[PriceEntryIn] = Field(min_length=1, description="按线色登记的每针工价（整表）")
    note: str | None = Field(default=None, description="备注（如调价说明）")

    @field_validator("entries")
    @classmethod
    def _no_duplicate_color(cls, v: list[PriceEntryIn]) -> list[PriceEntryIn]:
        colors = [e.color for e in v]
        dup = sorted({c for c in colors if colors.count(c) > 1})
        if dup:
            raise ValueError(f"线色在表内重复登记：{', '.join(dup)}")
        return v


# ---------- 领域工具 ----------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _err(code: int, detail: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=code,
                         detail={"message": detail, **extra} if extra else detail)


def _segment_ranges(segments: list[dict]) -> list[dict]:
    """给色段标上全局针号区间 [from, to]。"""
    pos = 0
    out = []
    for s in segments:
        out.append({**s, "from": pos + 1, "to": pos + s["stitch_count"]})
        pos += s["stitch_count"]
    return out


def _breakdown(ranged: list[dict], start: int, end: int) -> list[dict]:
    """批次区间 [start, end] 跨色段的分解。"""
    parts = []
    for s in ranged:
        lo, hi = max(start, s["from"]), min(end, s["to"])
        if lo <= hi:
            parts.append({"color": s["color"], "from": lo, "to": hi,
                          "stitches": hi - lo + 1})
    return parts


def _yuan(amount_li: int) -> str:
    """厘转元展示：1000 厘 = 1 元，保留三位小数。"""
    return f"{amount_li / 1000:.3f}"


def _get_active_price_list(conn):
    """当前生效价目表；未启用时为 None。"""
    return conn.execute(
        "SELECT * FROM price_lists WHERE status='active'").fetchone()


def _price_list_view(conn, row) -> dict:
    entries = [dict(r) for r in conn.execute(
        "SELECT color, price_li FROM price_entries"
        " WHERE price_list_id=? ORDER BY color", (row["id"],)).fetchall()]
    return {
        "price_list_id": row["id"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "validated_at": row["validated_at"],
        "entries": entries,
    }


def _locked_prices(conn, batch_id: int) -> list[dict]:
    """批次锁定的各色单价（领针时的快照，单位厘）。"""
    return [dict(r) for r in conn.execute(
        "SELECT color, price_li FROM batch_prices WHERE batch_id=? ORDER BY id",
        (batch_id,)).fetchall()]


def _required_colors(ranged: list[dict], start: int, end: int) -> list[str]:
    """批次 [start, end] 实际覆盖到的线色（按缝制顺序、去重）。"""
    seen: dict[str, None] = {}
    for part in _breakdown(ranged, start, end):
        seen.setdefault(part["color"], None)
    return list(seen.keys())


def _batch_wage(conn, batch) -> dict:
    """按批结算工费：确认针数按完工/核针口径计算，单价用批次锁价快照。"""
    ranged = _segment_ranges(_load_segments(conn, batch["frame_id"]))
    locked = _locked_prices(conn, batch["id"])
    base = {
        "batch_id": batch["id"],
        "frame_id": batch["frame_id"],
        "request_id": batch["request_id"],
        "status": batch["status"],
        "price_list_id": batch["price_list_id"],
        "start_stitch": batch["start_stitch"],
        "end_stitch": batch["end_stitch"],
    }

    # 旧卷里的旧批：没有任何工价记录
    if not locked:
        return {**base, "settlement_status": "unpriced",
                "message": "旧批没有工价记录，未计价",
                "lines": [], "total_wage_li": None, "total_wage_yuan": None}

    # 完工或核针前：待结算，暂不计金额
    if batch["status"] not in SETTLED_STATUSES:
        lines = [{
            "color": p["color"], "price_li": p["price_li"],
            "confirmed_stitches": None, "wage_li": None,
        } for p in locked]
        return {**base, "settlement_status": "pending",
                "message": "完工或核针前显示待结算，暂不计工费",
                "lines": lines, "total_wage_li": None, "total_wage_yuan": None}

    # 已结算口径：完工按整批；核针只算首针到核定针位（核定 0 针 → 空区间 → 记零）
    if batch["status"] == "completed":
        eff_end = batch["end_stitch"]
    else:
        eff_end = batch["verified_stitch"]
    eff_start = batch["start_stitch"]
    confirmed_parts = (_breakdown(ranged, eff_start, eff_end)
                       if eff_end >= eff_start else [])
    # 同一线色可能分处多个色段，按色聚合确认针数
    stitches_by_color: dict[str, int] = {}
    for part in confirmed_parts:
        stitches_by_color[part["color"]] = (
            stitches_by_color.get(part["color"], 0) + part["stitches"])

    lines: list[dict] = []
    total = 0
    for p in locked:
        stitches = stitches_by_color.get(p["color"], 0)
        wage = stitches * p["price_li"]
        total += wage
        lines.append({"color": p["color"], "price_li": p["price_li"],
                      "confirmed_stitches": stitches, "wage_li": wage,
                      "wage_yuan": _yuan(wage)})
    return {**base, "settlement_status": "settled",
            "effective_from": eff_start if confirmed_parts else None,
            "effective_to": eff_end if confirmed_parts else None,
            "verified_stitch": batch["verified_stitch"],
            "lines": lines,
            "total_confirmed_stitches": sum(l["confirmed_stitches"] for l in lines),
            "total_wage_li": total, "total_wage_yuan": _yuan(total)}


def _load_segments(conn, frame_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, color, stitch_count FROM segments WHERE frame_id=? ORDER BY seq",
        (frame_id,)).fetchall()
    return [dict(r) for r in rows]


def _get_frame(conn, frame_id: int):
    row = conn.execute("SELECT * FROM frames WHERE id=?", (frame_id,)).fetchone()
    if row is None:
        raise _err(404, f"绣框 {frame_id} 不存在")
    return row


def _get_batch(conn, batch_id: int):
    row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None:
        raise _err(404, f"批次 {batch_id} 不存在")
    return row


def _batch_view(conn, row, *, with_breakdown: bool = True) -> dict:
    view = {
        "batch_id": row["id"],
        "frame_id": row["frame_id"],
        "request_id": row["request_id"],
        "machine_id": row["machine_id"],
        "max_stitches": row["max_stitches"],
        "start_stitch": row["start_stitch"],
        "end_stitch": row["end_stitch"],
        "stitches": row["end_stitch"] - row["start_stitch"] + 1,
        "status": row["status"],
        "verified_stitch": row["verified_stitch"],
        "price_list_id": row["price_list_id"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "voided_at": row["voided_at"],
        "verified_at": row["verified_at"],
    }
    if with_breakdown:
        ranged = _segment_ranges(_load_segments(conn, row["frame_id"]))
        view["color_segments"] = _breakdown(ranged, row["start_stitch"], row["end_stitch"])
    view["locked_prices"] = _locked_prices(conn, row["id"])
    return view


def _pending_ranges(conn, frame_id: int) -> list[dict]:
    """待核范围：已作废未核针的批次区间。"""
    rows = conn.execute(
        "SELECT * FROM batches WHERE frame_id=? AND status='voided' ORDER BY id",
        (frame_id,)).fetchall()
    return [{"batch_id": r["id"],
             "from": r["start_stitch"],
             "to": r["end_stitch"],
             "voided_at": r["voided_at"]} for r in rows]


# ---------- 应用工厂 ----------

def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH
    init_db(path)

    app = FastAPI(
        title="续绣 API",
        version="1.0.0",
        description="绣框色段录入、机台领针、断线作废与核针续绣。演示流程见 README。",
    )

    # ----- 绣框与色段 -----

    @app.post("/frames", status_code=201, tags=["绣框"])
    def create_frame(body: FrameCreate):
        """新建绣框，可随附按缝制顺序排列的色段。"""
        with transaction(path) as conn:
            cur = conn.execute(
                "INSERT INTO frames(name, created_at) VALUES (?, ?)",
                (body.name, _now()))
            frame_id = cur.lastrowid
            for i, seg in enumerate(body.segments, start=1):
                conn.execute(
                    "INSERT INTO segments(frame_id, seq, color, stitch_count)"
                    " VALUES (?, ?, ?, ?)",
                    (frame_id, i, seg.color, seg.stitch_count))
        return {"frame_id": frame_id, "name": body.name, "confirmed_pos": 0}

    @app.post("/frames/{frame_id}/segments", status_code=201, tags=["绣框"])
    def append_segments(frame_id: int, body: SegmentsAppend):
        """按缝制顺序为绣框追加色段（每段填线色和针数）。"""
        with transaction(path) as conn:
            _get_frame(conn, frame_id)
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM segments WHERE frame_id=?",
                (frame_id,)).fetchone()
            seq = row["m"]
            for seg in body.segments:
                seq += 1
                conn.execute(
                    "INSERT INTO segments(frame_id, seq, color, stitch_count)"
                    " VALUES (?, ?, ?, ?)",
                    (frame_id, seq, seg.color, seg.stitch_count))
        return get_frame(frame_id)

    @app.get("/frames", tags=["查询"])
    def list_frames():
        with closing(connect(path)) as conn:
            rows = conn.execute("SELECT id FROM frames ORDER BY id").fetchall()
            return [get_frame(r["id"]) for r in rows]

    @app.get("/frames/{frame_id}", tags=["查询"])
    def get_frame(frame_id: int):
        """绣框详情：色段、总针数、当前针位、状态与待核范围。"""
        with closing(connect(path)) as conn:
            frame = _get_frame(conn, frame_id)
            segments = _load_segments(conn, frame_id)
            ranged = _segment_ranges(segments)
            total = ranged[-1]["to"] if ranged else 0
            confirmed = frame["confirmed_pos"]
            pending = _pending_ranges(conn, frame_id)
            active = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? AND status='active'",
                (frame_id,)).fetchone()
            if pending:
                state = "pending_verification"   # 有待核范围，停发
            elif active is not None:
                state = "sewing"                 # 一批在绣
            elif total > 0 and confirmed >= total:
                state = "finished"
            else:
                state = "idle"
            return {
                "frame_id": frame["id"],
                "name": frame["name"],
                "state": state,
                "confirmed_pos": confirmed,
                "total_stitches": total,
                "next_stitch": confirmed + 1 if confirmed < total else None,
                "active_price_list_id": (_get_active_price_list(conn) or {"id": None})["id"],
                "segments": ranged,
                "active_batch": _batch_view(conn, active) if active else None,
                "pending_verification": pending,
            }

    @app.get("/frames/{frame_id}/pending", tags=["查询"])
    def get_pending(frame_id: int):
        """待核范围：断线作废后尚未核针的批次区间。"""
        with closing(connect(path)) as conn:
            _get_frame(conn, frame_id)
            return {"frame_id": frame_id,
                    "pending_verification": _pending_ranges(conn, frame_id)}

    @app.get("/frames/{frame_id}/batches", tags=["查询"])
    def list_batches(frame_id: int):
        """绣框的领针历史。"""
        with closing(connect(path)) as conn:
            _get_frame(conn, frame_id)
            rows = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? ORDER BY id",
                (frame_id,)).fetchall()
            return [_batch_view(conn, r) for r in rows]

    # ----- 领针 -----

    @app.post("/frames/{frame_id}/batches", status_code=201, tags=["领针"])
    def claim_batch(frame_id: int, body: ClaimRequest, response: Response):
        """机台报针数上限和请求号，领取下一批连续针迹（可跨色段）。

        - 同一请求号重发返回原批；但原批已因断线作废（含已核针）时拒绝。
        - 同一绣框须等当前批完工或核针后才发下一批。
        - 已启用价目表时锁定该批各色当时单价；缺线色工价则指出缺色并退回，
          不生成批次，补价后可用同一请求号再领。
        """
        with transaction(path) as conn:
            # 幂等：请求号已存在 → 返回原批或拒绝
            dup = conn.execute(
                "SELECT * FROM batches WHERE request_id=?",
                (body.request_id,)).fetchone()
            if dup is not None:
                if (dup["frame_id"] != frame_id
                        or dup["max_stitches"] != body.max_stitches
                        or dup["machine_id"] != body.machine_id):
                    raise _err(409, "请求号已被参数不同的领针请求占用",
                               request_id=body.request_id)
                if dup["status"] in ("voided", "verified"):
                    raise _err(409, "该批已因断线作废，领针重发被拒绝",
                               batch_id=dup["id"], status=dup["status"])
                response.status_code = 200  # 原请求重发，返回原批
                return _batch_view(conn, dup)

            frame = _get_frame(conn, frame_id)
            pending = _pending_ranges(conn, frame_id)
            if pending:
                raise _err(409, "存在断线待核范围，须先核针才能再领针",
                           pending_verification=pending)
            active = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? AND status='active'",
                (frame_id,)).fetchone()
            if active is not None:
                raise _err(409, "上一批尚未完工或核针，不能发下一批",
                           active_batch_id=active["id"])

            total = conn.execute(
                "SELECT COALESCE(SUM(stitch_count), 0) AS t FROM segments"
                " WHERE frame_id=?", (frame_id,)).fetchone()["t"]
            confirmed = frame["confirmed_pos"]
            if confirmed >= total:
                raise _err(409, "绣框已全部绣完，无针可领",
                           confirmed_pos=confirmed, total_stitches=total)

            start = confirmed + 1
            end = min(confirmed + body.max_stitches, total)

            # 启用价目表后：本批覆盖到的线色都必须有价，缺色先指出并退回，
            # 不写批次记录，补价后可用同一请求号再领
            active_list = _get_active_price_list(conn)
            price_list_id = None
            locked: list[tuple[str, int]] = []
            if active_list is not None:
                ranged = _segment_ranges(_load_segments(conn, frame_id))
                colors = _required_colors(ranged, start, end)
                priced = {r["color"]: r["price_li"] for r in conn.execute(
                    "SELECT color, price_li FROM price_entries"
                    " WHERE price_list_id=?", (active_list["id"],)).fetchall()}
                missing = [c for c in colors if c not in priced]
                if missing:
                    raise _err(409, "价目表缺线色工价，已退回；补价后可用原请求号再领",
                               request_id=body.request_id, missing_colors=missing)
                price_list_id = active_list["id"]
                locked = [(c, priced[c]) for c in colors]

            cur = conn.execute(
                "INSERT INTO batches(frame_id, request_id, machine_id,"
                " max_stitches, start_stitch, end_stitch, status, price_list_id,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                (frame_id, body.request_id, body.machine_id, body.max_stitches,
                 start, end, price_list_id, _now()))
            batch_id = cur.lastrowid
            for color, price_li in locked:
                conn.execute(
                    "INSERT INTO batch_prices(batch_id, color, price_li)"
                    " VALUES (?, ?, ?)", (batch_id, color, price_li))
            row = conn.execute("SELECT * FROM batches WHERE id=?",
                               (batch_id,)).fetchone()
            return _batch_view(conn, row)

    # ----- 完工 / 断线 / 核针 -----

    @app.post("/batches/{batch_id}/complete", tags=["批次"])
    def complete_batch(batch_id: int):
        """整批完工回报：只推进一次针位；作废批的完工回报拒绝。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] in ("voided", "verified"):
                raise _err(409, "该批已因断线作废，完工回报被拒绝",
                           batch_id=batch_id, status=batch["status"])
            if batch["status"] == "completed":
                frame = _get_frame(conn, batch["frame_id"])
                return {"batch_id": batch_id, "advanced": False,
                        "message": "该批已完工，针位不再重复推进",
                        "confirmed_pos": frame["confirmed_pos"]}
            conn.execute(
                "UPDATE batches SET status='completed', completed_at=? WHERE id=?",
                (_now(), batch_id))
            conn.execute("UPDATE frames SET confirmed_pos=? WHERE id=?",
                         (batch["end_stitch"], batch["frame_id"]))
            return {"batch_id": batch_id, "advanced": True,
                    "confirmed_pos": batch["end_stitch"]}

    @app.post("/batches/{batch_id}/break", tags=["批次"])
    def break_batch(batch_id: int):
        """机台按批号报断线：该批即作废，服务停发并列出待核范围。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] in ("completed", "verified"):
                raise _err(409, "该批已完工/已核针，不能报断线",
                           batch_id=batch_id, status=batch["status"])
            if batch["status"] == "active":
                conn.execute(
                    "UPDATE batches SET status='voided', voided_at=? WHERE id=?",
                    (_now(), batch_id))
            frame = _get_frame(conn, batch["frame_id"])
            return {
                "batch_id": batch_id,
                "status": "voided",
                "message": "批次已作废，该绣框停发新批，等待核针",
                "confirmed_pos": frame["confirmed_pos"],
                "pending_verification": _pending_ranges(conn, batch["frame_id"]),
            }

    @app.post("/batches/{batch_id}/verify", tags=["批次"])
    def verify_batch(batch_id: int, body: VerifyRequest):
        """工人按故障批号核定最后绣好的一针，续绣从后一针开始。"""
        with transaction(path) as conn:
            batch = _get_batch(conn, batch_id)
            if batch["status"] == "verified":
                if batch["verified_stitch"] == body.confirmed_stitch:
                    return {"batch_id": batch_id, "status": "verified",
                            "message": "该批已核针，结果不变",
                            "confirmed_pos": body.confirmed_stitch,
                            "resume_from": body.confirmed_stitch + 1}
                raise _err(409, "该批已核针，不能改为其他针位",
                           verified_stitch=batch["verified_stitch"])
            if batch["status"] != "voided":
                raise _err(409, "只有断线作废的批次才能核针",
                           batch_id=batch_id, status=batch["status"])
            lo, hi = batch["start_stitch"] - 1, batch["end_stitch"]
            if not (lo <= body.confirmed_stitch <= hi):
                raise _err(422, "核定针位须在本批范围内或等于领批前已确认针位",
                           allowed_from=lo, allowed_to=hi)
            conn.execute(
                "UPDATE batches SET status='verified', verified_stitch=?,"
                " verified_at=? WHERE id=?",
                (body.confirmed_stitch, _now(), batch_id))
            conn.execute("UPDATE frames SET confirmed_pos=? WHERE id=?",
                         (body.confirmed_stitch, batch["frame_id"]))
            return {"batch_id": batch_id, "status": "verified",
                    "confirmed_pos": body.confirmed_stitch,
                    "resume_from": body.confirmed_stitch + 1}

    # ----- 价目表 -----

    @app.post("/price-lists", status_code=201, tags=["价目表"])
    def create_price_list(body: PriceListCreate):
        """登记整表工价（按线色，每针工价为非负整数厘）。

        提交后仅生成草稿（draft），处于调价校验期：机台仍按旧表照常领针，
        待校验通过整表生效后才作为新批锁价依据。
        """
        with transaction(path) as conn:
            cur = conn.execute(
                "INSERT INTO price_lists(status, note, created_at)"
                " VALUES ('draft', ?, ?)", (body.note, _now()))
            price_list_id = cur.lastrowid
            for e in body.entries:
                conn.execute(
                    "INSERT INTO price_entries(price_list_id, color, price_li)"
                    " VALUES (?, ?, ?)", (price_list_id, e.color, e.price_li))
            row = conn.execute("SELECT * FROM price_lists WHERE id=?",
                               (price_list_id,)).fetchone()
            return _price_list_view(conn, row)

    @app.post("/price-lists/{price_list_id}/validate", tags=["价目表"])
    def validate_price_list(price_list_id: int):
        """校验通过：草稿整表生效；旧生效表整表转为 superseded（同一事务完成）。"""
        with transaction(path) as conn:
            row = conn.execute("SELECT * FROM price_lists WHERE id=?",
                               (price_list_id,)).fetchone()
            if row is None:
                raise _err(404, f"价目表 {price_list_id} 不存在")
            if row["status"] != "draft":
                raise _err(409, "只有草稿价目表才能校验生效",
                           price_list_id=price_list_id, status=row["status"])
            conn.execute(
                "UPDATE price_lists SET status='superseded' WHERE status='active'")
            conn.execute(
                "UPDATE price_lists SET status='active', validated_at=? WHERE id=?",
                (_now(), price_list_id))
            row = conn.execute("SELECT * FROM price_lists WHERE id=?",
                               (price_list_id,)).fetchone()
            return _price_list_view(conn, row)

    @app.get("/price-lists", tags=["价目表"])
    def list_price_lists():
        """全部价目表（草稿/生效/已被替代），新表在前。"""
        with closing(connect(path)) as conn:
            rows = conn.execute(
                "SELECT * FROM price_lists ORDER BY id DESC").fetchall()
            return [_price_list_view(conn, r) for r in rows]

    @app.get("/price-lists/active", tags=["价目表"])
    def get_active_price_list():
        """当前生效价目表；尚未启用时返回 404。"""
        with closing(connect(path)) as conn:
            row = _get_active_price_list(conn)
            if row is None:
                raise _err(404, "尚未启用任何价目表，领针不锁价、批次工费未计价")
            return _price_list_view(conn, row)

    @app.get("/price-lists/{price_list_id}", tags=["价目表"])
    def get_price_list(price_list_id: int):
        """按号查价目表（含草稿与历史表）。"""
        with closing(connect(path)) as conn:
            row = conn.execute("SELECT * FROM price_lists WHERE id=?",
                               (price_list_id,)).fetchone()
            if row is None:
                raise _err(404, f"价目表 {price_list_id} 不存在")
            return _price_list_view(conn, row)

    # ----- 工费结算 -----

    @app.get("/batches/{batch_id}/wage", tags=["工费"])
    def get_batch_wage(batch_id: int):
        """按批号查工费：各色确认针数、锁定单价与总工费。

        - 在绣/待核批显示「待结算」，只列锁定单价，暂不计金额；
        - 完工批按整批计；断线核针批只算本批首针到核定针位的部分，
          核定一针未绣好则总工费记零；
        - 沿用旧 SQLite 卷、没有锁价记录的旧批显示「未计价」。
        金额单位为厘，同时给出元（1000 厘 = 1 元）。
        """
        with closing(connect(path)) as conn:
            batch = _get_batch(conn, batch_id)
            return _batch_wage(conn, batch)

    @app.get("/frames/{frame_id}/wages", tags=["工费"])
    def list_frame_wages(frame_id: int):
        """绣框下各批工费一览（含待结算与未计价的旧批）。"""
        with closing(connect(path)) as conn:
            _get_frame(conn, frame_id)
            rows = conn.execute(
                "SELECT * FROM batches WHERE frame_id=? ORDER BY id",
                (frame_id,)).fetchall()
            return [_batch_wage(conn, r) for r in rows]

    return app


app = create_app()
