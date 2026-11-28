"""颁奖台：奖项设置、待发名单（最大可发 + 字典序最优）、确认发放、并发与幂等。

每个用例使用独立临时数据库（见 conftest.py），配置为 5 圈、每圈 10000ms。
"""

import threading

from tests.conftest import LAPS


def _post(client, bib, ts):
    return client.post("/api/readings", json={"bib": bib, "ts_ms": ts})


def _finish(client, bib, finish_ts):
    """补齐 5 圈：前 4 圈 10000..40000，末圈为 finish_ts（>=50000）。"""
    for ts in (10000, 20000, 30000, 40000):
        _post(client, bib, ts)
    r = _post(client, bib, finish_ts)
    assert r.json()["result"]["status"] == "finished", r.text
    return r


def _set_awards(client, awards):
    r = client.put("/api/awards", json={"awards": awards})
    return r


def _award(code, priority, quota, bibs, name=None):
    return {
        "code": code,
        "name": name or code,
        "priority": priority,
        "quota": quota,
        "eligible_bibs": bibs,
    }


def _planned(client):
    return {
        it["code"]: [p["bib"] for p in it["planned"]]
        for it in client.get("/api/awards/slate").json()["awards"]
    }


# ------------------------------ 奖项设置 ---------------------------------

def test_setup_limits_and_validation(client):
    ok = _set_awards(client, [_award("A", 1, 2, [1]), _award("B", 2, 1, [2])])
    assert ok.status_code == 200
    body = ok.json()
    assert body["total_medals"] == 3
    assert [a["code"] for a in body["awards"]] == ["A", "B"]
    assert body["awards"][0]["eligible_bibs"] == [1]

    # 超过 8 项
    too_many = [_award(f"X{i}", i + 1, 1, [i + 1]) for i in range(9)]
    assert _set_awards(client, too_many).status_code == 422

    # 奖牌总数超过 32
    too_many_medals = [_award(f"Y{i}", i + 1, 5, [i + 1]) for i in range(7)]  # 35
    assert _set_awards(client, too_many_medals).status_code == 422

    # 优先级重复
    dup_pri = [_award("P", 1, 1, [1]), _award("Q", 1, 1, [2])]
    assert _set_awards(client, dup_pri).status_code == 422

    # 代码重复
    dup_code = [_award("R", 1, 1, [1]), _award("R", 2, 1, [2])]
    assert _set_awards(client, dup_code).status_code == 422


def test_slate_requires_awards(client):
    r = client.get("/api/awards/slate")
    assert r.status_code == 409


# ---------------------------- 名单：最大数量 -----------------------------

def test_slate_maximizes_total_medals(client):
    # 1..4 完赛：101 最快，其余依次更慢。
    _finish(client, 101, 50000)
    _finish(client, 102, 51000)
    _finish(client, 103, 52000)
    _finish(client, 104, 53000)
    # A 只收 101/102，B 只收 101/102 —— 每项名额 1，最多只能发 2 枚（各取一人）。
    _set_awards(
        client,
        [_award("A", 1, 1, [101, 102]), _award("B", 2, 1, [101, 102])],
    )
    slate = client.get("/api/awards/slate").json()
    assert slate["total_planned"] == 2
    planned = _planned(client)
    # 均按用时优先：A 取 101，B 取 102。
    assert planned == {"A": [101], "B": [102]}


def test_cross_award_single_medal_and_backfill(client):
    # 三名完赛，A/B 项均有资格；每项名额 1。
    _finish(client, 201, 50000)  # 最快
    _finish(client, 202, 52000)
    _finish(client, 203, 54000)
    _set_awards(
        client,
        [_award("A", 1, 1, [201, 202, 203]), _award("B", 2, 1, [201, 202, 203])],
    )
    planned = _planned(client)
    assert planned == {"A": [201], "B": [202]}  # 202 兼报 B 项补位

    # 给 A 发 201，B 发 202：各得一枚。
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 201}).status_code == 200
    assert client.post("/api/awards/issue", json={"award_code": "B", "bib": 202}).status_code == 200

    # 201 已领 A 奖，不能再领 B（最多一枚），且 B 已满/无待发。
    r = client.post("/api/awards/issue", json={"award_code": "B", "bib": 201})
    assert r.status_code == 409


def test_lexicographic_tiebreak_with_equal_totals(client):
    # 构造总数相同但名单不同：A 名额 1、B 名额 1。
    # A 只收 11（慢）与 12（快），B 同样；每项取 1，总数恒为 2。
    # 字典序优先：A 取最快者，B 再取剩下最快者。
    _finish(client, 11, 60000)  # 慢
    _finish(client, 12, 50000)  # 快
    _set_awards(
        client,
        [_award("A", 1, 1, [11, 12]), _award("B", 2, 1, [11, 12])],
    )
    planned = _planned(client)
    assert planned == {"A": [12], "B": [11]}


def test_quota_and_eligibility_filter(client):
    for i, bib in enumerate(range(301, 306)):
        _finish(client, bib, 50000 + i * 1000)
    # 只 302、304 有 A 资格，名额 3 => 只能列 2 人。
    _set_awards(client, [_award("A", 1, 3, [302, 304])])
    planned = _planned(client)
    assert planned == {"A": [302, 304]}  # 按用时（302 快于 304）
    slate = client.get("/api/awards/slate").json()
    item = slate["awards"][0]
    assert item["planned_count"] == 2 and item["planned_total"] == 2


def test_unfinished_never_in_slate(client):
    _post(client, 401, 10000)  # 仅 1 圈
    _finish(client, 402, 50000)
    _set_awards(client, [_award("A", 1, 2, [401, 402])])
    assert _planned(client) == {"A": [402]}


def test_earlier_award_wins_when_total_ties(client):
    """总发牌数相同的情况下，靠前奖项优先占人（空位排最后）。"""
    _finish(client, 21, 50000)
    _finish(client, 22, 52000)
    # A 名额 2、B 名额 2，都只收 21/22。总上限都是 2（只有两名选手）。
    # 字典序：A 先拿满 [21, 22]，B 空；而不是 A=[21]、B=[22]。
    _set_awards(
        client,
        [_award("A", 1, 2, [21, 22]), _award("B", 2, 2, [21, 22])],
    )
    planned = _planned(client)
    assert planned == {"A": [21, 22], "B": []}
    slate = client.get("/api/awards/slate").json()
    assert slate["total_planned"] == 2


# ------------------------- 每项读取条数上限 ------------------------------

def test_rows_read_bounded_by_unissued_medals(client):
    # 20 名完赛，保证候选远超未发奖牌数。
    for i in range(20):
        _finish(client, 500 + i, 50000 + i * 1000)
    # 名额总和 = 3 + 2 = 5 => 未发奖牌数 5。
    _set_awards(
        client,
        [_award("A", 1, 3, list(range(500, 520))), _award("B", 2, 2, list(range(500, 520)))],
    )
    slate = client.get("/api/awards/slate").json()
    assert slate["max_reads"] == 5
    for item in slate["awards"]:
        assert item["rows_read"] <= 5
    assert slate["max_reads_used"] <= 5


def test_rows_read_decreases_after_issue(client):
    for i in range(10):
        _finish(client, 600 + i, 50000 + i * 1000)
    _set_awards(client, [_award("A", 1, 3, list(range(600, 610)))])
    s1 = client.get("/api/awards/slate").json()
    assert s1["max_reads"] == 3 and s1["max_reads_used"] == 3
    client.post("/api/awards/issue", json={"award_code": "A", "bib": 600})
    s2 = client.get("/api/awards/slate").json()
    assert s2["max_reads"] == 2  # 已发 1，未发 2
    assert s2["max_reads_used"] <= 2
    assert s2["awards"][0]["issued"] == 1


# ----------------------------- 确认发放 ----------------------------------

def test_issue_requires_current_slate_membership(client):
    _finish(client, 701, 50000)
    _finish(client, 702, 52000)
    _set_awards(client, [_award("A", 1, 1, [701, 702])])
    # 702 不在当前名单（701 更快）。
    r = client.post("/api/awards/issue", json={"award_code": "A", "bib": 702})
    assert r.status_code == 409
    # 失败不占名额：701 仍可发。
    r = client.post("/api/awards/issue", json={"award_code": "A", "bib": 701})
    assert r.status_code == 200
    assert r.json()["replayed"] is False
    # 701 发出后名额满，702 仍不可发。
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 702}).status_code == 409


def test_issue_idempotent_and_replay(client):
    _finish(client, 711, 50000)
    _set_awards(client, [_award("A", 1, 2, [711])])
    r1 = client.post("/api/awards/issue", json={"award_code": "A", "bib": 711})
    r2 = client.post("/api/awards/issue", json={"award_code": "A", "bib": 711})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    assert r2.json()["replayed"] is True
    # 只写了一条记录。
    issues = client.get("/api/awards/issues").json()
    assert len(issues) == 1


def test_single_medal_across_awards_blocks_reissue(client):
    _finish(client, 721, 50000)
    _finish(client, 722, 52000)
    # A、B 各 1 个名额，且都只收 721/722。
    _set_awards(
        client,
        [_award("A", 1, 1, [721, 722]), _award("B", 2, 1, [721, 722])],
    )
    assert _planned(client) == {"A": [721], "B": [722]}
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 721}).status_code == 200
    # 721 已有奖牌，不能在 B 再领（最多一枚）。
    r = client.post("/api/awards/issue", json={"award_code": "B", "bib": 721})
    assert r.status_code == 409
    # A 已满，B 的名单仍为 722；发 722 成功。
    assert _planned(client)["B"] == [722]
    assert client.post("/api/awards/issue", json={"award_code": "B", "bib": 722}).status_code == 200


def test_correction_before_issue_removes_from_slate(client):
    """改时使完赛成绩变慢，确认发放改用新名单。"""
    _finish(client, 801, 50000)  # 先最快
    _finish(client, 802, 52000)
    _set_awards(client, [_award("A", 1, 1, [801, 802])])
    assert _planned(client)["A"] == [801]

    # 把 801 末圈 50000 改到 60000（仍完赛但更慢）。
    r = client.post(
        "/api/readings/correct",
        json={"bib": 801, "old_ts_ms": 50000, "new_ts_ms": 60000},
    )
    assert r.status_code == 200
    assert _planned(client)["A"] == [802]
    # 确认发放以新名单为准：801 不再可发。
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 801}).status_code == 409
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 802}).status_code == 200


def test_correction_to_review_removes_medal_candidate(client):
    _finish(client, 811, 50000)
    _finish(client, 812, 52000)
    client.post("/api/departures", json={"bib": 811})
    _set_awards(client, [_award("A", 1, 2, [811, 812])])
    assert 811 in _planned(client)["A"]
    # 改时使 811 少圈 => review，不再完赛。
    client.post(
        "/api/readings/correct",
        json={"bib": 811, "old_ts_ms": 50000, "new_ts_ms": 45000},
    )
    assert _planned(client)["A"] == [812]
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 811}).status_code == 409


def test_issue_unknown_award_404(client):
    _finish(client, 821, 50000)
    _set_awards(client, [_award("A", 1, 1, [821])])
    r = client.post("/api/awards/issue", json={"award_code": "NOPE", "bib": 821})
    assert r.status_code == 404


# --------------------------- 持久化 / 重启 -------------------------------

def test_issues_persist_across_restart(client):
    from fastapi.testclient import TestClient

    from app.main import app

    _finish(client, 901, 50000)
    _set_awards(client, [_award("GOLD", 1, 1, [901])])
    issued = client.post("/api/awards/issue", json={"award_code": "GOLD", "bib": 901}).json()
    assert issued["replayed"] is False

    with TestClient(app) as c2:
        issues = c2.get("/api/awards/issues").json()
        assert [i["bib"] for i in issues] == [901]
        # 重启后重试仍返回原记录。
        again = c2.post("/api/awards/issue", json={"award_code": "GOLD", "bib": 901})
        assert again.status_code == 200 and again.json()["id"] == issued["id"]
        assert again.json()["replayed"] is True
        # 奖项设置也在。
        assert c2.get("/api/awards").json()["awards"][0]["code"] == "GOLD"


# ------------------------------ 并发 -------------------------------------

def test_concurrent_issue_same_award_quota_one(client):
    """两名裁判并发给同一奖项（名额 1）确认不同号码：只能一人成功。"""
    _finish(client, 1001, 50000)
    _finish(client, 1002, 52000)
    _set_awards(client, [_award("A", 1, 1, [1001, 1002])])

    results = {}

    def worker(bib):
        results[bib] = client.post(
            "/api/awards/issue", json={"award_code": "A", "bib": bib}
        ).status_code

    t1 = threading.Thread(target=worker, args=(1001,))
    t2 = threading.Thread(target=worker, args=(1002,))
    t1.start(); t2.start(); t1.join(); t2.join()
    codes = sorted(results.values())
    assert codes == [200, 409]
    assert len(client.get("/api/awards/issues").json()) == 1


def test_issue_and_correction_serialize(client):
    """发放与改时并发：结果须符合某个先后顺序，不出现两者都按旧名单生效。"""
    _finish(client, 1101, 50000)  # 快
    _finish(client, 1102, 52000)  # 慢
    _set_awards(client, [_award("A", 1, 1, [1101, 1102])])

    out = {}

    def do_issue():
        out["issue"] = client.post(
            "/api/awards/issue", json={"award_code": "A", "bib": 1101}
        ).status_code

    def do_correct():
        out["correct"] = client.post(
            "/api/readings/correct",
            json={"bib": 1101, "old_ts_ms": 50000, "new_ts_ms": 60000},
        ).status_code

    t1 = threading.Thread(target=do_issue)
    t2 = threading.Thread(target=do_correct)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert out["correct"] == 200
    issues = client.get("/api/awards/issues").json()
    if out["issue"] == 200:
        # 发放在改时之前：记录保留 1101，且为当时成绩。
        assert len(issues) == 1 and issues[0]["bib"] == 1101
        assert issues[0]["finish_ms"] == 50000
    else:
        # 改时在先：1101 变慢，发放失败不占名额。
        assert out["issue"] == 409
        assert issues == []


def test_issue_after_correction_uses_new_finish(client):
    _finish(client, 1201, 50000)
    _set_awards(client, [_award("A", 1, 1, [1201])])
    client.post(
        "/api/readings/correct",
        json={"bib": 1201, "old_ts_ms": 50000, "new_ts_ms": 55000},
    )
    r = client.post("/api/awards/issue", json={"award_code": "A", "bib": 1201})
    assert r.status_code == 200
    assert r.json()["finish_ms"] == 55000


def test_reissue_after_failed_issue(client):
    """失败不占名额：先失败一次，名额与名单不受影响。"""
    _finish(client, 1301, 50000)
    _finish(client, 1302, 52000)
    _set_awards(client, [_award("A", 1, 1, [1301])])
    # 1302 无资格，失败。
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 1302}).status_code == 409
    assert client.get("/api/awards/slate").json()["awards"][0]["planned"] == [
        {"bib": 1301, "finish_ms": 50000}
    ]
    assert client.post("/api/awards/issue", json={"award_code": "A", "bib": 1301}).status_code == 200
