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
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .db import connect

MAX_AWARDS = 8
MAX_MEDALS = 32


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
        # 写事务开始即抢占写锁：与改时/发放并发时按某一先后顺序串行执行。
        conn.execute("BEGIN IMMEDIATE")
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
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if "locked" in str(exc).lower():
            raise ApiError(503, "数据库忙，请重试")
        raise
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
        # 写事务开始即抢占写锁：与发放在同一串行顺序下执行，结果符合某个先后次序。
        conn.execute("BEGIN IMMEDIATE")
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
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if "locked" in str(exc).lower():
            raise ApiError(503, "数据库忙，请重试")
        raise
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
        conn.execute("BEGIN IMMEDIATE")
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



# ---------------------------------------------------------------------------
# 颁奖台：奖项设置、待发名单、确认发放
# ---------------------------------------------------------------------------
#
# 规则对应：
#   * 选手可符合多个奖项资格，但最多领一枚奖牌 —— 每名选手至多获一项奖。
#   * 待发名单先使全场可发奖牌数最多；总数相同则按奖项顺序逐项比较名单，
#     每项从第一位比起：用时短者优先、同用时号码小者优先，空位排最后。
#     等价于在所有“发牌数最大”的分配中，取按奖项顺序字典序最小的名单。
#   * 每项从未领奖完赛成绩中取回至多“全场未发奖牌数”条（重读也计数），
#     返回各项实取条数；名额总和上限 32 使问题规模极小。
#   * 成绩与已发记录在同一读事务（同一时点）内读取。
#   * 确认发放以确认时重新计算的名单为准；失败不占名额、已发奖牌占位；
#     同一奖项+号码重试返回原记录（持久化，重启后仍可查）。
#   * 发放与改时均在 BEGIN IMMEDIATE 写事务内串行，结果等价于某个先后顺序。


def _validate_award_defs(awards: Sequence[dict]) -> None:
    if not awards:
        raise ApiError(422, "至少需要设置 1 个奖项")
    if len(awards) > MAX_AWARDS:
        raise ApiError(422, f"最多设置 {MAX_AWARDS} 个奖项，收到 {len(awards)} 个")
    codes: Set[str] = set()
    priorities: Set[int] = set()
    total = 0
    for a in awards:
        code = a["code"]
        if not code or not code.strip():
            raise ApiError(422, "奖项代码不能为空")
        if code in codes:
            raise ApiError(422, f"奖项代码重复：{code}")
        codes.add(code)
        if a["priority"] in priorities:
            raise ApiError(422, f"奖项优先顺序重复：{a['priority']}")
        priorities.add(a["priority"])
        total += a["quota"]
    if total > MAX_MEDALS:
        raise ApiError(422, f"奖牌总数 {total} 超过上限 {MAX_MEDALS}")


def set_awards(awards: Sequence[dict]) -> dict:
    """整体设置奖项（按优先顺序）；已发奖牌保留。仍挂有已发奖牌的奖项不可删除。"""
    _validate_award_defs(awards)
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing_codes = {
            r["code"] for r in conn.execute("SELECT code FROM awards").fetchall()
        }
        new_codes = {a["code"] for a in awards}
        removed = existing_codes - new_codes
        if removed:
            placeholders = ",".join("?" for _ in removed)
            issued = conn.execute(
                f"SELECT DISTINCT award_code FROM medal_issues "
                f"WHERE award_code IN ({placeholders})",
                tuple(removed),
            ).fetchall()
            if issued:
                raise ApiError(
                    409,
                    "以下奖项已有发放记录，不能删除：" + ",".join(r[0] for r in issued),
                )
            conn.execute(
                f"DELETE FROM awards WHERE code IN ({placeholders})",
                tuple(removed),
            )
        for a in awards:
            # 名额不得低于该奖项已发数（已发奖牌占名额，不能凭空缩水）。
            already = conn.execute(
                "SELECT COUNT(*) AS n FROM medal_issues WHERE award_code = ?",
                (a["code"],),
            ).fetchone()["n"]
            if a["quota"] < already:
                raise ApiError(
                    409,
                    f"奖项 {a['code']} 名额 {a['quota']} 小于已发奖牌数 {already}",
                )
            conn.execute(
                "INSERT INTO awards (code, name, priority, quota) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(code) DO UPDATE SET name=excluded.name, "
                "priority=excluded.priority, quota=excluded.quota",
                (a["code"], a["name"], a["priority"], a["quota"]),
            )
        conn.execute("DELETE FROM award_eligibility")
        for a in awards:
            for bib in sorted(set(a["eligible_bibs"])):
                conn.execute(
                    "INSERT OR IGNORE INTO award_eligibility (award_code, bib) "
                    "VALUES (?, ?)",
                    (a["code"], bib),
                )
        conn.commit()
        return list_awards(conn=conn)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_awards(conn: Optional[sqlite3.Connection] = None) -> dict:
    own = conn is None
    if own:
        conn = connect()
    try:
        rows = conn.execute(
            "SELECT code, name, priority, quota FROM awards ORDER BY priority"
        ).fetchall()
        items = []
        for r in rows:
            bibs = [
                x[0]
                for x in conn.execute(
                    "SELECT bib FROM award_eligibility WHERE award_code = ? ORDER BY bib",
                    (r["code"],),
                ).fetchall()
            ]
            items.append(
                {
                    "code": r["code"],
                    "name": r["name"],
                    "priority": r["priority"],
                    "quota": r["quota"],
                    "eligible_bibs": bibs,
                }
            )
        return {
            "max_awards": MAX_AWARDS,
            "max_medals": MAX_MEDALS,
            "total_medals": sum(i["quota"] for i in items),
            "count": len(items),
            "awards": items,
        }
    finally:
        if own:
            conn.close()


def _build_candidates(conn: sqlite3.Connection):
    """按奖项分别从数据库取回待发候选，返回 (奖项, 每项候选, 每项实取条数, 上限)。

    规则：每项从数据库取回的“未领奖完赛成绩”至多等于**全场未发奖牌数**；
    重读也计数。故每项只做一次 ``... LIMIT k`` 的有界读取（k = 未发奖牌数），
    再按本奖项资格过滤；已获任何奖牌的号码不作为候选。
    """
    awards = conn.execute(
        "SELECT code, name, priority, quota FROM awards ORDER BY priority"
    ).fetchall()
    issued_by_award: Dict[str, Set[int]] = {a["code"]: set() for a in awards}
    issued_bibs: Set[int] = set()
    for r in conn.execute("SELECT award_code, bib FROM medal_issues ORDER BY id").fetchall():
        issued_bibs.add(r["bib"])
        if r["award_code"] in issued_by_award:
            issued_by_award[r["award_code"]].add(r["bib"])

    total_quota = sum(a["quota"] for a in awards)
    issued_total = sum(len(s) for s in issued_by_award.values())
    # 全场未发奖牌数：每项取回条数上限，也用于“重读也计数”的计量。
    max_reads = max(0, total_quota - issued_total)
    limit = max_reads

    cand: List[List[Tuple[int, int]]] = []
    rows_read: List[int] = []
    for a in awards:
        # 一次有界读取：只取本奖项有资格、且未领任何奖牌的完赛成绩，
        # 按 (用时, 号码) 排序取前 limit 条；实取多少就报多少（重读也计数）。
        fetched = conn.execute(
            "SELECT r.bib, r.finish_ms FROM results r "
            "JOIN award_eligibility e ON e.bib = r.bib AND e.award_code = ? "
            "WHERE r.status = 'finished' AND r.finish_ms IS NOT NULL "
            "AND r.bib NOT IN (SELECT bib FROM medal_issues) "
            "ORDER BY r.finish_ms ASC, r.bib ASC LIMIT ?",
            (a["code"], limit),
        ).fetchall()
        rows_read.append(len(fetched))
        issued = issued_by_award[a["code"]]
        cand.append(
            [(r["finish_ms"], r["bib"]) for r in fetched if r["bib"] not in issued]
        )
    return awards, cand, rows_read, max_reads


def _slate(
    awards: Sequence[sqlite3.Row],
    cand: Sequence[Sequence[Tuple[int, int]]],
    issued_fill: Sequence[int],
) -> List[List[Tuple[int, int]]]:
    """最大发牌数下按奖项顺序字典序最优的名单。

    把每个奖项拆成 ``cap[j]`` 个名额槽（按奖项顺序、再按槽位先后编号），
    用“带锁定名额的二分图最大匹配”逐个名额判定：
    对当前槽位，按候选顺序尝试每个尚未使用的号码；若把该号码锁给此槽后
    仍能通过增广路达到全局最大匹配数，则采用（即该位取字典序最小）。
    否则试下一号码，全都不行则此槽留空。
    """
    n = len(awards)
    cap = [max(0, awards[j]["quota"] - issued_fill[j]) for j in range(n)]
    slots: List[Tuple[int, int]] = []  # (奖项下标, 槽位序号)
    for j in range(n):
        for k in range(cap[j]):
            slots.append((j, k))

    # 每个槽位的候选选手（按名单比较序，去重）。
    slot_cands: List[List[int]] = []
    for j, _k in slots:
        seen: Set[int] = set()
        lst = []
        for _finish, bib in cand[j]:
            if bib not in seen:
                seen.add(bib)
                lst.append(bib)
        slot_cands.append(lst)

    chosen: Dict[int, int] = {}  # 槽位下标 -> 号码（已锁定）
    used: Set[int] = set()

    def max_matching_with_locks() -> int:
        """当前锁定不变时，其余槽位最多还能匹配多少（含已锁定）。"""
        # 右部：号码；左部：槽位。先放锁定，再对余下槽位按顺序增广。
        match_bib: Dict[int, int] = {}  # 号码 -> 槽位
        for si, bib in chosen.items():
            match_bib[bib] = si

        def augment(si: int, seen: Set[int]) -> bool:
            for bib in slot_cands[si]:
                if bib in seen:
                    continue
                seen.add(bib)
                cur = match_bib.get(bib)
                if cur is None:
                    match_bib[bib] = si
                    return True
                if cur in chosen:
                    continue  # 锁定槽位不可挪
                if augment(cur, seen):
                    match_bib[bib] = si
                    return True
            return False

        for si in range(len(slots)):
            if si in chosen:
                continue
            augment(si, set())
        return len(match_bib)

    best_total = max_matching_with_locks()

    for si, (j, _k) in enumerate(slots):
        if si in chosen:
            continue
        for bib in slot_cands[si]:
            if bib in used:
                continue
            chosen[si] = bib
            used.add(bib)
            if max_matching_with_locks() >= best_total:
                break  # 锁定该号码仍可达最大，采用（字典序最小）
            del chosen[si]
            used.discard(bib)
        # 若所有号码都保不住最大总数，则此槽留空（不写入 chosen）。

    # 组装：每个奖项的名单按槽位顺序取已锁定号码，保持候选顺序。
    result: List[List[Tuple[int, int]]] = [[] for _ in range(n)]
    slot_index = 0
    finish_of = [
        {bib: f for f, bib in cand[j]} for j in range(n)  # 按奖项分别映射
    ]
    for j in range(n):
        for _k in range(cap[j]):
            si = slot_index
            slot_index += 1
            if si in chosen:
                bib = chosen[si]
                result[j].append((finish_of[j][bib], bib))
        result[j].sort(key=lambda x: (x[0], x[1]))
    return result


def _slate_payload(conn: sqlite3.Connection) -> dict:
    """在调用方事务内计算待发名单（供查询与发放共用同一口径）。"""
    awards, cand, rows_read, max_reads = _build_candidates(conn)
    if not awards:
        raise ApiError(409, "尚未设置奖项：请先在 /docs 调用 PUT /api/awards")
    issued_fill = [
        len(
            conn.execute(
                "SELECT 1 FROM medal_issues WHERE award_code = ?", (a["code"],)
            ).fetchall()
        )
        for a in awards
    ]
    choice = _slate(awards, cand, issued_fill)

    items = []
    total_planned = 0
    for idx, a in enumerate(awards):
        planned = choice[idx]
        total_planned += len(planned)
        items.append(
            {
                "code": a["code"],
                "name": a["name"],
                "priority": a["priority"],
                "quota": a["quota"],
                "issued": issued_fill[idx],
                "planned_count": len(planned),
                "planned_total": issued_fill[idx] + len(planned),
                "planned": [{"bib": bib, "finish_ms": f} for f, bib in planned],
                "rows_read": rows_read[idx],
            }
        )
    return {
        "total_planned": total_planned,
        "as_of_ms": now_ms(),
        "max_reads": max_reads,
        "max_reads_used": max(rows_read) if rows_read else 0,
        "awards": items,
    }


def award_slate() -> dict:
    """计算待发名单；成绩与已发记录在同一读事务（同一时点）内读取。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        payload = _slate_payload(conn)
        conn.commit()
        return payload
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def issue_medal(award_code: str, bib: int) -> dict:
    """按“奖项 + 号码”确认发放，以确认时重新计算的名单为准。

    - 同一奖项+号码已发：返回原记录（幂等，重启后仍可查）。
    - 失败（不在名单/奖项已满/已有其他奖牌）不占名额，不写记录。
    - 与改时或另一发放并发：BEGIN IMMEDIATE 串行，结果符合某个先后顺序。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        awards = conn.execute(
            "SELECT code FROM awards ORDER BY priority"
        ).fetchall()
        if not any(a["code"] == award_code for a in awards):
            raise ApiError(404, f"奖项 {award_code} 不存在")

        existing = conn.execute(
            "SELECT id, award_code, bib, finish_ms, issued_at_ms FROM medal_issues "
            "WHERE award_code = ? AND bib = ?",
            (award_code, bib),
        ).fetchone()
        if existing is not None:
            out = dict(existing)
            out["replayed"] = True
            conn.commit()
            return out

        other = conn.execute(
            "SELECT award_code FROM medal_issues WHERE bib = ? LIMIT 1", (bib,)
        ).fetchone()
        if other is not None:
            raise ApiError(409, f"号码 {bib} 已获 {other['award_code']} 奖牌，最多领一枚")

        # 以确认时重新计算的名单为准；名单里的 finish_ms 即确认时的成绩。
        payload = _slate_payload(conn)
        item = next((x for x in payload["awards"] if x["code"] == award_code), None)
        slot = next(
            (p for p in (item["planned"] if item else []) if p["bib"] == bib), None
        )
        if slot is None:
            if item is not None and item["issued"] >= item["quota"]:
                raise ApiError(409, f"奖项 {award_code} 名额已满")
            raise ApiError(409, f"号码 {bib} 不在奖项 {award_code} 的当前待发名单中")

        finish_ms = slot["finish_ms"]
        issued_at = now_ms()
        cur = conn.execute(
            "INSERT INTO medal_issues (award_code, bib, finish_ms, issued_at_ms) "
            "VALUES (?, ?, ?, ?)",
            (award_code, bib, finish_ms, issued_at),
        )
        issue_id = cur.lastrowid
        conn.commit()
        return {
            "id": issue_id,
            "award_code": award_code,
            "bib": bib,
            "finish_ms": finish_ms,
            "issued_at_ms": issued_at,
            "replayed": False,
        }
    except sqlite3.IntegrityError:
        # 并发唯一约束兜底：已由另一事务写入则返回原记录。
        conn.rollback()
        return _fetch_issue(award_code, bib)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _fetch_issue(award_code: str, bib: int) -> dict:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id, award_code, bib, finish_ms, issued_at_ms FROM medal_issues "
            "WHERE award_code = ? AND bib = ?",
            (award_code, bib),
        ).fetchone()
        if row is None:
            raise ApiError(409, "发放冲突，请重试")
        out = dict(row)
        out["replayed"] = True
        return out
    finally:
        conn.close()


def list_medal_issues() -> list:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, award_code, bib, finish_ms, issued_at_ms "
            "FROM medal_issues ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
