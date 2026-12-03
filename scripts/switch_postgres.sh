#!/usr/bin/env bash
# Run from any directory. Operates on the Compose project in this checkout.
set -euo pipefail

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
umask 077

lock=.env.postgres.cutover.lock
if ! mkdir "$lock"; then
    echo "已有切换操作，或者上一次异常退出留下了 $lock。请先核对当前部署。" >&2
    exit 1
fi
trap 'rmdir "$lock"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ ! -f .env.postgres ]; then
    password=$(openssl rand -hex 24)
    {
        printf 'AQUEST_POSTGRES_PASSWORD=%s\n' "$password"
        printf 'AQUEST_POSTGRES_STATE_DSN=postgresql://aquest:%s@postgres:5432/aquest\n' "$password"
    } > "$lock/env"
    mv "$lock/env" .env.postgres
    unset password
fi

compose() {
    if [ -f .env ]; then
        docker compose --env-file .env --env-file .env.postgres \
            -f docker-compose.yml -f docker-compose.postgres.yml "$@"
    else
        docker compose --env-file .env.postgres \
            -f docker-compose.yml -f docker-compose.postgres.yml "$@"
    fi
}

# Confirm the selected image already includes the runtime before stopping existing services.
compose run --rm --no-deps -T --entrypoint python backend \
    -c 'from aquest.market_data.postgres_state import PostgresStateStore'
compose up -d --wait postgres
target=$(compose exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -U aquest -d aquest -c "
    SELECT CASE
        WHEN to_regprocedure('public.aquest_claim_strategy_job(text,text[],double precision)')
             IS NOT NULL
          AND to_regprocedure('public.aquest_update_strategy_progress(text,text,jsonb,double precision)')
              IS NOT NULL
          AND 9 = (SELECT count(*) FROM pg_tables WHERE schemaname = 'public'
                   AND tablename IN (
                     'strategy_jobs', 'strategy_pool_entries', 'strategy_pool_focus',
                     'strategy_pool_focus_groups', 'strategy_pool_focus_members',
                     'strategy_pool_research_settings', 'pool_tracking_versions',
                     'pool_simulation_signals', 'pool_simulations'
                   )) THEN 'ready'
        WHEN NOT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public') THEN 'empty'
        ELSE 'unexpected' END")
case "$target" in
    ready)
        echo "PostgreSQL 状态表已就绪，跳过导入。"
        ;;
    empty)
        backup_root=${AQUEST_POSTGRES_BACKUP_DIR:-$HOME}
        backup=$(mktemp -d "$backup_root/aquest-state-before-postgres.XXXXXX")
        echo "停止应用写入。离线备份目录：$backup"
        compose stop -t 120 strategy-worker
        compose stop -t 120 backend

        # Keep the original files; the helper recovers WAL only on its private copy.
        # A truncated export leaves an uncommitted transaction, which psql rolls back.
        if ! compose run --rm --no-deps -T --user 0:0 -e PYTHONPATH=/app \
            -v "$root/scripts:/app/scripts:ro" -v "$backup:/migration-backup" \
            --entrypoint python backend /app/scripts/prepare_postgres_state.py \
            --data /data/market --backup /migration-backup |
            compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U aquest -d aquest
        then
            echo "导入未完成，应用保持停止，备份目录：$backup" >&2
            exit 1
        fi
        ;;
    *)
        echo "PostgreSQL 目标库已有未识别的表。请核对目标数据库后重试。" >&2
        exit 1
        ;;
esac

compose up -d --no-build --wait backend strategy-worker
compose exec -T backend python -c '
import urllib.request
with urllib.request.urlopen("http://127.0.0.1:8123/readyz", timeout=5) as response:
    print(response.read().decode())
'
