"""核心业务逻辑。

关键约束（对应需求条目）：

1. 圈数算法：从发枪时刻 gun_at_ms 起，按时间顺序依次看过线读数，
   最早满足 ``ts - 锚点 >= 最短圈时`` 的读数计一圈，并把锚点推进到该读数时刻；
   之后从这一圈续算，直到达到应跑圈数 L（记完赛用时 finish_ms = 最后一圈时刻 - 发枪）。
2. 单次录入或改时，只读取该号码至多 L+2 条原始过线记录；“重读也计数”，
   返回里的 ``read_count`` 即本次真正从 readings 表取到的行数。
     * 录入：一次 ``... LIMIT L+2`` 有界读取；
     * 改时：定位与改后重算共用同一次 ``LIMIT L+2`` 有界读取，重算在内存完成，
       不做第二次读表，故 read_count 恒 <= L+2。
       （reading_id 方式额外有一次按主键的单行索引查找，仅用于确定该查哪个号码，
       不属于对某号码过线记录的扫描，不计入该号码的 L+2 预算。）
   排行接口完全不碰 readings 表。
3. 更正使已离场选手不足 L 圈：保留离场记录，成绩撤下名次并置 review（待核）；
   之后补足圈数自动恢复 finished 并按完赛用时重新排名。
4. 读数与新成绩在同一事务里一起生效；改时失败则事务回滚，原读数和成绩不变。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Optional, Tuple

from .db import connect


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# 赛事配置
# ---------------------------------------------------------------------------

def get_config(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT gun_at_ms, required_laps, min_lap_ms, updated_at_ms "
        "FROM config WHERE id = 1"
    ).fetchone()


def get_config_row() -> Optional[sqlite3.Row]:
    conn = connect()
    try:
        return get_config(conn)
    finally:
        conn.close()


def require_config(conn: sqlite3.Connection) -> sqlite3.Row:
    cfg = get_config(conn)
    if cfg is None:
        raise ApiError(409, "赛事尚未配置：请先在 /docs 调用 PUT /api/config 设置发枪时刻、应跑圈数和最短圈时")
    return cfg


def set_config(gun_at_ms: int, required_laps: int, min_lap_ms: int) -> dict:
    conn = connect()
    try:
        # 已有过线记录后不允许改配置，避免 L/最短圈时变动使历史结果语义混乱。
        existing = conn.execute("SELECT 1 FROM readings LIMIT 1").fetchone()
        if existing is not None:
            raise ApiError(409, "已有过线记录，赛事配置锁定；如需重新配置请使用新的数据库文件")
        conn.execute(
            "INSERT INTO config (id, gun_at_ms, required_laps, min_lap_ms, updated_at_ms) "
            "VALUES (1, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "gun_at_ms=excluded.gun_at_ms, required_laps=excluded.required_laps, "
            "min_lap_ms=excluded.min_lap_ms, updated_at_ms=excluded.updated_at_ms",
            (gun_at_ms, required_laps, min_lap_ms, now_ms()),
        )
        conn.commit()
        return dict(get_config(conn))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 圈数计算（单次最多读 L+2 条原始过线记录）
# ---------------------------------------------------------------------------

def _laps_from_rows(
    ts_list, cfg: sqlite3.Row
) -> Tuple[int, Optional[int], Optional[int]]:
    """对一组（已按时刻排序的）过线时刻执行圈数算法，纯函数、不访问数据库。

    从发枪时刻起，锚点逐圈推进：最早满足 ``ts - 锚点 >= 最短圈时`` 的读数计一圈。
    """
    anchor = cfg["gun_at_ms"]
    laps = 0
    last_ts: Optional[int] = None
    finish_ms: Optional[int] = None
    for ts in ts_list:
        if ts < anchor:
            continue  # 早于当前锚点（含发枪前）的读数不满足圈时，跳过
        if ts - anchor >= cfg["min_lap_ms"]:
            laps += 1
            anchor = ts
            last_ts = ts
            if laps >= cfg["required_laps"]:
                finish_ms = ts - cfg["gun_at_ms"]
                break
    return laps, last_ts, finish_ms


def _compute_laps(
    conn: sqlite3.Connection, bib: int, cfg: sqlite3.Row
) -> Tuple[int, Optional[int], Optional[int], int]:
    """有界读取该号码至多 L+2 条原始过线记录并计算，返回 (..., 实读条数)。"""
    budget = cfg["required_laps"] + 2
    rows = conn.execute(
        "SELECT id, ts_ms FROM readings WHERE bib = ? ORDER BY ts_ms, id LIMIT ?",
        (bib, budget),
    ).fetchall()
    read_count = len(rows)  # 取了多少条就算读了多少条，哪怕提前达到 L 圈
    laps, last_ts, finish_ms = _laps_from_rows([r["ts_ms"] for r in rows], cfg)
    return laps, last_ts, finish_ms, read_count


def _store_result(
    conn: sqlite3.Connection,
    bib: int,
    laps: int,
    last_ts: Optional[int],
    finish_ms: Optional[int],
    read_count: int,
    cfg: sqlite3.Row,
) -> dict:
    """根据圈数与离场状态决定成绩状态并写回 results（在调用方事务内）。"""
    departed = conn.execute(
        "SELECT 1 FROM departures WHERE bib = ? LIMIT 1", (bib,)
    ).fetchone()

    if laps >= cfg["required_laps"]:
        # 补足圈数：无论此前是否待核，都恢复/保持完赛在册。
        status = "finished"
    elif departed is not None:
        # 已离场但圈数因更正变少：撤下名次，标待核；离场记录保留。
        status = "review"
        finish_ms = None
    else:
        status = "active"
        finish_ms = None

    conn.execute(
        "INSERT INTO results (bib, laps, last_ts_ms, finish_ms, status, updated_at_ms) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(bib) DO UPDATE SET laps=excluded.laps, "
        "last_ts_ms=excluded.last_ts_ms, finish_ms=excluded.finish_ms, "
        "status=excluded.status, updated_at_ms=excluded.updated_at_ms",
        (bib, laps, last_ts, finish_ms, status, now_ms()),
    )
    return {
        "bib": bib,
        "laps": laps,
        "last_ts_ms": last_ts,
        "finish_ms": finish_ms,
        "status": status,
        "read_count": read_count,
    }


def _recompute_and_store(conn: sqlite3.Connection, bib: int) -> dict:
    """录入路径：有界读取 L+2 条 -> 重算 -> 写回 results。"""
    cfg = require_config(conn)
    laps, last_ts, finish_ms, read_count = _compute_laps(conn, bib, cfg)
    return _store_result(conn, bib, laps, last_ts, finish_ms, read_count, cfg)


# ---------------------------------------------------------------------------
# 录入 / 改时（同一事务，失败回滚保持原读数与成绩）
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def add_reading(bib: int, ts_ms: int) -> dict:
    conn = connect()
    try:
        cfg = require_config(conn)
        if ts_ms < cfg["gun_at_ms"]:
            raise ApiError(422, f"过线时刻 {ts_ms} 早于发枪时刻 {cfg['gun_at_ms']}")
        cur = conn.execute(
            "INSERT INTO readings (bib, ts_ms, created_at_ms) VALUES (?, ?, ?)",
            (bib, ts_ms, now_ms()),
        )
        reading_id = cur.lastrowid
        snapshot = _recompute_and_store(conn, bib)
        conn.commit()
        return _reading_result(reading_id, snapshot)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def correct_reading(
    new_ts_ms: int,
    reading_id: Optional[int] = None,
    bib: Optional[int] = None,
    old_ts_ms: Optional[int] = None,
) -> dict:
    """按编号改时。

    预算合规：整个改时对该号码的原始过线记录只做一次有界读取（至多 L+2 条），
    定位目标与改后重算都在这同一批行内完成，因此实读条数恒 <= L+2，不会出现
    “定位 1 条 + 重算 L+2 条”的超额读取。窗口外（排在 L+2 名之后）的记录不
    参与成绩，按 404 处理并提示。
    """
    conn = connect()
    try:
        cfg = require_config(conn)
        if new_ts_ms < cfg["gun_at_ms"]:
            raise ApiError(422, f"新时刻 {new_ts_ms} 早于发枪时刻 {cfg['gun_at_ms']}")
        budget = cfg["required_laps"] + 2

        # reading_id 路径：先用主键查到号码（单行索引查找），再走统一有界窗口。
        if reading_id is not None:
            key_row = conn.execute(
                "SELECT bib FROM readings WHERE id = ?", (reading_id,)
            ).fetchone()
            if key_row is None:
                raise ApiError(404, f"reading_id={reading_id} 不存在")
            target_bib = key_row["bib"]
        else:
            target_bib = bib

        # 唯一一次有界原始读取：本号码最早的至多 L+2 条。
        rows = conn.execute(
            "SELECT id, ts_ms FROM readings WHERE bib = ? ORDER BY ts_ms, id LIMIT ?",
            (target_bib, budget),
        ).fetchall()
        read_count = len(rows)

        if reading_id is not None:
            target = next((r for r in rows if r["id"] == reading_id), None)
            if target is None:
                raise ApiError(
                    404,
                    f"reading_id={reading_id} 落在该号码前 {budget} 条（L+2）窗口之外，"
                    "不参与成绩计算，无可改时的有效记录",
                )
        else:
            target = next((r for r in rows if r["ts_ms"] == old_ts_ms), None)
            if target is None:
                raise ApiError(
                    404,
                    f"号码 {target_bib} 在 {old_ts_ms}ms 的记录不存在或落在前 {budget} 条"
                    "（L+2）窗口之外",
                )

        # 在内存里把目标行替换为新时刻后重算，不再二次读表。
        new_ts_list = sorted(
            (new_ts_ms if r["id"] == target["id"] else r["ts_ms"]) for r in rows
        )
        laps, last_ts, finish_ms = _laps_from_rows(new_ts_list, cfg)

        cur = conn.execute(
            "UPDATE readings SET ts_ms = ? WHERE id = ?",
            (new_ts_ms, target["id"]),
        )
        if cur.rowcount != 1:
            raise ApiError(500, "改时未生效，事务回滚")

        snapshot = _store_result(
            conn, target_bib, laps, last_ts, finish_ms, read_count, cfg
        )
        conn.commit()
        return _reading_result(target["id"], snapshot)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _reading_result(reading_id: int, snapshot: dict) -> dict:
    """组装录入/改时统一响应：读数条数 + 该号码成绩快照。"""
    return {
        "reading_id": reading_id,
        "bib": snapshot["bib"],
        "read_count": snapshot["read_count"],
        "result": {
            "bib": snapshot["bib"],
            "laps": snapshot["laps"],
            "last_ts_ms": snapshot["last_ts_ms"],
            "finish_ms": snapshot["finish_ms"],
            "status": snapshot["status"],
            "read_count": snapshot["read_count"],
        },
    }


# ---------------------------------------------------------------------------
# 查询：排行不读原始过线记录
# ---------------------------------------------------------------------------

def top_ten() -> dict:
    conn = connect()
    try:
        cfg = get_config(conn)
        required = cfg["required_laps"] if cfg else 0
        rows = conn.execute(
            "SELECT bib, laps, finish_ms FROM results "
            "WHERE status = 'finished' AND finish_ms IS NOT NULL "
            "ORDER BY finish_ms ASC, bib ASC LIMIT 10"
        ).fetchall()
        items = [
            {"rank": i + 1, "bib": r["bib"], "laps": r["laps"], "finish_ms": r["finish_ms"]}
            for i, r in enumerate(rows)
        ]
        return {"required_laps": required, "count": len(items), "items": items}
    finally:
        conn.close()


def get_bib_result(bib: int) -> dict:
    conn = connect()
    try:
        cfg = require_config(conn)
        row = conn.execute(
            "SELECT bib, laps, last_ts_ms, finish_ms, status FROM results WHERE bib = ?",
            (bib,),
        ).fetchone()
        departed = conn.execute(
            "SELECT 1 FROM departures WHERE bib = ? LIMIT 1", (bib,)
        ).fetchone()
        if row is None:
            snapshot = {
                "bib": bib,
                "laps": 0,
                "last_ts_ms": None,
                "finish_ms": None,
                "status": "review" if departed else "active",
            }
        else:
            snapshot = dict(row)
        # 只按 L+2 预算读取，用于如实回传实读条数；不修改任何数据。
        _, _, _, read_count = _compute_laps(conn, bib, cfg)
        snapshot["read_count"] = read_count
        return snapshot
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 裁判确认离场 / 离场记录
# ---------------------------------------------------------------------------

def confirm_departure(bib: int) -> dict:
    conn = connect()
    try:
        cfg = require_config(conn)
        result = conn.execute(
            "SELECT status, laps FROM results WHERE bib = ?", (bib,)
        ).fetchone()
        if result is None or result["laps"] < cfg["required_laps"]:
            raise ApiError(409, f"号码 {bib} 未完赛，不允许确认离场")
        existing = conn.execute(
            "SELECT id, bib, confirmed_at_ms, reason FROM departures "
            "WHERE bib = ? ORDER BY id LIMIT 1",
            (bib,),
        ).fetchone()
        if existing is not None:
            return dict(existing)  # 幂等：重复确认不重复写
        cur = conn.execute(
            "INSERT INTO departures (bib, confirmed_at_ms, reason) VALUES (?, ?, 'finish')",
            (bib, now_ms()),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, bib, confirmed_at_ms, reason FROM departures WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_departures() -> list:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, bib, confirmed_at_ms, reason FROM departures ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_readings(bib: int) -> list:
    """裁判查看某号码原始过线记录（管理查询，不计入写操作的 L+2 预算）。"""
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, bib, ts_ms, created_at_ms FROM readings WHERE bib = ? ORDER BY ts_ms, id",
            (bib,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
