"""FastAPI 入口，交互式文档见 /docs（Swagger UI）。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import init_db
from .models import (
    AwardIssueIn,
    AwardIssueOut,
    AwardSlateOut,
    AwardsIn,
    AwardsOut,
    ConfigIn,
    ConfigOut,
    CorrectIn,
    DepartureIn,
    DepartureOut,
    RankOut,
    ReadingIn,
    ReadingOut,
    ReadingResultOut,
    ResultOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="绕圈赛计时接口",
    description=(
        "共用计时线、芯片连读、允许乱序补记与按编号改时的绕圈赛计时服务。"
        "所有时刻均为毫秒时间戳。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(request: Request, exc: service.ApiError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/health")
def health():
    return {"status": "ok"}


# ------------------------------- 赛事配置 --------------------------------

@app.put("/api/config", response_model=ConfigOut, tags=["config"])
def put_config(payload: ConfigIn):
    """设置发枪时刻、应跑圈数、最短圈时（已有过线记录后锁定）。"""
    return service.set_config(
        payload.gun_at_ms, payload.required_laps, payload.min_lap_ms
    )


@app.get("/api/config", response_model=ConfigOut, tags=["config"])
def get_config():
    cfg = service.get_config_row()
    if cfg is None:
        raise service.ApiError(404, "赛事尚未配置")
    return dict(cfg)


# ------------------------------- 过线记录 --------------------------------

@app.post("/api/readings", response_model=ReadingResultOut, tags=["readings"])
def post_reading(payload: ReadingIn):
    """录入一条带编号的过线记录，支持乱序补记；返回实读条数与该号码成绩。"""
    return service.add_reading(payload.bib, payload.ts_ms)


@app.post("/api/readings/correct", response_model=ReadingResultOut, tags=["readings"])
def correct_reading(payload: CorrectIn):
    """按编号改时（reading_id 或 bib+原时刻定位）。失败回滚，原读数与成绩不变。"""
    return service.correct_reading(
        new_ts_ms=payload.new_ts_ms,
        reading_id=payload.reading_id,
        bib=payload.bib,
        old_ts_ms=payload.old_ts_ms,
    )


@app.get("/api/bibs/{bib}/readings", response_model=list[ReadingOut], tags=["readings"])
def get_bib_readings(bib: int):
    """裁判查看某号码全部原始过线记录（管理查询，不占写操作的 L+2 预算）。"""
    return service.list_readings(bib)


# --------------------------------- 成绩 ----------------------------------

@app.get("/api/ranking", response_model=RankOut, tags=["results"])
def get_ranking():
    """完赛前十；只查 results 表，不读原始过线记录。"""
    return service.top_ten()


@app.get("/api/bibs/{bib}/result", response_model=ResultOut, tags=["results"])
def get_bib_result(bib: int):
    """按号码查圈数、状态与本次实读条数（上限 L+2）。"""
    return service.get_bib_result(bib)


# -------------------------------- 离场 -----------------------------------

@app.post("/api/departures", response_model=DepartureOut, tags=["departures"])
def post_departure(payload: DepartureIn):
    """裁判确认完赛选手离场（幂等；未完赛拒绝）。"""
    return service.confirm_departure(payload.bib)


@app.get("/api/departures", response_model=list[DepartureOut], tags=["departures"])
def get_departures():
    """离场记录（更正撤榜也不删除）。"""
    return service.list_departures()


# -------------------------------- 颁奖台 -----------------------------------

@app.put("/api/awards", response_model=AwardsOut, tags=["awards"])
def put_awards(payload: AwardsIn):
    """一次设置奖项优先顺序、名额与各项有资格号码（最多 8 项，奖牌总数 <= 32）。"""
    return service.set_awards([a.model_dump() for a in payload.awards])


@app.get("/api/awards", response_model=AwardsOut, tags=["awards"])
def get_awards():
    """查看当前奖项设置。"""
    return service.list_awards()


@app.get("/api/awards/slate", response_model=AwardSlateOut, tags=["awards"])
def get_award_slate():
    """计算待发名单：先使全场可发奖牌数最多，同数时按奖项顺序逐项比较。"""
    return service.award_slate()


@app.post("/api/awards/issue", response_model=AwardIssueOut, tags=["awards"])
def post_award_issue(payload: AwardIssueIn):
    """按奖项+号码确认发放；以确认时的名单为准，幂等，失败不占名额。"""
    return service.issue_medal(payload.award_code, payload.bib)


@app.get("/api/awards/issues", response_model=list[AwardIssueOut], tags=["awards"])
def get_award_issues():
    """已发奖牌记录（重启后可查）。"""
    return service.list_medal_issues()
