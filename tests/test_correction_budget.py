"""改时路径的 L+2 读预算：定位与重算共用一次有界读取，实读恒 <= L+2。"""


def _post(client, bib, ts):
    return client.post("/api/readings", json={"bib": bib, "ts_ms": ts})


def test_correct_read_count_within_budget(client):
    bib = 31
    # 先写满 L+2=7 条（均为不满足圈时的早读数），再加若干合格读数，
    # 使该号码原始记录总数超过 L+2。
    for ts in (100, 200, 300, 400, 500, 600, 700):
        _post(client, bib, ts)
    for ts in (10000, 20000, 30000):
        _post(client, bib, ts)
    assert len(client.get(f"/api/bibs/{bib}/readings").json()) == 10

    # 改窗口内（前 7 条）的一条：定位+重算只做一次有界读取，read_count = L+2。
    r = client.post(
        "/api/readings/correct",
        json={"bib": bib, "old_ts_ms": 100, "new_ts_ms": 150},
    )
    assert r.status_code == 200, r.text
    assert r.json()["read_count"] == 7  # L+2，未超额
    assert r.json()["result"]["laps"] == 0  # 前 7 条仍全是早读数


def test_correct_record_outside_window_404_and_state_unchanged(client):
    bib = 32
    for ts in (100, 200, 300, 400, 500, 600, 700):
        _post(client, bib, ts)
    _post(client, bib, 10000)  # 第 8 条，落在 L+2=7 窗口之外
    r = client.post(
        "/api/readings/correct",
        json={"bib": bib, "old_ts_ms": 10000, "new_ts_ms": 20000},
    )
    assert r.status_code == 404
    # 原始记录不变；第 8 条本就在 L+2 窗口外，成绩按前 7 条计算为 0 圈。
    raw = client.get(f"/api/bibs/{bib}/readings").json()
    assert 10000 in [x["ts_ms"] for x in raw]
    assert client.get(f"/api/bibs/{bib}/result").json()["laps"] == 0


def test_correct_by_reading_id_uses_same_budget(client):
    bib = 33
    for ts in (10000, 20000, 30000):
        _post(client, bib, ts)
    raw = client.get(f"/api/bibs/{bib}/readings").json()
    rid = next(x["id"] for x in raw if x["ts_ms"] == 30000)
    r = client.post(
        "/api/readings/correct",
        json={"reading_id": rid, "new_ts_ms": 12000},
    )
    assert r.status_code == 200
    assert r.json()["read_count"] == 3  # 实读 3 条，远低于 L+2
    # 改后序列 10000/12000/20000：10000 成第 1 圈；12000 与锚点差 2000 不满足；
    # 20000 与锚点差恰好 10000 成第 2 圈；原 30000 的第 3 圈消失，圈数 3 -> 2。
    assert r.json()["result"]["laps"] == 2
    assert r.json()["result"]["last_ts_ms"] == 20000


def test_correct_unknown_reading_id_404(client):
    r = client.post(
        "/api/readings/correct",
        json={"reading_id": 999999, "new_ts_ms": 10000},
    )
    assert r.status_code == 404
