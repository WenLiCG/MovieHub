"""Install a new single-host cinema, keeping the owner password in memory."""
import contextlib
import getpass
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from configure import domain, prepare
from portal.onboarding import account_values
from scripts.bootstrap_owner import ROOT, local_marker
from scripts.check_public_login import check_public_login
from scripts.quick_owner import quick_install

BASE = ('openlist', 'emby', 'prowlarr', 'sonarr', 'qbittorrent', 'portal', 'uploader')
SERVICES = (*BASE, 'gateway', 'relay')


def read_input():
    if sys.stdin.isatty():
        address = input('影院域名：')
        name = input('管理员账号：')
        password = getpass.getpass('管理员密码（不回显）：')
    else:
        # Automation consumes one JSON line on stdin. Never use argv or env for passwords.
        try:
            fields = json.loads(sys.stdin.buffer.readline(16385))
            if not isinstance(fields, dict) or set(fields) != {'domain', 'username', 'password'}:
                raise ValueError
            address, name, password = fields['domain'], fields['username'], fields['password']
        except (ValueError, UnicodeError):
            raise ValueError('请在交互终端运行，或通过标准输入提供域名、账号和密码的 JSON。') from None
    if not isinstance(address, str):
        raise ValueError('请输入影院域名。')
    address = domain(address)
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return address, *account_values(name, password)
    raise ValueError('请使用域名。')


def initialize(root, address):
    marker = root / '.cinema-quick-install'
    if (root / '.env').exists():
        if not quick_install(root) or marker.read_text().strip() != address:
            raise ValueError('已有部署或域名不同，保留原配置。升级请使用更新脚本。')
        return
    if any((root / n).exists() for n in ('state', 'media', '.cinema-owner-pending', '.cinema-web-setup')):
        raise ValueError('发现既有安装数据，请使用空目录。')
    if marker.exists():
        if not local_marker(marker) or marker.read_text().strip() != address:
            raise ValueError('请核对之前输入的域名及安装目录。')
    else:
        with marker.open('x', encoding='utf-8') as stream:
            marker.chmod(0o600)
            stream.write(address + '\n')
    prepare(root, address)


def host_proxy(address, sites=Path('/etc/caddy/sites-enabled')):
    # Support a preconfigured host Caddy without editing it or any unrelated site.
    site = sites / (address + '.caddy')
    if not site.is_file():
        return None
    match = re.fullmatch(re.escape(address) + r'\s*\{\s*reverse_proxy\s+127\.0\.0\.1:(\d{1,5})\s*\}',
                         site.read_text().strip())
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise ValueError('已有同域名站点，无法确认其专用回环端口。请先核对宿主 Caddy 配置。')
    return int(match[1])


def managed_file(path, content):
    if path.is_symlink() or path.exists():
        if path.is_symlink() or path.read_text() != content:
            raise ValueError('保留已有配置，请先核对 ' + path.name)
        return
    with path.open('x', encoding='utf-8') as f:
        f.write(content)


def gateway_override(root, address, port):
    managed_file(root / 'compose.override.yaml', f'''services:
  gateway:
    environment:
      MOVIE_DOMAIN: http://{address}
    ports: !override
      - "127.0.0.1:{port}:80"
    volumes:
      - ./gateway/Caddyfile.local:/etc/caddy/Caddyfile:ro
''')


def gateway_config(root, gateway):
    address = ipaddress.IPv4Address(gateway)
    if not address.is_private or address.is_loopback or address.is_unspecified:
        raise ValueError('无法确认容器网桥地址。')
    base = (root / 'gateway/Caddyfile').read_text()
    route = '        reverse_proxy portal:8097\n'
    if base.count(route) != 3:
        raise ValueError('网关模板已改变，请核对代理配置。')
    local = ('{\n    servers {\n        trusted_proxies static ' + str(address) +
             '/32\n        trusted_proxies_strict\n    }\n}\n\n')
    managed_file(root / 'gateway/Caddyfile.local', local + base.replace(
        route, route.rstrip() + ' {\n            header_up X-Forwarded-For {client_ip}\n        }\n'))


def run(*args, capture=False):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else None,
                            check=True, text=True)
    return result.stdout.strip() if capture else None


def compose(*args, capture=False):
    return run('docker', 'compose', '--profile', 'public', *args, capture=capture)


def verify_public(address):
    for attempt in range(12):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            if check_public_login('https://' + address):
                return
        if attempt < 11:
            time.sleep(5)
    print(output.getvalue().rstrip())
    raise ValueError('HTTPS 入口尚未就绪，请核对 DNS、防火墙和证书后用原信息重试。')


def bind_owner(name, password, *, verify_only=False):
    payload = json.dumps({'username': name, 'password': password}) + '\n'
    args = [sys.executable, '-B', '-m', 'scripts.quick_owner']
    if verify_only:
        args.append('--verify')
    subprocess.run(args, input=payload, text=True, check=True)


def check_running():
    running = compose('ps', '--status', 'running', '--services', capture=True).split()
    missing = sorted(set(SERVICES) - set(running))
    if missing:
        raise ValueError('以下服务未运行，请先检查 docker compose ps：' + '、'.join(missing))


def install(root, address, name, password):
    port = host_proxy(address)
    initialize(root, address)
    started = root / 'state/base-services-started'
    if started.is_file():
        print('已安装，仅核对管理员、容器与 HTTPS 入口。', flush=True)
        run(sys.executable, '-B', 'scripts/compose_preflight.py')
        check_running()
        bind_owner(name, password, verify_only=True)
        verify_public(address)
        print(f'影院验证通过。登录 https://{address}/discover/')
        return
    if port:
        gateway_override(root, address, port)
    print('1/4  检查端口、部署目录和服务配置', flush=True)
    run(sys.executable, '-B', 'scripts/compose_preflight.py', *SERVICES)
    print('2/4  构建镜像并启动影院内部服务', flush=True)
    compose('build', 'portal', 'uploader', 'relay')
    compose('up', '-d', '--no-build', *BASE)
    if port:
        networks = json.loads(run('docker', 'inspect', '-f', '{{json .NetworkSettings.Networks}}',
                                  compose('ps', '-q', 'portal', capture=True), capture=True))
        if len(networks) != 1:
            raise ValueError('请确认单机影院专用网桥。')
        gateway_config(root, next(iter(networks.values()))['Gateway'])
    print('3/4  初始化原生服务、媒体库和影院管理员', flush=True)
    bind_owner(name, password)
    print('4/4  启动播放代理，检查 HTTPS 与登录入口', flush=True)
    compose('up', '-d', '--no-build', '--no-deps', 'relay', 'gateway')
    check_running()
    started.write_text(time.strftime('%Y-%m-%dT%H:%M:%SZ\n', time.gmtime()))
    verify_public(address)
    print(f'影院已就绪。登录 https://{address}/discover/ ，电影墙 https://{address}/')
    print('影院管理员已创建。云盘和 PT 站点需各自的授权，可在「设置」连接。')


def main():
    os.umask(0o077)
    try:
        install(ROOT, *read_input())
    except subprocess.CalledProcessError:
        raise SystemExit('安装步骤失败，请核对上方服务信息后用原参数重试。') from None
    except (OSError, ValueError, EOFError, http.client.HTTPException) as exc:
        raise SystemExit('安装中断。' + (str(exc) if type(exc) is ValueError else '请检查输入、网络及服务就绪状态后重试。')) from None


if __name__ == '__main__':
    main()
