"""发车核验领域服务：箱级核查、复验结论、装货确认占用与电子运单快照。

业务背景
--------
仓库已有 ``cargo_audit`` 模块的批次级装货核查记录，但派车需要箱号粒度的
发车核验入口。本模块以“箱号（原编号）”为主线维护：

* 每只箱件的初检 / 复验结论（append-only，复验与重包都不改变原箱号）；
* 发车核验视图（出场核验单）：按车次（车辆）呈现本次可装箱号与待复验余量，
  并按批次列出可派车箱件及复验结论；
* 装货确认：原子占用箱号，``confirm_ref`` 为幂等键（司机断线重投返回原记录，
  原车次占用量不变）；已被一个车次占用的箱号不能再分给另一车次；
* 电子运单登记 / 补录：把“运走时的箱号名单 + 实际核查结果”冻结为快照，
  之后任何复验结论变化都不会改写该批货的历史。

存储沿用 ``dispatch_feature`` 的独立 SQLite 模式，路径由 ``DEPARTURE_DB``
覆盖（测试使用临时库），默认 ``runtime/departure.sqlite3``。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

DB_ENV = "DEPARTURE_DB"
DEFAULT_DB_PATH = "runtime/departure.sqlite3"

# 核查结论（中文枚举值即对外契约的一部分）
PASS = "通过"
FAIL = "不通过"
PASS_ALIASES = {"通过", "合格", "包装合格", "合格通过", "核查通过", "pass", "passed", "ok"}
FAIL_ALIASES = {"不通过", "不合格", "复验失败", "核查不通过", "fail", "failed", "reject"}

KIND_INITIAL = "初检"
KIND_RECHECK = "复验"

TRIP_AT_DOCK = "在台待装"
TRIP_LOADING = "装货确认中"
TRIP_CONFIRMED = "已确认"
TRIP_DEPARTED = "已驶离"
TRIP_STATUSES = [TRIP_AT_DOCK, TRIP_LOADING, TRIP_CONFIRMED, TRIP_DEPARTED]

RECORD_REGISTER = "登记"
RECORD_SUPPLEMENT = "补录"

# 箱件当前业务状态（由最新一条核查结论推导）
STATE_UNCHECKED = "待核查"
STATE_LOADABLE = "可装"
STATE_PENDING_RECHECK = "待复验"
STATE_RECHECK_FAILED = "复验不通过"


class DepartureVerifyError(Exception):
    """业务规则冲突；``status`` 为建议 HTTP 状态码，``code`` 为机器可读错误码。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 409,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_conclusion(value: str | None) -> str:
    """把“合格/通过/pass”等写法归一为 通过 / 不通过。"""
    text = str(value or "").strip()
    if not text:
        raise DepartureVerifyError("CONCLUSION_REQUIRED", "核查结论不能为空", status=422)
    if text in PASS_ALIASES:
        return PASS
    if text in FAIL_ALIASES:
        return FAIL
    raise DepartureVerifyError(
        "CONCLUSION_INVALID",
        f"核查结论必须为「{PASS}」或「{FAIL}」（也可写 合格/不合格），收到：{text}",
        status=422,
    )


def _uid(prefix: str) -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:8].upper()}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _loads(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS trips (
    trip_no TEXT PRIMARY KEY,
    vehicle_no TEXT NOT NULL,
    carrier TEXT,
    driver TEXT,
    dock TEXT,
    status TEXT NOT NULL DEFAULT '在台待装',
    created_at TEXT NOT NULL,
    departed_at TEXT
);
CREATE TABLE IF NOT EXISTS batches (
    batch_no TEXT PRIMARY KEY,
    batch_name TEXT,
    trip_no TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS boxes (
    box_no TEXT PRIMARY KEY,
    batch_no TEXT NOT NULL,
    cargo_name TEXT,
    repacked_by TEXT,
    repacked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_no TEXT NOT NULL,
    batch_no TEXT,
    kind TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 1,
    conclusion TEXT NOT NULL,
    packaging TEXT,
    reason TEXT,
    inspector TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inspections_box ON inspections(box_no, id);
CREATE TABLE IF NOT EXISTS occupancies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    box_no TEXT UNIQUE NOT NULL,
    trip_no TEXT NOT NULL,
    vehicle_no TEXT NOT NULL,
    confirm_ref TEXT NOT NULL,
    pass_inspection_id INTEGER NOT NULL,
    batch_no TEXT,
    occupied_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_occupancies_trip ON occupancies(trip_no, id);
CREATE TABLE IF NOT EXISTS confirmations (
    confirm_ref TEXT PRIMARY KEY,
    trip_no TEXT NOT NULL,
    vehicle_no TEXT NOT NULL,
    submitter TEXT,
    channel TEXT,
    box_numbers TEXT NOT NULL,
    box_count INTEGER NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '已确认',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confirmations_trip ON confirmations(trip_no);
CREATE TABLE IF NOT EXISTS dispatch_orders (
    dispatch_no TEXT PRIMARY KEY,
    order_no TEXT UNIQUE NOT NULL,
    trip_no TEXT NOT NULL,
    vehicle_no TEXT NOT NULL,
    carrier TEXT,
    based_on TEXT,
    status TEXT NOT NULL DEFAULT '已下发',
    box_numbers TEXT NOT NULL,
    box_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_trip ON dispatch_orders(trip_no);
CREATE TABLE IF NOT EXISTS waybills (
    waybill_no TEXT PRIMARY KEY,
    trip_no TEXT UNIQUE NOT NULL,
    dispatch_no TEXT,
    vehicle_no TEXT,
    carrier TEXT,
    record_type TEXT NOT NULL DEFAULT '登记',
    transport_time TEXT,
    actual_loading_time TEXT,
    cargo_snapshot TEXT NOT NULL,
    box_numbers TEXT NOT NULL,
    box_count INTEGER NOT NULL,
    source_confirm_refs TEXT,
    created_at TEXT NOT NULL,
    snapshot_at TEXT NOT NULL
);
"""


class DepartureVerifyService:
    """发车核验 / 装货确认 / 运单快照领域服务（线程安全：每次调用独立连接）。"""

    # ── 持久化基础设施 ──────────────────────────────────────────────

    def db_path(self) -> Path:
        return Path(os.environ.get(DB_ENV, DEFAULT_DB_PATH))

    @contextmanager
    def connect(self) -> Iterable[sqlite3.Connection]:
        path = self.db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterable[sqlite3.Connection]:
        """BEGIN IMMEDIATE：并发写串行化，占用判定与插入在同一原子事务内。"""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ── 演示场景种子（36 合格 + 4 重包待复验 + 20 余货） ───────────

    def seed_demo_scenario(self, *, reset: bool = False) -> dict[str, Any]:
        """写入任务场景：原车 T1 两批核查（36 箱合格 / 4 箱重包待复验），
        以及供第二辆车申请的 20 箱余货批次。幂等：已有箱件时不重复写入。"""
        with self.transaction() as conn:
            existing = conn.execute("SELECT COUNT(*) AS n FROM boxes").fetchone()["n"]
            if existing and not reset:
                return {
                    "seeded": False,
                    "boxes": existing,
                    "trips": conn.execute("SELECT COUNT(*) AS n FROM trips").fetchone()["n"],
                    "message": "场景数据已存在，跳过播种",
                }
            if reset:
                for table in (
                    "waybills",
                    "dispatch_orders",
                    "confirmations",
                    "occupancies",
                    "inspections",
                    "boxes",
                    "batches",
                    "trips",
                ):
                    conn.execute(f"DELETE FROM {table}")

            t0 = "2026-12-02 08:00:00"
            conn.execute(
                "INSERT INTO trips(trip_no,vehicle_no,carrier,driver,dock,status,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                ("TRIP-20261202-YC01", "沪D88001", "快捷货运", "王建国", "2号货台",
                 TRIP_AT_DOCK, t0),
            )
            conn.execute(
                "INSERT INTO batches(batch_no,batch_name,trip_no,created_at) VALUES(?,?,?,?)",
                ("PC-20261202-A", "原车第一批：36箱包装核查合格", "TRIP-20261202-YC01", t0),
            )
            conn.execute(
                "INSERT INTO batches(batch_no,batch_name,trip_no,created_at) VALUES(?,?,?,?)",
                ("PC-20261202-B", "原车第二批：4箱破箱重包待复验", "TRIP-20261202-YC01",
                 "2026-12-02 09:00:00"),
            )
            conn.execute(
                "INSERT INTO batches(batch_no,batch_name,trip_no,created_at) VALUES(?,?,?,?)",
                ("PC-20261202-C", "库内余货批次：第二辆车可派箱件", None,
                 "2026-12-02 09:30:00"),
            )

            inspector = "核查员·陈曦"
            for i in range(1, 37):
                box = f"BX-{i:04d}"
                conn.execute(
                    "INSERT INTO boxes(box_no,batch_no,cargo_name,created_at) VALUES(?,?,?,?)",
                    (box, "PC-20261202-A", "箱装日用百货", "2026-12-02 08:05:00"),
                )
                conn.execute(
                    "INSERT INTO inspections(box_no,batch_no,kind,round,conclusion,packaging,"
                    "reason,inspector,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (box, "PC-20261202-A", KIND_INITIAL, 1, PASS, "完好", None, inspector,
                     "2026-12-02 08:12:00"),
                )

            break_reasons = {
                "BX-0037": "外箱顶角被叉车货叉划破，内盒外露",
                "BX-0038": "纸箱受潮软化，箱底开裂",
                "BX-0039": "装卸抛掷导致箱角撞击破裂",
                "BX-0040": "封箱胶带脱开，箱体散包",
            }
            for i in range(37, 41):
                box = f"BX-{i:04d}"
                conn.execute(
                    "INSERT INTO boxes(box_no,batch_no,cargo_name,repacked_by,repacked_at,"
                    "created_at) VALUES(?,?,?,?,?,?)",
                    (box, "PC-20261202-B", "箱装日用百货", "装卸班组·老刘",
                     "2026-12-02 09:20:00", "2026-12-02 08:50:00"),
                )
                conn.execute(
                    "INSERT INTO inspections(box_no,batch_no,kind,round,conclusion,packaging,"
                    "reason,inspector,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (box, "PC-20261202-B", KIND_INITIAL, 1, FAIL, "破损",
                     break_reasons[box], inspector, "2026-12-02 09:05:00"),
                )

            for i in range(41, 61):
                box = f"BX-{i:04d}"
                conn.execute(
                    "INSERT INTO boxes(box_no,batch_no,cargo_name,created_at) VALUES(?,?,?,?)",
                    (box, "PC-20261202-C", "箱装日用百货", "2026-12-02 09:35:00"),
                )
                conn.execute(
                    "INSERT INTO inspections(box_no,batch_no,kind,round,conclusion,packaging,"
                    "reason,inspector,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (box, "PC-20261202-C", KIND_INITIAL, 1, PASS, "完好", None, inspector,
                     "2026-12-02 09:42:00"),
                )

            return {
                "seeded": True,
                "trips": 1,
                "batches": 3,
                "boxes": 60,
                "loadable_initial": 56,
                "pending_recheck": 4,
                "message": "已播种：原车沪D88001 的 36 箱合格、4 箱重包待复验；余货批次 20 箱",
            }

    def reset_demo(self) -> dict[str, Any]:
        """清空本功能库并重新播种（验收脚本 / 测试便利方法）。"""
        return self.seed_demo_scenario(reset=True)

    # ── 核查 / 复验记录 ─────────────────────────────────────────────

    def record_inspection(
        self,
        *,
        box_no: str,
        conclusion: str,
        kind: str | None = None,
        packaging: str | None = None,
        reason: str | None = None,
        inspector: str | None = None,
        batch_no: str | None = None,
        repacked_by: str | None = None,
        repacked_at: str | None = None,
    ) -> dict[str, Any]:
        """登记一次包装核查结果（初检或复验）。记录 append-only，箱号保持原编号。

        结论归一为 通过/不通过；复验/核查不通过时必须给出原因，原因可凭箱号查询。
        箱件不存在时按 ``batch_no`` 自动建档。
        """
        box_no = str(box_no or "").strip()
        if not box_no:
            raise DepartureVerifyError("BOX_NO_REQUIRED", "箱号（原编号）不能为空", status=422)
        verdict = normalize_conclusion(conclusion)
        reason = str(reason or "").strip() or None
        if verdict == FAIL and not reason:
            raise DepartureVerifyError(
                "REASON_REQUIRED",
                "核查/复验不通过时必须填写破损或失败原因，便于凭原编号追溯",
                status=422,
            )

        with self.transaction() as conn:
            box = _row_dict(conn.execute(
                "SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone())
            if box is None:
                batch = str(batch_no or "PC-MANUAL").strip()
                conn.execute(
                    "INSERT INTO boxes(box_no,batch_no,cargo_name,created_at) VALUES(?,?,?,?)",
                    (box_no, batch, None, now_text()),
                )
                box = _row_dict(conn.execute(
                    "SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone())
            elif batch_no:
                conn.execute("UPDATE boxes SET batch_no=? WHERE box_no=?",
                              (str(batch_no).strip(), box_no))
                box["batch_no"] = str(batch_no).strip()

            prior = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(round),0) AS mr FROM inspections WHERE box_no=?",
                (box_no,),
            ).fetchone()
            round_no = int(prior["mr"]) + 1
            if kind is None:
                kind = KIND_INITIAL if int(prior["n"]) == 0 else KIND_RECHECK
            kind = str(kind).strip()
            if kind not in (KIND_INITIAL, KIND_RECHECK):
                raise DepartureVerifyError(
                    "KIND_INVALID", f"核查类型必须为 {KIND_INITIAL} 或 {KIND_RECHECK}", status=422)

            if repacked_by:
                conn.execute(
                    "UPDATE boxes SET repacked_by=?, repacked_at=COALESCE(?,repacked_at) "
                    "WHERE box_no=?",
                    (str(repacked_by).strip(), repacked_at or now_text(), box_no),
                )

            created_at = now_text()
            cur = conn.execute(
                "INSERT INTO inspections(box_no,batch_no,kind,round,conclusion,packaging,"
                "reason,inspector,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (box_no, box["batch_no"], kind, round_no, verdict,
                 str(packaging).strip() if packaging else None, reason,
                 str(inspector).strip() if inspector else None, created_at),
            )
            inspection_id = cur.lastrowid

        return {
            "inspection": self.get_inspection(inspection_id),
            "box": self.get_box(box_no),
            "box_state": self._box_state_by_no(box_no),
            "loadable": self._box_state_by_no(box_no) == "可装",
        }

    def get_inspection(self, inspection_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            return _row_dict(conn.execute(
                "SELECT * FROM inspections WHERE id=?", (inspection_id,)).fetchone())

    def list_inspections(self, box_no: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if box_no:
                rows = conn.execute(
                    "SELECT * FROM inspections WHERE box_no=? ORDER BY id", (box_no,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM inspections ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def box_reason_history(self, box_no: str) -> dict[str, Any]:
        """破箱 / 复验失败原因：凭原箱号查询全部不通过记录与最新原因。"""
        with self.connect() as conn:
            box = _row_dict(conn.execute("SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone())
            if box is None:
                raise DepartureVerifyError("BOX_NOT_FOUND", f"箱号 {box_no} 不存在", status=404)
            rows = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id",
                (box_no, FAIL),
            ).fetchall()
            reasons = [
                {
                    "inspection_id": r["id"],
                    "kind": r["kind"],
                    "round": r["round"],
                    "conclusion": r["conclusion"],
                    "packaging": r["packaging"],
                    "reason": r["reason"],
                    "inspector": r["inspector"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
            latest = reasons[-1]["reason"] if reasons else None
            return {
                "box_no": box_no,
                "original_box_no": box_no,
                "repacked_by": box.get("repacked_by"),
                "repacked_at": box.get("repacked_at"),
                "failure_count": len(reasons),
                "reasons": reasons,
                "latest_failure_reason": latest,
            }

    def get_box(self, box_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            box = _row_dict(conn.execute("SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone())
            if box is None:
                return None
            latest = _row_dict(conn.execute(
                "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                (box_no,)).fetchone())
            pass_row = _row_dict(conn.execute(
                "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id DESC LIMIT 1",
                (box_no, PASS)).fetchone())
            occ = _row_dict(conn.execute(
                "SELECT * FROM occupancies WHERE box_no=?", (box_no,)).fetchone())
            state = self._state_from_latest(latest)
            return {
                **box,
                "current_state": state,
                "latest_inspection": latest,
                "pass_inspection_id": pass_row["id"] if pass_row else None,
                "occupancy": occ,
            }

    def _box_state_by_no(self, box_no: str) -> str:
        with self.connect() as conn:
            latest = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                (box_no,)).fetchone()
            return self._state_from_latest(latest)

    @staticmethod
    def _state_from_latest(latest: sqlite3.Row | dict | None) -> str:
        if latest is None:
            return STATE_UNCHECKED
        conclusion = latest["conclusion"] if not isinstance(latest, dict) else latest["conclusion"]
        kind = latest["kind"] if not isinstance(latest, dict) else latest["kind"]
        if conclusion == PASS:
            return STATE_LOADABLE
        return STATE_PENDING_RECHECK if kind == KIND_INITIAL else STATE_RECHECK_FAILED

    # ── 车次 / 货台窗口 ──────────────────────────────────────────────

    def open_trip(
        self,
        *,
        vehicle_no: str,
        trip_no: str | None = None,
        carrier: str | None = None,
        driver: str | None = None,
        dock: str | None = None,
    ) -> dict[str, Any]:
        """打开（或复用）一辆车的装车确认窗口；同车在台车次直接复用。"""
        vehicle_no = str(vehicle_no or "").strip()
        if not vehicle_no:
            raise DepartureVerifyError("VEHICLE_REQUIRED", "车辆编号不能为空", status=422)
        with self.transaction() as conn:
            if trip_no:
                existing = _row_dict(conn.execute(
                    "SELECT * FROM trips WHERE trip_no=?", (str(trip_no).strip(),)).fetchone())
                if existing:
                    return {**existing, "reused": True}
            open_row = conn.execute(
                "SELECT * FROM trips WHERE vehicle_no=? AND status!=? ORDER BY created_at DESC LIMIT 1",
                (vehicle_no, TRIP_DEPARTED)).fetchone()
            if open_row is not None:
                return {**dict(open_row), "reused": True}
            new_trip_no = str(trip_no or _uid("TRIP")).strip()
            conn.execute(
                "INSERT INTO trips(trip_no,vehicle_no,carrier,driver,dock,status,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (new_trip_no, vehicle_no, carrier, driver, dock, TRIP_AT_DOCK, now_text()),
            )
            row = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (new_trip_no,)).fetchone())
            return {**row, "reused": False}

    def list_trips(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM trips ORDER BY created_at, trip_no")]

    def get_trip(self, trip_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            return _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (trip_no,)).fetchone())

    def mark_departed(self, trip_no: str, *, departed_at: str | None = None) -> dict[str, Any]:
        with self.transaction() as conn:
            trip = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (trip_no,)).fetchone())
            if trip is None:
                raise DepartureVerifyError("TRIP_NOT_FOUND", f"车次 {trip_no} 不存在", status=404)
            conn.execute("UPDATE trips SET status=?, departed_at=? WHERE trip_no=?",
                         (TRIP_DEPARTED, departed_at or now_text(), trip_no))
            return _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (trip_no,)).fetchone())

    def resolve_trip(
        self, conn: sqlite3.Connection, *, trip_no: str | None, vehicle_no: str | None
    ) -> dict[str, Any]:
        if trip_no:
            trip = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?",
                                          (str(trip_no).strip(),)).fetchone())
            if trip is None:
                raise DepartureVerifyError("TRIP_NOT_FOUND", f"车次 {trip_no} 不存在", status=404)
            if vehicle_no and str(vehicle_no).strip() != trip["vehicle_no"]:
                raise DepartureVerifyError(
                    "VEHICLE_MISMATCH",
                    f"车辆 {vehicle_no} 与车次 {trip_no} 登记车辆 {trip['vehicle_no']} 不一致",
                )
            return trip
        if vehicle_no:
            trip = conn.execute(
                "SELECT * FROM trips WHERE vehicle_no=? AND status!=? ORDER BY created_at DESC LIMIT 1",
                (str(vehicle_no).strip(), TRIP_DEPARTED)).fetchone()
            if trip is not None:
                return dict(trip)
            # 第二辆车直接申请装货：自动开窗口
            new_no = _uid("TRIP")
            conn.execute(
                "INSERT INTO trips(trip_no,vehicle_no,carrier,driver,dock,status,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (new_no, str(vehicle_no).strip(), None, None, None, TRIP_AT_DOCK, now_text()),
            )
            return _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (new_no,)).fetchone())
        raise DepartureVerifyError("TRIP_OR_VEHICLE_REQUIRED",
                                   "必须提供 trip_no（车次）或 vehicle_no（车辆编号）", status=422)

    # ── 发车核验视图（出场核验单） ─────────────────────────────────

    def verification_view(
        self, *, trip_no: str | None = None, vehicle_no: str | None = None,
        batch_no: str | None = None,
    ) -> dict[str, Any]:
        """发车核验视图：按车给出出场核验单，含每批可派车箱件与复验结论，
        以及全局尚未占用的余货。"""
        with self.connect() as conn:
            trips = [dict(r) for r in conn.execute("SELECT * FROM trips ORDER BY created_at, trip_no")]
            if trip_no:
                trips = [t for t in trips if t["trip_no"] == str(trip_no).strip()]
            if vehicle_no:
                vn = str(vehicle_no).strip()
                trips = [t for t in trips if t["vehicle_no"] == vn]
            if (trip_no or vehicle_no) and not trips:
                raise DepartureVerifyError("TRIP_NOT_FOUND", "没有匹配的车次/车辆核验单", status=404)

            orders = [self._build_order(conn, trip, batch_no=batch_no) for trip in trips]
            remaining = self._remaining_rows(conn, batch_no=batch_no)
            remaining_by_batch: dict[str, list[dict[str, Any]]] = {}
            for box in remaining:
                remaining_by_batch.setdefault(box["batch_no"], []).append(box["box_no"])
            return {
                "view": "发车核验视图",
                "generated_at": now_text(),
                "order_count": len(orders),
                "orders": orders,
                "remaining": {
                    "label": "下一辆车可申请的尚未占用余货",
                    "count": len(remaining),
                    "box_numbers": [b["box_no"] for b in remaining],
                    "by_batch": remaining_by_batch,
                    "boxes": remaining,
                },
            }

    def exit_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.verification_view(**kwargs)["orders"]

    def _build_order(
        self, conn: sqlite3.Connection, trip: dict[str, Any], *, batch_no: str | None = None
    ) -> dict[str, Any]:
        batches = [dict(r) for r in conn.execute(
            "SELECT * FROM batches WHERE trip_no=? ORDER BY created_at, batch_no",
            (trip["trip_no"],))]
        batch_map = {b["batch_no"]: b for b in batches}

        box_rows = conn.execute(
            "SELECT * FROM boxes ORDER BY box_no").fetchall()
        occ_map = {r["box_no"]: dict(r) for r in conn.execute("SELECT * FROM occupancies").fetchall()}

        grouped: dict[str, list[sqlite3.Row]] = {}
        for br in box_rows:
            if br["batch_no"] not in batch_map and br["batch_no"] != batch_no:
                # 未挂到本车次批次表的箱件：仅当按批次过滤时才纳入
                if batch_no is not None and br["batch_no"] != batch_no:
                    continue
            if batch_no is not None and br["batch_no"] != batch_no:
                continue
            # 属于本车次：批次表挂在本车次，或箱件批次属于本车次批次
            belongs = br["batch_no"] in batch_map or (
                batch_no is not None and br["batch_no"] == batch_no
                and self._batch_trip(conn, br["batch_no"]) == trip["trip_no"])
            if not belongs:
                continue
            grouped.setdefault(br["batch_no"], []).append(br)

        batch_views: list[dict[str, Any]] = []
        all_loadable: list[str] = []
        all_pending: list[str] = []
        all_failed: list[str] = []
        all_loaded: list[str] = []
        all_available: list[str] = []

        for bno, brows in grouped.items():
            bmeta = batch_map.get(bno, {"batch_no": bno, "batch_name": bno, "trip_no": trip["trip_no"]})
            box_views: list[dict[str, Any]] = []
            for br in sorted(brows, key=lambda r: r["box_no"]):
                box = dict(br)
                latest = conn.execute(
                    "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                    (box["box_no"],)).fetchone()
                pass_row = conn.execute(
                    "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id DESC LIMIT 1",
                    (box["box_no"], PASS)).fetchone()
                state = self._state_from_latest(latest)
                occ = occ_map.get(box["box_no"])
                box_view = {
                    "box_no": box["box_no"],
                    "batch_no": bno,
                    "cargo_name": box.get("cargo_name"),
                    "state": state,
                    "conclusion": latest["conclusion"] if latest else None,
                    "kind": latest["kind"] if latest else None,
                    "packaging": latest["packaging"] if latest else None,
                    "latest_inspection_id": latest["id"] if latest else None,
                    "pass_inspection_id": pass_row["id"] if pass_row else None,
                    "reason": latest["reason"] if latest and latest["conclusion"] == FAIL else None,
                    "repacked_by": box.get("repacked_by"),
                    "repacked_at": box.get("repacked_at"),
                    "occupied": bool(occ),
                    "occupying_trip": occ["trip_no"] if occ else None,
                    "occupying_vehicle": occ["vehicle_no"] if occ else None,
                    "confirm_ref": occ["confirm_ref"] if occ else None,
                }
                box_views.append(box_view)
                if state == STATE_LOADABLE:
                    all_loadable.append(box["box_no"])
                    if not occ:
                        all_available.append(box["box_no"])
                elif state == STATE_PENDING_RECHECK:
                    all_pending.append(box["box_no"])
                elif state == STATE_RECHECK_FAILED:
                    all_failed.append(box["box_no"])
                if occ and occ["trip_no"] == trip["trip_no"]:
                    all_loaded.append(box["box_no"])

            dispatchable = [bv["box_no"] for bv in box_views if bv["state"] == STATE_LOADABLE]
            pending = [bv["box_no"] for bv in box_views if bv["state"] == STATE_PENDING_RECHECK]
            failed = [bv["box_no"] for bv in box_views if bv["state"] == STATE_RECHECK_FAILED]
            batch_views.append({
                "batch_no": bno,
                "batch_name": bmeta.get("batch_name") or bno,
                "trip_no": bmeta.get("trip_no") or trip["trip_no"],
                "box_count": len(box_views),
                "boxes": box_views,
                "dispatchable_boxes": dispatchable,
                "pending_recheck_boxes": pending,
                "recheck_failed_boxes": failed,
                "audit_conclusion": self._batch_conclusion(box_views),
            })

        return {
            "order_no": f"CHK-{trip['trip_no']}",
            "trip_no": trip["trip_no"],
            "vehicle_no": trip["vehicle_no"],
            "carrier": trip.get("carrier"),
            "driver": trip.get("driver"),
            "dock": trip.get("dock"),
            "status": trip["status"],
            "generated_at": now_text(),
            "batches": batch_views,
            "loadable_boxes": sorted(all_loadable),
            "available_boxes": sorted(all_available),
            "loaded_boxes": sorted(set(all_loaded)),
            "pending_recheck_boxes": sorted(all_pending),
            "recheck_failed_boxes": sorted(all_failed),
            "counts": {
                "total_boxes": sum(b["box_count"] for b in batch_views),
                "loadable": len(all_loadable),
                "available": len(all_available),
                "loaded_by_trip": len(set(all_loaded)),
                "pending_recheck": len(all_pending),
                "recheck_failed": len(all_failed),
            },
        }

    @staticmethod
    def _batch_trip(conn: sqlite3.Connection, batch_no: str) -> str | None:
        row = conn.execute("SELECT trip_no FROM batches WHERE batch_no=?", (batch_no,)).fetchone()
        return row["trip_no"] if row else None

    @staticmethod
    def _batch_conclusion(box_views: list[dict[str, Any]]) -> str:
        if not box_views:
            return "无箱件"
        if all(b["state"] == "可装" for b in box_views):
            return "全部包装通过，可派车"
        if any(b["state"] == "复验不通过" for b in box_views):
            return "存在复验不通过箱件，需凭原编号查因处理"
        if any(b["state"] == "待复验" for b in box_views):
            return "部分箱件重包后待复验"
        if any(b["state"] == "待核查" for b in box_views):
            return "部分箱件尚未核查"
        return "存在不可装箱件"

    def remaining_boxes(
        self, *, batch_no: str | None = None, trip_no: str | None = None,
        vehicle_no: str | None = None,
    ) -> list[dict[str, Any]]:
        """尚未占用且当前核查通过的余货箱件（供下一辆车申请装货）。"""
        with self.connect() as conn:
            return self._remaining_rows(conn, batch_no=batch_no)

    def _remaining_rows(
        self, conn: sqlite3.Connection, *, batch_no: str | None = None
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT b.* FROM boxes b WHERE NOT EXISTS ("
            "SELECT 1 FROM occupancies o WHERE o.box_no=b.box_no) "
            "ORDER BY b.box_no").fetchall()
        result: list[dict[str, Any]] = []
        for br in rows:
            if batch_no and br["batch_no"] != str(batch_no).strip():
                continue
            latest = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                (br["box_no"],)).fetchone()
            if latest is None or latest["conclusion"] != PASS:
                continue
            pass_row = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id DESC LIMIT 1",
                (br["box_no"], PASS)).fetchone()
            result.append({
                "box_no": br["box_no"],
                "batch_no": br["batch_no"],
                "cargo_name": br["cargo_name"],
                "state": "可装",
                "pass_inspection_id": pass_row["id"],
                "pass_result": {
                    "inspection_id": pass_row["id"],
                    "kind": pass_row["kind"],
                    "round": pass_row["round"],
                    "conclusion": pass_row["conclusion"],
                    "packaging": pass_row["packaging"],
                    "inspector": pass_row["inspector"],
                    "created_at": pass_row["created_at"],
                },
            })
        return result

    def trip_boxes(self, trip_no: str) -> list[dict[str, Any]]:
        """某车次已占用（实际装货确认）的箱件及关联的包装通过结果。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT o.*, b.batch_no AS box_batch, b.cargo_name FROM occupancies o "
                "JOIN boxes b ON b.box_no=o.box_no WHERE o.trip_no=? ORDER BY o.id",
                (trip_no,)).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                insp = _row_dict(conn.execute(
                    "SELECT * FROM inspections WHERE id=?", (r["pass_inspection_id"],)).fetchone())
                item["pass_result"] = insp
                out.append(item)
            return out

    # ── 装货确认（并发安全 + 幂等重投） ─────────────────────────────

    @staticmethod
    def _confirm_hash(trip_no: str, vehicle_no: str | None, boxes: list[str]) -> str:
        payload = _dumps({
            "trip_no": trip_no,
            "vehicle_no": vehicle_no or "",
            "box_numbers": sorted(set(boxes)),
        })
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def submit_loading_confirmation(
        self,
        *,
        confirm_ref: str,
        box_numbers: list[str],
        trip_no: str | None = None,
        vehicle_no: str | None = None,
        carrier: str | None = None,
        submitter: str | None = None,
        channel: str | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        """提交装货确认。

        * ``confirm_ref`` 为幂等键：司机断线重投相同编号与名单 → 返回原确认，
          ``idempotent=True``，车次占用量不变；同编号不同名单 → 409；
        * 并发提交由 ``BEGIN IMMEDIATE`` + ``occupancies.box_no UNIQUE`` 保证
          箱号不会被两个车次同时占用，冲突整体回滚（不产生部分占用）；
        * 每只箱件必须存在且最新核查结论为通过（关联一次包装通过结果）。
        """
        confirm_ref = str(confirm_ref or "").strip()
        if not confirm_ref:
            raise DepartureVerifyError("CONFIRM_REF_REQUIRED",
                                       "装货确认编号（幂等键）不能为空", status=422)
        raw_boxes = [str(b).strip() for b in (box_numbers or []) if str(b).strip()]
        if not raw_boxes:
            raise DepartureVerifyError("BOXES_REQUIRED", "装货确认必须包含至少一个箱号", status=422)
        # 同一请求内去重并保序
        boxes = list(dict.fromkeys(raw_boxes))

        with self.transaction() as conn:
            trip = self.resolve_trip(conn, trip_no=trip_no, vehicle_no=vehicle_no)
            if trip["status"] == TRIP_DEPARTED:
                raise DepartureVerifyError(
                    "TRIP_DEPARTED",
                    f"车次 {trip['trip_no']}（{trip['vehicle_no']}）已驶离货台，装货确认窗口关闭",
                    details={"trip_no": trip["trip_no"], "vehicle_no": trip["vehicle_no"]},
                )
            if carrier and not trip.get("carrier"):
                conn.execute("UPDATE trips SET carrier=? WHERE trip_no=?",
                             (str(carrier).strip(), trip["trip_no"]))
                trip["carrier"] = str(carrier).strip()

            request_hash = self._confirm_hash(trip["trip_no"], trip["vehicle_no"], boxes)

            # 幂等重投：同一确认编号
            old = conn.execute(
                "SELECT * FROM confirmations WHERE confirm_ref=?", (confirm_ref,)).fetchone()
            if old is not None:
                if old["request_hash"] != request_hash:
                    raise DepartureVerifyError(
                        "CONFIRM_REF_CONFLICT",
                        f"确认编号 {confirm_ref} 已用于另一份装货名单，不能重复使用",
                        details={"confirm_ref": confirm_ref,
                                 "original_box_numbers": _loads(old["box_numbers"], [])},
                    )
                return self._confirmation_result(conn, old, idempotent=True)

            # 箱件存在性与可装性
            missing: list[str] = []
            not_loadable: list[dict[str, Any]] = []
            pass_map: dict[str, int] = {}
            for box_no in boxes:
                box = conn.execute("SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone()
                if box is None:
                    missing.append(box_no)
                    continue
                pass_row = conn.execute(
                    "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id DESC LIMIT 1",
                    (box_no, PASS)).fetchone()
                latest = conn.execute(
                    "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                    (box_no,)).fetchone()
                if pass_row is None or (latest is not None and latest["conclusion"] != PASS):
                    state = self._state_from_latest(latest)
                    not_loadable.append({
                        "box_no": box_no,
                        "state": state,
                        "reason": latest["reason"] if latest else None,
                    })
                else:
                    pass_map[box_no] = pass_row["id"]
            if missing:
                raise DepartureVerifyError(
                    "BOX_NOT_FOUND", f"以下箱号尚未建档：{'、'.join(missing)}",
                    status=404, details={"missing": missing})
            if not_loadable:
                raise DepartureVerifyError(
                    "BOX_NOT_LOADABLE",
                    "存在未取得包装通过结果的箱件，不能准予装车："
                    + "、".join(f"{x['box_no']}({x['state']})" for x in not_loadable),
                    details={"not_loadable": not_loadable},
                )

            # 占用冲突检查（跨车次）
            placeholders = ",".join("?" for _ in boxes)
            occupied = conn.execute(
                f"SELECT * FROM occupancies WHERE box_no IN ({placeholders})", boxes).fetchall()
            conflicts = [
                {"box_no": o["box_no"], "trip_no": o["trip_no"],
                 "vehicle_no": o["vehicle_no"], "confirm_ref": o["confirm_ref"]}
                for o in occupied if o["trip_no"] != trip["trip_no"]
            ]
            if conflicts:
                raise DepartureVerifyError(
                    "BOX_OCCUPIED",
                    "箱号已占用给其他车次，不能重复分配："
                    + "、".join(f"{c['box_no']}→{c['vehicle_no']}" for c in conflicts),
                    details={"conflicts": conflicts},
                )

            created_at = now_text()
            conn.execute(
                "INSERT INTO confirmations(confirm_ref,trip_no,vehicle_no,submitter,channel,"
                "box_numbers,box_count,request_hash,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (confirm_ref, trip["trip_no"], trip["vehicle_no"], submitter, channel,
                 _dumps(boxes), len(boxes), request_hash, "已确认", created_at),
            )
            for box_no in boxes:
                exists = conn.execute(
                    "SELECT 1 FROM occupancies WHERE box_no=?", (box_no,)).fetchone()
                if exists is None:
                    box = conn.execute("SELECT batch_no FROM boxes WHERE box_no=?",
                                       (box_no,)).fetchone()
                    try:
                        conn.execute(
                            "INSERT INTO occupancies(box_no,trip_no,vehicle_no,confirm_ref,"
                            "pass_inspection_id,batch_no,occupied_at) VALUES(?,?,?,?,?,?,?)",
                            (box_no, trip["trip_no"], trip["vehicle_no"], confirm_ref,
                             pass_map[box_no], box["batch_no"] if box else None, created_at),
                        )
                    except sqlite3.IntegrityError as exc:  # 并发硬约束兜底
                        raise DepartureVerifyError(
                            "BOX_OCCUPIED", f"箱号 {box_no} 已被并发占用",
                            details={"box_no": box_no}) from exc
            if trip["status"] == TRIP_AT_DOCK:
                conn.execute("UPDATE trips SET status=? WHERE trip_no=?",
                             (TRIP_LOADING, trip["trip_no"]))

            new_row = conn.execute(
                "SELECT * FROM confirmations WHERE confirm_ref=?", (confirm_ref,)).fetchone()
            return self._confirmation_result(conn, new_row, idempotent=False)

    def _confirmation_result(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, idempotent: bool
    ) -> dict[str, Any]:
        boxes = _loads(row["box_numbers"], [])
        occ_count = conn.execute(
            "SELECT COUNT(*) AS n FROM occupancies WHERE trip_no=?", (row["trip_no"],)).fetchone()["n"]
        occupied_rows = conn.execute(
            "SELECT box_no, confirm_ref, pass_inspection_id FROM occupancies "
            "WHERE trip_no=? ORDER BY id", (row["trip_no"],)).fetchall()
        trip = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?",
                                       (row["trip_no"],)).fetchone())
        return {
            "idempotent": idempotent,
            "confirmation": {**dict(row), "box_numbers": boxes},
            "trip": trip,
            "requested_box_numbers": boxes,
            "trip_occupied_count": occ_count,
            "trip_occupied_boxes": [r["box_no"] for r in occupied_rows],
            "message": ("重投命中原装货确认，占用量不变" if idempotent
                         else f"装货确认已生效，车次 {row['trip_no']} 累计占用 {occ_count} 箱"),
        }

    def list_confirmations(self, trip_no: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if trip_no:
                rows = conn.execute(
                    "SELECT * FROM confirmations WHERE trip_no=? ORDER BY rowid", (trip_no,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM confirmations ORDER BY rowid").fetchall()
            return [{**dict(r), "box_numbers": _loads(r["box_numbers"], [])} for r in rows]

    def get_confirmation(self, confirm_ref: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM confirmations WHERE confirm_ref=?",
                              (confirm_ref,)).fetchone()
            if row is None:
                return None
            return {**dict(row), "box_numbers": _loads(row["box_numbers"], [])}

    # ── 调度接口：依据出场核验单下发车辆 ─────────────────────────────

    def dispatch_vehicle(
        self,
        *,
        trip_no: str | None = None,
        vehicle_no: str | None = None,
        dispatch_no: str | None = None,
        order_no: str | None = None,
        carrier: str | None = None,
        box_numbers: list[str] | None = None,
        confirm_ref: str | None = None,
        submitter: str | None = "调度",
        register_waybill: bool = True,
        waybill_no: str | None = None,
        actual_loading_time: str | None = None,
    ) -> dict[str, Any]:
        """调度依据发车核验视图（出场核验单）下发车辆。

        若调用方已先提交装货确认，则按该车次实际占用箱件下发；若显式传入
        ``box_numbers``（可带 ``confirm_ref``），则在同一原子事务内完成占用。
        下发后可选地为电子运单登记本次实装箱件（冻结快照），并返回下一辆车的余货。
        """
        with self.transaction() as conn:
            trip = self.resolve_trip(conn, trip_no=trip_no, vehicle_no=vehicle_no)
            if carrier:
                conn.execute("UPDATE trips SET carrier=? WHERE trip_no=?",
                             (carrier, trip["trip_no"]))
                trip["carrier"] = carrier

            source_refs: list[str] = []
            if box_numbers:
                ref = str(confirm_ref or _uid("CFM-DISP")).strip()
                result = self._allocate_with_confirmation(
                    conn, trip=trip, confirm_ref=ref, boxes=box_numbers,
                    submitter=submitter, channel="dispatch-api")
                source_refs.append(ref)
                trip = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?",
                                              (trip["trip_no"],)).fetchone())
            else:
                refs = [r["confirm_ref"] for r in conn.execute(
                    "SELECT DISTINCT confirm_ref FROM occupancies WHERE trip_no=? ORDER BY confirm_ref",
                    (trip["trip_no"],)).fetchall()]
                source_refs = refs
                if not refs:
                    raise DepartureVerifyError(
                        "NO_LOADING_CONFIRMATION",
                        "该车次还没有装货确认记录；请先提交装货确认，或在调度请求中携带本次实装箱号",
                    )

            actual_boxes = [r["box_no"] for r in conn.execute(
                "SELECT box_no FROM occupancies WHERE trip_no=? ORDER BY id",
                (trip["trip_no"],)).fetchall()]

            dno = str(dispatch_no or _uid("DISP-DV")).strip()
            ono = str(order_no or f"CHK-{trip['trip_no']}").strip()
            if conn.execute("SELECT 1 FROM dispatch_orders WHERE dispatch_no=?", (dno,)).fetchone():
                raise DepartureVerifyError("DISPATCH_EXISTS", f"调度编号 {dno} 已存在", status=409)
            if conn.execute("SELECT 1 FROM dispatch_orders WHERE order_no=?", (ono,)).fetchone():
                raise DepartureVerifyError("ORDER_EXISTS", f"出场核验单编号 {ono} 已下发", status=409)

            created_at = now_text()
            conn.execute(
                "INSERT INTO dispatch_orders(dispatch_no,order_no,trip_no,vehicle_no,carrier,"
                "based_on,status,box_numbers,box_count,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (dno, ono, trip["trip_no"], trip["vehicle_no"], trip.get("carrier"),
                 "发车核验视图/出场核验单", "已下发", _dumps(actual_boxes), len(actual_boxes),
                 created_at),
            )
            if trip["status"] == TRIP_AT_DOCK:
                conn.execute("UPDATE trips SET status=? WHERE trip_no=?",
                             (TRIP_CONFIRMED, trip["trip_no"]))
            dispatch_row = _row_dict(conn.execute(
                "SELECT * FROM dispatch_orders WHERE dispatch_no=?", (dno,)).fetchone())
            dispatch_row["box_numbers"] = _loads(dispatch_row["box_numbers"], [])

            waybill = None
            waybill_idempotent = False
            if register_waybill:
                existing_wb = conn.execute(
                    "SELECT * FROM waybills WHERE trip_no=?", (trip["trip_no"],)).fetchone()
                if existing_wb is not None:
                    # 运单已登记（或调度重试）：复用冻结快照，绝不重复建单/覆盖历史
                    waybill = {
                        **dict(existing_wb),
                        "cargo_snapshot": _loads(existing_wb["cargo_snapshot"], []),
                        "box_numbers": _loads(existing_wb["box_numbers"], []),
                        "source_confirm_refs": _loads(existing_wb["source_confirm_refs"], []),
                    }
                    waybill_idempotent = True
                else:
                    waybill = self._create_waybill_row(
                        conn, trip=trip, waybill_no=waybill_no, record_type=RECORD_REGISTER,
                        transport_time=None, actual_loading_time=actual_loading_time,
                        source_refs=source_refs,
                    )

            order_view = self._build_order(conn, trip)
            remaining = self._remaining_rows(conn)

        return {
            "dispatch": dispatch_row,
            "verification_order": order_view,
            "waybill": waybill,
            "waybill_idempotent": waybill_idempotent,
            "remaining": {
                "count": len(remaining),
                "box_numbers": [b["box_no"] for b in remaining],
                "boxes": remaining,
            },
            "message": f"已依据出场核验单 {ono} 向车辆 {trip['vehicle_no']} 下发调度，"
                       f"实装 {len(actual_boxes)} 箱",
        }

    def _allocate_with_confirmation(
        self, conn: sqlite3.Connection, *, trip: dict[str, Any], confirm_ref: str,
        boxes: list[str], submitter: str | None, channel: str,
    ) -> dict[str, Any]:
        """在已有事务内执行装货确认占用（供 dispatch 复用）。"""
        boxes = list(dict.fromkeys(str(b).strip() for b in boxes if str(b).strip()))
        if not boxes:
            raise DepartureVerifyError("BOXES_REQUIRED", "装货必须包含至少一个箱号", status=422)
        old = conn.execute("SELECT * FROM confirmations WHERE confirm_ref=?", (confirm_ref,)).fetchone()
        if old is not None:
            return {"idempotent": True}
        pass_map: dict[str, int] = {}
        for box_no in boxes:
            box = conn.execute("SELECT * FROM boxes WHERE box_no=?", (box_no,)).fetchone()
            if box is None:
                raise DepartureVerifyError("BOX_NOT_FOUND", f"箱号 {box_no} 尚未建档", status=404)
            pass_row = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? AND conclusion=? ORDER BY id DESC LIMIT 1",
                (box_no, PASS)).fetchone()
            latest = conn.execute(
                "SELECT * FROM inspections WHERE box_no=? ORDER BY id DESC LIMIT 1",
                (box_no,)).fetchone()
            if pass_row is None or (latest is not None and latest["conclusion"] != PASS):
                raise DepartureVerifyError(
                    "BOX_NOT_LOADABLE", f"箱号 {box_no} 未取得包装通过结果，不能装车",
                    details={"box_no": box_no, "state": self._state_from_latest(latest)})
            pass_map[box_no] = pass_row["id"]
        placeholders = ",".join("?" for _ in boxes)
        conflicts = [
            dict(o) for o in conn.execute(
                f"SELECT * FROM occupancies WHERE box_no IN ({placeholders})", boxes).fetchall()
            if o["trip_no"] != trip["trip_no"]
        ]
        if conflicts:
            raise DepartureVerifyError(
                "BOX_OCCUPIED", "箱号已占用给其他车次",
                details={"conflicts": [
                    {"box_no": c["box_no"], "trip_no": c["trip_no"], "vehicle_no": c["vehicle_no"]}
                    for c in conflicts]})
        created_at = now_text()
        conn.execute(
            "INSERT INTO confirmations(confirm_ref,trip_no,vehicle_no,submitter,channel,"
            "box_numbers,box_count,request_hash,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (confirm_ref, trip["trip_no"], trip["vehicle_no"], submitter, channel,
             _dumps(boxes), len(boxes),
             hashlib.sha256(_dumps({"trip_no": trip["trip_no"], "boxes": sorted(set(boxes))})
                            .encode()).hexdigest(),
             "已确认", created_at),
        )
        for box_no in boxes:
            if conn.execute("SELECT 1 FROM occupancies WHERE box_no=?", (box_no,)).fetchone() is None:
                b = conn.execute("SELECT batch_no FROM boxes WHERE box_no=?", (box_no,)).fetchone()
                conn.execute(
                    "INSERT INTO occupancies(box_no,trip_no,vehicle_no,confirm_ref,"
                    "pass_inspection_id,batch_no,occupied_at) VALUES(?,?,?,?,?,?,?)",
                    (box_no, trip["trip_no"], trip["vehicle_no"], confirm_ref,
                     pass_map[box_no], b["batch_no"] if b else None, created_at))
        if trip["status"] == TRIP_AT_DOCK:
            conn.execute("UPDATE trips SET status=? WHERE trip_no=?",
                         (TRIP_LOADING, trip["trip_no"]))
        return {"idempotent": False, "boxes": boxes}

    def list_dispatches(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM dispatch_orders ORDER BY rowid").fetchall()
            return [{**dict(r), "box_numbers": _loads(r["box_numbers"], [])} for r in rows]

    # ── 电子运单：实装登记与补录（不可变快照） ───────────────────────

    def register_waybill(
        self,
        *,
        trip_no: str,
        waybill_no: str | None = None,
        actual_loading_time: str | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        """为已装货确认的车次登记电子运单，冻结本次实装箱件名单与核查结果。

        同一车次重复登记返回已存在运单（幂等），快照永不被后续复验改写。
        """
        with self.transaction() as conn:
            trip = self.resolve_trip(conn, trip_no=trip_no, vehicle_no=None)
            existing = conn.execute("SELECT * FROM waybills WHERE trip_no=?",
                                   (trip["trip_no"],)).fetchone()
            if existing is not None:
                wb = dict(existing)
                wb["cargo_snapshot"] = _loads(wb["cargo_snapshot"], [])
                wb["box_numbers"] = _loads(wb["box_numbers"], [])
                wb["idempotent"] = True
                return {"waybill": wb, "idempotent": True,
                        "message": "该车次电子运单已登记，返回原运单（历史名单不变）"}
            refs = [r["confirm_ref"] for r in conn.execute(
                "SELECT DISTINCT confirm_ref FROM occupancies WHERE trip_no=? ORDER BY confirm_ref",
                (trip["trip_no"],)).fetchall()]
            if not refs:
                raise DepartureVerifyError(
                    "NO_LOADED_BOXES", "该车次尚无装货确认箱件，无法登记电子运单", status=409)
            wb = self._create_waybill_row(
                conn, trip=trip, waybill_no=waybill_no, record_type=RECORD_REGISTER,
                transport_time=None, actual_loading_time=actual_loading_time,
                source_refs=refs, remark=remark)
            return {"waybill": wb, "idempotent": False,
                    "message": f"电子运单 {wb['waybill_no']} 已登记 {wb['box_count']} 箱实装名单"}

    def supplement_waybill(
        self,
        *,
        box_numbers: list[str],
        transport_time: str,
        trip_no: str | None = None,
        vehicle_no: str | None = None,
        waybill_no: str | None = None,
        carrier: str | None = None,
        driver: str | None = None,
        dock: str | None = None,
    ) -> dict[str, Any]:
        """补录运单：按运走时的名单一次性补登装货占用并冻结当时核查结果。

        名单中的箱号同样受全局占用唯一约束保护；快照复制核查结论，
        此后其他箱子（乃至本批箱子）通过复验都不会改变该批货的历史。
        """
        boxes = list(dict.fromkeys(str(b).strip() for b in (box_numbers or []) if str(b).strip()))
        if not boxes:
            raise DepartureVerifyError("BOXES_REQUIRED", "补录运单必须提供运走时的箱号名单", status=422)
        if not str(transport_time or "").strip():
            raise DepartureVerifyError("TRANSPORT_TIME_REQUIRED",
                                       "补录运单必须填写运走时间", status=422)
        with self.transaction() as conn:
            if trip_no:
                trip = self.resolve_trip(conn, trip_no=trip_no, vehicle_no=vehicle_no)
            elif vehicle_no:
                trip = self.open_trip_in_conn(
                    conn, vehicle_no=vehicle_no, carrier=carrier, driver=driver, dock=dock)
            else:
                raise DepartureVerifyError("TRIP_OR_VEHICLE_REQUIRED",
                                          "补录运单必须提供 trip_no 或 vehicle_no", status=422)
            if carrier:
                conn.execute("UPDATE trips SET carrier=? WHERE trip_no=?",
                             (carrier, trip["trip_no"]))
                trip["carrier"] = carrier
            if conn.execute("SELECT 1 FROM waybills WHERE trip_no=?", (trip["trip_no"],)).fetchone():
                raise DepartureVerifyError(
                    "WAYBILL_EXISTS",
                    f"车次 {trip['trip_no']} 已存在运单，补录不能覆盖既有历史",
                    details={"trip_no": trip["trip_no"]},
                )
            wno = str(waybill_no or _uid("WB-SUP")).strip()
            ref = f"SUP-{wno}"
            self._allocate_with_confirmation(
                conn, trip=trip, confirm_ref=ref, boxes=boxes,
                submitter="补录员", channel="waybill-supplement")
            trip = _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?",
                                          (trip["trip_no"],)).fetchone())
            wb = self._create_waybill_row(
                conn, trip=trip, waybill_no=wno, record_type=RECORD_SUPPLEMENT,
                transport_time=str(transport_time).strip(), actual_loading_time=None,
                source_refs=[ref])
            return {"waybill": wb, "idempotent": False,
                    "message": f"补录运单 {wno} 已冻结运走时 {wb['box_count']} 箱名单与核查结果"}

    def open_trip_in_conn(
        self, conn: sqlite3.Connection, *, vehicle_no: str, carrier: str | None,
        driver: str | None, dock: str | None,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM trips WHERE vehicle_no=? AND status!=? ORDER BY created_at DESC LIMIT 1",
            (vehicle_no, TRIP_DEPARTED)).fetchone()
        if row is not None:
            return dict(row)
        new_no = _uid("TRIP")
        conn.execute(
            "INSERT INTO trips(trip_no,vehicle_no,carrier,driver,dock,status,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (new_no, vehicle_no, carrier, driver, dock, TRIP_AT_DOCK, now_text()))
        return _row_dict(conn.execute("SELECT * FROM trips WHERE trip_no=?", (new_no,)).fetchone())

    def _create_waybill_row(
        self, conn: sqlite3.Connection, *, trip: dict[str, Any], waybill_no: str | None,
        record_type: str, transport_time: str | None, actual_loading_time: str | None,
        source_refs: list[str], remark: str | None = None,
    ) -> dict[str, Any]:
        occupied = conn.execute(
            "SELECT * FROM occupancies WHERE trip_no=? ORDER BY id", (trip["trip_no"],)).fetchall()
        box_numbers = [o["box_no"] for o in occupied]
        snapshot = self._build_snapshot(conn, occupied)
        wno = str(waybill_no or _uid("WB-DV")).strip()
        if conn.execute("SELECT 1 FROM waybills WHERE waybill_no=?", (wno,)).fetchone():
            raise DepartureVerifyError("WAYBILL_NO_EXISTS", f"运单号 {wno} 已存在", status=409)
        snapshot_at = now_text()
        conn.execute(
            "INSERT INTO waybills(waybill_no,trip_no,dispatch_no,vehicle_no,carrier,record_type,"
            "transport_time,actual_loading_time,cargo_snapshot,box_numbers,box_count,"
            "source_confirm_refs,created_at,snapshot_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (wno, trip["trip_no"], None, trip["vehicle_no"], trip.get("carrier"), record_type,
             transport_time, actual_loading_time, _dumps(snapshot), _dumps(box_numbers),
             len(box_numbers), _dumps(source_refs), now_text(), snapshot_at),
        )
        # 若由调度链路创建，回填 dispatch_no（同一事务内找最新调度单）
        disp = conn.execute(
            "SELECT dispatch_no FROM dispatch_orders WHERE trip_no=? ORDER BY rowid DESC LIMIT 1",
            (trip["trip_no"],)).fetchone()
        if disp is not None:
            conn.execute("UPDATE waybills SET dispatch_no=? WHERE waybill_no=?",
                         (disp["dispatch_no"], wno))
        row = _row_dict(conn.execute("SELECT * FROM waybills WHERE waybill_no=?", (wno,)).fetchone())
        row["cargo_snapshot"] = snapshot
        row["box_numbers"] = box_numbers
        row["source_confirm_refs"] = source_refs
        return row

    @staticmethod
    def _build_snapshot(conn: sqlite3.Connection, occupied: list[sqlite3.Row]) -> list[dict[str, Any]]:
        """复制运走时点的箱号名单与全部实际核查结果（深拷贝为纯 JSON 数据）。"""
        snapshot: list[dict[str, Any]] = []
        for o in occupied:
            box = conn.execute("SELECT * FROM boxes WHERE box_no=?", (o["box_no"],)).fetchone()
            pass_insp = conn.execute(
                "SELECT * FROM inspections WHERE id=?", (o["pass_inspection_id"],)).fetchone()
            history = [dict(r) for r in conn.execute(
                "SELECT id,kind,round,conclusion,packaging,reason,inspector,created_at "
                "FROM inspections WHERE box_no=? ORDER BY id", (o["box_no"],)).fetchall()]
            fail_reasons = [
                {"inspection_id": h["id"], "kind": h["kind"], "reason": h["reason"],
                 "created_at": h["created_at"]}
                for h in history if h["conclusion"] == FAIL and h.get("reason")
            ]
            snapshot.append({
                "box_no": o["box_no"],
                "batch_no": o["batch_no"] or (box["batch_no"] if box else None),
                "cargo_name": box["cargo_name"] if box else None,
                "occupied_at": o["occupied_at"],
                "confirm_ref": o["confirm_ref"],
                "pack_pass_result": {
                    "inspection_id": pass_insp["id"] if pass_insp else o["pass_inspection_id"],
                    "kind": pass_insp["kind"] if pass_insp else None,
                    "round": pass_insp["round"] if pass_insp else None,
                    "conclusion": pass_insp["conclusion"] if pass_insp else PASS,
                    "packaging": pass_insp["packaging"] if pass_insp else None,
                    "inspector": pass_insp["inspector"] if pass_insp else None,
                    "created_at": pass_insp["created_at"] if pass_insp else None,
                },
                "inspection_history_at_record": history,
                "failure_reasons_original": fail_reasons,
            })
        return snapshot

    def get_waybill(self, waybill_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM waybills WHERE waybill_no=?", (waybill_no,)).fetchone()
            if row is None:
                return None
            return {
                **dict(row),
                "cargo_snapshot": _loads(row["cargo_snapshot"], []),
                "box_numbers": _loads(row["box_numbers"], []),
                "source_confirm_refs": _loads(row["source_confirm_refs"], []),
            }

    def list_waybills(self, trip_no: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if trip_no:
                rows = conn.execute("SELECT * FROM waybills WHERE trip_no=? ORDER BY rowid",
                                    (trip_no,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM waybills ORDER BY rowid").fetchall()
            return [
                {
                    **dict(r),
                    "cargo_snapshot": _loads(r["cargo_snapshot"], []),
                    "box_numbers": _loads(r["box_numbers"], []),
                    "source_confirm_refs": _loads(r["source_confirm_refs"], []),
                }
                for r in rows
            ]


# 进程级单例：无连接状态，可被路由与测试共用
departure_service = DepartureVerifyService()


# ── 模块级便捷函数（与 dispatch_feature 的函数式风格对齐，便于直接导入测试） ──

def seed_demo_scenario(reset: bool = False) -> dict[str, Any]:
    return departure_service.seed_demo_scenario(reset=reset)


def reset_demo() -> dict[str, Any]:
    return departure_service.reset_demo()


def verification_view(**kwargs: Any) -> dict[str, Any]:
    return departure_service.verification_view(**kwargs)


def exit_orders(**kwargs: Any) -> list[dict[str, Any]]:
    return departure_service.exit_orders(**kwargs)


def remaining_boxes(**kwargs: Any) -> list[dict[str, Any]]:
    return departure_service.remaining_boxes(**kwargs)


def record_inspection(**kwargs: Any) -> dict[str, Any]:
    return departure_service.record_inspection(**kwargs)


def box_reason_history(box_no: str) -> dict[str, Any]:
    return departure_service.box_reason_history(box_no)


def get_box(box_no: str) -> dict[str, Any] | None:
    return departure_service.get_box(box_no)


def open_trip(**kwargs: Any) -> dict[str, Any]:
    return departure_service.open_trip(**kwargs)


def list_trips() -> list[dict[str, Any]]:
    return departure_service.list_trips()


def get_trip(trip_no: str) -> dict[str, Any] | None:
    return departure_service.get_trip(trip_no)


def mark_departed(trip_no: str, *, departed_at: str | None = None) -> dict[str, Any]:
    return departure_service.mark_departed(trip_no, departed_at=departed_at)


def trip_boxes(trip_no: str) -> list[dict[str, Any]]:
    return departure_service.trip_boxes(trip_no)


def submit_loading_confirmation(**kwargs: Any) -> dict[str, Any]:
    return departure_service.submit_loading_confirmation(**kwargs)


def get_confirmation(confirm_ref: str) -> dict[str, Any] | None:
    return departure_service.get_confirmation(confirm_ref)


def list_confirmations(trip_no: str | None = None) -> list[dict[str, Any]]:
    return departure_service.list_confirmations(trip_no)


def dispatch_vehicle(**kwargs: Any) -> dict[str, Any]:
    return departure_service.dispatch_vehicle(**kwargs)


def list_dispatches() -> list[dict[str, Any]]:
    return departure_service.list_dispatches()


def register_waybill(**kwargs: Any) -> dict[str, Any]:
    return departure_service.register_waybill(**kwargs)


def supplement_waybill(**kwargs: Any) -> dict[str, Any]:
    return departure_service.supplement_waybill(**kwargs)


def get_waybill(waybill_no: str) -> dict[str, Any] | None:
    return departure_service.get_waybill(waybill_no)


def list_waybills(trip_no: str | None = None) -> list[dict[str, Any]]:
    return departure_service.list_waybills(trip_no)
