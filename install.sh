#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$ROOT"
MODE="${1:-install}"

die() { printf '停止：%s\n' "$*" >&2; exit 1; }
help() {
    cat <<'HELP'
用法：sudo bash install.sh install [all|playback|worker]
      sudo bash install.sh quick
      sudo bash install.sh [setup|setup-link|public|status|verify|stop|help]
  install  新目录默认 all 单机部署；播放服务器选 playback，下载上传服务器选 worker
  quick    新单机输入域名、影院管理员名和密码后自动安装，无需网页领取
  setup    为本机角色配置服务连接
  setup-link  在安装终端重新显示尚未领取的网页设置链接
  public   检查账号和配置，开启单机部署的 80/443 HTTPS 公网入口
  status   查看本项目容器
  verify   检查本机角色对应的服务
  stop     停止本项目容器，保留配置和媒体
HELP
}

check_host() {
    [[ $EUID -eq 0 ]] || die '请使用 sudo bash install.sh。'
    [[ -r /etc/os-release ]] || die '无法识别系统。'
    . /etc/os-release
    [[ ${ID:-} == debian && (${VERSION_ID:-} == 12 || ${VERSION_ID:-} == 13) ]] || die '仅支持 Debian 12/13。'
    case "$(dpkg --print-architecture)" in amd64|arm64) ;; *) die '仅支持 amd64/arm64。' ;; esac
}

ensure_docker() {
    if ! command -v python3 >/dev/null 2>&1; then
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove python3
    fi
    if command -v docker >/dev/null 2>&1; then
        docker compose version >/dev/null 2>&1 || die '已有 Docker，但缺少 Compose v2 插件；请为现有引擎安装 Compose 插件后重试，不会替换现有 Docker。'
    else
        # Docker's official Debian repository; never remove an existing runtime.
        for package in docker.io docker-compose docker-doc docker-buildx podman-docker containerd runc; do
            if [[ $(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true) == installed ]]; then
                die "检测到已有 $package；请先人工确认运行时兼容性，本脚本不卸载它。"
            fi
        done
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove ca-certificates curl
        if ! grep -Rqs 'download.docker.com/linux/debian' /etc/apt/sources.list /etc/apt/sources.list.d; then
            install -m 0755 -d /etc/apt/keyrings
            [[ ! -e /etc/apt/sources.list.d/cinema-docker.sources ]] || die '已有同名 Docker 仓库文件，拒绝覆盖。'
            curl -fsSL --retry 3 https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/cinema-docker.asc.tmp
            chmod 0644 /etc/apt/keyrings/cinema-docker.asc.tmp
            if [[ -e /etc/apt/keyrings/cinema-docker.asc ]]; then
                cmp -s /etc/apt/keyrings/cinema-docker.asc.tmp /etc/apt/keyrings/cinema-docker.asc || die '已有同名签名密钥与官方文件不同，拒绝覆盖。'
                rm /etc/apt/keyrings/cinema-docker.asc.tmp
            else
                mv /etc/apt/keyrings/cinema-docker.asc.tmp /etc/apt/keyrings/cinema-docker.asc
            fi
            cat > /etc/apt/sources.list.d/cinema-docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: ${VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/cinema-docker.asc
EOF
            chmod 0644 /etc/apt/sources.list.d/cinema-docker.sources
        fi
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        systemctl start docker
    fi
    docker info >/dev/null 2>&1 || die 'Docker daemon 不可用；请检查现有服务后重试，本脚本不会重启它。'
}

preflight() {
    python3 "$ROOT/scripts/compose_preflight.py" "$@"
}

case "$MODE" in help|--help|-h) help; exit 0 ;; install|quick|setup|setup-link|public|status|verify|stop) ;; *) help; die "未知命令：$MODE" ;; esac
[[ $# -le 1 || ($# -eq 2 && $MODE == install) ]] || die '只有 install 接受可选角色参数。'
case "${2-all}" in all|playback|worker) ;; *) die '部署角色必须为 all、playback 或 worker。' ;; esac
check_host
if [[ $MODE == setup-link ]]; then
    exec python3 scripts/bootstrap_owner.py --link
fi
if [[ $MODE != status && $MODE != verify ]]; then
    exec 9<.
    flock -n 9 || die '另一项部署操作正在进行，请在结束后重试。'
fi
role="${2-all}"
if [[ $MODE == quick ]]; then
    ensure_docker </dev/null
    exec python3 -B -m scripts.quick_install
fi
if [[ $MODE == install ]]; then
    ensure_docker
else
    command -v python3 >/dev/null 2>&1 || die '缺少 Python 3，请先运行 install。'
    command -v docker >/dev/null 2>&1 || die '缺少 Docker，请先运行 install。'
    [[ -f .env ]] || die '尚未初始化，请先运行 install。'
fi
if [[ -f .env ]]; then
    role=$(python3 -c 'from pathlib import Path; from configure import deployment_role; print(deployment_role(Path.cwd()))')
    [[ $# -lt 2 || $2 == "$role" ]] || die "此目录已配置为 $role；请用新目录安装其他角色。"
fi
case "$role" in
    all) services=(openlist emby prowlarr sonarr qbittorrent portal uploader) ;;
    playback) services=(openlist emby) ;;
    worker) services=(openlist prowlarr sonarr qbittorrent portal uploader) ;;
esac
[[ $MODE != public || $role == all ]] || die 'public 仅用于单机部署；分机请按 README 配置访问入口。'
if [[ $MODE == install ]]; then
    if [[ ! -f .env ]]; then python3 configure.py --role "$role"; fi
    [[ $role != all || -f state/relay/config.yml ]] || die '配置不完整，请运行 python3 configure.py 检查。'
    docker compose config --quiet
    preflight "${services[@]}"
    docker compose up -d --build "${services[@]}"
    if [[ $role == all && -f .cinema-owner-pending ]]; then
        python3 scripts/bootstrap_owner.py --legacy
        preflight gateway relay
        docker compose --profile public up -d --build gateway
        rm -- .cinema-owner-pending
        printf '\n旧版安装已恢复。请使用原影院管理员账号登录 /discover/。\n'
    elif [[ $role == all ]] && { [[ -f .cinema-web-setup ]] || python3 scripts/bootstrap_owner.py --pending; }; then
        python3 scripts/bootstrap_owner.py
        preflight gateway relay
        docker compose --profile public up -d --build gateway
        python3 scripts/bootstrap_owner.py --link
    fi
    if [[ $role == playback && -f state/openlist-runtime/scan-token ]]; then
        bash scripts/playback-timer.sh enable
    fi
    date -u '+%Y-%m-%dT%H:%M:%SZ' > state/base-services-started
    if [[ $role != all ]]; then
        printf '\n%s 服务已启动。按 README 中该角色的说明连接管理页，完成账号初始化和云盘挂载后运行：\n  cd %q\n  sudo bash install.sh setup\n' "$role" "$ROOT"
    fi
else
    preflight
    case "$MODE" in
        setup)
            case "$role" in
                playback)
                    python3 scripts/playback_setup.py
                    bash scripts/playback-timer.sh enable
                    ;;
                worker)
                    python3 configure.py --role worker --connect
                    docker compose up -d --build uploader
                    ;;
                all)
                    preflight relay uploader
                    python3 configure.py --connect
                    docker compose --profile connected build relay uploader
                    docker compose --profile connected up -d --no-build relay uploader
                    ;;
            esac
            ;;
        public)
            python3 configure.py --check-public
            preflight gateway relay
            python3 configure.py --migrate-relay-token
            docker compose --profile public up -d gateway
            ;;
        status)
            docker compose --profile '*' ps
            printf '\n本机角色为 %s。完成设置后，运行 sudo bash install.sh verify 验收。\n' "$role"
            ;;
        verify)
            if [[ $role == playback ]]; then
                python3 scripts/playback_setup.py --verify
                bash scripts/playback-timer.sh verify || die '请检查影院扫描定时器和最近一次扫描服务状态。'
            else
                docker compose exec -T portal python -m portal.verify_setup || die '接线验收未通过，请查看上方结果并确认 portal 容器正在运行。'
            fi
            ;;
        stop)
            if [[ $role == playback && -f state/openlist-runtime/scan-token ]]; then
                bash scripts/playback-timer.sh disable
            fi
            docker compose --profile '*' stop
            ;;
    esac
fi
