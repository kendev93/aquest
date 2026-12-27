"""Pure selection and batch planning for strategy tracking."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .tracking_store import ENGINE_VERSION


def _snapshot_reusable(version: Mapping[str, Any], revision: str | None, target_date: str) -> bool:
    """行情日、数据修订与回放引擎都没变时，上一份快照就是这一轮的结果。

    只比日期不够：同一天的数据被修正（全量重刷）时修订号会变，必须重放。
    旧快照没有修订号/引擎版本，第一次扫描重放一遍后写入摘要，之后才可复用。
    """

    if not target_date or not revision or str(version.get("status") or "") == "failed":
        return False
    summary = version.get("summary")
    if not isinstance(summary, Mapping):
        return False
    if "holding" not in summary:
        # 摘要不完整（旧版本只写了半份）就没法直接投影，照旧读检查点回放。
        return False
    if not isinstance(summary.get("full_period"), Mapping):
        # 升级前的老快照没有「回放到最新收盘」的全区间指标：重放一次把它补上，
        # 否则表格里的绩效会一直停在研究那一刻。
        return False
    return (
        str(summary.get("engine_version") or "") == ENGINE_VERSION
        and str(summary.get("data_revision") or "") == revision
        and str(summary.get("as_of_date") or "") == target_date
    )


def select_tracking_versions(
    all_versions: list[dict[str, Any]],
    payload: Mapping[str, Any],
    *,
    historical: bool,
    selected_goal: str,
    single_objective: bool,
) -> tuple[Any, list[dict[str, Any]]]:
    versions = (
        [v for v in all_versions if str(v["objective"]) == selected_goal]
        if single_objective
        else all_versions
    )
    selected_ids = payload.get("version_ids")
    if historical and payload.get("market") and payload.get("code"):
        selected_ids = {
            v["version_id"]
            for v in versions
            if v["market"] == payload["market"] and v["code"] == payload["code"]
        }
    if selected_ids is None and single_objective:
        # 单目标全市场扫描也走「只处理选中版本」的路径：另一目标由下面的
        # 缓存摘要补全，不重放、不覆盖它的信号归档。
        selected_ids = {v["version_id"] for v in versions}
    selected_versions = [
        v for v in versions if selected_ids is None or v["version_id"] in selected_ids
    ]
    return selected_ids, selected_versions


def plan_tracking_batches(
    selected_versions: list[dict[str, Any]],
    revisions: Mapping[tuple[str, str], str],
    target_data_date: str,
    *,
    chunk_size: int,
) -> tuple[list[tuple[list[list[dict[str, Any]]], bool]], list[str]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for v in selected_versions:
        key = (
            v["market"],
            v["code"],
            v["signature"],
            v["summary"].get("checkpoint_hash"),
            bool(v["summary"]),
        )
        groups.setdefault(key, []).append(v)
    # 复用与否只看摘要，先整体判定一遍；后面按这个顺序消费，需要回放的那几只
    # 检查点也按同样的顺序成批预取（一只检查点解压后接近 1 MB，不能一次全拿）。
    work_items = list(groups.values())
    reusable = [
        all(
            _snapshot_reusable(
                member,
                revisions.get((str(member["market"]), str(member["code"]))),
                target_data_date,
            )
            for member in group
        )
        for group in work_items
    ]
    # 回放任务按批提交：整批只开一次状态库连接读检查点，也不让单只慢票把整轮拖长。
    # 复用组仍逐组内联处理（不提交任何任务），保持原来的「行情没变就秒过」。
    tasks: list[tuple[list[list[dict[str, Any]]], bool]] = []
    chunk: list[list[dict[str, Any]]] = []
    for group, is_reusable in zip(work_items, reusable, strict=True):
        if is_reusable:
            if chunk:
                tasks.append((chunk, False))
                chunk = []
            tasks.append(([group], True))
        else:
            chunk.append(group)
            if len(chunk) >= chunk_size:
                tasks.append((chunk, False))
                chunk = []
    if chunk:
        tasks.append((chunk, False))
    replay_ids = [
        group[0]["version_id"]
        for group, is_reusable in zip(work_items, reusable, strict=True)
        if not is_reusable
    ]
    return tasks, replay_ids
