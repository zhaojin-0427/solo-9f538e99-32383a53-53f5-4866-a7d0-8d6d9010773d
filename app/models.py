"""Pydantic 请求/响应模型。所有时刻均为毫秒时间戳（整数）。"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ConfigIn(BaseModel):
    """发枪时刻、应跑圈数、最短圈时（毫秒）。"""

    gun_at_ms: int = Field(..., description="发枪时刻，毫秒时间戳")
    required_laps: int = Field(..., gt=0, description="应跑圈数 L，必须为正整数")
    min_lap_ms: int = Field(..., gt=0, description="最短圈时，毫秒，必须为正整数")


class ConfigOut(ConfigIn):
    updated_at_ms: int


class ReadingIn(BaseModel):
    bib: int = Field(..., gt=0, description="选手号码（背号）")
    ts_ms: int = Field(..., description="过线时刻，毫秒时间戳（允许乱序补记）")


class ReadingOut(BaseModel):
    id: int
    bib: int
    ts_ms: int
    created_at_ms: int


class CorrectIn(BaseModel):
    """按编号改时：可用 reading_id，或 (bib, old_ts_ms) 定位原始过线记录。"""

    new_ts_ms: int = Field(..., description="改后的毫秒时刻")
    reading_id: Optional[int] = Field(None, gt=0)
    bib: Optional[int] = Field(None, gt=0)
    old_ts_ms: Optional[int] = None

    @model_validator(mode="after")
    def _require_locator(self) -> "CorrectIn":
        has_id = self.reading_id is not None
        has_pair = self.bib is not None and self.old_ts_ms is not None
        if not has_id and not has_pair:
            raise ValueError(
                "必须提供 reading_id，或同时提供 bib 与 old_ts_ms 来定位记录"
            )
        return self


class ResultOut(BaseModel):
    bib: int
    laps: int
    last_ts_ms: Optional[int]
    finish_ms: Optional[int]
    status: str = Field(..., description="active=未完赛，finished=完赛在册，review=待核（已离场但圈数不足）")
    read_count: int = Field(..., description="本次处理实际读取的原始过线条数（上限 L+2）")


class ReadingResultOut(BaseModel):
    """单次录入/改时的返回：读数条数 + 该号码最新成绩快照。"""

    reading_id: Optional[int]
    bib: int
    read_count: int = Field(..., description="实读原始过线条数，重读也计入")
    result: ResultOut


class RankItem(BaseModel):
    rank: int
    bib: int
    laps: int
    finish_ms: int


class RankOut(BaseModel):
    required_laps: int
    count: int
    items: List[RankItem] = Field(..., description="完赛前十（不足十人则有多少给多少）")
    note: str = "排行只查 results 表，不读原始过线记录"


class DepartureIn(BaseModel):
    bib: int = Field(..., gt=0)


class DepartureOut(BaseModel):
    id: int
    bib: int
    confirmed_at_ms: int
    reason: str


class ErrorOut(BaseModel):
    detail: str

    model_config = ConfigDict(extra="ignore")
