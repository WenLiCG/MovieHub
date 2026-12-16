#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
SOURCE="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
TARGET="${1:-/opt/cinema}"
[[ $EUID -eq 0 && $# -le 1 ]] || { echo '用法：sudo bash scripts/update_portal.sh [/opt/cinema]' >&2; exit 1; }

update_files() (
    trap - ERR
    cd "$SOURCE"
    python3 -m scripts.update_files "$1" "$SOURCE" "$TARGET" "${@:2}"
)

TARGET="$(update_files check)"
cd "$TARGET"
exec 9<.
flock -n 9 || { echo '另一项部署操作正在进行，请在结束后重试。' >&2; exit 1; }
role="$(update_files role)"
case "$role" in
    all) apps=(portal uploader relay) ;;
    worker) apps=(portal uploader) ;;
    playback) apps=() ;;
esac
touched=("${apps[@]}" openlist)
if [[ $role == playback ]]; then touched+=(emby); fi
python3 "$SOURCE/scripts/compose_preflight.py"
running="$(docker compose --profile '*' ps --status running --services)"
RUNNING=()
if [[ -n $running ]]; then mapfile -t RUNNING <<< "$running"; fi
was_running() { grep -Fxq -- "$1" <<< "$running"; }
restart_apps=()
for service in "${apps[@]}"; do
    if was_running "$service"; then restart_apps+=("$service"); fi
done
# Snapshot checks the archive and SQLite scratch filesystems before creating image tags or stopping services.
BACKUP="$(update_files snapshot)"
echo "源码及配置状态已备份：$BACKUP"
STAMP="$(date -u +%Y%m%dT%H%M%S%N)"
declare -A OLD_IMAGES
for service in "${apps[@]}"; do
    container="$(docker compose --profile '*' ps -aq "$service")"
    if [[ -n $container ]]; then
        OLD_IMAGES[$service]="$(docker inspect --format '{{.Config.Image}}' "$container")"
        docker tag "$(docker inspect --format '{{.Image}}' "$container")" "cinema-update-backup:$service-$STAMP"
    fi
done

retry_startup() {
    local attempt
    for attempt in {1..10}; do
        "$@" && return 0
        sleep 1
    done
    return 1
}

reload_gateway() {
    retry_startup docker compose --profile '*' exec -T gateway caddy reload --config /etc/caddy/Caddyfile
}

check_portal() {
    # Check inside this container so deployments may change or omit the host port.
    retry_startup docker compose --profile '*' exec -T portal python -c '
from http.client import HTTPConnection
conn = HTTPConnection("127.0.0.1", 8097, timeout=3)
conn.request("GET", "/discover/api/session")
raise SystemExit(0 if conn.getresponse().status == 401 else "门户会话接口未就绪。")
'
}

restore_on_error() {
    local status=$? failed=0
    trap - ERR
    set +e
    echo '更新未完成，正在恢复旧源码和应用镜像。' >&2
    update_files restore "$BACKUP" || failed=1
    if [[ $role == playback && -f state/openlist-runtime/scan-token ]]; then
        bash scripts/playback-timer.sh refresh || failed=1
    fi
    for service in "${!OLD_IMAGES[@]}"; do
        docker tag "cinema-update-backup:$service-$STAMP" "${OLD_IMAGES[$service]}" || failed=1
    done
    for service in "${touched[@]}"; do
        if ! was_running "$service"; then docker compose --profile '*' stop "$service" || failed=1; fi
    done
    if ((${#RUNNING[@]})); then
        docker compose --profile '*' up -d --no-build --no-deps "${RUNNING[@]}" || failed=1
    fi
    if was_running gateway; then
        reload_gateway || failed=1
    fi
    if was_running portal; then
        check_portal || failed=1
    fi
    if ((failed)); then echo "部分恢复失败，请使用备份检查：$BACKUP" >&2; fi
    exit "$status"
}
trap restore_on_error ERR
for service in portal uploader; do
    if was_running "$service"; then docker compose --profile '*' stop "$service"; fi
done
update_files apply "$BACKUP"
docker compose --profile '*' config --quiet
if [[ $role == playback ]]; then
    if [[ -f state/openlist-runtime/scan-token ]]; then bash scripts/playback-timer.sh refresh; fi
    for service in openlist emby; do
        if was_running "$service"; then
            docker compose up -d --no-build --no-deps --wait "$service"
        fi
    done
    trap - ERR
    echo '播放端源码与运行服务已更新。'
    exit 0
fi
if [[ ! -s state/openlist-runtime/instance-id ]] && was_running openlist; then
    python3 - <<'PY_UPLOADS'
import contextlib, json, sqlite3
from pathlib import Path
from integration import Client
p=Path('state/uploader/data/uploads.sqlite3')
if p.exists():
    with contextlib.closing(sqlite3.connect(p.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('uploading','queued','moving')").fetchone():
                raise SystemExit('请等待正在上传或发布的任务结束后，再安装此次升级。')
config_path=Path('state/uploader/config.json')
config=json.loads(config_path.read_text(encoding='utf-8')) if config_path.is_file() else {}
if config.get('openlist_url') and not config.get('openlist_token'):
    raise SystemExit('已连接的 OpenList 缺少管理令牌，无法核对未完成上传，请先修复连接。')
if config.get('openlist_token'):
    client=Client('http://127.0.0.1:5244/openlist')
    client.opener.addheaders=[('Authorization',config['openlist_token'])]
    value=client.json('GET','/api/admin/task/upload/undone')
    if not isinstance(value,dict) or value.get('code')!=200 or not isinstance(value.get('data'),list) or value['data']:
        raise SystemExit('OpenList 仍有上传任务，请结束后再升级。')
PY_UPLOADS
    docker compose --profile connected up -d --no-deps openlist
elif [[ ! -s state/openlist-runtime/instance-id ]]; then
    echo 'OpenList 原先已停用。下次请用 docker compose up -d --no-deps openlist 恢复并生成实例标识。'
fi
docker compose --profile connected build "${apps[@]}"
# Omitting the service list would bring up the entire profile, including a deliberately stopped uploader.
if ((${#restart_apps[@]})); then
    docker compose --profile connected up -d --no-build --no-deps --force-recreate "${restart_apps[@]}"
fi
if was_running portal; then
    check_portal
fi
if was_running gateway; then
    docker compose --profile '*' run --rm -T --no-deps gateway caddy validate --config /etc/caddy/Caddyfile
    docker compose --profile '*' up -d --no-deps gateway
    reload_gateway
fi
trap - ERR
echo '更新完成，保留升级前的服务启停状态。停用的服务请用 docker compose --profile connected up -d --no-build --no-deps 服务名 恢复到新版。'
