"""Pydantic 请求/响应模型。所有时刻均为毫秒时间戳（整数）。"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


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


# ------------------------------- 颁奖台 -----------------------------------

class AwardIn(BaseModel):
    """单个奖项：优先顺序（1 最优先）、名额、有资格号码。"""

    code: str = Field(..., min_length=1, max_length=64, description="奖项代码，唯一")
    name: str = Field(..., min_length=1, description="奖项名称")
    priority: int = Field(..., ge=1, description="优先顺序，1 为最高")
    quota: int = Field(..., ge=1, description="该奖项名额（金牌数）")
    eligible_bibs: List[int] = Field(
        default_factory=list, description="有资格选手号码（可兼报多个奖项）"
    )

    @field_validator("eligible_bibs")
    @classmethod
    def _bibs_positive(cls, v: List[int]) -> List[int]:
        if any(b <= 0 for b in v):
            raise ValueError("选手号码必须为正整数")
        return v


class AwardsIn(BaseModel):
    """一次设置颁奖台的全部奖项（最多 8 项，奖牌总数不超过 32）。"""

    awards: List[AwardIn] = Field(..., min_length=1, max_length=8)


class AwardOut(BaseModel):
    code: str
    name: str
    priority: int
    quota: int
    eligible_bibs: List[int]


class AwardsOut(BaseModel):
    max_awards: int = 8
    max_medals: int = 32
    total_medals: int
    count: int
    awards: List[AwardOut]


class PlannedSlot(BaseModel):
    bib: int
    finish_ms: int = Field(..., description="对阵完赛用时，名单比较依据")


class AwardSlateItem(BaseModel):
    code: str
    name: str
    priority: int
    quota: int
    issued: int = Field(..., description="该奖项已发奖牌数（占名额）")
    planned_count: int = Field(..., description="本次待发数量")
    planned_total: int = Field(..., description="已发 + 本次待发 = 计划发放数")
    planned: List[PlannedSlot] = Field(
        ..., description="本次待发名单，按可领顺序；已发奖牌占位，不重复列出"
    )
    rows_read: int = Field(..., description="本次为该奖项取回的未领奖完赛成绩条数")


class AwardSlateOut(BaseModel):
    """待发名单：先使全场可发奖牌数最多；同数时按奖项顺序逐项比较名单。"""

    total_planned: int = Field(..., description="本名单可新发的奖牌总数")
    as_of_ms: int = Field(..., description="成绩与已发记录对应的同一时点")
    max_reads: int = Field(..., description="每项允许取回的未领奖完赛成绩条数上限")
    max_reads_used: int = Field(..., description="各项实际取回条数的最大值")
    awards: List[AwardSlateItem]
    note: str = "成绩与已发记录取自同一时点；同总数时按奖项顺序逐项比较名单"


class AwardIssueIn(BaseModel):
    award_code: str = Field(..., min_length=1)
    bib: int = Field(..., gt=0)


class AwardIssueOut(BaseModel):
    id: int
    award_code: str
    bib: int
    finish_ms: int
    issued_at_ms: int
    replayed: bool = Field(False, description="true 表示该奖项+号码此前已发，返回原记录")


class ErrorOut(BaseModel):
    detail: str

    model_config = ConfigDict(extra="ignore")
