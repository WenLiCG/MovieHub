"""One-time installation claim and the authenticated operator setup steps."""
import hashlib
import hmac
import json
import re
import secrets
import time
from contextlib import ExitStack, contextmanager, suppress

from archive import watch_lock
from configure import UPLOADER_CONNECTIONS, private_write, write_relay_token
from integration import APIError


# Region codes from /Localization/Countries on the pinned Emby 4.10.2 server.
# The first-run form is public. Submission rechecks the selection in an authenticated session.
METADATA_COUNTRIES = (
    '001 029 419 AD AE AF AL AM AR AT AU AZ BA BD BE BG BH BN BO BR BT BW BY BZ CA CD CH CI CL CM CN CO CR CU CZ '
    'DE DJ DK DO DZ EC EE EG ER ES ET FI FO FR GB GE GL GR GT HK HN HR HT HU ID IE IL IN IQ IR IS IT '
    'JM JO JP KE KG KH KR KW KZ LA LB LI LK LT LU LV LY MA MC MD ME MK ML MM MN MO MT MV MX MY NG NI '
    'NL NO NP NZ OM PA PE PH PK PL PR PT PY QA RE RO RS RU RW SA SE SG SI SK SN SO SV SY TH TJ TM TN '
    'TR TT TW UA US UY UZ VE VN YE ZA ZW'
).split()


def account_values(username, password):
    if (not isinstance(username, str) or not 1 <= len(username) <= 64 or username != username.strip()
            or any(not c.isprintable() or c in '/\\' for c in username)):
        raise ValueError("请输入有效的管理员用户名。")
    if (not isinstance(password, str) or not password.strip() or not 4 <= len(password) <= 256 or
            any(not c.isprintable() for c in password)):
        raise ValueError("请输入 4–256 个可打印字符的管理员密码。")
    return username, password


@contextmanager
def emby_admin(app, name, password):
    # A unique device keeps revoking this short-lived setup login separate from the browser session.
    client = app.client('emby')
    client.opener.addheaders = [('X-Emby-Authorization',
        'Emby Client="CinemaSetup", Device="Setup", DeviceId="' + secrets.token_hex(16) + '", Version="1"')]
    result = client.json('POST', '/Users/AuthenticateByName', {'Username': name, 'Pw': password})
    user = result.get('User') or {}
    token = result.get('AccessToken')
    if not token:
        raise ValueError("Emby 登录失败，请确认当前账号密码。")
    client.opener.addheaders.append(('X-Emby-Token', token))
    try:
        if not user.get('Id') or (user.get('Policy') or {}).get('IsAdministrator') is not True:
            raise ValueError("请使用当前 Emby 管理员账号。")
        yield client, user
    finally:
        with suppress(ValueError, OSError):
            client.request('POST', '/Sessions/Logout')


def check_qb(client, username, password):
    reply = client.request('POST', '/api/v2/auth/login', form={'username': username, 'password': password})
    if reply.strip() not in (b'', b'Ok.') or not any(
            c.value and re.fullmatch(r'SID|QBT_SID_[0-9]+', c.name) for c in client.cookies):
        raise ValueError('qB 登录失败，请核对已有下载器凭据。')


def save_connections(app, username, password, *, qb_url=None, relay_dir=None):
    """Adopt only working service credentials. The application continues to own any old native accounts."""
    config = app.config()
    qb_user = config.get('qb_username') or username
    qb_password = config.get('qb_password') or password
    qb = app.client('qb')
    check_qb(qb, qb_user, qb_password)
    qb.request('POST', '/api/v2/auth/logout')
    session = {'username': username}
    body = {} if config.get('openlist_token') else {'openlist_password': password}
    ol, token = app.openlist(session, body)
    app.ol(ol, 'GET', '/api/admin/setting/get?key=site_title')
    if not app.worker:
        write_relay_token(relay_dir or app.state / 'relay-token', token)
    config.update(qb_url=qb_url or app.origins['qb'], qb_username=qb_user, qb_password=qb_password, openlist_token=token)
    # openlist_url and the remaining uploader fields are committed by configure() after mount verification.
    private_write(app.state / 'config.json', json.dumps(config, ensure_ascii=False))


def mark_account(app, uid):
    private_write(app.state / 'onboarding-account.json', json.dumps({'user_id': uid}))


def owner_record(app):
    try:
        return json.loads((app.state / 'onboarding-account.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def claim_pending(app):
    record = owner_record(app)
    config = app.config()
    return (not app.worker and record.get('version') == 1 and record.get('phase') in ('ready', 'binding')
            and bool(record.get('user_id')) and not all(config.get(k) for k in UPLOADER_CONNECTIONS))


def claim_owner(app, body):
    """Bind a locally provisioned, single temporary Emby owner. No pending file means no public claim."""
    with watch_lock(app.state / 'owner-setup'):
        record = owner_record(app)
        token = body.get('token')
        if (not claim_pending(app) or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token)
                or not secrets.compare_digest(token, record['token'])):
            raise PermissionError('设置链接无效或已使用。')
        name, password = account_values(body.get('username'), body.get('password'))
        country = body.get('metadata_country', record.get('metadata_country', 'CN'))
        if country not in METADATA_COUNTRIES:
            raise ValueError('请选择有效的影片资料国家或地区。')
        old_name, old_password, uid = record['username'], record['password'], record['user_id']
        if name.casefold() == old_name.casefold() or password == old_password:
            raise ValueError('请选择自己的管理员账号和密码。')
        binding = hmac.digest(token.encode(), json.dumps([name, password]).encode(), 'sha256').hex()
        resuming = record['phase'] == 'binding'
        if resuming and not secrets.compare_digest(record['binding'], binding):
            raise ValueError('请使用首次提交的用户名和密码继续设置。')
        if resuming and country != record.get('metadata_country', country):
            raise ValueError('请使用首次提交的影片资料国家或地区继续设置。')
        with ExitStack() as stack:
            # A crash can leave Emby before rename, between the two native writes, or after both.
            # An unbound link is only allowed to authenticate the generated identity, never an existing user.
            identities = [(old_name, old_password)]
            if resuming:
                identities = [(name, password), (name, old_password), *identities]
            for login, secret in identities:
                try:
                    client, user = stack.enter_context(emby_admin(app, login, secret))
                    break
                except APIError as error:
                    if error.status not in (401, 403):
                        raise
            else:
                raise ValueError('无法核实这次安装的临时账号，已停止首次设置。')
            if user['Id'] != uid:
                raise ValueError('当前影院实例与设置链接不匹配。')
            users = client.json('GET', '/Users')
            if any(u['Id'] != uid and (u.get('Policy') or {}).get('IsAdministrator') for u in users):
                raise ValueError('影院已有其他管理员，首次设置已停止。')
            if any(u['Id'] != uid and u['Name'].casefold() == name.casefold() for u in users):
                raise ValueError('同名用户已存在，请选择其他用户名。')
            countries = client.json('GET', '/Localization/Countries')
            if not isinstance(countries, list) or not any(
                    isinstance(row, dict) and row.get('TwoLetterISORegionName') == country for row in countries):
                raise ValueError('Emby 不支持所选的影片资料国家或地区。')
            if not resuming or 'metadata_country' not in record:
                record.update(phase='binding', binding=binding, metadata_country=country)
                private_write(app.state / 'onboarding-account.json', json.dumps(record))
            path = '/Users/' + uid
            if login != name:
                client.json('POST', path, {**client.json('GET', path), 'Name': name})
            if secret != password:
                client.json('POST', path + '/Password', {'Id': uid, 'NewPw': password, 'ResetPassword': False})
        with emby_admin(app, name, password) as (client, user):
            if user['Id'] != uid:
                raise ValueError('Emby 未确认新管理员。')
            config = client.json('GET', '/System/Configuration')
            if not isinstance(config, dict) or not config:
                raise ValueError('无法读取 Emby 服务器配置，请重试。')
            if config.get('MetadataCountryCode') != country:
                client.request('POST', '/System/Configuration', {**config, 'MetadataCountryCode': country})
                saved = client.json('GET', '/System/Configuration')
                if not isinstance(saved, dict) or saved.get('MetadataCountryCode') != country:
                    raise ValueError('Emby 尚未确认影片资料国家或地区，请重试。')
        # One atomic replacement both records ownership and removes the link and temporary Emby credentials.
        mark_account(app, uid)


def account_ready(app, config):
    # Releases predating this wizard already verified native logins before saving a complete connection.
    record = owner_record(app)
    return bool(record.get('user_id') and not record.get('phase')) or all(config.get(k) for k in UPLOADER_CONNECTIONS)


def state(app, checks=None):
    if checks is None:
        checks = app.status()['checks']
    config = app.config()
    return {
        'account': account_ready(app, config),
        'cloud': checks['cloud']['complete'] and checks['downloader']['complete']
                 and all(config.get(k) for k in UPLOADER_CONNECTIONS),
        'indexer': checks['indexers']['complete'] and checks['television']['complete'],
    }


def account(app, session, body):
    name, password = account_values(body.get('username'), body.get('password'))
    current_password = body.get('current_password') or password
    if not isinstance(current_password, str) or len(current_password) > 1024:
        raise ValueError("请输入当前影院管理员密码。")
    old_name, uid = session['username'], session['user']
    changed = (name != old_name or password != current_password)
    with emby_admin(app, old_name, current_password) as (client, user):
        if user['Id'] != uid:
            raise ValueError("登录账号与当前会话不一致。")
        renamed = name != old_name
        path = '/Users/' + uid
        if renamed:
            users = client.json('GET', '/Users')
            if any(u['Id'] != uid and u['Name'].casefold() == name.casefold() for u in users):
                raise ValueError("同名用户已存在，请使用其他用户名。")
        save_connections(app, old_name, current_password)
        if renamed:
            client.json('POST', path, {**client.json('GET', path), 'Name': name})
        if password != current_password:
            try:
                client.json('POST', path + '/Password', {'Id': uid, 'NewPw': password, 'ResetPassword': False})
            except (ValueError, OSError):
                # A lost HTTP response can follow a successful password write. Verify before compensating.
                try:
                    with emby_admin(app, name, password) as (_, active):
                        if active['Id'] != uid:
                            raise ValueError("Emby 账号不一致。")
                except (ValueError, OSError):
                    if renamed:
                        with emby_admin(app, name, current_password) as (original, active):
                            if active['Id'] == uid:
                                original.json('POST', path, {**original.json('GET', path), 'Name': old_name})
                    raise ValueError("Emby 未确认密码更新，请使用原有凭据检查后重试。") from None
    if changed:
        with emby_admin(app, name, password) as (_, active):
            if active['Id'] != uid:
                raise ValueError('Emby 未确认账号更新。')
        with app.lock:
            for sid, value in list(app.sessions.items()):
                if value.get('user') == uid:
                    app.sessions.pop(sid, None)
    mark_account(app, uid)
    return {'complete': True, 'reauthenticate': changed,
            'message': '影院管理员已更新，请使用新凭据登录。' if changed else '影院管理员已确认。'}


def cloud(app, session, body):
    config = app.config()
    if not account_ready(app, config):
        raise ValueError('请先完成影院账号设置。')
    mount = config.get('cloud_mount', '/aliyun')
    token = body.get('refresh_token', '')
    if not isinstance(token, str) or len(token) > 4096 or any(c.isspace() or not c.isprintable() for c in token):
        raise ValueError('请填写有效的阿里云盘 Refresh Token。')
    values = {'mount_path': mount, 'expected_mount': mount, 'refresh_token': token}
    # On a retry, recheck an already-created mount without overwriting its rotating token.
    ol, _ = app.openlist(session)
    existing = app.mount_inventory(ol).get(mount.casefold())
    attempt = app.state / 'onboarding-cloud-attempt.json'
    if not existing and token:
        private_write(attempt, json.dumps({'path': mount, 'hashes': [hashlib.sha256(token.encode()).hexdigest()]}))
    if existing and existing['eligible'] and existing['path'] == mount:
        if token and attempt.exists():
            # OpenList can persist a failed creation. Only renew an unmodified credential that this
            # wizard submitted into a previously empty slot; never replace a native or healthy grant.
            prior = json.loads(attempt.read_text())
            storage = next((s for s in app.mount_pages(ol) if s.get('mount_path') == mount), None)
            if (prior.get('path') == mount and storage and storage.get('driver') == 'AliyundriveOpen'
                    and storage.get('status') and storage['status'].casefold() != 'work'):
                full = app.ol(ol, 'GET', '/api/admin/storage/get?id=' + str(int(storage['id'])))
                addition = json.loads(full['addition'])
                previous = addition.get('refresh_token', '')
                if (full.get('mount_path') == mount and full.get('driver') == 'AliyundriveOpen'
                        and not full.get('disabled') and full.get('status', '').casefold() != 'work'
                        and previous and previous != token
                        and hashlib.sha256(previous.encode()).hexdigest() in prior.get('hashes', [])):
                    addition['refresh_token'] = token
                    # The driver may save a new invalid value even when its HTTP reply is an error.
                    private_write(attempt, json.dumps({'path': mount, 'hashes': [
                        hashlib.sha256(v.encode()).hexdigest() for v in (previous, token)]}))
                    app.ol(ol, 'POST', '/api/admin/storage/update', {**full, 'addition': json.dumps(addition)})
        values['refresh_token'] = ''
    app.cloud_mount(session, values)
    attempt.unlink(missing_ok=True)
    app.configure(session, {'expected_mount': mount})
    return {'complete': True, 'message': '阿里云盘已验证，下载、追剧和归档服务已接线。'}


def indexers(app):
    checks = app.status()['checks']
    if not checks['indexers']['complete']:
        return {'complete': False, 'message': checks['indexers']['message']}
    if not checks['television']['complete']:
        c = app.client('prowlarr')
        active = c.json('GET', '/api/v1/command')
        job = next((j for j in active if (j.get('name') or '').lower() == 'applicationindexersync'
                    and j.get('status') in ('queued', 'started')), None)
        if not job:
            job = c.json('POST', '/api/v1/command', {'name': 'ApplicationIndexerSync'})
        for _ in range(12):
            result = c.json('GET', '/api/v1/command/' + str(int(job['id'])))
            if result['status'] == 'completed':
                break
            if result['status'] in ('failed', 'aborted', 'cancelled'):
                raise ValueError('Prowlarr 同步失败，请检查索引站并重试。')
            time.sleep(0.5)
        checks = app.status()['checks']
    complete = checks['indexers']['complete'] and checks['television']['complete']
    return {'complete': complete, 'message': '索引站已启用，追剧同步验证通过。' if complete else checks['television']['message']}

