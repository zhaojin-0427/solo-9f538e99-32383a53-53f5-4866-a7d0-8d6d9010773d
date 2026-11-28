# 绕圈赛计时接口（FastAPI + SQLite）

共用一条计时线、芯片连读、允许**乱序补记**与**按编号改时**的绕圈赛计时服务。
交互式接口文档：启动后访问 <http://localhost:8000/docs>（Swagger UI）。

## 一、数据模型与核心规则

所有时刻均为**毫秒时间戳整数**。

- 发枪时刻 `gun_at_ms`、应跑圈数 `L`、最短圈时 `min_lap_ms` 通过 `PUT /api/config` 配置。
- 圈数算法：从发枪时刻起，按时间顺序扫描过线读数，维护“锚点”（初始为发枪时刻）：
  - 最早满足 `ts - 锚点 >= 最短圈时` 的读数计 **1 圈**，锚点推进到该读数时刻；
  - 之后从这一圈续算，逐圈推进；
  - 达到 `L` 圈即完赛，`finish_ms = 最后一圈时刻 - 发枪时刻`。
  - 不满足圈时的读数（含芯片连读、发枪前时刻）跳过但仍占用读预算。
- **读预算 L+2**：单次录入或改时，对该号码的原始过线记录最多读取 `L+2` 条，
  重读也计数；每笔响应都如实返回 `read_count`。
  - 录入：一次 `... ORDER BY ts_ms, id LIMIT L+2` 有界读取；
  - 改时：定位目标与改后重算**共用同一次**有界读取，重算在内存完成，不二次读表，
    因此改时实读条数同样恒 `<= L+2`（`reading_id` 方式另有一次主键单行查找，
    仅用于确定号码，不属于对某号码过线记录的扫描）。
  - 排在 L+2 名之后的记录不参与成绩；改时落在窗口外返回 404 且不动数据。
- **排行不读原始过线记录**：`GET /api/ranking` 只查物化成绩表 `results`。
- **事务**：读数写入与成绩重算在同一事务内一起提交；改时失败整体回滚，原读数与成绩不变。
- **离场与待核**：
  - 裁判只能对已完赛选手确认离场（幂等），离场记录独立留存；
  - 更正导致已离场选手不足 L 圈：撤下名次、状态置 `review`（待核），离场记录保留；
  - 之后补足圈数自动恢复 `finished` 并按完赛用时重新进入排名。
- **持久化**：SQLite 文件（容器内 `/data/timing.db`，命名卷挂载），重启后成绩、
  原始记录、离场记录均可继续查询。

### 成绩状态

| status | 含义 |
|---|---|
| `active` | 未完赛 |
| `finished` | 完赛在册，参与前十排名 |
| `review` | 已离场但更正后圈数不足，已撤榜待核 |

## 二、接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| PUT | `/api/config` | 设置发枪时刻/应跑圈数/最短圈时（已有过线记录后锁定，409） |
| GET | `/api/config` | 查看当前配置 |
| POST | `/api/readings` | 录入过线记录 `{bib, ts_ms}`，支持乱序；返回实读条数与成绩 |
| POST | `/api/readings/correct` | 按 `reading_id` 或 `{bib, old_ts_ms}` 改时 |
| GET | `/api/bibs/{bib}/readings` | 该号码全部原始过线记录（裁判核查用） |
| GET | `/api/ranking` | 完赛前十，只查成绩表 |
| GET | `/api/bibs/{bib}/result` | 按号码查圈数/状态/完赛用时/实读条数 |
| POST | `/api/departures` | 裁判确认完赛选手离场（幂等，未完赛 409） |
| GET | `/api/departures` | 离场记录（撤榜也不删除） |
| GET | `/health` | 健康检查 |

## 三、启动方式

### Docker Compose（推荐）

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs
docker compose logs -f
docker compose down          # 保留数据（命名卷 timing-data）
docker compose down -v       # 连同数据卷一起删除
```

### 本地 Python

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 数据库路径可用环境变量 TIMING_DB_PATH 覆盖，默认 ./timing.db
```

## 四、测试与冒烟

```bash
pip install -r requirements.txt httpx pytest
python -m pytest -q                      # 17 个单元/集成测试，每个用例独立临时库
# 真实 HTTP 冒烟（先启动服务）：
python scripts/smoke_http.py http://127.0.0.1:8000
```

冒烟脚本覆盖：乱序补记 → 完赛前十 → 离场确认 → 改时撤榜待核 → 失败回滚 →
补足圈数恢复排名 → 实读条数校验。

## 五、目录结构

```
app/
  db.py        # SQLite 连接、建表（config/readings/results/departures）
  models.py    # Pydantic 请求/响应模型
  service.py   # 圈数算法、L+2 有界读取、事务、撤榜/恢复、离场
  main.py      # FastAPI 路由与异常处理
tests/         # pytest 套件（每用例独立临时数据库）
scripts/smoke_http.py
Dockerfile, docker-compose.yml, requirements.txt
```

## 六、已知边界（余项）

1. 改时若把窗口内记录改到很后的时刻，理论上窗口外的第 L+3 条可能补位；受单次
   L+2 读预算限制，本次重算不会抓取它，成绩仍严格按“最早 L+2 条”的有界语义计算，
   该号码下一次写入时会按新窗口自动重算自愈。
2. 配置在出现任意过线记录后锁定，避免改 L/最短圈时使历史成绩语义不一致；
   重新办赛请使用新的数据库文件（或清空数据卷）。
3. 当前为单实例 + SQLite（WAL、busy_timeout 5s）；每请求独立短事务，
   适合计时点单机部署，未做水平分片。
4. 同一号码同一时刻允许重复读数（芯片连读），重复读数因不满足最短圈时自然不计圈。
