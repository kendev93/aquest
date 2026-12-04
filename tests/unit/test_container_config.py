import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_backend_healthcheck_tolerates_a_startup_compaction() -> None:
    """启动时的一次全库压缩不能被健康检查判成「起不来」。

    lifespan 在绑定端口之前同步跑 `maintenance.run_if_needed()`：交换数据文件必须在还没有
    读取者时做。本轮实测（2026-10-18，昨天「一键修复」删并重写 113 万根之后触发）4.69GB 压到
    3.06GB 用了约 6 分钟，但共享卷慢的场景能到几十分钟，所以宽限按上限留到 60 分钟。旧配置
    start-period=20s + retries=3 约 110 秒就判 unhealthy，worker 因 `depends_on:
    service_healthy` 一直卡在 Created，看上去像整站挂了。
    """

    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    lines = dockerfile.splitlines()
    start = next(index for index, item in enumerate(lines) if item.startswith("HEALTHCHECK"))
    # 指令用反斜杠续行，真正的探测命令在下一行，要整块看。
    block = " ".join(lines[start : start + 2])
    flags = dict(re.findall(r"--([a-z-]+)=(\d+)s?", block))

    # 宽限期要盖得住一次最慢的全库压缩（实测 45 分钟）并留余量。
    assert int(flags["start-period"]) >= 3600
    # 过了宽限期必须恢复灵敏：真坏掉的启动不能被继续说成“还在启动”，取 3 次连败 × 30 秒。
    assert int(flags["retries"]) * int(flags["interval"]) <= 180
    # 健康检查探测的是 readiness（/healthz 经 nginx 打到应用），不是进程活着而已。
    assert "/healthz" in block


def test_container_backend_uses_port_8123_end_to_end() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    supervisord = (PROJECT_ROOT / "docker" / "supervisord.conf").read_text(encoding="utf-8")
    nginx = (PROJECT_ROOT / "docker" / "nginx.conf").read_text(encoding="utf-8")
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

    assert '      - "8123"' in compose
    assert "127.0.0.1:${API_PORT:-8123}:8123" in compose
    assert "EXPOSE 8123" in dockerfile
    # 单镜像：supervisord 托管 uvicorn 与 nginx，uvicorn 只监听容器内 8123。
    assert 'CMD ["supervisord"' in dockerfile
    assert "uvicorn aquest.web.app:app --host 0.0.0.0 --port 8123" in supervisord
    # nginx 与 uvicorn 同容器，upstream 指向本机回环而不是其他服务名。
    assert "server 127.0.0.1:8123;" in nginx
    assert "server backend:8123;" not in nginx
    assert "API_PORT=8123" in env_example


def test_compose_defines_an_isolated_strategy_worker() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "  strategy-worker:" in compose
    assert 'command: ["python", "-m", "aquest.strategy_discovery.worker"]' in compose
    assert "AQUEST_DATA_DIR: /data/market" in compose
    assert (
        compose.count(
            'AQUEST_DISCOVERY_MEMORY_BUDGET_MB: "${AQUEST_DISCOVERY_MEMORY_BUDGET_MB:-auto}"'
        )
        == 2
    )
    assert compose.count('AQUEST_DISCOVERY_WORKERS: "${AQUEST_DISCOVERY_WORKERS:-1}"') == 2
    assert "- aquest-data:/data/market" in compose
    assert "AQUEST_DISCOVERY_JOB_DIR" not in compose
    assert "AQUEST_STRATEGY_WORKER_API_URL: http://backend:8123" in compose
    assert "AQUEST_STRATEGY_WORKER_TOKEN_FILE: /data/market/.strategy-worker-token" in compose
    assert "AQUEST_DISCOVERY_WORKERS" in compose
    assert 'mem_limit: "${STRATEGY_WORKER_MEMORY_LIMIT:-0}"' in compose
    assert "healthcheck:" in compose
    assert 'test: ["CMD-SHELL", "kill -0 1"]' in compose
    assert "AQUEST_DISCOVERY_WORKERS=1" in env_example
    assert "AQUEST_DISCOVERY_MEMORY_BUDGET_MB=auto" in env_example
    assert 'AQUEST_STRATEGY_POOL_MAX_WORKERS: "${AQUEST_STRATEGY_POOL_MAX_WORKERS:-1}"' in compose
    assert "AQUEST_STRATEGY_POOL_MAX_WORKERS=1" in env_example


COMPOSE = PROJECT_ROOT / "docker-compose.yml"
BIND_COMPOSE = PROJECT_ROOT / "docker-compose.bind.yml"


def test_compose_has_no_external_datasource_dependency() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert "AQUEST_MARKET_DATA_SOURCE" not in compose
    assert "run/secrets" not in compose


def test_compose_defaults_to_a_named_volume() -> None:
    """默认必须是命名卷：绑定挂载会引入宿主 uid 与文件共享层的问题。"""

    compose = COMPOSE.read_text(encoding="utf-8")

    assert compose.count("- aquest-data:/data/market\n") == 2
    assert "- aquest-data:/data/market:ro" in compose
    assert "- aquest-postgres:/var/lib/postgresql" in compose
    assert "type: bind" not in compose
    assert "\nvolumes:\n  aquest-data:\n" in compose


def test_compose_generates_the_worker_token_on_first_boot() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert "AQUEST_STRATEGY_WORKER_TOKEN_FILE: /data/market/.strategy-worker-token" in compose
    assert 'AQUEST_STRATEGY_WORKER_TOKEN_AUTOGENERATE: "1"' in compose
    assert "AQUEST_STRATEGY_WORKER_API_URL: http://backend:8123" in compose


def test_default_compose_uses_postgres_without_legacy_maintenance() -> None:
    """应用和 worker 都应使用 PostgreSQL，旧库维护只属于迁移流程。"""

    compose = COMPOSE.read_text(encoding="utf-8")

    assert "AQUEST_DB_BACKUP_RETENTION_DAYS" not in compose
    assert "image: postgres:19.0-alpine" in compose
    assert compose.count('AQUEST_POSTGRES_MARKET_ENABLED: "1"') == 2
    assert "target: migration" in compose


def test_bind_override_only_repoints_the_volume() -> None:
    """覆盖文件只改卷的落盘位置，服务定义不动，避免 volumes 列表的合并歧义。"""

    override = BIND_COMPOSE.read_text(encoding="utf-8")

    assert "\nservices:" not in override
    assert "driver_opts:" in override
    assert "device: ${DATA_DIR:?请设置 DATA_DIR 为宿主目录}" in override
    assert "chown 10001:10001" in override, "必须写明绑定挂载的属主要求"


def test_image_tag_must_be_set_explicitly() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert compose.count("${AQUEST_IMAGE:?") == 3


def test_pip_index_is_an_opt_in_build_argument() -> None:
    """构建期取包源可以换，但默认必须是官方 PyPI，而且换源不能放松哈希校验。

    直连 pypi.org 在部分网络会在 TLS 上被掐断（`SSLEOFError` → "No matching distribution
    found"），整场构建挂在装依赖这一层。镜像站只是另一条传输通道：`--require-hashes`
    仍然逐文件比对锁文件里的 sha256，所以这里同时钉住"默认没被改成镜像站"和"哈希没被去掉"。
    """

    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = COMPOSE.read_text(encoding="utf-8")
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "ARG PIP_INDEX_URL=https://pypi.org/simple" in dockerfile
    install = next(
        line
        for line in dockerfile.splitlines()
        if "pip install" in line and "requirements.txt" in line
    )
    assert "--require-hashes" in install
    assert '--index-url "${PIP_INDEX_URL}"' in install
    assert "PIP_INDEX_URL: " not in dockerfile  # 只读构建参数，不污染运行期环境
    assert compose.count('PIP_INDEX_URL: "${PIP_INDEX_URL:-https://pypi.org/simple}"') == 3, (
        "应用及迁移镜像构建参数应使用同一默认源"
    )
    assert "PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/" in env_example


def test_pool_recheck_settings_reach_both_services() -> None:
    """四个重研周期变量必须同时注入 backend 与 strategy-worker。

    页面「待重算」由 backend 的预估端点算，实际重研跑在 worker；任何一边读不到变量，
    两边就会按不同的周期各说各话（2026-11-18 之前只有 RESEARCH_ENABLED 被注入，
    no_strategy / 弱策略两个周期写在 .env.example 里却从没进过容器）。
    """

    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for name in (
        "AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS",
        "AQUEST_POOL_WEAK_RECHECK_DAYS",
        "AQUEST_POOL_BOTTOM_RECHECK_PERCENT",
        "AQUEST_POOL_BOTTOM_RECHECK_DAYS",
    ):
        # 每个服务各一行；每行里变量名还会在 ${...:-默认值} 里再出现一次。
        assert compose.count(f"      {name}:") == 2, name
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "AQUEST_POOL_BOTTOM_RECHECK_PERCENT=10" in env_example
    assert "AQUEST_POOL_BOTTOM_RECHECK_DAYS=7" in env_example
