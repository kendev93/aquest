"""Local filesystem boundaries for user-supplied paths.

The API accepts two kinds of paths from the browser: a TongDaXin ``vipdoc``
directory and a custom universe file.  Both used to be passed straight to
``Path(...)``, so any directory or file on the server could be probed (and, in
the vipdoc case, recursively imported).

Deployments that need a directory outside the defaults can list it in
``AQUEST_LOCAL_DATA_ROOTS`` (``:``- or ``,``-separated).  The list replaces the
defaults rather than extending them, so an operator can tighten it as well.
"""

from __future__ import annotations

import os
from pathlib import Path

LOCAL_DATA_ROOTS_ENV = "AQUEST_LOCAL_DATA_ROOTS"


def allowed_local_roots() -> tuple[Path, ...]:
    """Directories user-supplied paths are allowed to resolve into."""

    raw = os.getenv(LOCAL_DATA_ROOTS_ENV, "").strip()
    candidates: list[Path] = []
    if raw:
        for chunk in raw.replace(os.pathsep, ",").split(","):
            value = chunk.strip()
            if value:
                candidates.append(Path(value).expanduser())
    else:
        candidates.extend(
            [
                Path("/data"),
                Path("/host"),
                Path.cwd(),
                Path.home() / "vipdoc",
            ]
        )
        for env_name in ("AQUEST_VIPDOC_PATH", "AQUEST_DATA_DIR"):
            configured = os.getenv(env_name, "").strip()
            if configured:
                candidates.append(Path(configured).expanduser())
    roots: list[Path] = []
    for candidate in candidates:
        try:
            roots.append(candidate.resolve())
        except OSError:
            continue
    # 去重且保持顺序：默认列表里 cwd 与 AQUEST_DATA_DIR 可能指向同一处。
    return tuple(dict.fromkeys(roots))


def ensure_local_path(value: str | Path, *, what: str = "文件") -> Path:
    """Resolve ``value`` and reject anything outside :func:`allowed_local_roots`.

    ``resolve()`` follows symlinks, so a link created inside an allowed root
    cannot be used to escape it.  The message lists the allowed roots rather
    than the rejected path: the caller is a browser and does not need a
    filesystem oracle.
    """

    resolved = Path(value).expanduser().resolve()
    roots = allowed_local_roots()
    if any(resolved == root or resolved.is_relative_to(root) for root in roots):
        return resolved
    visible = "、".join(str(root) for root in roots) or "（未配置）"
    raise ValueError(f"{what}只能位于允许的数据目录内：{visible}")
