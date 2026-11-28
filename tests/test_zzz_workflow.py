"""端到端：完赛前十、离场、改时撤榜再恢复、失败回滚、排行不读原始记录、持久化。"""

import sqlite3

from app.db import db_path


def _post(client, bib, ts):
    return client.post("/api/readings", json={"bib": bib, "ts_ms": ts})


def _finish(client, bib, finish_ts):
    """补成 5 圈：前 4 圈每圈 10000ms，末圈时刻为 finish_ts（需 >=50000）。"""
    for ts in (10000, 20000, 30000, 40000):
        _post(client, bib, ts)
    r = _post(client, bib, finish_ts)
    assert r.json()["result"]["status"] == "finished"
    return r.json()["reading_id"]


def test_ranking_departure_correction_remove_and_restore(client):
    # 12 名完赛选手：101 最快(50000)，201..211 依次 50000..60000。
    _finish(client, 101, 50000)
    for i, bib in enumerate(range(201, 212)):
        _finish(client, bib, 50000 + i * 1000)

    rank = client.get("/api/ranking").json()
    assert rank["count"] == 10
    assert [it["bib"] for it in rank["items"]] == [101] + list(range(201, 210))
    assert rank["items"][0]["rank"] == 1 and rank["items"][0]["finish_ms"] == 50000

    # 裁判确认 101 离场（幂等）。
    r = client.post("/api/departures", json={"bib": 101})
    assert r.status_code == 200
    r2 = client.post("/api/departures", json={"bib": 101})
    assert r2.status_code == 200 and r2.json()["id"] == r.json()["id"]

    # 改时：把第 5 圈 50000 改成 45000（与锚点 40000 只差 5000，不成立）
    # -> 只剩 4 圈；已离场 => 撤下名次并标待核，离场记录保留。
    r = client.post(
        "/api/readings/correct",
        json={"bib": 101, "old_ts_ms": 50000, "new_ts_ms": 45000},
    )
    assert r.status_code == 200, r.text
    snap = r.json()
    assert snap["read_count"] >= 1
    assert snap["result"]["laps"] == 4
    assert snap["result"]["status"] == "review"
    assert snap["result"]["finish_ms"] is None

    rank = client.get("/api/ranking").json()
    bibs = [it["bib"] for it in rank["items"]]
    assert 101 not in bibs and bibs == list(range(201, 211))  # 210 补入前十
    deps = client.get("/api/departures").json()
    assert any(d["bib"] == 101 for d in deps)  # 离场记录保留
    assert client.get("/api/bibs/101/result").json()["status"] == "review"

    # 改时失败（不存在的记录）-> 404，原读数和成绩保持不变。
    bad = client.post(
        "/api/readings/correct",
        json={"bib": 101, "old_ts_ms": 999999, "new_ts_ms": 60000},
    )
    assert bad.status_code == 404
    bad2 = client.post(
        "/api/readings/correct",
        json={"reading_id": 999999, "new_ts_ms": 60000},
    )
    assert bad2.status_code == 404
    assert client.get("/api/bibs/101/result").json()["status"] == "review"
    raw = client.get("/api/bibs/101/readings").json()
    assert sorted(x["ts_ms"] for x in raw) == [10000, 20000, 30000, 40000, 45000]

    # 补足圈数（把 45000 改回 50000，走 reading_id 路径）-> 恢复排名，且仍为第一。
    rid = next(x["id"] for x in raw if x["ts_ms"] == 45000)
    r = client.post(
        "/api/readings/correct",
        json={"reading_id": rid, "new_ts_ms": 50000},
    )
    assert r.status_code == 200
    assert r.json()["result"]["status"] == "finished"
    assert r.json()["result"]["laps"] == 5
    rank = client.get("/api/ranking").json()
    assert rank["items"][0]["bib"] == 101
    assert rank["count"] == 10

    # 离场记录依然在。
    assert any(d["bib"] == 101 for d in client.get("/api/departures").json())


def test_correct_to_before_gun_fails_and_keeps_old_state(client):
    _finish(client, 201, 50000)
    r = client.post(
        "/api/readings/correct",
        json={"bib": 201, "old_ts_ms": 50000, "new_ts_ms": -1},
    )
    assert r.status_code == 422
    raw = client.get("/api/bibs/201/readings").json()
    assert 50000 in [x["ts_ms"] for x in raw]
    # 成绩同样未变。
    assert client.get("/api/bibs/201/result").json()["status"] == "finished"


def test_departure_requires_finished(client):
    _post(client, 77, 10000)  # 只有 1 圈
    r = client.post("/api/departures", json={"bib": 77})
    assert r.status_code == 409


def test_correct_requires_locator(client):
    r = client.post("/api/readings/correct", json={"new_ts_ms": 12345})
    assert r.status_code == 422


def test_ranking_does_not_read_raw_readings(client):
    """排行查询期间禁止访问 readings 表；用 SQLite 授权回调验证。"""
    for i, bib in enumerate(range(301, 312)):  # 11 名完赛，取前十
        _finish(client, bib, 50000 + i * 1000)

    conn = sqlite3.connect(db_path())
    conn.set_authorizer(
        lambda action, arg1, arg2, db_name, trigger: (
            sqlite3.SQLITE_DENY if arg1 == "readings" else sqlite3.SQLITE_OK
        )
    )
    rows = conn.execute(
        "SELECT bib, laps, finish_ms FROM results "
        "WHERE status = 'finished' AND finish_ms IS NOT NULL "
        "ORDER BY finish_ms ASC, bib ASC LIMIT 10"
    ).fetchall()
    conn.close()
    assert len(rows) == 10
    # 与接口结果一致。
    rank = client.get("/api/ranking").json()
    assert [it["bib"] for it in rank["items"]] == [r[0] for r in rows]


def test_persistence_across_restart(client):
    """模拟重启：关闭客户端后用全新 TestClient 重新打开同一磁盘数据库文件。"""
    from fastapi.testclient import TestClient

    from app.main import app

    # 准备数据：一个完赛并离场的选手 + 一个待核选手。
    _finish(client, 101, 50000)
    assert client.post("/api/departures", json={"bib": 101}).status_code == 200
    _post(client, 202, 10000)
    before_items = client.get("/api/ranking").json()["items"]

    # 新客户端等价于新进程：重新触发 lifespan、重新建表（IF NOT EXISTS）。
    with TestClient(app) as c2:
        rank = c2.get("/api/ranking").json()
        assert rank["items"] == before_items
        deps = c2.get("/api/departures").json()
        assert any(d["bib"] == 101 for d in deps)
        bib = c2.get("/api/bibs/101/result").json()
        assert bib["status"] == "finished" and bib["laps"] == 5
        assert c2.get("/api/bibs/202/result").json()["laps"] == 1
        # 重启后新写入仍然正常生效。
        r = c2.post("/api/readings", json={"bib": 888, "ts_ms": 10000})
        assert r.status_code == 200 and r.json()["result"]["laps"] == 1
