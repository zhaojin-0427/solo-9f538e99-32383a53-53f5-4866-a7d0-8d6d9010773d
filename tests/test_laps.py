"""圈数算法、乱序补记、最短圈时边界与 L+2 读预算。"""

from tests.conftest import GUN, LAPS, MIN_LAP


def _post(client, bib, ts):
    return client.post("/api/readings", json={"bib": bib, "ts_ms": ts})


def test_earliest_qualifying_reading_counts_and_anchors(client):
    # 9000 不满足最短圈（10000），10000 满足 -> 第 1 圈，锚点推进到 10000。
    bib = 11
    r = _post(client, bib, 10000)
    assert r.status_code == 200
    assert r.json()["result"]["read_count"] == 1
    assert r.json()["result"]["laps"] == 1

    r = _post(client, bib, 9000)  # 乱序补记：早于当前锚点，不满足，跳过
    assert r.json()["result"]["laps"] == 1
    assert r.json()["result"]["read_count"] == 2  # 重读也计数

    # 19000-10000=9000 不满足；20000-10000=10000 满足 -> 第 2 圈
    _post(client, bib, 19000)
    r = _post(client, bib, 20000)
    assert r.json()["result"]["laps"] == 2

    for ts in (30000, 40000, 50000):
        r = _post(client, bib, ts)
    body = r.json()
    assert body["result"]["laps"] == 5
    assert body["result"]["status"] == "finished"
    assert body["result"]["finish_ms"] == 50000 - GUN


def test_boundary_min_lap_is_inclusive(client):
    bib = 12
    _post(client, bib, 10000)  # 恰好等于最短圈，算第 1 圈
    r = client.get(f"/api/bibs/{bib}/result").json()
    assert r["laps"] == 1 and r["read_count"] == 1


def test_read_budget_caps_at_l_plus_two(client):
    bib = 13
    # 前 L+2 条全是不满足圈时的早读数，预算被逐条占满。
    for n, ts in enumerate((100, 200, 300, 400, 500, 600, 700), start=1):
        r = _post(client, bib, ts)
        assert r.json()["result"]["read_count"] == n
    # 之后即使来了合格读数，前 L+2 条里没有它，本预算下圈数仍为 0。
    r = _post(client, bib, 50000)
    body = r.json()
    assert body["read_count"] == LAPS + 2
    assert body["result"]["laps"] == 0
    assert body["result"]["status"] == "active"


def test_read_count_reflects_actual_rows(client):
    bib = 14
    for i in range(3):
        r = _post(client, bib, (i + 1) * 10000)
        assert r.json()["result"]["read_count"] == i + 1
    r = client.get(f"/api/bibs/{bib}/result").json()
    assert r["read_count"] == 3 and r["laps"] == 3


def test_reading_before_gun_rejected(client):
    r = _post(client, 999, GUN - 1)
    assert r.status_code == 422


def test_out_of_order_backfill(client):
    bib = 15
    for ts in (50000, 40000, 30000, 20000, 10000):  # 完全逆序补记
        r = _post(client, bib, ts)
    assert r.json()["result"]["laps"] == 5
    assert r.json()["result"]["finish_ms"] == 50000


def test_min_lap_requires_full_gap(client):
    bib = 16
    _post(client, bib, 10000)
    _post(client, bib, 19999)  # 差 9999，不满足
    r = client.get(f"/api/bibs/{bib}/result").json()
    assert r["laps"] == 1
    _post(client, bib, 20000)
    r = client.get(f"/api/bibs/{bib}/result").json()
    assert r["laps"] == 2 and MIN_LAP == 10000
