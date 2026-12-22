"""运行期业务设置：默认值、环境变量回退与页面保存覆盖。

设置保存在 ``AQUEST_DATA_DIR/settings.json``（默认 ``~/.aquest/settings.json``），
后端、策略 worker 与后台子进程共享同一份文件。优先级：页面保存值 > 环境变量 >
默认值。模块只依赖标准库，可以在低层资源规划函数里安全导入。

用户可通过设置页面修改的只有业务运行参数；数据库、端口、目录、token 等部署参数
仍由环境变量或桌面配置管理。
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

SettingKind = Literal["bool", "int", "auto_int"]
SettingValue = bool | int | str

_MIB = 1024**2
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class SettingSection:
    """设置页的分组标题与说明。"""

    key: str
    title: str
    description: str


@dataclass(frozen=True)
class SettingDefinition:
    """单个业务设置的展示元数据、默认值与校验规则。"""

    key: str
    env_var: str
    section: str
    label: str
    description: str
    kind: SettingKind
    default: SettingValue
    minimum: int | None = None
    maximum: int | None = None
    scale: int = 1
    unit: str | None = None
    env_divisor: int = 1
    restart_required: bool = False


SECTIONS: tuple[SettingSection, ...] = (
    SettingSection(
        key="market",
        title="行情与自动同步",
        description="控制收盘后的在线行情同步。修改后从下一次后台检查开始生效，进行中的任务不受影响。",
    ),
    SettingSection(
        key="automation",
        title="后台自动任务",
        description="控制策略追踪、策略池收盘跟踪与到期自动增量研究。保存后立即影响后续调度。",
    ),
    SettingSection(
        key="research",
        title="研究与性能",
        description="控制研究任务的并发、内存预算与回测加速。进行中的任务不受影响，新设置从下一次任务开始生效。",
    ),
    SettingSection(
        key="update",
        title="版本更新",
        description="控制后台是否联网检查新版本；关闭后不会发起任何版本检查请求。",
    ),
)

_DEFINITIONS: tuple[SettingDefinition, ...] = (
    SettingDefinition(
        key="auto_sync_enabled",
        env_var="AQUEST_AUTO_SYNC_ENABLED",
        section="market",
        label="自动同步行情",
        description="启动后及收盘后自动检查并同步最新交易日日线；关闭后只能手动点「同步行情」。",
        kind="bool",
        default=True,
    ),
    SettingDefinition(
        key="auto_sync_check_interval_seconds",
        env_var="AQUEST_AUTO_SYNC_CHECK_INTERVAL_SECONDS",
        section="market",
        label="自动同步检查间隔",
        description="后台多久检查一次是否到了自动同步时间。默认 15 分钟。",
        kind="int",
        default=15 * 60,
        minimum=60,
        maximum=24 * 60 * 60,
        scale=60,
        unit="分钟",
    ),
    SettingDefinition(
        key="strategy_tracking_enabled",
        env_var="AQUEST_STRATEGY_TRACKING_ENABLED",
        section="automation",
        label="自动刷新策略追踪",
        description="有新交易日行情后自动重放已上线的策略追踪；关闭后仍可在策略追踪页手动刷新。",
        kind="bool",
        default=True,
    ),
    SettingDefinition(
        key="strategy_tracking_interval_seconds",
        env_var="AQUEST_STRATEGY_TRACKING_CHECK_INTERVAL_SECONDS",
        section="automation",
        label="策略追踪检查间隔",
        description="后台多久检查一次已上线策略是否落后于最新交易日。默认 15 分钟。",
        kind="int",
        default=15 * 60,
        minimum=60,
        maximum=24 * 60 * 60,
        scale=60,
        unit="分钟",
    ),
    SettingDefinition(
        key="pool_tracking_enabled",
        env_var="AQUEST_POOL_TRACKING_ENABLED",
        section="automation",
        label="收盘后自动更新策略池跟踪",
        description="行情就绪后自动重算策略池的信号面板与模拟盘持仓；关闭时只在手动刷新后更新。",
        kind="bool",
        default=False,
    ),
    SettingDefinition(
        key="pool_research_enabled",
        env_var="AQUEST_POOL_RESEARCH_ENABLED",
        section="automation",
        label="自动增量更新策略池",
        description="每天最多一次检查到期或待补算的策略并自动提交增量研究；关闭时只手动点「增量更新策略池」。",
        kind="bool",
        default=False,
    ),
    SettingDefinition(
        key="pool_no_strategy_recheck_days",
        env_var="AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS",
        section="automation",
        label="无策略标的的重查周期",
        description="结论为「没有可用策略」的标的隔多少自然日重新研究一次。默认 7 天。",
        kind="int",
        default=7,
        minimum=1,
        maximum=365,
        unit="天",
    ),
    SettingDefinition(
        key="pool_weak_recheck_days",
        env_var="AQUEST_POOL_WEAK_RECHECK_DAYS",
        section="automation",
        label="弱策略的重研周期",
        description="连续 5 个交易日判定为弱策略后，距上次研究满多少自然日再重新寻优。默认 7 天。",
        kind="int",
        default=7,
        minimum=1,
        maximum=365,
        unit="天",
    ),
    SettingDefinition(
        key="pool_bottom_recheck_percent",
        env_var="AQUEST_POOL_BOTTOM_RECHECK_PERCENT",
        section="automation",
        label="综合排行靠后策略的重研比例",
        description="每个目标内四项指标名次平均排在末尾的比例，默认后 10% 纳入定期重研。",
        kind="int",
        default=10,
        minimum=1,
        maximum=100,
        unit="%",
    ),
    SettingDefinition(
        key="pool_bottom_recheck_days",
        env_var="AQUEST_POOL_BOTTOM_RECHECK_DAYS",
        section="automation",
        label="综合排行靠后策略的重研周期",
        description="综合排行靠后的策略距上次研究满多少自然日后重新寻优。默认 7 天。",
        kind="int",
        default=7,
        minimum=1,
        maximum=365,
        unit="天",
    ),
    SettingDefinition(
        key="discovery_workers",
        env_var="AQUEST_DISCOVERY_WORKERS",
        section="research",
        label="策略发现评估进程数",
        description=(
            "单个策略发现/寻优任务最多并行使用的评估进程数；auto 表示按 CPU 与内存自动分配。"
        ),
        kind="auto_int",
        default="auto",
        minimum=1,
        maximum=8,
        unit="个",
    ),
    SettingDefinition(
        key="discovery_memory_budget_mb",
        env_var="AQUEST_DISCOVERY_MEMORY_BUDGET_MB",
        section="research",
        label="策略发现内存预算",
        description="单个策略发现任务可使用的内存上限；auto 表示按可用内存的 80% 计算。",
        kind="auto_int",
        default="auto",
        minimum=1,
        maximum=1_048_576,
        unit="MB",
    ),
    SettingDefinition(
        key="strategy_pool_max_workers",
        env_var="AQUEST_STRATEGY_POOL_MAX_WORKERS",
        section="research",
        label="全市场策略池并发上限",
        description="同时研究多少只标的；默认按可见 CPU 数与运行时资源自动调整。",
        kind="auto_int",
        default="auto",
        minimum=1,
        maximum=64,
        unit="个",
    ),
    SettingDefinition(
        key="condition_research_workers",
        env_var="AQUEST_CONDITION_RESEARCH_WORKERS",
        section="research",
        label="买卖条件研究进程数",
        description="买卖条件研究最多使用的 worker 数；auto 表示按 CPU 与内存预算自动计算。",
        kind="auto_int",
        default="auto",
        minimum=1,
        maximum=8,
        unit="个",
    ),
    SettingDefinition(
        key="condition_research_memory_budget_mb",
        env_var="AQUEST_CONDITION_RESEARCH_MEMORY_BUDGET_MB",
        section="research",
        label="买卖条件研究内存预算",
        description="单次买卖条件研究的父进程内存预算；auto 表示按可用内存自动计算。",
        kind="auto_int",
        default="auto",
        minimum=1,
        maximum=1_048_576,
        unit="MB",
    ),
    SettingDefinition(
        key="factor_panel_max_memory_mb",
        env_var="FACTOR_PANEL_MAX_MEMORY_BYTES",
        section="research",
        label="因子检验内存上限",
        description="因子面板允许占用的最大内存；auto 表示按当前可用内存自动计算。",
        kind="auto_int",
        default="auto",
        minimum=64,
        maximum=1_048_576,
        unit="MB",
        env_divisor=_MIB,
    ),
    SettingDefinition(
        key="swing_panel_max_memory_mb",
        env_var="SWING_PANEL_MAX_MEMORY_BYTES",
        section="research",
        label="波段研究内存上限",
        description="波段研究面板允许占用的最大内存；auto 表示按当前可用内存自动计算。",
        kind="auto_int",
        default="auto",
        minimum=64,
        maximum=1_048_576,
        unit="MB",
        env_divisor=_MIB,
    ),
    SettingDefinition(
        key="fast_sim_enabled",
        env_var="AQUEST_FAST_SIM",
        section="research",
        label="启用回测加速内核",
        description=(
            "开启后回测与寻优优先使用 numba 加速；关闭时使用纯 Python 实现，结果一致但更慢。"
        ),
        kind="bool",
        default=True,
    ),
    SettingDefinition(
        key="update_check_enabled",
        env_var="AQUEST_UPDATE_CHECK",
        section="update",
        label="自动检查新版本",
        description="每天检查一次 GitHub Release 是否有新版本；离线或内网环境可关闭。",
        kind="bool",
        default=True,
    ),
)

DEFINITIONS: dict[str, SettingDefinition] = {item.key: item for item in _DEFINITIONS}
_SECTION_BY_KEY: dict[str, SettingSection] = {item.key: item for item in SECTIONS}


def settings_path() -> Path:
    """返回当前数据目录下的设置文件路径。"""

    configured = (os.getenv("AQUEST_DATA_DIR") or "").strip()
    root = Path(configured).expanduser() if configured else Path.home() / ".aquest"
    return root / "settings.json"


def _parse_bool(raw: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _BOOL_TRUE:
        return True
    if normalized in _BOOL_FALSE:
        return False
    raise ValueError(f"无法解析为开关值: {raw!r}")


def _coerce_int(value: object, *, minimum: int | None, maximum: int | None, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}必须是整数")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label}不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label}不能大于 {maximum}")
    return value


def _coerce_canonical(
    definition: SettingDefinition,
    raw: object,
    *,
    source: Literal["env", "saved"],
) -> SettingValue:
    label = definition.label
    if definition.kind == "bool":
        if source == "env":
            if not isinstance(raw, str):
                raise ValueError(f"{label}环境变量必须是开关值")
            return _parse_bool(raw)
        if not isinstance(raw, bool):
            raise ValueError(f"{label}必须是布尔开关")
        return raw
    if source == "env":
        if not isinstance(raw, str):
            raise ValueError(f"{label}环境变量必须是整数")
        text = raw.strip()
        if definition.kind == "auto_int":
            if text.lower() in {"", "auto"}:
                return "auto"
        try:
            parsed = int(text)
        except ValueError as exc:
            raise ValueError(f"{label}必须是 auto 或整数") from exc
        if definition.env_divisor != 1:
            parsed //= definition.env_divisor
        return _coerce_canonical(definition, parsed, source="saved")
    if definition.kind == "int":
        return _coerce_int(
            raw,
            minimum=definition.minimum,
            maximum=definition.maximum,
            label=label,
        )
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return "auto"
    return _coerce_int(
        raw,
        minimum=definition.minimum,
        maximum=definition.maximum,
        label=label,
    )


def _read_saved_raw() -> dict[str, object]:
    path = settings_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _saved_values(raw: Mapping[str, object] | None = None) -> dict[str, SettingValue]:
    payload = _read_saved_raw() if raw is None else raw
    result: dict[str, SettingValue] = {}
    for key, definition in DEFINITIONS.items():
        if key not in payload:
            continue
        try:
            result[key] = _coerce_canonical(definition, payload[key], source="saved")
        except ValueError:
            continue
    return result


def _resolve_effective(
    key: str, *, strict_env: bool
) -> tuple[SettingValue, Literal["saved", "env", "default"]]:
    definition = DEFINITIONS[key]
    saved = _saved_values()
    if key in saved:
        return saved[key], "saved"
    raw_env = os.getenv(definition.env_var)
    if raw_env is not None and raw_env.strip() != "":
        try:
            return _coerce_canonical(definition, raw_env, source="env"), "env"
        except ValueError:
            if strict_env:
                raise
    return definition.default, "default"


def effective_setting(key: str) -> tuple[SettingValue, Literal["saved", "env", "default"]]:
    """读取一项设置的有效值与来源；环境变量非法时抛出 ``ValueError``。"""

    return _resolve_effective(key, strict_env=True)


def bool_setting(key: str) -> bool:
    """读取布尔设置；调用方需传入已注册的 bool 设置键。"""

    value, _source = effective_setting(key)
    return bool(value)


def int_setting(key: str) -> int:
    """读取整数设置；调用方需传入已注册的 int 设置键。"""

    value, _source = effective_setting(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"设置 {key} 不是整数")
    return value


def auto_int_setting(key: str) -> int | Literal["auto"]:
    """读取 auto/整数设置，返回规范值（``"auto"`` 或整数）。"""

    value, _source = effective_setting(key)
    if value == "auto":
        return "auto"
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"设置 {key} 不是 auto 或整数")
    return value


def has_saved(key: str) -> bool:
    """该设置是否存在页面保存值。"""

    return key in _saved_values()


def _display_value(
    definition: SettingDefinition, canonical: SettingValue
) -> bool | int | float | str:
    if isinstance(canonical, int) and not isinstance(canonical, bool) and definition.scale != 1:
        quotient, remainder = divmod(canonical, definition.scale)
        return quotient if remainder == 0 else canonical / definition.scale
    return canonical


def _display_bounds(definition: SettingDefinition) -> tuple[int | None, int | None]:
    def convert(bound: int | None) -> int | None:
        if bound is None:
            return None
        return bound // definition.scale if definition.scale != 1 else bound

    return convert(definition.minimum), convert(definition.maximum)


def _canonical_from_input(definition: SettingDefinition, value: object) -> SettingValue:
    if definition.kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{definition.label}必须是布尔开关")
        return value
    if definition.kind == "auto_int" and isinstance(value, str):
        if value.strip().lower() != "auto":
            raise ValueError(f"{definition.label}必须是 auto 或整数")
        return "auto"
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{definition.label}必须是整数")
    canonical = value * definition.scale
    return _coerce_int(
        canonical,
        minimum=definition.minimum,
        maximum=definition.maximum,
        label=definition.label,
    )


def describe_settings() -> list[dict[str, object]]:
    """按分组返回可供设置页渲染的完整元数据与当前值。"""

    saved = _saved_values()
    grouped: dict[str, list[dict[str, object]]] = {section.key: [] for section in SECTIONS}
    for definition in _DEFINITIONS:
        if definition.key in saved:
            canonical: SettingValue = saved[definition.key]
            source: Literal["saved", "env", "default"] = "saved"
        else:
            try:
                canonical, source = _resolve_effective(definition.key, strict_env=False)
            except ValueError:
                canonical, source = definition.default, "default"
        minimum, maximum = _display_bounds(definition)
        grouped[definition.section].append(
            {
                "key": definition.key,
                "label": definition.label,
                "description": definition.description,
                "kind": definition.kind,
                "value": _display_value(definition, canonical),
                "source": source,
                "env_var": definition.env_var,
                "restart_required": definition.restart_required,
                "unit": definition.unit,
                "minimum": minimum,
                "maximum": maximum,
            }
        )
    return [
        {
            "key": section.key,
            "title": section.title,
            "description": section.description,
            "items": grouped[section.key],
        }
        for section in SECTIONS
    ]


def _write_raw(payload: Mapping[str, object]) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def update_settings(values: Mapping[str, Any]) -> dict[str, object]:
    """校验并保存页面提交的设置，返回已保存项与需重启项。"""

    if not isinstance(values, Mapping) or not values:
        raise ValueError("请至少提交一项要保存的设置")
    unknown = sorted(key for key in values if key not in DEFINITIONS)
    if unknown:
        raise ValueError(f"未知的设置项: {', '.join(unknown)}")
    raw = _read_saved_raw()
    saved_keys: list[str] = []
    restart_required: list[str] = []
    for key, value in values.items():
        definition = DEFINITIONS[key]
        canonical = _canonical_from_input(definition, value)
        raw[key] = canonical
        saved_keys.append(key)
        if definition.restart_required:
            restart_required.append(key)
    try:
        _write_raw(raw)
    except OSError as exc:
        raise ValueError("保存设置文件失败，请检查应用数据目录是否可写") from exc
    return {
        "saved": saved_keys,
        "restart_required": restart_required,
        "effective": saved_keys,
    }


def save_legacy_value_if_absent(key: str, value: bool) -> bool:
    """首次升级时把旧版持久化的开关搬进设置文件；已有页面设置时不覆盖。"""

    if key not in DEFINITIONS or has_saved(key):
        return False
    raw = _read_saved_raw()
    raw[key] = _coerce_canonical(DEFINITIONS[key], value, source="saved")
    try:
        _write_raw(raw)
    except OSError:
        return False
    return True


__all__ = [
    "DEFINITIONS",
    "SECTIONS",
    "auto_int_setting",
    "bool_setting",
    "describe_settings",
    "effective_setting",
    "has_saved",
    "int_setting",
    "save_legacy_value_if_absent",
    "settings_path",
    "update_settings",
]
