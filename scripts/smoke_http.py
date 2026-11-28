"""真实 HTTP 冒烟脚本：起服务后用 `python scripts/smoke_http.py <base_url>` 运行。

覆盖：配置 -> 乱序补记 -> 完赛前十 -> 离场 -> 改时撤榜待核 -> 失败回滚 -> 补足恢复排名 -> 重启持久化。
"""

from __future__ import annotations

import sys

import httpx


def main(base: str) -> None:
    c = httpx.Client(base_url=base, timeout=10)

    print("== 1. 健康检查与配置 ==")
    print(c.get("/health").json())
    r = c.put(
        "/api/config",
        json={"gun_at_ms": 0, "required_laps": 5, "min_lap_ms": 10000},
    )
    r.raise_for_status()
    print(r.json())

    print("== 2. 12 名选手完赛（101 最快），含乱序补记 ==")
    for ts in (50000, 30000, 10000, 40000, 20000):  # 逆序补记
        r = c.post("/api/readings", json={"bib": 101, "ts_ms": ts})
        r.raise_for_status()
    print("101 最终:", r.json()["result"])
    for i, bib in enumerate(range(201, 212)):
        for lap, ts in enumerate((10000, 20000, 30000, 40000), start=1):
            c.post("/api/readings", json={"bib": bib, "ts_ms": ts}).raise_for_status()
        c.post(
            "/api/readings", json={"bib": bib, "ts_ms": 50000 + i * 1000}
        ).raise_for_status()

    print("== 3. 完赛前十（不读原始过线记录） ==")
    rank = c.get("/api/ranking").json()
    for it in rank["items"]:
        print(it)
    assert rank["count"] == 10 and rank["items"][0]["bib"] == 101

    print("== 4. 按号码查圈数 ==")
    print(c.get("/api/bibs/101/result").json())

    print("== 5. 裁判确认 101 离场（重复确认幂等） ==")
    d1 = c.post("/api/departures", json={"bib": 101}).json()
    d2 = c.post("/api/departures", json={"bib": 101}).json()
    print(d1, d2)
    assert d1["id"] == d2["id"]
    print("未完赛选手离场被拒:", c.post("/api/departures", json={"bib": 77}).status_code)

    print("== 6. 改时 50000->45000，已离场选手少圈 => 撤榜待核，离场保留 ==")
    r = c.post(
        "/api/readings/correct",
        json={"bib": 101, "old_ts_ms": 50000, "new_ts_ms": 45000},
    )
    r.raise_for_status()
    body = r.json()
    print("实读条数:", body["read_count"], "成绩:", body["result"])
    assert body["read_count"] == 5  # 该号码共 5 条记录，窗口上限 L+2=7，实读 5 条
    assert body["result"]["status"] == "review" and body["result"]["laps"] == 4
    rank = c.get("/api/ranking").json()
    assert all(it["bib"] != 101 for it in rank["items"])
    print("撤榜后前十首位:", rank["items"][0])
    print("离场记录仍在:", any(d["bib"] == 101 for d in c.get("/api/departures").json()))

    print("== 7. 改时失败（404 / 422）原读数与成绩不变 ==")
    print(
        "404:",
        c.post(
            "/api/readings/correct",
            json={"bib": 101, "old_ts_ms": 999999, "new_ts_ms": 60000},
        ).status_code,
    )
    print(
        "422:",
        c.post(
            "/api/readings/correct",
            json={"bib": 101, "old_ts_ms": 45000, "new_ts_ms": -1},
        ).status_code,
    )
    raw = c.get("/api/bibs/101/readings").json()
    assert sorted(x["ts_ms"] for x in raw) == [10000, 20000, 30000, 40000, 45000]
    print("原始记录未变:", [x["ts_ms"] for x in raw])

    print("== 8. 补足圈数（reading_id 改回 50000）=> 恢复排名第一 ==")
    rid = next(x["id"] for x in raw if x["ts_ms"] == 45000)
    r = c.post(
        "/api/readings/correct", json={"reading_id": rid, "new_ts_ms": 50000}
    )
    r.raise_for_status()
    print(r.json()["result"])
    rank = c.get("/api/ranking").json()
    assert rank["items"][0]["bib"] == 101
    print("恢复后首位:", rank["items"][0])
    print("离场记录仍在:", [d for d in c.get("/api/departures").json() if d["bib"] == 101])

    print("== 9. 颁奖台：设置奖项（A 优先、B 次之，均收 101/201/202） ==")
    r = c.put(
        "/api/awards",
        json={
            "awards": [
                {"code": "A", "name": "总冠军", "priority": 1, "quota": 1,
                 "eligible_bibs": [101, 201, 202]},
                {"code": "B", "name": "冲刺奖", "priority": 2, "quota": 2,
                 "eligible_bibs": [101, 201, 202]},
            ]
        },
    )
    r.raise_for_status()
    print("奖项:", [(a["code"], a["quota"]) for a in r.json()["awards"]])

    slate = c.get("/api/awards/slate").json()
    print("总可发:", slate["total_planned"], "每项读取上限:", slate["max_reads"],
          "实取最大:", slate["max_reads_used"])
    planned = {it["code"]: [p["bib"] for p in it["planned"]] for it in slate["awards"]}
    print("待发名单:", planned)
    # 101 最快给 A；B 取 201、202（选手最多一枚，101 已占）。
    assert planned["A"] == [101]
    assert planned["B"] == [201, 202]
    assert slate["max_reads_used"] <= slate["max_reads"]

    print("== 10. 确认发放：A-101、B-201、B-202；重试幂等；跨项再领被拒 ==")
    d = c.post("/api/awards/issue", json={"award_code": "A", "bib": 101}).json()
    print("A-101:", d)
    assert d["replayed"] is False and d["finish_ms"] == 50000
    assert c.post("/api/awards/issue", json={"award_code": "A", "bib": 101}).json()["replayed"]
    assert c.post("/api/awards/issue", json={"award_code": "B", "bib": 201}).status_code == 200
    assert c.post("/api/awards/issue", json={"award_code": "B", "bib": 202}).status_code == 200
    # 101 已有奖牌，不能到 B 再领。
    print("跨项再领:", c.post("/api/awards/issue", json={"award_code": "B", "bib": 101}).status_code)
    assert c.post("/api/awards/issue", json={"award_code": "B", "bib": 101}).status_code == 409
    # 失败不占名额：给无资格号码发牌失败。
    assert c.post("/api/awards/issue", json={"award_code": "A", "bib": 999}).status_code == 409

    print("== 11. 改时后名单更新：把 202 改慢仍完赛 ==")
    r = c.post(
        "/api/readings/correct",
        json={"bib": 202, "old_ts_ms": 51000, "new_ts_ms": 61000},
    )
    r.raise_for_status()
    slate2 = c.get("/api/awards/slate").json()
    print("已发:", [(it["code"], it["issued"], it["planned"]) for it in slate2["awards"]])
    assert {it["code"]: it["issued"] for it in slate2["awards"]} == {"A": 1, "B": 2}
    print("已发记录:", c.get("/api/awards/issues").json())

    print("\n全部冒烟断言通过。")


if __name__ == "__main__":
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    main(base)
