"""Request schemas and shared constants for the strategy-pool API."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: 手动覆盖候选的序列化上限。正常候选是几 KB 的规则树；没有上限时一个
#: 无鉴权的 overrides 请求就能写入超大嵌套 JSON 把状态库撑大。
MAX_CANDIDATE_BYTES = 1_000_000

DEFAULT_RESEARCH_BOARDS: tuple[str, ...] = ("main", "chinext", "star")
VALID_RESEARCH_BOARDS = frozenset(DEFAULT_RESEARCH_BOARDS)


class PoolJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["full", "single", "signals", "portfolio"] = "full"
    market: Literal["SH", "SZ"] | None = None
    code: str | None = Field(default=None, pattern=r"^\d{6}$")
    objective: Literal["annual_return", "sharpe"] | None = None
    automatic: bool = False
    #: 指定信号回放日（只用于手动补齐缺失的历史交易日；不填则扫最新已完成交易日）。
    as_of_date: date | None = None
    rebuild: bool = False
    risk_trials: Literal[1_000, 2_000, 3_000] = 3_000
    #: 最长持仓**交易日**数，逐股研究时下发给每个候选（None = 不限制）。
    max_hold_days: int | None = Field(default=20, ge=1, le=10_000)
    reversal_multiple: float = Field(default=2.0, gt=0, le=20)
    atr_window: int = Field(default=14, ge=1, le=250)
    min_bars: int = Field(default=5, ge=1, le=1_000)
    horizon: int = Field(default=10, ge=1, le=250)
    #: 全市场任务的研究范围。None = 不限板块（兼容历史任务）；单股重跑忽略。
    #: 只决定"哪些票参与研究"，不进入研究口径指纹，改勾选不会触发存量重跑。
    boards: list[Literal["main", "chinext", "star"]] | None = Field(default=None, min_length=1)
    exclude_st: bool = False
    #: 信号扫描是否同时刷新年化与夏普两套目标。None 兼容旧任务（双目标）；
    #: False 只刷当前 objective，另一套榜单保留上次结果。
    dual_objectives: bool | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> PoolJobRequest:
        if self.automatic and (self.mode != "signals" or self.market or self.code):
            raise ValueError("每日自动扫描只支持全市场当天信号")
        if self.as_of_date is not None and (self.mode != "signals" or self.automatic):
            raise ValueError("指定回放日期只支持手动信号扫描")
        if self.rebuild and self.mode != "full":
            raise ValueError("只有全市场任务支持清空重建")
        if self.mode == "single" and (self.market is None or self.code is None):
            raise ValueError("单股重跑必须提供市场和 6 位证券代码")
        if self.mode == "full" and (self.market is not None or self.code is not None):
            raise ValueError("全市场任务不应指定单只证券")
        if self.mode in {"signals", "portfolio"} and self.objective is None:
            raise ValueError("信号扫描或组合回测必须选择年化收益或夏普目标")
        if self.mode not in {"signals", "portfolio"} and self.objective is not None:
            raise ValueError("年化/夏普目标只用于信号扫描或组合回测")
        if self.dual_objectives is not None and self.mode != "signals":
            raise ValueError("双目标开关只用于信号扫描")
        if self.mode == "signals" and (self.market is None) != (self.code is None):
            raise ValueError("定向信号扫描必须同时提供市场和证券代码")
        if self.mode == "portfolio" and (self.market is not None or self.code is not None):
            raise ValueError("组合回测不应指定单只证券")
        return self


class PoolCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: dict[str, object]
    benchmark: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_replayable(self) -> PoolCandidateRequest:
        encoded = json.dumps(self.candidate, ensure_ascii=False, default=str)
        if len(encoded.encode("utf-8")) > MAX_CANDIDATE_BYTES:
            raise ValueError("策略候选内容过大")
        if not isinstance(self.candidate.get("buy_rule"), Mapping):
            raise ValueError("策略候选缺少买入规则")
        if not isinstance(self.candidate.get("sell_rule"), Mapping):
            raise ValueError("策略候选缺少卖出规则")
        return self


class ResearchSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    boards: list[Literal["main", "chinext", "star"]] = Field(min_length=1)
    exclude_st: bool = False


class FocusMemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["SH", "SZ"]
    code: str = Field(pattern=r"^\d{6}$")
    name: str = ""


class FocusGroupNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class FocusGroupMembershipRequest(FocusMemberRequest):
    group_ids: list[str]
