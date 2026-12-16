"""Claim a fresh single-host installation locally before publishing the gateway."""
import json
import sys

from configure import deployment_role, domain, private_write
from portal import onboarding
from scripts import bootstrap_owner as bootstrap


def quick_install(root):
    marker = root / '.cinema-quick-install'
    if (not bootstrap.local_marker(marker) or (root / '.cinema-owner-pending').exists()
            or deployment_role(root) != 'all'):
        return False
    names = [line.removeprefix('MOVIE_DOMAIN=') for line in (root / '.env').read_text().splitlines()
             if line.startswith('MOVIE_DOMAIN=')]
    return len(names) == 1 and marker.read_text().strip() == domain(names[0])


def ensure_owner(username, password, *, verify_only=False):
    name, password = onboarding.account_values(username, password)
    root = bootstrap.ROOT
    if not quick_install(root):
        raise ValueError('当前目录不属于本次单机快速安装。')
    app = bootstrap.App(root / 'state/uploader', root / 'state', bootstrap.LOCAL)
    record = onboarding.owner_record(app)
    if not verify_only:
        if record.get('user_id'):
            # On a retry after a cold restart, bootstrap skips service readiness.
            bootstrap.wait_ready(root, app)
        if not record or record.get('phase'):
            bootstrap.main()
            record = onboarding.owner_record(app)
            # initialize_emby already verified the library preset. Avoid a second
            # full refresh at the first portal login.
            private_write(app.state / 'emby-defaults.applied', '1\n')
            onboarding.claim_owner(app, {'username': name, 'password': password, 'token': record['token']})
            record = onboarding.owner_record(app)
    if set(record) != {'user_id'} or not record.get('user_id'):
        raise ValueError('尚未完成管理员绑定。')
    # Replays must only authenticate the bound owner, never change credentials.
    with onboarding.emby_admin(app, name, password) as (_, user):
        if user['Id'] != record['user_id'] or user.get('Policy', {}).get('IsDisabled'):
            raise ValueError('当前账号与此影院的管理员不匹配。')


def main():
    if sys.argv[1:] not in ([], ['--verify']):
        raise SystemExit('用法：python3 -m scripts.quick_owner [--verify]，从标准输入读取管理员资料。')
    try:
        fields = json.loads(sys.stdin.readline())
        if not isinstance(fields, dict) or set(fields) != {'username', 'password'}:
            raise ValueError
        name, password = onboarding.account_values(fields['username'], fields['password'])
    except (ValueError, TypeError):
        raise SystemExit('请输入有效的管理员用户名和 4–256 个可打印字符的密码。') from None
    try:
        ensure_owner(name, password, verify_only='--verify' in sys.argv)
    except Exception as exc:
        # Do not emit upstream response bodies, setup tokens or credentials.
        raise SystemExit(f'管理员初始化或登录验证失败（{type(exc).__name__}）。请核对安装目录与服务状态，'
                         '使用首次输入的账号密码重试。') from None
    print('影院管理员登录和身份验证通过。')


if __name__ == '__main__':
    main()
