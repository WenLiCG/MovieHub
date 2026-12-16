"""Prepare a fresh Debian deployment. Uses only Python's standard library."""
import argparse
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
UPLOADER_CONNECTIONS = {
    "openlist_url": "OpenList", "openlist_token": "OpenList",
    "qb_url": "qBittorrent", "qb_username": "qBittorrent", "qb_password": "qBittorrent",
    "sonarr_url": "Sonarr", "sonarr_api_key": "Sonarr",
}
ROLES = ("all", "playback", "worker")
COMMON_DIRECTORIES = ("state", "state/openlist", "state/openlist-runtime")
PLAYBACK_DIRECTORIES = ("state/emby", "state/library", "state/library/aliyun",
                        "state/library/aliyun/Movies", "state/library/aliyun/TV")
WORKER_DIRECTORIES = (
    "media", "media/downloads", "state/prowlarr", "state/sonarr",
    "state/uploader", "state/uploader/data",
    "state/qbittorrent",
    "media/downloads/movies", "media/downloads/tv", "media/downloads/tv-manual", "media/incomplete",
    "media/library", "media/library/tv",
)
DIRECTORIES = COMMON_DIRECTORIES + PLAYBACK_DIRECTORIES + WORKER_DIRECTORIES + (
    "state/relay", "state/relay/lib", "state/relay/lib/playback", "state/relay-token",
    "state/caddy", "state/caddy/data", "state/caddy/config",
)


def domain(value):
    value = value.strip().lower().encode("idna").decode("ascii")
    labels = value.split(".")
    if len(value) > 253 or len(labels) < 2 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in labels
    ) or labels[-1].isdigit():
        raise ValueError("请输入域名，不要包含协议、端口、路径或 IP。")
    return value


def deployment_role(root):
    path = root / ".env"
    if not path.exists():
        return "all"
    roles = re.findall(r"^\s*(?:export\s+)?CINEMA_ROLE\s*=([^\r\n]*)", path.read_text(encoding="utf-8"), re.MULTILINE)
    if not roles:
        return "all"
    role = roles[0].strip()
    if len(roles) != 1 or role not in ROLES:
        raise ValueError(".env 中的 CINEMA_ROLE 必须是唯一的 all、playback 或 worker。")
    return role


def emby_address(value):
    message = "请输入 A 的 Emby HTTPS 地址，或使用私网 IP 的 HTTP 地址，不含凭据、查询或片段。"
    if not re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::\d+)?(?:/[a-zA-Z0-9._/-]*)?", value):
        raise ValueError(message)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(message) from None
    if port == 0 or any(p in (".", "..") for p in parsed.path.split("/")):
        raise ValueError(message)
    if parsed.scheme == "http":
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            raise ValueError(message) from None
        private = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
        if not any(address in ipaddress.ip_network(network) for network in private):
            raise ValueError(message)
    return value.rstrip("/")


def prepare(root, movie="", role="all", emby_url=""):
    if role not in ROLES:
        raise ValueError("未知部署角色。")
    env = f"CINEMA_ROLE={role}\n"
    if role == "all":
        env += f"MOVIE_DOMAIN={domain(movie)}\n"
        directories = DIRECTORIES
    else:
        env += f"COMPOSE_FILE=compose.{role}.yaml\n"
        directories = COMMON_DIRECTORIES + (PLAYBACK_DIRECTORIES if role == "playback" else WORKER_DIRECTORIES)
        if role == "worker":
            env += f"CINEMA_EMBY_URL={emby_address(emby_url)}\n"
    if (root / ".env").exists():
        raise ValueError("已有配置：为避免覆盖，停止初始化。修改现有文件即可。")
    # Fail before touching an existing install, even if its config was moved.
    if any((root / name).exists() for name in ("state", "media", ".cinema-owner-pending", ".cinema-web-setup")):
        raise ValueError("发现已有 state/media 目录，请使用新的部署目录。")
    for name in directories:
        p = root / name
        p.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            p.chmod(0o750)
            if os.geteuid() == 0:
                os.chown(p, 1000, 1000)
    if role == "all":
        config = (root / "relay/config.example.yml").read_text(encoding="utf-8")
        config = config.replace("__RELAY_SECRET__", secrets.token_urlsafe(32))
        private_write(root / "state/relay/config.yml", config)
        # No library has been selected yet. Older installs without an inventory use their YAML.
        private_write(root / "state/relay-token/cinema-mounts.json", '{"mounts":[]}')
        # Only a fresh directory gets the local bootstrap marker. Reinstalls never claim older deployments.
        (root / ".cinema-web-setup").touch(mode=0o600, exist_ok=False)
    path = root / ".env"
    path.write_text(env, encoding="utf-8")
    if os.name == "posix":
        path.chmod(0o600)


def set_token(root, token):
    if not token or any(c.isspace() or ord(c) < 32 for c in token):
        raise ValueError("Token 不可为空或含空白。")
    path = root / "state/relay/config.yml"
    config = path.read_text(encoding="utf-8")
    marker = '  token: "__OPENLIST_TOKEN__"'
    if config.count(marker) != 1:
        raise ValueError("Token 已配置或模板已修改；不会覆盖，请手动编辑配置。")
    path.write_text(config.replace(marker, "  token: " + json.dumps(token)), encoding="utf-8")
    write_relay_token(root / 'state/relay-token', token)


def private_write(path, content):
    """Replace one owned secret file atomically without a world-readable interval."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".cinema-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(name, 1000, 1000)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def prepare_relay_token_directory(directory):
    if directory.is_symlink():
        raise ValueError('云盘令牌目录不可为符号链接。')
    directory.mkdir(mode=0o750, exist_ok=True)
    if os.name == 'posix' and os.geteuid() == 0:
        directory.chmod(0o750)
        os.chown(directory, 1000, 1000)


def verified_mounts(config, selected):
    """Include an old default only if setup actually connected it, not after account setup."""
    from archive import cloud_mount
    history = config.get('cloud_mounts', [])
    if not isinstance(history, list):
        raise ValueError('云盘历史挂载配置无效，请检查影院配置。')
    paths = list(history)
    if 'cloud_mount' in config:
        paths.append(config['cloud_mount'])
    elif not history and config.get('openlist_url') and config.get('openlist_token'):
        paths.append('/aliyun')
    return list(dict.fromkeys(cloud_mount(path) for path in [*paths, selected]))


def write_relay_token(directory, token, mounts=None):
    prepare_relay_token_directory(directory)
    if mounts is not None:
        private_write(directory / 'cinema-mounts.json', json.dumps({'mounts': mounts}))
    private_write(directory / 'openlist-token', token)


def migrate_relay_token(root):
    directory = root / 'state/relay-token'
    old = root / 'state/uploader/openlist-token'
    current = directory / 'openlist-token'
    if directory.is_symlink() or old.is_symlink() or current.is_symlink():
        raise ValueError('云盘令牌路径不可为符号链接。')
    prepare_relay_token_directory(directory)
    if current.is_file():
        return
    if old.is_file():
        token = old.read_text(encoding='utf-8').strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError('现有云盘令牌无效，请重新配置。')
        write_relay_token(directory, token)


def connect(root):
    from archive import cloud_mount
    from integration import connect_services, read_api_key
    role = deployment_role(root)
    if role == "playback":
        raise ValueError("播放端无需配置下载器，请在服务器 B 运行 setup。")
    existing_path = root / "state/uploader/config.json"
    existing = json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.exists() else {}
    mount = cloud_mount(existing.get('cloud_mount', '/aliyun'))
    mounts = verified_mounts(existing, mount)
    print(f"请先在网页完成 OpenList 挂载 {mount}、Prowlarr/Sonarr 登录设置和 qB 密码设置。")
    token = getpass.getpass("OpenList 管理 Token（不回显；留空沿用已保存值）: ").strip()
    token = token or existing.get("openlist_token", "")
    if not token or any(c.isspace() or ord(c) < 32 for c in token):
        raise ValueError("需要有效的 OpenList Token。")
    username = input(f"qB 用户名 [{existing.get('qb_username', 'admin')}]: ").strip()
    username = username or existing.get("qb_username", "admin")
    password = getpass.getpass("qB 密码（不回显；留空沿用已保存值）: ")
    password = password or existing.get("qb_password", "")
    if not username or not password:
        raise ValueError("需要 qB 用户名和密码。")
    prowlarr_key = read_api_key(root / "state/prowlarr/config.xml")
    sonarr_key = read_api_key(root / "state/sonarr/config.xml")
    connect_services(token, username, password, prowlarr_key, sonarr_key, mount_path=mount)
    if role == "all":
        config_path = root / "state/relay/config.yml"
        config = config_path.read_text(encoding="utf-8")
        if len(re.findall(r'^  token: .*$', config, re.MULTILINE)) != 1:
            raise ValueError("relay 配置中的 Token 行不唯一，请检查后再运行 setup。")
        config = re.sub(r'^  token: .*$', lambda _: "  token: " + json.dumps(token), config, flags=re.MULTILINE)
        private_write(config_path, config)
        write_relay_token(root / 'state/relay-token', token, mounts)
    private_write(existing_path, json.dumps({
        **existing,
        "cloud_mount": mount, "cloud_mounts": mounts,
        "openlist_url": "http://openlist:5244/openlist", "openlist_token": token,
        "qb_url": "http://qbittorrent:8080", "qb_username": username, "qb_password": password,
        "sonarr_url": "http://sonarr:8989/sonarr", "sonarr_api_key": sonarr_key,
    }, ensure_ascii=False, indent=2) + "\n")
    print("下载器、分类、追剧连接和上传配置已保存。PT 凭据仍在 Prowlarr 中添加。")


def check_public(root, username=None, password=None):
    import xml.etree.ElementTree as ET
    from integration import Client, read_api_key, verify_emby_accounts
    for name, port, prefix, api in (("prowlarr", 9696, "search", "v1"), ("sonarr", 8989, "sonarr", "v3")):
        client = Client(f"http://127.0.0.1:{port}/{prefix}", read_api_key(root / f"state/{name}/config.xml"))
        host = client.json("GET", f"/api/{api}/config/host")
        if (host.get("authenticationMethod", "").lower() != "forms" or
                host.get("authenticationRequired", "").lower() != "enabled" or host.get("trustedNetworks", "")):
            raise ValueError(f"{name} 必须启用 Forms 登录认证，Authentication Required=Enabled，且无免认证 Trusted Networks。")
    openlist = Client("http://127.0.0.1:5244/openlist")
    status = openlist.json("GET", "/api/public/init_status")
    if (status.get("code") != 200 or (status.get("data") or {}).get("initialized") is not True or
            openlist.json("GET", "/api/me").get("code") not in (401, 403)):
        raise ValueError("OpenList 必须先创建管理员并禁用游客访问。")
    try:
        Client("http://127.0.0.1:8080").request("GET", "/api/v2/app/version")
    except ValueError as error:
        if not any(f"HTTP {code}" in str(error) for code in (401, 403)):
            raise
    else:
        raise ValueError("qB 必须启用登录认证，关闭本地地址和子网免认证。")
    # Emby's public-info response does not reliably expose wizard state across versions.
    try:
        emby = ET.parse(root / "state/emby/config/system.xml").getroot()
    except (OSError, ET.ParseError):
        raise ValueError("Emby 首次设置尚未生成有效配置，请先完成网页向导。") from None
    if (emby.findtext("IsStartupWizardCompleted") or "").lower() != "true":
        raise ValueError("请先完成 Emby 首次设置及管理员密码配置。")
    print("为确认隐藏账号也没有免密入口，临时登录 Emby 检查用户；不会保存本次密码和会话。")
    if username is None:
        username = input("Emby 管理员用户名 [admin]: ").strip() or "admin"
    verify_emby_accounts(username, password if password is not None else getpass.getpass("Emby 管理员密码（不回显）: "))
    print("初始化和搜索认证检查通过。公网开启不代表真实播放验收通过。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=ROLES, help="初始化的部署角色，默认 all")
    parser.add_argument("--token", action="store_true", help="隐藏输入 OpenList Token")
    parser.add_argument("--connect", action="store_true", help="连接已初始化的应用并配置上传")
    parser.add_argument("--check-public", action="store_true", help="开启公网前检查初始化及搜索认证")
    parser.add_argument("--migrate-relay-token", action="store_true", help="将旧版播放令牌迁移到独立目录")
    args = parser.parse_args()
    if os.name != "posix" or (os.geteuid() != 0 and os.geteuid() != 1000):
        raise ValueError("请在 Debian 上以 root 或 UID 1000 运行；此程序不会修改系统用户。")
    role = deployment_role(ROOT) if (ROOT / ".env").exists() else (args.role or "all")
    if args.role and args.role != role:
        raise ValueError("角色与已有部署不一致。")
    if role != "all" and (args.token or args.check_public or args.migrate_relay_token):
        raise ValueError("此操作仅适用于单机部署。")
    if args.check_public:
        check_public(ROOT)
    elif args.migrate_relay_token:
        migrate_relay_token(ROOT)
    elif args.connect:
        connect(ROOT)
    elif args.token:
        set_token(ROOT, getpass.getpass("OpenList Token（不回显）: ").strip())
        print("已写入 Token。重启或启动 relay 生效。")
    else:
        movie = input("影院域名（如 movie.example.com，所有应用共用）: ") if role == "all" else ""
        address = input("服务器 A 的 Emby 地址（如 http://10.0.0.1:8096 或 https://emby.example.com）: ").strip() if role == "worker" else ""
        prepare(ROOT, movie, role, address)
        print("配置完成。按 README 中对应部署角色的说明完成初始化。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, UnicodeError) as error:
        print(f"停止：{error}", file=sys.stderr)
        sys.exit(1)
