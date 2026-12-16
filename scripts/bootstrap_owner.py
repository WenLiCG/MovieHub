"""Provision the isolated native identities and an unguessable link before starting the public gateway."""
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from configure import check_public, deployment_role, domain, private_write
from integration import APIError, Client, emby_defaults, read_api_key, wire_downloads
from portal.onboarding import account_ready, account_values, check_qb, claim_pending, emby_admin, mark_account, owner_record, save_connections
from portal.server import App, BASE

LOCAL = {'emby': 'http://127.0.0.1:8096', 'qb': 'http://127.0.0.1:8080',
         'openlist': 'http://127.0.0.1:5244/openlist', 'sonarr': 'http://127.0.0.1:8989/sonarr',
         'prowlarr': 'http://127.0.0.1:9696/search'}


def initialize_emby(app, root, name, password, *, hide=False):
    wizard = ET.parse(root / 'state/emby/config/system.xml').getroot().findtext('IsStartupWizardCompleted')
    if wizard not in ('true', 'false'):
        raise ValueError('无法核实 Emby 安装向导状态。')
    if wizard == 'false':
        c = app.client('emby')
        c.opener.addheaders = [('X-Emby-Authorization', 'Emby Client="CinemaSetup", Device="Debian", DeviceId="cinema-startup", Version="1"')]
        c.request('POST', '/Startup/Configuration', form={'UICulture': 'zh-CN'})
        c.request('POST', '/Startup/User', form={'Name': name, 'Password': password})
        c.request('POST', '/Startup/Complete')
    with emby_admin(app, name, password) as (c, user):
        policy = user['Policy']
        if hide and not policy.get('IsHidden'):
            c.json('POST', '/Users/' + user['Id'] + '/Policy', {**policy, 'IsHidden': True})
        emby_defaults(c)
        return user['Id']


def initialize_openlist(app, name, password):
    ol = app.client('openlist')
    ready = app.ol(ol, 'GET', '/api/public/init_status')
    if ready.get('initialized') is False:
        app.ol(ol, 'POST', '/api/public/init/setup', {'username': name, 'password': password, 'site_title': 'OpenList'})
    ol, _ = app.openlist({'username': name}, {'openlist_password': password})
    users = app.ol(ol, 'GET', '/api/admin/user/list?page=1&per_page=100')
    for user in users['content']:
        if user['username'] == 'guest' and not user['disabled']:
            app.ol(ol, 'POST', '/api/admin/user/update', {**user, 'disabled': True})
    if app.client('openlist').json('GET', '/api/me').get('code') not in (401, 403):
        raise ValueError('OpenList 游客仍能访问，请检查。')


def initialize_qb(app, name, password):
    qb = app.client('qb')
    try:
        check_qb(qb, name, password)
    except (APIError, ValueError):
        logs = subprocess.check_output(['docker', 'compose', 'logs', '--no-color', '--tail', '120', 'qbittorrent'],
                                       cwd=ROOT, stderr=subprocess.STDOUT, text=True)
        temporary = re.findall(r'temporary password[^\n]*?:\s*(\S+)', logs, re.I)
        if not temporary:
            raise ValueError('qB 已有独立账号或尚未就绪，未修改原有凭据。') from None
        qb = app.client('qb')
        check_qb(qb, 'admin', temporary[-1])
        if qb.json('GET', '/api/v2/app/preferences').get('web_ui_username') != 'admin':
            raise ValueError('qB 已有其他管理员，停止初始化。')
        qb.request('POST', '/api/v2/app/setPreferences', form={'json': json.dumps({
            'web_ui_username': name, 'web_ui_password': password, 'bypass_local_auth': False,
            'bypass_auth_subnet_whitelist_enabled': False})})
        qb = app.client('qb')
        check_qb(qb, name, password)
    qb.request('POST', '/api/v2/auth/logout')


def initialize_arr(app, service, version, name, password):
    c = app.client(service)
    path = '/api/' + version + '/config/host'
    host = c.json('GET', path)
    if not host.get('username'):
        host.update(username=name, password=password, passwordConfirmation=password,
                    authenticationMethod='forms', authenticationRequired='enabled')
        c.json('PUT', path + '/' + str(host['id']), host)
    host = c.json('GET', path)
    if (host.get('username') != name or host.get('authenticationMethod') != 'forms' or
            host.get('authenticationRequired') != 'enabled' or host.get('trustedNetworks')):
        raise ValueError(service + ' 的现有认证与新装设置不一致，未覆盖。')
    login = Client(c.base)
    try:
        login.request('POST', '/login', form={'username': name, 'password': password})
    except APIError as exc:
        if exc.status not in (302, 303):
            raise
    if not any('auth' in k.name.lower() and k.value for k in login.cookies):
        raise ValueError(service + ' 表单登录失败，未修改已有账号。')


def wait_ready(root, app):
    deadline = time.monotonic() + 180
    while True:
        try:
            ET.parse(root / 'state/emby/config/system.xml')
            for name, path in [('emby', '/System/Info/Public'), ('openlist', '/api/public/init_status'),
                               ('sonarr', '/api/v3/system/status'), ('prowlarr', '/api/v1/system/status')]:
                app.client(name).json('GET', path)
            try:
                app.client('qb').request('GET', '/api/v2/app/version')
            except APIError as exc:
                if exc.status not in (401, 403):
                    raise
            return
        except (OSError, ET.ParseError, ValueError):
            if time.monotonic() >= deadline:
                raise ValueError('应用尚未全部就绪，请检查容器，恢复后重新运行安装。') from None
            time.sleep(2)


def initialize_services(root, app, owner, native, *, hide=False):
    name, password = native
    wait_ready(root, app)
    uid = initialize_emby(app, root, *owner, hide=hide)
    initialize_openlist(app, name, password)
    initialize_qb(app, name, password)
    initialize_arr(app, 'prowlarr', 'v1', name, password)
    initialize_arr(app, 'sonarr', 'v3', name, password)
    wire_downloads(app.client('prowlarr'), app.client('sonarr'), app.client('qb'), name, password,
                   read_api_key(root / 'state/sonarr/config.xml'))
    save_connections(app, name, password, qb_url=BASE['qb'], relay_dir=root / 'state/relay-token')
    check_public(root, *owner)
    return uid


def local_marker(path):
    return path.is_file() and not path.is_symlink() and path.stat().st_uid == 0 and not path.stat().st_mode & 0o077


def resume_legacy(root, app):
    marker = root / '.cinema-owner-pending'
    if not local_marker(marker) or (root / '.cinema-web-setup').exists() or owner_record(app).get('phase'):
        raise ValueError('旧版初始化状态异常；请检查本机原安装备份。')
    if marker.stat().st_size:
        saved = json.loads(marker.read_text())
        if not isinstance(saved, list) or len(saved) != 2:
            raise ValueError('旧版管理员记录无效；请检查本机原安装备份。')
        creds = account_values(*saved)
    else:
        if not sys.stdin.isatty():
            raise ValueError('旧版安装尚未保存账号；请通过 SSH 终端重新运行 sudo bash install.sh install。')
        creds = account_values(input('继续旧版安装，原影院管理员用户名：').strip(), getpass.getpass('管理员密码（不回显）：'))
        fd, path = tempfile.mkstemp(dir=root)
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(creds, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path, marker)
        finally:
            Path(path).unlink(missing_ok=True)
    if account_ready(app, app.config()):
        check_public(root, *creds)
    else:
        uid = initialize_services(root, app, creds, creds)
        mark_account(app, uid)


def main(mode='prepare'):
    root = ROOT
    if deployment_role(root) != 'all':
        raise ValueError('仅单机影院安装提供首次设置链接。')
    app = App(root / 'state/uploader', root / 'state', LOCAL)
    if mode == '--legacy':
        resume_legacy(root, app)
        return 0
    if mode == '--pending':
        return 0 if claim_pending(app) else 1
    if mode == '--link':
        if not claim_pending(app):
            raise ValueError('本站没有待领取的设置链接。已有管理员可直接登录。')
        fields = [s.removeprefix('MOVIE_DOMAIN=') for s in (root / '.env').read_text().splitlines()
                  if s.startswith('MOVIE_DOMAIN=')]
        if len(fields) != 1:
            raise ValueError('域名配置无效。')
        record = owner_record(app)
        if not record.get('token'):
            raise ValueError('首次设置已完成。')
        print(f"首次设置链接：https://{domain(fields[0])}/discover/#setup={record['token']}")
        return 0
    if mode != 'prepare':
        raise ValueError('未知安装操作。')
    marker = root / '.cinema-web-setup'
    if (root / '.cinema-owner-pending').exists():
        raise ValueError('旧版本安装已开始，请沿用已有管理员，不能重新开启匿名首次设置。')
    if claim_pending(app):
        marker.unlink(missing_ok=True)
        return 0
    if not local_marker(marker) or account_ready(app, app.config()):
        raise ValueError('此操作仅适用于本机全新未领取的安装。')
    record = owner_record(app)
    if not record:
        record = {'version': 1, 'phase': 'initializing', 'token': secrets.token_urlsafe(32),
                  'username': 'setup-' + secrets.token_hex(12), 'password': secrets.token_urlsafe(32),
                  'service_user': 'cinema-' + secrets.token_hex(12), 'service_password': secrets.token_urlsafe(32)}
        private_write(app.state / 'onboarding-account.json', json.dumps(record))
    if record.get('version') != 1 or record.get('phase') != 'initializing':
        raise ValueError('现有账号状态不属于这次初始化。')
    uid = initialize_services(root, app, (record['username'], record['password']),
                              (record['service_user'], record['service_password']), hide=True)
    del record['service_user'], record['service_password']
    record.update(phase='ready', user_id=uid)
    private_write(app.state / 'onboarding-account.json', json.dumps(record))
    marker.unlink()
    return 0


if __name__ == '__main__':
    try:
        if len(sys.argv) > 2:
            raise ValueError('参数无效。')
        raise SystemExit(main(sys.argv[1] if len(sys.argv) == 2 else 'prepare'))
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        raise SystemExit('停止：' + str(exc)) from None

