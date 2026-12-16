"""Administrator-only cinema UI; service credentials never leave the server."""
import collections
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import ipaddress
import math
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from urllib.parse import urlencode, urlsplit, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from configure import UPLOADER_CONNECTIONS, emby_address, private_write, verified_mounts, write_relay_token
from integration import APIError, Client, connect_services, read_api_key, emby_defaults, activate_cloud_library
from portal.metadata import metadata, resource_id
from portal.playback import playback_records
from portal import onboarding, task_views
from portal.versions import NOT_GROUPS, details, rule, matches, validate_profile, release_series_title, provider_id, matching_series
from archive import SUBTITLES, archived_counts, archived_keys, watch_lock, read_requests, save_requests, apply_scope, space_required, create_actions, task_actions, delete_target, torrent_instance, video, TaskScopeChanged, episodes_with_monitoring, cloud_mount, finish_kept_delete

BASE = {"emby": "http://emby:8096", "openlist": "http://openlist:5244/openlist",
        "qb": "http://qbittorrent:8080", "sonarr": "http://sonarr:8989/sonarr",
        "prowlarr": "http://prowlarr:9696/search"}
STATIC = Path(__file__).parent
USER_ERROR_PREFIXES = (
    "请", "已", "搜索", "结果", "下载器", "云盘", "VPS", "/aliyun", "Sonarr", "Emby",
    "OpenList", "qB", "QBittorrent", "Prowlarr", "prowlarr", "sonarr", "登录", "会话", "追更",
    "季数", "所选集数", "播放记录", "影院", "同名", "重复的", "当前应用", "应用设置",
    "当前影院实例与设置链接不匹配。", "此剧已从追剧列表移除",
    "本地应用", "需要", "无法", "请求", "所选挂载", "目标目录", "Cinema ", "API 响应",
)


def session_cookie(header):
    """Extract the portal session cookie without letting malformed sibling cookies break parsing."""
    value = ""
    for part in (header or "").split(";"):
        name, sep, raw = part.strip().partition("=")
        if sep and name.strip() == "cinema":
            value = raw.strip()
    return value


def trim_mapping(mapping, limit=500):
    while len(mapping) > limit:
        mapping.pop(next(iter(mapping)))


class SessionCheckUnavailable(Exception):
    pass


class CurrentMountChanged(ValueError):
    pass


def archive_error(code):
    messages = {
        'network_or_protocol': '传输连接中断，等待重试；不代表云盘授权失效。',
        'upload_timeout': '上传请求超时，等待重试。',
        'service_timeout': '服务响应超时，稍后自动重试。',
        'native_upload_failed': 'OpenList 后台上传任务失败，请在云盘管理的任务页面检查并重试。',
        'native_upload_retrying': 'OpenList 后台上传任务正在自动重试。',
        'upload_cache_space_low': 'VPS 暂存空间不足，保留源文件并等待释放空间。',
        'destination_conflict': '云端目标已存在，已停止发布以避免覆盖。',
        'remote_hash_mismatch': '云端 SHA1 校验不一致，已停止发布。',
        'remote_size_mismatch': '云端大小校验未通过，暂不发布。',
        'source_changed': '本地源文件发生变化，已停止发布。',
        'move_pending': '正在等待云端移动任务确认，不会重复上传。',
        'missing_upload_task': '上传任务编号未确认，请检查 OpenList 任务。',
        'openlist_code_404': '云盘上传任务或路径未找到，请检查 OpenList 任务。',
        'openlist_code_401': '云盘管理授权已失效，请重新连接。',
        'openlist_code_403': '云盘拒绝访问，请检查权限。',
        'upload_unconfirmed': '旧上传任务状态尚未确认，保留源文件和暂存文件，等待核对。',
        'upload_cancelled': '上传已取消；可以手动重新上传。',
        'upload_retry_exhausted': '多次重传仍失败，请检查云盘后重新上传。',
        'native_upload_stopping': '云盘任务正在结束，等待确认后再处理。',
        'subtitle_pending': '等待同名外挂字幕发布。',
        'remote_hash_unavailable': '云盘尚未提供完整校验证据，保留源文件并等待确认。',
        'move_retry_ready': '云端移动已结束，等待重新发布。',
        'archive_job_invalid': '归档资料未通过核对，请检查剧集编号及上传任务。',
        'invalid_episode_mapping': '剧集编号无效，等待 Sonarr 提供可确认的集数。',
        'destination_reserved': '已有归档任务占用此云端路径，请核对旧任务和保留的版本。',
    }
    return messages.get(code, '归档暂未完成，请查看云盘任务。') if code else ''


def text(value, maximum=200):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError("请输入有效内容。")
    return value.strip()


def integer(value, low=1, high=2147483647):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"请输入 {low}–{high} 之间的整数。")
    return value


def tvdb_id(value):
    # Choice values from the browser are strings, Sonarr IDs are integers.
    return integer(int(value) if isinstance(value, str) and re.fullmatch('[0-9]{1,10}', value) else value)


def selected_season(series, body):
    if body.get('mode') == 'season':
        number = integer(body.get('season'))
        if number not in [s['seasonNumber'] for s in series.get('seasons', [])]:
            raise ValueError('季数无效。')
        return number
    return None


def managed_download_client(clients, name, category, category_field='category'):
    named = [client for client in clients if client['name'] == name]
    if len(named) != 1:
        return None
    client = named[0]
    fields = {field['name']: field.get('value') for field in client.get('fields', [])}
    if (client.get('enable') and client.get('implementation') == 'QBittorrent' and not client.get('categories')
            and fields.get(category_field) == category and fields.get('host') == 'qbittorrent' and fields.get('port') == 8080
            and not fields.get('useSsl') and not (fields.get('urlBase') or '').strip('/')):
        return client
    return None


def same_resource_action(action, group, resource):
    payload = action['payload']
    return ((payload['group'] == group or action['action'] == 'delete') and
            any(torrent_instance(t) == torrent_instance(resource) for t in payload['torrents']))


def unfinished_cloud_removal(action):
    # A replacement request must not discard the only record of a remote deletion.
    if not action or action['state'] not in {'pending','blocked'} or action['action'] != 'delete':
        return False
    payload = action['payload']
    return bool(payload.get('delete_all') and
                (payload.get('cloud_removed') or payload.get('cloud_inflight') or
                 payload.get('delete_plan') and 'cloud_removed' not in payload))


def tags(title):
    resolution = next((label for pattern, label in [(r"(?<!\d)(2160p|4k)(?!\w)", "4K"),
                       (r"(?<!\d)1080[pi](?!\w)", "1080p"), (r"(?<!\d)720p(?!\w)", "720p")]
                       if re.search(pattern, title, re.I)), "未知")
    codec = "H.265" if re.search(r"\b(hevc|[xh][ ._-]?265)\b", title, re.I) else (
        "H.264" if re.search(r"\b(avc|[xh][ ._-]?264)\b", title, re.I) else "未知")
    return resolution, codec


class Metrics:
    def __init__(self):
        self.previous = None
        self.lock = threading.Lock()

    def read(self, proc=Path("/proc"), media=Path("/media")):
        disk = shutil.disk_usage(media)
        result = {"disk": {"total": disk.total, "used": disk.used, "free": disk.free}}
        try:
            mem = {line.split(":")[0]: int(line.split()[1]) * 1024
                   for line in (proc / "meminfo").read_text(encoding="utf-8").splitlines() if len(line.split()) >= 2}
            result["memory"] = {"total": mem["MemTotal"], "used": mem["MemTotal"] - mem["MemAvailable"]}
            values = list(map(int, (proc / "stat").read_text(encoding="utf-8").splitlines()[0].split()[1:]))
            # guest/guest_nice are already included in user/nice.
            current = (sum(values[:8]), values[3] + values[4])
            with self.lock:
                old, self.previous = self.previous, current
            result["cpu"] = None if old is None or current[0] <= old[0] else round(
                max(0, min(100, 100 * (1 - (current[1] - old[1]) / (current[0] - old[0])))), 1)
        except (OSError, ValueError, KeyError, IndexError):
            result.update(memory=None, cpu=None)
        return result


class App:
    def __init__(self, state=Path("/state"), services=Path("/services"), origins=None):
        self.state, self.services = Path(state), Path(services)
        self.origins = origins or BASE
        self.worker = os.environ.get("CINEMA_ROLE") == "worker"
        if self.worker:
            self.origins = {**self.origins, "emby": emby_address(os.environ.get("CINEMA_EMBY_URL", ""))}
        self.sessions, self.attempts = {}, {}
        self.login_total = collections.deque()
        self.pending_logins = 0
        self.data = self.state / 'data'
        # shortcut: serialize admin writes; use per-series locks if concurrent administrators need independent downloads.
        self.lock, self.mutation = threading.Lock(), threading.Lock()
        self.metrics = Metrics()
        self.task_alerts = None
        self.localized = {}
        self.title_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='cinema-title')
        self.title_jobs = set()
        self.title_generation = 0
        self.recommendations_lock, self.recommendations_cache = threading.Lock(), None

    def client(self, service):
        key = read_api_key(self.services / service / "config.xml") if service in {"sonarr", "prowlarr"} else None
        return Client(self.origins[service], key)

    def config(self):
        path = self.state / "config.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def settings(self):
        path = self.state / "settings.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"retention_days": 7}

    def login(self, body, peer="local"):
        username = text(body.get("username"))
        text(body.get("password"), 1024)
        password = body["password"]
        sid = secrets.token_urlsafe(32)
        with self.login_slot(username, peer) as now:
            session = self.emby_session(username, password, now)
            with self.lock:
                self.sessions[sid] = session
        self.initialize_library(session)
        return sid, session

    @contextmanager
    def login_slot(self, username, peer, require_portal=True):
        with self.lock:
            now = time.time()
            for key in list(self.attempts):
                while self.attempts[key] and self.attempts[key][0] < now-60:
                    self.attempts[key].popleft()
                if not self.attempts[key]:
                    self.attempts.pop(key)
            while self.login_total and self.login_total[0] < now-60:
                self.login_total.popleft()
            key=(peer,username.casefold())
            attempts=self.attempts.setdefault(key,collections.deque())
            if len(attempts)>=8 or sum(len(v) for k,v in self.attempts.items() if k[0]==peer)>=16 or len(self.login_total)>=120:
                raise ValueError('登录尝试过多，请一分钟后重试。')
            if len(self.attempts)>1024:
                self.attempts.pop(next(iter(self.attempts)))
            attempts.append(now);self.login_total.append(now)
            self.sessions = {k: v for k, v in self.sessions.items() if v["expires"] > now}
            if require_portal and len(self.sessions) + self.pending_logins >= 32:
                raise ValueError("会话数量已满，请注销其他会话。")
            self.pending_logins += 1
        try:
            yield now
        finally:
            with self.lock:
                self.pending_logins -= 1

    def initialize_library(self, session):
        if not self.worker:
            try:
                self.metadata_defaults(session, only_once=True)
            except (ValueError, OSError):
                pass  # The settings check exposes incomplete initialization without blocking login.

    def web_login(self, body, headers, query, peer, previous_sid):
        """Let Emby authenticate its own browser. Grant a portal cookie only from its reply."""
        username = text(body.get("Username") or body.get("username"))
        client = self.client("emby")
        client.timeout = 15
        client_headers = []
        metadata = {}
        for name in ("X-Emby-Authorization", "X-Emby-Client", "X-Emby-Device-Name",
                     "X-Emby-Device-Id", "X-Emby-Device", "X-Emby-Client-Version", "X-Emby-Language"):
            value = headers.get(name)
            if value:
                if len(value) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in value):
                    raise ValueError("请求中的客户端信息无效。")
                client_headers.append((name, value))
            if name.lower() in query:
                metadata[name] = query[name.lower()][0]
        client.opener.addheaders = client_headers
        with self.login_slot(username, peer, require_portal=False) as now:
            path = "/Users/AuthenticateByName"
            result = client.json("POST", path + ("?" + urlencode(metadata) if metadata else ""), body)
            user = result.get("User") or {}
            if not result.get("AccessToken") or not user.get("Id"):
                raise ValueError("Emby 未返回有效的用户会话。")
            session = None
            sid = None
            policy = user.get("Policy") or {}
            if policy.get("IsAdministrator") is True and not policy.get("IsDisabled"):
                session = self.portal_session(result, user.get("Name") or username, now)
                sid = secrets.token_urlsafe(32)
            with self.lock:
                self.sessions.pop(previous_sid, None)
                if session is not None and len(self.sessions) < 32:
                    self.sessions[sid] = session
                else:
                    session = sid = None
        if session is not None:
            self.initialize_library(session)
        return result, sid

    def emby_session(self, username, password, now):
        client = self.client("emby")
        client.timeout = 15
        device = secrets.token_hex(16)
        client.opener.addheaders = [("X-Emby-Authorization", f'Emby Client="Cinema", Device="Web", DeviceId="{device}", Version="1"')]
        try:
            result = client.json("POST", "/Users/AuthenticateByName", {"Username": username, "Pw": password})
        except APIError as error:
            if error.status == 401:
                raise ValueError("登录失败：Emby 用户名或密码不正确。") from None
            raise ValueError(f"登录失败：Emby 暂时没有正常响应（HTTP {error.status}），请确认 Emby 正在运行后重试。") from None
        except ValueError:
            # Unreachable, timed out or non-JSON: an outage, not a credential problem.
            raise ValueError("登录失败：暂时无法连接 Emby，请确认 Emby 正在运行后重试。") from None
        if not isinstance(result, dict):
            raise ValueError("登录失败：Emby 未返回有效会话，请稍后重试。")
        user = result.get("User") if isinstance(result.get("User"), dict) else {}
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        if not result.get("AccessToken") or not user.get("Id") or policy.get("IsAdministrator") is not True:
            if result.get("AccessToken"):
                client.opener.addheaders.append(("X-Emby-Token", result["AccessToken"]))
                try:
                    client.request("POST", "/Sessions/Logout")
                except (ValueError, OSError):
                    pass
            raise ValueError("请使用 Emby 管理员账号登录。")
        return self.portal_session(result, username, now)

    @staticmethod
    def portal_session(result, username, now):
        return {"token": result["AccessToken"], "user": result["User"]["Id"], "expires": now + 8 * 3600,
                "username": username, "csrf": secrets.token_urlsafe(24), "results": {}}

    def authenticate(self, sid):
        with self.lock:
            session = self.sessions.get(sid)
            if not session or session["expires"] <= time.time():
                self.sessions.pop(sid, None)
                raise PermissionError("请重新登录。")
        client = self.client("emby")
        client.timeout = 10
        client.opener.addheaders = [("X-Emby-Token", session["token"])]
        try:
            user = client.json("GET", "/Users/" + session["user"])
            policy = user.get('Policy') if isinstance(user, dict) else None
            if not isinstance(policy, dict) or type(policy.get('IsAdministrator')) is not bool:
                raise SessionCheckUnavailable()
        except APIError as error:
            if error.status not in {401, 403, 404}:
                raise SessionCheckUnavailable() from None
            policy = {}
        except (ValueError, OSError):
            raise SessionCheckUnavailable() from None
        with self.lock:
            if policy.get('IsAdministrator') is not True or policy.get('IsDisabled'):
                self.sessions.pop(sid, None)
                raise PermissionError("管理员权限已失效。")
            if self.sessions.get(sid) is not session or session['expires'] <= time.time():
                raise PermissionError("请重新登录。")
            return session

    def logout(self, sid, csrf):
        """Revoke the local session first; Emby may be unreachable and must not keep it alive."""
        with self.lock:
            session = self.sessions.get(sid)
            if not session:
                return True  # Already signed out; clearing the cookie is idempotent.
            if not secrets.compare_digest(csrf, session["csrf"]):
                return False
            self.sessions.pop(sid, None)
        client = self.client("emby")
        client.timeout = 10
        client.opener.addheaders = [("X-Emby-Token", session["token"])]
        try:
            client.request("POST", "/Sessions/Logout")
        except (ValueError, OSError):
            pass  # The portal session is already gone; Emby expires its own token later.
        return True

    def watch_session(self, session):
        if self.worker:
            raise ValueError("请直接登录服务器 A 的 Emby 观看。")
        info=self.client('emby').json('GET','/System/Info/Public')
        return {'server_id':info['Id'],'name':info.get('ServerName','私人影院'),
                'user_id':session['user'],'token':session['token']}

    def qb(self, timeout=None):
        config = self.config()
        if not config.get("qb_password"):
            raise ValueError("请先在设置中自动配置下载器。")
        qb = self.client("qb")
        if timeout is not None:
            qb.timeout = timeout
        raw = qb.request("POST", "/api/v2/auth/login", form={"username": config["qb_username"], "password": config["qb_password"]})
        if raw.strip() not in (b"", b"Ok.") or not any(re.fullmatch(r"SID|QBT_SID_[0-9]+", c.name) and c.value for c in qb.cookies):
            raise ValueError("下载器登录失败，请更新下载器账号。")
        return qb

    @staticmethod
    def ol(client, method, path, value=None):
        response = client.json(method, path, value)
        if not isinstance(response, dict) or response.get("code") != 200:
            raise ValueError("云盘操作失败，请检查授权或打开 OpenList 查看挂载状态。")
        return response.get("data")

    def openlist(self, session, body=None):
        client = self.client("openlist")
        token = self.config().get("openlist_token")
        body = body or {}
        if not token or body.get('openlist_password'):
            username=text(body.get('openlist_username') or session['username'])
            password=body.get('openlist_password')
            if not password:
                raise ValueError('请填写 OpenList 管理员账号和密码，仅用于本次连接。')
            text(password,1024)
            try:
                response = client.json('POST', '/api/auth/login', {'username':username,'password':password})
            except APIError as error:
                if error.status in {400, 401, 403}:
                    raise ValueError('OpenList 管理员登录失败，请检查 OpenList 用户名和密码。') from None
                raise
            if not isinstance(response, dict) or response.get('code') != 200 or not (response.get('data') or {}).get('token'):
                raise ValueError('OpenList 管理员登录失败，请检查 OpenList 用户名和密码。')
            client.opener.addheaders = [("Authorization", response["data"]["token"])]
            setting = self.ol(client, "GET", "/api/admin/setting/get?key=token")
            token = setting.get("value") if isinstance(setting, dict) else ""
            if not isinstance(token, str) or not token:
                raise ValueError("云盘操作失败，未能读取 OpenList 服务令牌。")
        client.opener.addheaders = [("Authorization", token)]
        return client, token

    def mount_pages(self, ol, directory=None):
        """Read the entire inventory before treating a mount path as available."""
        page, seen, total = 1, 0, None
        previous = set()
        while True:
            if directory is not None:
                data = self.ol(ol, "POST", "/api/fs/list", {"path": directory, "password": "", "page": page, "per_page": 100, "refresh": page == 1})
            else:
                data = self.ol(ol, "GET", f"/api/admin/storage/list?page={page}&per_page=100")
            if not isinstance(data, dict) or "content" not in data:
                raise ValueError("OpenList 目录列表不完整，请刷新后重试。")
            items = [] if data["content"] is None else data["content"]
            count = data.get("total", 0 if items == [] and page == 1 else None)
            if (not isinstance(items, list) or any(not isinstance(item, dict) for item in items)
                    or type(count) is not int or (total is not None and count != total)
                    or seen + len(items) > count or (not items and seen < count)):
                raise ValueError("OpenList 目录列表不完整，请刷新后重试。")
            key = "mount_path" if directory is None else "name"
            for item in items:
                name = item.get(key)
                if not isinstance(name, str) or name in previous:
                    raise ValueError("OpenList 目录列表已更改，请刷新后重试。")
                previous.add(name)
            yield from items
            total, seen = count, seen + len(items)
            if seen == total:
                return
            page += 1

    def mount_inventory(self, ol):
        roots = {}
        for item in self.mount_pages(ol):
            path, driver = item.get("mount_path"), item.get("driver")
            if not isinstance(path, str) or not path.startswith("/") or not isinstance(driver, str) or not driver:
                raise ValueError("OpenList 挂载列表不完整，请在原生管理中检查。")
            # OpenList resolves ".balance..." suffixes and exposes intermediate directories of nested mounts.
            actual = path.rsplit(".balance", 1)[0].rstrip("/")
            top = "/" + actual.lstrip("/").split("/", 1)[0]
            key = top.casefold()
            if key in roots:
                roots[key].update(provider="", eligible=False)
            else:
                provider = driver if path.rstrip("/") == top else ""
                roots[key] = {"path": top, "provider": provider, "eligible": provider == "AliyundriveOpen" and not item.get("disabled")}
        return roots

    @staticmethod
    def create_cloud_storage(ol, path, refresh):
        addition = {
            "root_folder_id": "root", "drive_type": "resource", "use_online_api": True,
            "alipan_type": "default", "api_url_address": "https://api.oplist.org/alicloud/renewapi",
            "client_id": "", "client_secret": "", "remove_way": "trash", "internal_upload": False,
            "rapid_upload": True, "livp_download_format": "jpeg", "refresh_token": refresh}
        App.ol(ol, "POST", "/api/admin/storage/create",
               {"mount_path": path, "driver": "AliyundriveOpen", "cache_expiration": 30, "order": 0,
                "addition": json.dumps(addition), "web_proxy": False, "webdav_policy": "302_redirect", "disabled": False})

    def cloud_mounts(self, session, body):
        ol, _ = self.openlist(session, body)
        mounts = []
        for mount in self.mount_inventory(ol).values():
            try:
                cloud_mount(mount["path"])
            except ValueError:
                continue
            mounts.append(mount)
        return {"mounts": sorted(mounts, key=lambda item: item["path"].casefold())}

    def prepare_cloud_mount(self, ol, path, refresh):
        if refresh != "":
            refresh = text(refresh, 4096)
        roots = self.mount_inventory(ol)
        found = roots.get(path.casefold())
        if found:
            if not found["eligible"] or found["path"] != path:
                raise ValueError("所选挂载路径已被占用或停用，请在 OpenList 检查，或选择其他顶级路径。")
            if refresh:
                raise ValueError("已有挂载的授权只能在 OpenList 原生管理中更新。请清空 Refresh Token 核验原挂载。")
        else:
            if not refresh:
                raise ValueError("请填写 Refresh Token 创建新挂载，或选择已有的阿里云盘 Open 挂载。")
            if "/" in roots:
                for item in self.mount_pages(ol, "/"):
                    if not isinstance(item.get("name"), str) or item["name"].casefold() == path[1:].casefold():
                        raise ValueError("OpenList 根目录存在同名文件、目录或无法核对的条目，请选择其他路径。")
            try:
                self.create_cloud_storage(ol, path, refresh)
            except (ValueError, OSError):
                raise ValueError("OpenList 未确认挂载创建成功。请先刷新挂载列表，在原生管理中检查授权与存储状态。") from None
        try:
            props = self.ol(ol, "POST", "/api/fs/get", {"path": path, "password": ""})
            if not isinstance(props, dict) or not props.get("is_dir") or props.get("provider") != "AliyundriveOpen":
                raise ValueError
        except (ValueError, OSError):
            raise ValueError("OpenList 挂载已存在，但尚未验证可读。请在原生管理中检查授权后，清空 Refresh Token 再次核验。") from None
        folders = ("Movies", "TV", ".cinema-upload")
        present = set()
        for item in self.mount_pages(ol, path):
            name = item.get("name")
            if not isinstance(name, str):
                raise ValueError("OpenList 返回了无法核对的目录信息。")
            if name.casefold() in {"movies", "tv", ".cinema-upload"}:
                if name not in folders or not item.get("is_dir") or name in present:
                    raise ValueError("云盘所需目录与现有文件或目录名称冲突，请在 OpenList 检查。")
                present.add(name)
        for folder in folders:
            if folder not in present:
                self.ol(ol, "POST", "/api/fs/mkdir", {"path": path + "/" + folder})
                info = self.ol(ol, "POST", "/api/fs/get", {"path": path + "/" + folder, "password": ""})
                if not isinstance(info, dict) or not info.get("is_dir") or info.get("provider") != "AliyundriveOpen":
                    raise ValueError("云盘尚未确认创建影院目录，请在 OpenList 检查后重试。")

    def cloud_mount(self, session, body):
        path = cloud_mount(body.get("mount_path"))
        config = self.config()
        current = cloud_mount(config.get("cloud_mount", "/aliyun"))
        if "expected_mount" in body and body["expected_mount"] != current:
            raise CurrentMountChanged("影院当前挂载已更改，请刷新设置后重试。")
        mounts = verified_mounts(config, path)
        ol, token = self.openlist(session, body)
        self.prepare_cloud_mount(ol, path, body.get("refresh_token", ""))
        with watch_lock(self.data / 'emby-defaults'):
            if not self.worker:
                emby = self.client("emby")
                emby.opener.addheaders = [("X-Emby-Token", session["token"])]
                activate_cloud_library(emby, path)
                write_relay_token(self.state / "relay-token", token, mounts)
            config.update(cloud_mount=path, cloud_mounts=mounts, openlist_url=self.origins["openlist"], openlist_token=token)
            private_write(self.state / "config.json", json.dumps(config))
        message = (f"已启用归档挂载 {path}。请确认服务器 A 的片库也索引同一云盘目录。" if self.worker
                   else f"已启用 {path}，新归档和播放使用此挂载。")
        return {"path": path, "provider": "AliyundriveOpen", "message": message}

    def configure(self, session, body):
        config = self.config()
        path = cloud_mount(config.get("cloud_mount", "/aliyun"))
        if body.get("expected_mount", "/aliyun") != path:
            raise CurrentMountChanged("影院当前挂载已更改，请刷新设置后重试。")
        mounts = verified_mounts(config, path)
        ol, token = self.openlist(session, body)
        raw_user = body.get("qb_username")
        username = text(raw_user) if raw_user else (config.get("qb_username") or session["username"])
        password = body.get('qb_password') or config.get('qb_password')
        if not password:
            raise ValueError('请填写 qB 正式登录密码，后台下载服务需要保存此凭据。')
        text(password, 1024)
        self.prepare_cloud_mount(ol, path, body.get("refresh_token", ""))
        prowlarr_key = read_api_key(self.services / "prowlarr/config.xml")
        sonarr_key = read_api_key(self.services / "sonarr/config.xml")
        connect_services(token, username, password, prowlarr_key, sonarr_key, self.origins, mount_path=path)
        if not self.worker:
            write_relay_token(self.state / 'relay-token', token, mounts)
        config.update(cloud_mount=path, cloud_mounts=mounts,
                      openlist_url=self.origins["openlist"], openlist_token=token, qb_url=self.origins["qb"],
                      qb_username=username, qb_password=password, sonarr_url=self.origins["sonarr"], sonarr_api_key=sonarr_key)
        private_write(self.state / "config.json", json.dumps(config))
        return {"message": "阿里云盘与下载器已连接。可在设置中查看上传服务心跳。"}

    def playbacks(self, session):
        items = playback_records(Path('/playback'))
        names = {}
        if items:
            client = self.client('emby')
            client.opener.addheaders = [('X-Emby-Token', session['token'])]
            try:
                ids = ','.join(dict.fromkeys(item['item_id'] for item in items))
                response = client.json('GET', '/Items?' + urlencode({'Ids':ids,'Fields':'SeriesName','Recursive':'true'}))
                found = response.get('Items') if isinstance(response, dict) else None
                for value in found if isinstance(found, list) else ():
                    if not isinstance(value, dict) or 'Id' not in value:
                        continue
                    name = value.get('Name') or '未命名影片'
                    if value.get('Type') == 'Episode':
                        name = f"{value.get('SeriesName') or '剧集'} · S{value.get('ParentIndexNumber') or 0:02}E{value.get('IndexNumber') or 0:02} · {name}"
                    names[str(value['Id'])] = name
            except (ValueError, OSError, TypeError, KeyError):
                pass
        return {'items':[{**item,'title':names.get(item['item_id'],'媒体 #'+item['item_id'])} for item in items]}

    def metadata_defaults(self, session, only_once=False):
        if self.worker:
            raise ValueError("请在服务器 A 的 Emby 管理媒体库和刮削设置。")
        with watch_lock(self.data / 'emby-defaults'):
            marker = self.state / 'emby-defaults.applied'
            if only_once and marker.is_file():
                return
            client = self.client('emby')
            client.timeout = 15
            client.opener.addheaders = [('X-Emby-Token', session['token'])]
            mounts = self.config().get('cloud_mounts', [])
            if any(m != '/aliyun' for m in mounts):
                emby_defaults(client, mounts)
            else:
                emby_defaults(client)
            private_write(marker, '1\n')
        with self.lock:
            self.localized.clear()
            self.title_generation += 1
        return {'message': '已应用中文刮削推荐设置，并提交补充缺失资料和图片；已有手工修改及海报保留。'}

    def session_active(self, session):
        # Called under self.lock. A revoked session must not populate a cache later.
        return session['expires'] > time.time() and any(v is session for v in self.sessions.values())

    def list_titles(self, session, values):
        """Lists can render aliases immediately. Only interactive matching waits for Emby."""
        now = time.time()
        with self.lock:
            snapshot = dict(self.localized)
            if session.get('token'):
                for v in values:
                    if len(self.title_jobs) >= 128:
                        break
                    key = v['tvdbId']
                    if key in self.title_jobs or snapshot.get(key, {}).get('expires', 0) > now:
                        continue
                    self.title_jobs.add(key)
                    self.title_pool.submit(self._refresh_title, session, v, self.title_generation)
        return self._title_rows(values, snapshot)

    def _refresh_title(self, session, value, generation):
        try:
            with self.lock:
                if generation != self.title_generation or ('expires' in session and not self.session_active(session)):
                    return
            self.localize(session, [value], generation=generation)
        finally:
            with self.lock:
                self.title_jobs.discard(value['tvdbId'])

    def localize(self, session, values, query=None, *, generation=None):
        def chinese(value):
            return isinstance(value, str) and bool(re.search(r'[\u3400-\u9fff]', value))
        def fetch(name, item=None):
            if not session.get('token'):
                return []
            client = self.client('emby')
            client.timeout = 12
            client.opener.addheaders = [('X-Emby-Token', session['token'])]
            info = {'Name': name, 'MetadataLanguage': 'zh-CN', 'MetadataCountryCode': 'CN'}
            if item:
                info['ProviderIds'] = {'Tvdb': str(item['tvdbId'])}
            try:
                result = client.json('POST', '/Items/RemoteSearch/Series', {'SearchInfo': info, 'IncludeDisabledProviders': False})
                return result if isinstance(result, list) and all(isinstance(v, dict) for v in result) else []
            except (ValueError, OSError):
                return None
        # Reuse Emby's installed providers; IDs, not translated titles, determine the series match.
        now = time.time()
        with self.lock:
            snapshot = dict(self.localized)
            if generation is None:
                generation = self.title_generation
        missing = [v for v in values if snapshot.get(v['tvdbId'], {}).get('expires', 0) < now]
        matches, failed = [], set()
        if query and missing:
            found = fetch(query)
            matches.extend(found or [])
        if not query:
            for value in missing:
                fetched = fetch(value['title'], value)
                if fetched is None:
                    failed.add(value['tvdbId'])
                else:
                    matches.extend(fetched)
        updates = {}
        for value in missing:
            for match in matches:
                ids = match.get('ProviderIds') or {}
                comparisons = [str(ids[remote]) == str(value[native]) for remote, native in
                               (('Tvdb', 'tvdbId'), ('Tmdb', 'tmdbId')) if ids.get(remote) and value.get(native)]
                if comparisons and all(comparisons) and chinese(match.get('Name')):
                    updates[value['tvdbId']] = {'title': match['Name'], 'overview': match.get('Overview'), 'expires': now + 86400}
                    break
        if updates or not query and missing:
            with self.lock:
                if generation != self.title_generation or ('expires' in session and not self.session_active(session)):
                    return self._title_rows(values, {})
                if len(self.localized) > 1024:
                    self.localized = {k: v for k, v in self.localized.items() if v.get('expires', 0) > now}
                    while len(self.localized) > 1024:
                        self.localized.pop(next(iter(self.localized)))
                self.localized.update(updates)
                if not query:
                    for value in missing:
                        key = value['tvdbId']
                        if key not in updates and self.localized.get(key, {}).get('expires', 0) < now:
                            # Confirmed lack of Chinese metadata is cached 24h; transient Emby failures retry in 5m.
                            self.localized[key] = {'expires': now + (300 if key in failed else 86400)}
                snapshot = dict(self.localized)
        return self._title_rows(values, snapshot)

    @staticmethod
    def _title_rows(values, snapshot):
        result = {}
        for value in values:
            cached = snapshot.get(value['tvdbId'], {})
            aliases = value.get('alternateTitles') or []
            title = cached.get('title') or next((a['title'] for a in aliases if isinstance(a.get('title'), str)
                                                  and re.search(r'[\u3400-\u9fff]', a['title'])), value['title'])
            result[value['tvdbId']] = {'title': title, 'original_title': value['title'] if title != value['title'] else '',
                                      'overview': cached.get('overview') or value.get('overview', '')}
        return result

    def recommendations(self):
        with self.recommendations_lock:
            client = self.client('prowlarr')
            client.timeout = 30
            indexers = [i for i in client.json('GET', '/api/v1/indexer') if i.get('enable') and i.get('supportsRss')]
            sites = {i['id']: i['name'] for i in indexers}
            cached = self.recommendations_cache
            if cached and cached['sites'] == sites and cached['expires'] > time.time():
                return cached['result']
            result = {'items': [], 'message': ''}
            if not sites:
                result['message'] = '先在设置中启用支持近期列表的 PT 站点。'
                return result
            try:
                values = client.json('GET', '/api/v1/search?' + urlencode(
                    {'query': '', 'type': 'search', 'categories': [2000, 5000],
                     'indexerIds': list(sites), 'limit': 100}, doseq=True))
                seen, counts, selected = set(), collections.Counter(), []
                for value in sorted(values, key=lambda v: v.get('seeders') or 0, reverse=True):
                    if value.get('indexerId') not in sites or not value.get('seeders'):
                        continue
                    categories = [c['id'] for c in value.get('categories', [])]
                    kind = 'movie' if any(2000 <= c < 3000 for c in categories) else (
                        'tv' if any(5000 <= c < 6000 for c in categories) else None)
                    title = text(value['title'], 2000)
                    # Keep the release's search terms when displaying a site-provided Chinese name.
                    query = re.split(r'[ ._-](?:(?:19|20)\d{2}|S\d{1,2}(?:E\d+)?|\d{3,4}p|BluRay|WEB-DL)\b', title, maxsplit=1, flags=re.I)[0]
                    query = re.sub(r'[._]+', ' ', query).strip()[:200] or title[:200]
                    key = (kind, value.get('imdbId') or query.casefold())
                    if not kind or key in seen or counts[kind] >= 6:
                        continue
                    seen.add(key); counts[kind] += 1
                    selected.append(value)
                    result['items'].append({'title': query, 'query': query, 'release': title, 'kind': kind,
                                            'site': sites[value['indexerId']], 'seeders': value['seeders']})
                def load(indexer):
                    try:
                        return indexer['id'], metadata(indexer, '', 'all')
                    except (ValueError, OSError, KeyError, TypeError, LookupError):
                        return indexer['id'], {}
                with ThreadPoolExecutor(max_workers=4) as pool:
                    supplements = dict(pool.map(load, [i for i in indexers if i['id'] in {v['indexerId'] for v in selected}]))
                for item, value in zip(result['items'], selected):
                    subtitle = supplements.get(value['indexerId'], {}).get(resource_id(value), {}).get('subtitle', '')
                    # Site subtitles start with the name, followed by aliases, episode counts or release notes.
                    name = re.split(r'[/／|｜【\[]|\s+(?:全|第)\s*[\d一二三四五六七八九十百零两]+[季集部期]', subtitle, maxsplit=1)[0].strip()
                    if len(name) <= 80 and re.search(r'[\u3400-\u9fff]', name):
                        item['title'] = name
                if not result['items']:
                    result['message'] = '站点近期列表暂无电影或剧集热种；仍可直接搜索。'
                ttl = 1800
            except (ValueError, OSError):
                result['message'] = '站点近期列表暂时不可用，稍后重试；仍可直接搜索。'
                ttl = 60
            self.recommendations_cache = {'sites': sites, 'expires': time.time() + ttl, 'result': result}
            return result

    def search(self, session, query, kind):
        query = text(query)
        if kind not in {'movie', 'tv'}:
            raise ValueError('请选择电影或剧集／综艺搜索。')
        params = {'query': query, 'type': 'search'}
        if kind == 'movie': params['categories'] = '2000'
        values = self.client("prowlarr").json("GET", "/api/v1/search?" + urlencode(params))
        if not isinstance(values, list):
            raise ValueError('搜索服务返回了意外格式，请稍后重试。')
        supplements, warnings = {}, []
        try:
            indexers = [i for i in self.client("prowlarr").json("GET", "/api/v1/indexer")
                        if i.get("enable") and i['id'] in {v['indexerId'] for v in values}]
            def load(indexer):
                try:
                    return indexer['id'], metadata(indexer, query, kind)
                except (ValueError, OSError, KeyError, TypeError, LookupError):
                    return indexer['id'], None
            with ThreadPoolExecutor(max_workers=4) as pool:
                supplements = dict(pool.map(load, indexers))
            if any(value is None for value in supplements.values()):
                warnings.append('部分站点的附加资料暂时不可用。')
        except (ValueError, OSError):
            if values:
                warnings.append('站点附加资料暂时不可用。')
        now = time.time()
        new_results, items = {}, []
        for value in values:
            rid = secrets.token_urlsafe(12)
            new_results[rid] = (now + 1800, {**value, '_kind': kind, '_query': query})
            resolution, codec = tags(value["title"])
            extra = (supplements.get(value['indexerId']) or {}).get(resource_id(value), {})
            version, span = details(value['title'])
            resolution, codec = version['resolution'] or resolution, version['codec'] or codec
            items.append({"id": rid, "title": value["title"], "size": value["size"], "seeders": value.get("seeders"),
                          "site": value["indexer"], "resolution": resolution, "codec": codec,
                          'group': version['group'], 'source': version['source'], 'episodes': span if kind == 'tv' else '',
                          'subtitle': extra.get('subtitle', ''), 'labels': extra.get('labels', []),
                          'metadata_available': bool(extra),
                          'categories': ', '.join(dict.fromkeys(
                              name for c in (value.get('categories') or [])
                              if isinstance(c, dict)
                              for name in (str(c.get('name') or '').strip(),) if name
                          )),
                          "free": "freeleech" in [f.lower() for f in (value.get("indexerFlags") or [])]})
        with self.lock:
            results = {k:v for k,v in session.get('results',{}).items() if v[0] > now}
            results.update(new_results)
            trim_mapping(results, 5000)
            session['results'] = results
        for item in items:
            if re.search(r'\b(?:BDMV|BDISO|COMPLETE[. _-]BLURAY)\b', item['title'], re.I):
                item['labels'] = [*item['labels'], '原盘']
        return {"items": sorted(items, key=lambda i: i['size']), 'warnings': warnings}

    def stored_release(self, session, rid, kind=None):
        if not isinstance(rid, str) or not rid:
            raise ValueError('请选择有效的资源条目。')
        with self.lock:
            stored = session.get('results', {}).get(rid)
        if not stored or stored[0] < time.time():
            raise ValueError('结果已过期，请重新搜索。')
        if kind and stored[1].get('_kind') != kind:
            raise ValueError('请选择对应搜索入口中的资源。')
        return stored[1]

    def preview_release(self, session, body):
        rid = text(body.get('release_id'))
        release = self.stored_release(session, rid, 'tv')
        with self.lock:
            pending = session.setdefault('preview_requests', {})
            generation = pending[rid] = object()
            trim_mapping(pending)
        sonarr = self.client('sonarr')
        try:
            parsed = sonarr.json('GET', '/api/v3/parse?' + urlencode({'title': release['title']})) or {}
        except APIError as error:
            if error.status not in (400, 404, 422):
                raise
            parsed = {}
        info = parsed.get('parsedEpisodeInfo') or {}
        title = release_series_title(release['title'], info)
        tvdb = provider_id(release, 'tvdbId')
        manual = text(body['series_query']) if 'series_query' in body else ''
        if re.fullmatch('[0-9]{1,12}', manual):
            manual = 'tvdb:' + manual
        term = manual or ('tvdb:' + tvdb if tvdb else title or release['_query'])
        native = parsed.get('series') if not manual else None
        lookup_failed = False
        try:
            lookup = sonarr.json('GET', '/api/v3/series/lookup?' + urlencode({'term': term}))
        except (OSError, ValueError):
            if not native or not native.get('tvdbId'):
                raise
            lookup, lookup_failed = [], True
        candidates = {s['tvdbId']: s for s in lookup if s.get('tvdbId')}
        if native and native.get('tvdbId'):
            candidates.setdefault(native['tvdbId'], native)
        if not candidates:
            return {'available': False, 'selected_id': '', 'candidates': [], 'message': 'Sonarr 没有找到可关联的剧集／综艺，可换用原名、别名或 TVDB 编号搜索。'}
        candidates = list(candidates.values())
        localized = self.localize(session, candidates, manual or release['_query'])
        selected = matching_series(release, title, info, candidates, localized, lookup_failed)
        if selected:
            candidates.sort(key=lambda s: str(s['tvdbId']) != selected)
        candidates = candidates[:20]
        fields, span = details(release['title'])
        native_group = info.get('releaseGroup') or ''
        if fields['group'] and native_group and not (fields['group'].casefold() == native_group.casefold() or fields['group'].casefold().startswith(native_group.casefold() + '@')):
            fields['group'] = ''
        if not fields['group'] and native_group and native_group.casefold() not in NOT_GROUPS:
            fields['group'] = native_group
        with self.lock:
            stored = session.get('results', {}).get(rid)
            if ('expires' in session and not self.session_active(session)):
                raise PermissionError()
            if not stored or stored[1] is not release or stored[0] <= time.time() or pending.get(rid) is not generation:
                raise ValueError('结果已过期，请重新搜索。')
            series_cache = session.setdefault('series', {})
            series_cache.update({str(v['tvdbId']): v for v in candidates})
            trim_mapping(series_cache, 500)
            previews = session.setdefault('version_previews', {})
            ids = previews.get(rid, {}).get('candidates', []) + [v['tvdbId'] for v in candidates]
            previews[rid] = {'info': info, 'candidates': list(dict.fromkeys(ids))[-500:]}
            trim_mapping(previews, 500)
        records = self.version_records()
        return {'available': True, 'selected_id': selected, 'title': release['title'], 'fields': fields, 'episodes': span,
                'missing': [key for key, value in fields.items() if not value],
                'candidates': [{'id': str(v['tvdbId']), 'title': localized[v['tvdbId']]['title'], 'year': v.get('year'),
                                'seasons': [s['seasonNumber'] for s in (v.get('seasons') or []) if s['seasonNumber'] > 0],
                                'version': records.get(str(v['tvdbId']), {}).get('fields')} for v in candidates]}

    def version_records(self):
        path = self.state / 'versions.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def require_version(self, sonarr, series, profiles=None, records=None):
        record = (self.version_records() if records is None else records).get(str(series['tvdbId']))
        if not record:
            raise ValueError('请先在剧集／综艺搜索中选择资源，保存该剧的版本规则。')
        profiles = sonarr.json('GET', '/api/v3/releaseprofile') if profiles is None else profiles
        return validate_profile(record,series,profiles)

    def save_version(self, session, body):
        with watch_lock(self.data):
            return self._save_version(session,body)

    def _save_version(self, session, body):
        rid = text(body.get('release_id'))
        release = self.stored_release(session, rid, 'tv')
        raw_id = body.get('id')
        tvdb = str(raw_id).strip() if isinstance(raw_id, (str, int)) and type(raw_id) is not bool else ''
        with self.lock:
            preview = session.get('version_previews', {}).get(rid)
            candidate = session.get('series', {}).get(tvdb)
        if not preview or not candidate or not tvdb.isdigit() or int(tvdb) not in preview['candidates']:
            raise ValueError('请先预览资源并选择对应的剧集。')
        mode=body.get('mode','all')
        if mode not in {'all','future','season','manual'}:
            raise ValueError('请选择追更范围。')
        fields, pattern = rule(body.get('fields'))
        if not matches(pattern, release['title']):
            raise ValueError('请检查版本条件：所选资源标题并不同时满足这些条件，未保存规则。')
        records = self.version_records()
        old = records.get(tvdb)
        if old and old['fields'] != fields and body.get('replace') is not True:
            raise ValueError('已有版本规则，请明确确认换版；已下载和正在下载的内容会保留。')
        sonarr = self.client('sonarr')
        info = preview['info']
        candidate = {**candidate, 'seriesType': 'daily' if info.get('isDaily') else ('anime' if info.get('isAbsoluteNumbering') else candidate.get('seriesType', 'standard'))}
        series = next((s for s in sonarr.json('GET', '/api/v3/series') if s['tvdbId'] == int(tvdb)), None)
        if series and mode == 'manual':
            self.require_active_series(sonarr, series)
        selected_season(series or candidate, body)
        if series and old and old['fields'] == fields:
            try:
                self.require_version(sonarr, series)
                return series
            except ValueError:
                pass  # Explicit confirmation also repairs an altered native rule.
        tag_name, profile_name = 'cinema-version-tvdb-' + tvdb, 'Cinema Version ' + tvdb
        tags = sonarr.json('GET', '/api/v3/tag')
        tag = next((t for t in tags if t['label'] == tag_name), None)
        tag = tag or sonarr.json('POST', '/api/v3/tag', {'label': tag_name})
        if any(s['tvdbId'] != int(tvdb) and tag['id'] in s.get('tags', []) for s in sonarr.json('GET', '/api/v3/series')):
            raise ValueError('Sonarr 版本标签被其他剧集共用，请先在高级管理修复，避免影响其他剧。')
        profiles = [p for p in sonarr.json('GET', '/api/v3/releaseprofile') if p['name'] == profile_name]
        if len(profiles) > 1 or (profiles and profiles[0].get('tags') != [tag['id']]):
            raise ValueError('Sonarr 存在冲突的同名版本规则，请在高级管理核对后重试。')
        quality = self.quality_profile(sonarr,fields['resolution'] or 'any')
        monitored = bool(series and series.get('monitored'))
        if series:
            series['monitored'] = False
            sonarr.json('PUT', '/api/v3/series/' + str(series['id']), series)
        try:
            profile = {'name': profile_name, 'enabled': True, 'required': [pattern], 'ignored': [], 'indexerId': 0, 'tags': [tag['id']]}
            if profiles:
                profile['id'] = profiles[0]['id']
                sonarr.json('PUT', '/api/v3/releaseprofile/' + str(profile['id']), profile)
            else:
                profile = sonarr.json('POST', '/api/v3/releaseprofile', profile)
            records[tvdb] = {'fields': fields, 'pattern': pattern, 'profile_id': profile['id'], 'tag_id': tag['id']}
            private_write(self.state / 'versions.json', json.dumps(records, ensure_ascii=False))
            if not series:
                candidate.pop('id', None)
                candidate['tags'] = sorted(set(candidate.get('tags', [])) | {tag['id']})
                mode = body.get('mode', 'all')
                # Native addOptions schedules searches after the initial metadata import, with rules already attached.
                added = self._follow({'series': {tvdb: candidate}}, {'id': tvdb, 'mode': mode, 'season': body.get('season'), 'quality': fields['resolution'] or 'any'})
                series = sonarr.json('GET', '/api/v3/series/' + str(added['series_id']))
                self.require_version(sonarr, series)
                return {**series, '_cinema_new': True}
            series['tags'] = sorted(set(series.get('tags', [])) | {tag['id']})
            series['qualityProfileId'] = quality['id']
            sonarr.json('PUT', '/api/v3/series/' + str(series['id']), series)
            self.require_version(sonarr, series)
            if monitored and body.get('mode') == 'manual':
                series['monitored'] = True
                sonarr.json('PUT', '/api/v3/series/' + str(series['id']), series)
        except (ValueError, OSError):
            raise ValueError('Sonarr 版本操作未完成或结果未确认；请刷新我的追剧核对规则与监控状态后重试。') from None
        return series

    def quality_profile(self, sonarr, quality):
        if quality not in {'1080p', '1080i', '4K', '720p', 'any'}:
            raise ValueError('请选择有效画质。')
        quality = '1080p' if quality == '1080i' else quality
        wanted = '2160p' if quality == '4K' else quality
        qualities = sonarr.json('GET', '/api/v3/qualityprofile/schema')
        qualities.pop('id', None)
        qualities.update(name='Cinema ' + quality, upgradeAllowed=False)
        allowed = []
        for item in qualities['items']:
            item['allowed'] = False
            for child in item.get('items') or [item]:
                child['allowed'] = quality == 'any' or wanted in child.get('quality', {}).get('name', '')
                if child['allowed']:
                    item['allowed'] = True
                    allowed.append(item['id'] if item.get('items') else child['quality']['id'])
        if not allowed:
            raise ValueError('Sonarr 没有对应画质模板，请打开高级管理检查。')
        qualities['cutoff'] = allowed[-1]
        profile = next((p for p in sonarr.json('GET', '/api/v3/qualityprofile') if p['name'] == qualities['name']), None)
        if profile and profile.get('upgradeAllowed') is not False:
            profile['upgradeAllowed'] = False
            sonarr.json('PUT', '/api/v3/qualityprofile/' + str(profile['id']), profile)
        return profile or sonarr.json('POST', '/api/v3/qualityprofile', qualities)

    def check_space(self, size):
        if type(size) is not int or size <= 0:
            raise ValueError('请先确认资源体积。')
        disk = shutil.disk_usage('/media')
        torrents = self.qb().json('GET', '/api/v2/torrents/info')
        if not isinstance(torrents, list) or any(not isinstance(t, dict) for t in torrents):
            raise ValueError('下载器任务列表暂不可用，请重试。')
        remaining = sum(max(0, t.get('amount_left', 0)) for t in torrents
                        if t.get('category') in {'cinema-movies','cinema-tv','sonarr-tv'}
                        and t.get('state') not in {'stoppedDL','pausedDL'})
        backlog = 0
        path = self.data / 'uploads.sqlite3'
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db, db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                    backlog = db.execute("SELECT COALESCE(max(size),0) FROM jobs WHERE state IN ('pending','uploading')").fetchone()[0]
        required = space_required(size, remaining, backlog, disk.total)
        if required > disk.free:
            missing_mib = math.ceil((required - disk.free) / 1024**2)
            raise ValueError(f'VPS 空间不足：含上传暂存和安全余量共需 {required/1024**3:.1f} GiB，'
                             f'当前可用 {disk.free/1024**3:.1f} GiB，请再释放 {missing_mib:,} MiB 后重试。')

    def download_release(self, session, body, kind='tv'):
        release = self.stored_release(session, body.get('release_id'), kind)
        if release.get('_downloaded'):
            raise ValueError('已提交此资源下载，请在下载任务查看进度。')
        self.check_space(release['size'])
        prowlarr = self.client('prowlarr')
        category = 'cinema-tv' if kind == 'tv' else 'cinema-movies'
        name = 'Cinema qB TV' if kind == 'tv' else 'Cinema qB'
        client = managed_download_client(prowlarr.json('GET', '/api/v1/downloadclient'), name, category)
        path = '/media/downloads/tv-manual' if kind == 'tv' else '/media/downloads/movies'
        if not client or self.qb().json('GET', '/api/v2/torrents/categories').get(category, {}).get('savePath', '').rstrip('/') != path:
            raise ValueError('下载器分类或连接已变更，请重新自动配置；未提交下载。')
        # Prowlarr grabs the exact cached GUID, with an explicit client to prevent category fallback.
        prowlarr.json('POST', '/api/v1/search', {'guid': release['guid'], 'indexerId': release['indexerId'], 'downloadClientId': client['id']})
        # Searches in different tabs can yield different row IDs for the same resource.
        # Only invalidate results already present at confirmation. A fresh search can re-download.
        with self.lock:
            for row_id, (_, item) in list(session['results'].items()):
                if (item.get('_kind'), item.get('indexerId'), item.get('guid')) != (kind, release['indexerId'], release['guid']):
                    continue
                if kind == 'tv':
                    item['_downloaded'] = True  # Keep the version picker available.
                else:
                    session['results'].pop(row_id)
        return {'message': '已提交此资源下载，完成后归档到 TV；合集会下载整包，不创建或修改追剧。' if kind == 'tv' else '已提交下载，请在下载任务查看进度。'}

    def remove_series(self, body):
        with watch_lock(self.data):
            return self._remove_series(body)

    def _remove_series(self, body):
        sonarr = self.client('sonarr')
        series = sonarr.json('GET', '/api/v3/series/' + str(integer(body.get('id'))))
        tags = sonarr.json('GET', '/api/v3/tag')
        tag = next((t for t in tags if t['label'] == 'cinema-unfollowed'), None)
        tag = tag or sonarr.json('POST', '/api/v3/tag', {'label': 'cinema-unfollowed'})
        # Keep native metadata so in-flight downloads can still import and archive safely.
        series.update(monitored=False, monitorNewItems='none', tags=sorted(set(series.get('tags', [])) | {tag['id']}))
        sonarr.json('PUT', '/api/v3/series/' + str(series['id']), series)
        self.cancel_request(series['tvdbId'])
        return {'message': '已删除追剧。已有文件和正在下载的任务保留，下载完成后继续归档。'}

    @staticmethod
    def is_removed(sonarr, series):
        return bool(series.get('tags')) and any(t['label'] == 'cinema-unfollowed' and t['id'] in series['tags']
                                               for t in sonarr.json('GET', '/api/v3/tag'))

    def require_active_series(self, sonarr, series):
        if self.is_removed(sonarr, series):
            raise ValueError('此剧已从追剧列表移除，请刷新后重新选择资源。')

    def cancel_request(self, tvdb):
        requests = read_requests(self.data)
        requests.pop(str(tvdb), None)
        save_requests(self.data, requests)

    def monitor_series(self, body):
        if type(body.get('monitored')) is not bool:
            raise ValueError('追更状态无效。')
        with watch_lock(self.data):
            sonarr = self.client('sonarr')
            series = sonarr.json('GET', '/api/v3/series/' + str(integer(body.get('id'))))
            self.require_active_series(sonarr, series)
            if body['monitored']:
                self.require_version(sonarr, series)
                self.release_task_block(series['tvdbId'])
                requests = read_requests(self.data)
                if str(series['tvdbId']) in requests:
                    raise ValueError('请先刷新集数，再设置追更范围。')
            else:
                self.cancel_request(series['tvdbId'])
            series['monitored'] = body['monitored']
            sonarr.json('PUT', '/api/v3/series/' + str(series['id']), series)
        return {'message': '追更状态已更新。'}

    def release_task_block(self, tvdb):
        key='series:'+str(tvdb)
        value=next((a for a in task_actions(self.data/'uploads.sqlite3') if a['id']==key),None)
        if value and value['action'] in {'cancel','delete'}:
            if value['state'] in {'pending', 'blocked'}:
                raise ValueError('请等待任务取消或删除完成，再恢复追更。')
            with closing(sqlite3.connect(self.data/'uploads.sqlite3')) as db, db:
                db.execute("UPDATE task_actions SET state='released' WHERE id=?",(key,))

    def follow(self, session, body):
        with watch_lock(self.data):
            return self._follow(session,body)

    def _follow(self, session, body):
        sonarr = self.client("sonarr")
        mode = body.get("mode", "all")
        if mode not in {'future', 'all', 'season', 'manual'}:
            raise ValueError('请选择追更范围。')
        if body.get('release_id'):
            prepared = self.save_version(session, body)
            if prepared.get('_cinema_new'):
                return {'series_id': prepared['id'], 'message': '版本规则已保存，Sonarr 将在集数同步后按所选范围处理。'}
            series = prepared
        else:
            with self.lock:
                series = session.get('series', {}).get(str(body.get('id')))
            if not series:
                series = {'tvdbId': tvdb_id(body.get('id'))}
        series = json.loads(json.dumps(series))
        existing = next((s for s in sonarr.json("GET", "/api/v3/series") if s["tvdbId"] == series["tvdbId"]), None)
        if not existing and ('seasons' not in series or series.get('id')):
            raise ValueError('搜索结果已过期，请重新搜索剧名。')
        season = selected_season(existing or series, body)
        if mode != 'manual':
            record = self.require_version(sonarr, existing or series)
            body = {**body, 'quality': record['fields']['resolution'] or 'any'}
        removed_tags = {t['id'] for t in sonarr.json('GET', '/api/v3/tag') if t['label'] == 'cinema-unfollowed'}
        if existing and removed_tags.intersection(existing.get('tags', [])):
            if not body.get('release_id') or mode == 'manual':
                raise ValueError('此剧已从追剧列表移除，请刷新后重新选择资源。')
            existing['tags'] = [t for t in existing['tags'] if t not in removed_tags]
            sonarr.json('PUT', '/api/v3/series/' + str(existing['id']), existing)
        if existing and mode == 'manual':
            return {'series_id': existing['id']}
        if existing:
            series = json.loads(json.dumps(existing))
        quality = body.get('quality', '1080p')
        profile = self.quality_profile(sonarr,quality)
        archived=archived_keys(self.data/'uploads.sqlite3',series['tvdbId'])
        if mode!='manual':self.release_task_block(series['tvdbId'])
        if existing:
            series['qualityProfileId']=profile['id']
            ready=apply_scope(sonarr,series,mode,season,archived)
            added=series
        else:
            series.pop('id',None)
            for entry in series['seasons']:
                entry['monitored']=mode!='manual' and entry['seasonNumber']>0 and (mode!='season' or entry['seasonNumber']==season)
            delayed=bool(archived and mode!='manual')
            series.update(qualityProfileId=profile['id'],rootFolderPath='/media/library/tv',monitored=mode!='manual' and not delayed,
                          seasonFolder=True, monitorNewItems='none' if mode in {'manual','season'} or delayed else 'all',
                          addOptions={'monitor':'none' if mode=='manual' or delayed else ('future' if mode=='future' else ('skip' if mode=='season' else 'all')),
                                      'searchForMissingEpisodes':mode not in {'manual','future'} and not delayed,'searchForCutoffUnmetEpisodes':False})
            added=sonarr.json('POST','/api/v3/series',series)
            ready=not delayed
        requests=read_requests(self.data)
        if not ready:
            if existing:
                series['monitored']=False
                sonarr.json('PUT','/api/v3/series/'+str(series['id']),series)
            requests[str(series['tvdbId'])]={'mode':mode,'season':season,'at':time.time()}
        else:
            requests.pop(str(series['tvdbId']),None)
        save_requests(self.data,requests)
        return {"message": "已添加追剧，Sonarr 将按所选范围自动寻找资源。", 'series_id': added['id']}

    def episodes(self, session, body):
        sonarr = self.client('sonarr')
        tvdb = tvdb_id(body.get('id'))
        matches = [s for s in sonarr.json('GET', '/api/v3/series') if s['tvdbId'] == tvdb]
        if len(matches) != 1:
            raise ValueError('请刷新追剧列表，当前剧集不存在或关联不明确。')
        series_id = matches[0]['id']
        series = sonarr.json('GET', '/api/v3/series/' + str(series_id))
        if series.get('tvdbId') != tvdb:
            raise TaskScopeChanged('剧集关联已变化，请刷新追剧列表。')
        self.require_active_series(sonarr, series)
        episodes = sonarr.json('GET', '/api/v3/episode?seriesId=' + str(series_id))
        try:
            self.require_version(sonarr, series)
            version_ready = True
        except APIError:
            raise
        except ValueError as error:
            if str(error).startswith('本地应用'):
                raise
            version_ready = False
        archived = archived_keys(self.data/'uploads.sqlite3', series['tvdbId'])
        downloading = self.queue_episode_ids(sonarr)
        return {'series_id':series_id,'version_ready':version_ready,'items':[
            {**{k:e.get(k) for k in ('id','seasonNumber','episodeNumber','title','airDateUtc','hasFile')},
             'archived':(e['seasonNumber'],e['episodeNumber']) in archived,'downloading':e['id'] in downloading}
            for e in episodes if e['seasonNumber']>0]}

    @staticmethod
    def queue_records(sonarr):
        page, records, total = 1, [], None
        seen = set()
        while True:
            response = sonarr.json('GET', f'/api/v3/queue?page={page}&pageSize=200&includeSeries=true&includeEpisode=true&includeUnknownSeriesItems=true')
            batch = response.get('records') if isinstance(response, dict) else None
            if not isinstance(batch, list) or response.get('page', page) != page:
                raise ValueError('Sonarr 下载队列暂时不可用，请刷新后重试。')
            reported = response.get('totalRecords')
            if type(reported) is not int or reported < 0 or (total is not None and reported != total):
                raise ValueError('Sonarr 下载队列未完整确认，请刷新后重试。')
            total = reported
            if page > 1 or len(batch) < total:
                ids = [row.get('id') for row in batch]
                if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids) or seen.intersection(ids):
                    raise ValueError('Sonarr 下载队列已变化，请刷新后重试。')
                seen.update(ids)
            records.extend(batch)
            if len(records) == total:
                return records
            if not batch or len(records) > total:
                raise ValueError('Sonarr 下载队列已变化，请刷新后重试。')
            page += 1

    @staticmethod
    def queue_episode_ids(sonarr):
        return {r.get('episodeId') or (r.get('episode') or {}).get('id') for r in App.queue_records(sonarr)}

    def download_episodes(self, body):
        with watch_lock(self.data):
            return self._download_episodes(body)

    def _download_episodes(self, body):
        series_id = integer(body.get('series_id'))
        ids = body.get('episode_ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('请选择 1–1000 集，不能重复。')
        sonarr = self.client('sonarr')
        series=sonarr.json('GET','/api/v3/series/'+str(series_id))
        self.require_active_series(sonarr, series)
        self.require_version(sonarr,series)
        archived=archived_keys(self.data/'uploads.sqlite3',series['tvdbId'])
        downloading=self.queue_episode_ids(sonarr)
        available = {e['id']: e for e in sonarr.json('GET', '/api/v3/episode?seriesId=' + str(series_id))}
        if any(i not in available or available[i].get('hasFile') or i in downloading or (available[i]['seasonNumber'],available[i]['episodeNumber']) in archived for i in ids):
            raise ValueError('所选集数无效、本地或云端已有，或正在下载，请刷新后重试。')
        for start in range(0,len(ids),100):
            batch = ids[start:start+100]
            try:
                sonarr.json('POST','/api/v3/command',{'name':'EpisodeSearch','episodeIds':batch})
            except (OSError, ValueError):
                remaining = ids[start+len(batch):]
                return {'confirmed': ids[:start], 'unknown': batch, 'unsent': remaining,
                        'message': f'已提交 {start} 集，{len(batch)} 集结果待核对，{len(remaining)} 集尚未提交。请先查看下载任务，再决定是否重试。'}
        return {'message': f'已提交 {len(ids)} 集的搜索任务；仅下载符合该剧版本规则的资源；没有匹配就等待。'}

    def uploads(self, all_jobs=False, *, order=None):
        path = self.state / "data/uploads.sqlite3"
        if not path.exists():
            return []
        fields = {'id', 'source', 'dest', 'state', 'error', 'progress', 'retry_at', 'torrent_hash', 'parent_id',
                  'terminal_proven', 'size', 'tvdb_id', 'download_source', 'added_on'}
        if all_jobs:
            fields.update({'identity', 'sha1'})
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                return []
            columns={r[1] for r in db.execute('PRAGMA table_info(jobs)')}
            where='WHERE hidden=0' if 'hidden' in columns else ''
            # A display page needs all visible group members, never private file identities.
            limit = '' if all_jobs or order is not None else ' LIMIT 1000'
            select = ','.join(sorted(columns & fields))
            values = [dict(r) for r in db.execute('SELECT rowid AS record_num,'+select+' FROM jobs '+where+' ORDER BY rowid DESC'+limit)]
        position = 0
        values.reverse()
        for item in values:
            record_num = item.pop('record_num')
            if order is not None:
                order[item['id']] = record_num
            if item['state'] == 'pending':
                position += 1
            item['queue_position'] = position if item['state'] == 'pending' else None
            item['terminal_proven'] = bool(item.get('terminal_proven'))
            if order is None:
                item['error_message'] = archive_error(item.get('error'))
        return values

    def retry_upload(self, body):
        job_id = text(body.get('id'), 64)
        path = self.data / 'uploads.sqlite3'
        if not path.exists():
            raise ValueError('请刷新任务列表后重试。')
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                raise ValueError('请刷新任务列表后重试。')
            job = db.execute('SELECT state,error FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job or job[0] not in {'failed','uploading','queued','moving','uploaded'}:
                raise ValueError('请刷新任务列表后重试。')
            db.execute('UPDATE jobs SET retry_requested=?,retry_at=0 WHERE id=?', (int(job[0]=='failed'),job_id))
        return {'message':'已请求重新检查；只有确认旧任务结束后才会重传。'}

    def tasks(self, session=None, all_jobs=False, *, scope='', target='', limit=50, cursor='', expanded=(), control=''):
        if scope not in {'','active','history','detail'} or all_jobs and scope:
            raise ValueError('请选择有效的任务范围。')
        integer(limit,1,50)
        qb = self.qb()
        digest = control.removeprefix('torrent:') if control.startswith('torrent:') else ''
        info = '/api/v2/torrents/info' + ('?' + urlencode({'hashes':digest}) if digest else '')
        torrents = [v for v in qb.json('GET',info) if v.get('category') in {'cinema-movies','cinema-tv','sonarr-tv'}
                    and (not digest or v['hash'] == digest)]
        order = {} if scope else None
        uploads = self.uploads(all_jobs, order=order)
        by_hash, children = collections.defaultdict(list), collections.defaultdict(list)
        visible_ids = {j['id'] for j in uploads}
        for job in uploads:
            by_hash[job.get('torrent_hash')].append(job)
            children[job.get('parent_id')].append(job)
        sonarr=self.client('sonarr')
        series=sonarr.json('GET','/api/v3/series')
        by_id={s['id']:s for s in series}
        by_tvdb={s['tvdbId']:s for s in series}
        queue=self.queue_records(sonarr)
        native_hash = collections.defaultdict(set)
        for q in queue:
            if q.get('downloadId'):
                native = by_id.get(q.get('seriesId') or (q.get('series') or {}).get('id'), {})
                native_hash[q['downloadId'].lower()].add(native.get('tvdbId'))
        actions = task_actions(self.data/'uploads.sqlite3', skip_removed=True)
        paused = task_views.disk_pauses(self.data)
        def associate(t):
            jobs = [j for j in by_hash.get(t['hash'], []) if not j.get('added_on') or j['added_on'] == t.get('added_on')]
            jobs = list({v['id']:v for j in jobs for v in [j, *children.get(j['id'], [])]}.values())
            tvdbs={j['tvdb_id'] for j in jobs if j.get('tvdb_id')}
            tvdbs.update(native_hash.get(t['hash'].lower(), ()))
            tvdb=next(iter(tvdbs)) if len(tvdbs)==1 and t['category']=='sonarr-tv' else None
            return {k:t.get(k) for k in ('hash','name','progress','state','dlspeed','size','category','save_path','download_path','added_on')} | {
                'uploads':jobs, 'files':[], 'files_unavailable':False, 'disk_paused':task_views.disk_paused(t,paused),
                'tvdb_id':tvdb, 'waiting_video':False}
        def load_files(t):
            try:
                raw = qb.json('GET','/api/v2/torrents/files?'+urlencode({'hash':t['hash']}))
                if not isinstance(raw, list) or any(not isinstance(v,dict) or not isinstance(v.get('name'),str)
                                                     or not v['name'] or type(v.get('size')) is not int for v in raw):
                    raise ValueError('下载器文件清单暂不可用，请刷新后重试。')
            except (ValueError, OSError):
                if all_jobs:
                    raise
                t['files_unavailable'] = True
                return
            files=[{k:v.get(k) for k in ('index','name','progress','size','priority')}
                   | {'role':'video' if video(v['name']) else ('subtitle' if PurePosixPath(v['name']).suffix.lower() in SUBTITLES else 'extra')}
                   for v in raw]
            job_for_path = {}
            for job in t['uploads']:
                job_for_path.setdefault(job['source'], job['id'])
                if job.get('download_source'):
                    job_for_path.setdefault(job['download_source'], job['id'])
            folder = Path(t['save_path'])
            for file in files:
                path = str(folder / file['name'])
                if path in job_for_path:
                    file['job_id'] = job_for_path[path]
            t['files'] = files
            t['waiting_video'] = any(f['priority'] and f['progress'] == 1 and not f.get('job_id') and f['role']=='video' for f in files)
        groups={}
        def group(key,tvdb,title):
            if key not in groups:
                native=by_tvdb.get(tvdb,{})
                groups[key]={'id':key,'tvdb_id':tvdb,'series_id':native.get('id'),'name':native.get('title') or title,'resources':[],'uploads':[],'action':None,'resource_actions':{}}
                if all_jobs or scope in {'history','detail'}:
                    groups[key]['monitored'] = native.get('monitored')
            return groups[key]
        linked=set()
        live_torrents = {}
        for resource in map(associate, torrents):
            key='series:'+str(resource['tvdb_id']) if resource['tvdb_id'] else 'torrent:'+resource['hash']
            live_torrents['torrent:'+resource['hash']] = (key, resource)
            value=group(key,resource['tvdb_id'],resource['name'])
            value['resources'].append(resource);value['uploads'].extend(resource['uploads']);linked.update(j['id'] for j in resource['uploads'])
        for job in uploads:
            if job['id'] in linked or job.get('parent_id') in visible_ids:
                continue
            key='series:'+str(job['tvdb_id']) if job.get('tvdb_id') else ('torrent:'+job['torrent_hash'] if job.get('torrent_hash') else 'job:'+job['id'])
            parts = PurePosixPath(job['dest']).parts
            value=group(key,job.get('tvdb_id'),parts[3] if len(parts) > 3 else PurePosixPath(job['dest']).name)
            value['uploads'].extend([job, *[j for j in children[job['id']] if j['id'] not in linked]])
        for action in actions:
            payload=action['payload'];key=payload['group']
            live = live_torrents.get(action['id'])
            if live and action['state'] not in {'pending','blocked'}:
                current_group, current = live
                if not same_resource_action(action, current_group, current):
                    continue
            if key not in groups and action['action'] in {'cancel','delete'}:
                group(key,payload.get('tvdb_id'),payload['name'])
            if key in groups:
                status={k:action[k] for k in ('id','action','state','error')}
                status['reconciling'] = bool(payload.get('keep_remaining') and action['state'] in {'pending','blocked'})
                status['must_finish'] = unfinished_cloud_removal(action)
                status['can_keep'] = bool(not status['reconciling'] and action['action'] in {'cancel','delete'} and action['error'] and
                                          (action['state']=='blocked' or action['state']=='pending' and payload.get('delete_files')))
                if action['id']==key:groups[key]['action']=status
                else:groups[key]['resource_actions'][action['id']]=status
        page, metadata = task_views.select(groups,scope,target,cursor,limit,order)
        if control:
            page = [g for g in page if g['id']==control or any(r['hash']==digest for r in g['resources'])]
        resources = [r for g in page for r in g['resources']]
        if resources:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(load_files, resources))
        needed = {g['tvdb_id'] for g in page if g['tvdb_id']}
        names = self.list_titles(session,[s for s in series if s.get('tvdbId') in needed]) if session and needed else {}
        for value in page:
            value['name'] = names.get(value['tvdb_id'],{}).get('title') or value['name']
            missing = any(r['files_unavailable'] for r in value['resources'])
            value['file_count']=None if missing else len(value['uploads'])+sum(1 for r in value['resources'] for f in r['files'] if f['priority'] and not f.get('job_id'))
            value['waiting_video'] = any(r['waiting_video'] for r in value['resources'])
            if scope in {'history','detail'}:
                value['revision'] = task_views.history_revision(value)
            if scope in {'active','history'}:
                task_views.summarize(value, value['id'] in expanded)
            if scope:
                for job in value['uploads']:
                    job['error_message'] = archive_error(job.get('error'))
        if scope == 'active':
            page.sort(key=lambda g: ('attention','active','seeding').index(g['section']))
            metadata['attention_count'] = sum(g['section']=='attention' for g in page)
            metadata['at'] = time.time()
            self.task_alerts = {'at':metadata['at'], 'count':metadata['attention_count'], 'local':False}
            if any(r['disk_paused'] for r in resources):
                try:
                    metadata['disk_free'] = shutil.disk_usage('/media').free
                except OSError:
                    pass
        issue = None
        try:
            heartbeat = json.loads((self.data/'heartbeat.json').read_text(encoding='utf-8'))
            found = heartbeat.get('discovery_issue')
            if isinstance(found, dict) and time.time()-heartbeat['at'] < 300:
                issue = {'dest':found['dest'],'message':archive_error(found['error'])}
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return {'items':page, 'discovery_issue':issue, **metadata}

    def ensure_emby_maintenance(self, session):
        client = self.client('emby')
        client.opener.addheaders = [('X-Emby-Token', session['token'])]
        name = 'Cinema library maintenance'
        keys = [k for k in client.json('GET', '/Auth/Keys')['Items'] if k.get('AppName') == name]
        if not keys:
            client.request('POST', '/Auth/Keys?' + urlencode({'App': name}))
            keys = [k for k in client.json('GET', '/Auth/Keys')['Items'] if k.get('AppName') == name]
        if len(keys) != 1 or not re.fullmatch(r'[a-fA-F0-9]{32}', keys[0].get('AccessToken', '')):
            raise ValueError('Emby 维护密钥未确认，请在 Emby API 密钥中检查重复的 Cinema library maintenance。')
        config = self.config()
        config.update(emby_url=self.origins['emby'], emby_token=keys[0]['AccessToken'])
        private_write(self.state / 'config.json', json.dumps(config))

    def task_action(self, session, body):
        action=body.get('action')
        if self.worker and body.get('delete_all'):
            raise ValueError("请在播放端核对片库后管理云端原件。下载上传端可删除任务和本地文件。")
        if (action not in {'pause','resume','cancel','delete','keep-remaining'} or type(body.get('delete_files',False)) is not bool
                or type(body.get('delete_all',False)) is not bool
                or type(body.get('preview',False)) is not bool
                or (body.get('preview') and action != 'delete')
                or (body.get('delete_files') and action != 'delete')
                or (body.get('delete_all') and (action != 'delete' or body.get('delete_files') is not True))):
            raise ValueError('请选择有效的任务操作。')
        key=text(body.get('id'),100)
        with watch_lock(self.data), watch_lock(self.data/'task-controls'):
            actions = {a['id']: a for a in task_actions(self.data/'uploads.sqlite3')}
            previous = actions.get(key)
            if previous and previous['payload'].get('keep_remaining') and previous['state'] in {'pending','blocked'}:
                raise ValueError('已停止删除，等待云盘核对已移除的原件，请稍后刷新。')
            if action == 'keep-remaining':
                if (not previous or previous['action'] not in {'cancel','delete'} or
                        not (previous['state']=='blocked' or previous['state']=='pending' and previous['payload'].get('delete_files'))):
                    raise ValueError('请刷新任务列表，请求状态已变化。')
                payload = previous['payload']
                with closing(sqlite3.connect(self.data/'uploads.sqlite3')) as db, db:
                    if payload.get('delete_all') and payload.get('delete_plan') and (
                            payload.get('cloud_inflight') or 'cloud_removed' not in payload):
                        # A lost response (or an older uploader) requires a read-only
                        # cloud check. The uploader must not resume any deletions.
                        payload['keep_remaining'] = True
                        db.execute("""UPDATE task_actions SET state='blocked', error='delete_all_waiting_cloud',
                            payload=?, at=? WHERE id=?""", (json.dumps(payload), time.time(), key))
                        return {'message': '已停止删除，等待云盘核对已移除的原件。'}
                    if payload.get('delete_files'):
                        finish_kept_delete(db, key, payload)
                    else:
                        db.execute("UPDATE task_actions SET state='released',error=NULL WHERE id=?", (key,))
                return {'message': '已结束请求，保留现有文件与当前任务状态。'}
            if action == 'delete' and unfinished_cloud_removal(previous):
                if previous['state'] == 'pending':
                    raise ValueError('请等待当前删除完成，后台会自动重试。')
                raise ValueError('请先保留剩余文件并结束，核对云端已移除的原件。')
            # Pausing and resuming only require the selected project or download.
            # Cancellation and deletion still resolve the full live ownership graph.
            groups=self.tasks(all_jobs=True, control=key if action in {'pause','resume'} else '')['items']
            group=next((g for g in groups if g['id']==key),None)
            resource=None
            if not group:
                pair=next(((g,r) for g in groups for r in g['resources'] if 'torrent:'+r['hash']==key),None)
                if not pair:raise ValueError('请刷新任务列表，项目已变化。')
                group,resource=pair
            resources=[resource] if resource else group['resources']
            if action == 'delete' and 'revision' in body and body['revision'] != task_views.history_revision(group):
                raise TaskScopeChanged('历史项目已变化，请返回任务列表刷新后重新选择。')
            if action == 'resume' and any(r['disk_paused'] for r in resources):
                raise ValueError('VPS 空间不足，已自动暂停。空间恢复后下载器会自动继续。')
            if previous and previous['state'] == 'done' and key.startswith('torrent:') and resources:
                if not same_resource_action(previous, group['id'], resources[0]):
                    previous = None
            jobs=list({j['id']:j for j in (resource['uploads'] if resource else group['uploads'])}.values())
            torrents = [{k:r[k] for k in ('hash','name','category','save_path','download_path','added_on')}
                        | {'files':[{k:f[k] for k in ('name','size')} for f in r['files']]} for r in resources]
            payload={'name':resource['name'] if resource else group['name'],'group':group['id'],
                     'tvdb_id':group['tvdb_id'] if not resource else None,'series_id':group['series_id'],
                     'torrents':torrents,
                     'jobs':[j['id'] for j in jobs],'delete_files':action=='delete' and body.get('delete_files',False),
                     'delete_all':body.get('delete_all',False)}
            if action == 'delete':
                if payload['delete_files'] and not jobs and not torrents:
                    raise ValueError('请刷新任务列表，当前没有可删除的文件。')
                if payload['delete_files'] and any(type(t['added_on']) is not int or t['added_on'] <= 0 for t in torrents):
                    raise ValueError('下载器尚未返回资源身份，请稍后重新预览。')
                targets = sorted((delete_target(j) for j in jobs), key=lambda j:j['id'])
                plan = sorted(
                    ({k:j.get(k) for k in ('id','dest','size','sha1')} for j in jobs
                     if payload['delete_all'] and j['state']=='published'), key=lambda j:j['id'])
                if payload['delete_files']:
                    payload.update(delete_targets=targets, delete_plan=plan)
                    if payload['delete_all']:
                        # Missing on legacy requests, empty on a new request before any cloud write.
                        payload['cloud_removed'] = {}
                scope = hashlib.sha256(json.dumps([
                    key, payload['group'], payload['series_id'], payload['delete_files'], payload['delete_all'],
                    group['monitored'], sorted(torrents, key=lambda t:t['hash']), targets, plan,
                ], sort_keys=True).encode()).hexdigest()
                if body.get('preview'):
                    if not payload['delete_files']:
                        return {'scope':scope, 'resources':[t['name'] for t in torrents], 'job_count':len(jobs),
                                'monitored':bool(group['monitored'] and not resource)}
                    paths = {str(Path(t['save_path']) / f['name']) for t in torrents for f in t['files']}
                    paths.update(value for j in jobs for value in (j['source'], j.get('download_source')) if value)
                    return {'scope':scope, 'local':sorted(paths), 'cloud':sorted(j['dest'] for j in payload['delete_plan'])}
                if body.get('scope') != scope:
                    raise TaskScopeChanged('文件清单已变化，请核对新清单后重新确认。')
            qb=self.qb();sonarr=self.client('sonarr')
            if previous and (previous['state']=='pending' or previous['state']=='blocked' and action!='delete'):
                raise ValueError('请等待当前取消或删除完成，后台会自动重试。')
            if payload['delete_all']:
                self.ensure_emby_maintenance(session)
            parent=actions.get(group['id'])
            if resource and parent and parent['state'] in {'pending','blocked'}:
                raise ValueError('请等待项目操作完成，再继续单个资源。')
            if not resource and any(a['state'] in {'pending','blocked'} and a['id'] != key
                                    and a['payload'].get('group') == group['id'] for a in actions.values()):
                raise ValueError('请先完成项目内各资源的操作。')
            if action=='resume' and previous and previous['action'] in {'cancel','delete'} and (previous['state']!='done' or previous['action']=='delete'):
                raise ValueError('请等待取消或删除完成，再操作任务。')
            if resource and group['series_id'] and action in {'cancel','delete'}:
                queued=[q for q in self.queue_records(sonarr) if (q.get('downloadId') or '').lower()==resource['hash'].lower()]
                if any((q.get('seriesId') or (q.get('series') or {}).get('id')) != group['series_id'] for q in queued):
                    raise TaskScopeChanged('资源关联的剧集已变化，请刷新任务列表后重试。')
                ids={q.get('episodeId') or (q.get('episode') or {}).get('id') for q in queued}
                if ids:
                    payload['monitored_episode_ids'] = episodes_with_monitoring(sonarr, group['series_id'], ids, True)
            restore = []
            if resource and action == 'resume' and previous and previous['payload'].get('monitored_episode_ids'):
                series = sonarr.json('GET','/api/v3/series/'+str(group['series_id']))
                if previous['payload']['series_id'] != series['id'] or series['tvdbId'] != group['tvdb_id']:
                    raise TaskScopeChanged('资源关联的剧集已变化，请刷新任务列表后重试。')
                if not self.is_removed(sonarr, series):
                    self.require_version(sonarr,series)
                    restore = episodes_with_monitoring(sonarr, series['id'], previous['payload']['monitored_episode_ids'], False)
                payload['monitored_episode_ids'] = restore
            if group['series_id'] and not resource:
                series=sonarr.json('GET','/api/v3/series/'+str(group['series_id']))
                if action=='resume':
                    original = previous['payload'].get('was_monitored') if previous else None
                    if type(original) is bool and not self.is_removed(sonarr, series):
                        if original:
                            self.require_version(sonarr,series)
                        payload['was_monitored'] = original
                        series['monitored'] = original
                        sonarr.json('PUT','/api/v3/series/'+str(series['id']),series)
                else:
                    payload['was_monitored']=previous['payload'].get('was_monitored',series['monitored']) if previous else series['monitored']
                    series['monitored']=False;self.cancel_request(series['tvdbId'])
                    if action=='delete':
                        self._remove_series({'id':series['id']})
                    else:
                        sonarr.json('PUT','/api/v3/series/'+str(series['id']),series)
            self.data.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(self.data/'uploads.sqlite3')) as db, db:
                create_actions(db)
                db.execute('INSERT OR REPLACE INTO task_actions VALUES (?,?,?,?,?,?)',(key,action,json.dumps(payload),'done' if action in {'pause','resume'} else 'pending','task_control_failed' if action=='resume' else None,time.time()))
            disk_path=self.data/'disk-paused.json'
            if disk_path.exists():
                disk=json.loads(disk_path.read_text(encoding='utf-8'))
                managed = disk.keys() & {r['hash'] for r in resources}
                if managed:
                    for digest in managed:
                        del disk[digest]
                    private_write(disk_path,json.dumps(disk))
            try:
                if action in {'pause','resume'}:
                    for r in resources:
                        qb.request('POST','/api/v2/torrents/'+('start' if action=='resume' else 'stop'),form={'hashes':r['hash']})
                    if restore:
                        sonarr.json('PUT','/api/v3/episode/monitor',{'episodeIds':restore,'monitored':True})
            except (ValueError,OSError):
                with closing(sqlite3.connect(self.data/'uploads.sqlite3')) as db, db:
                    db.execute("UPDATE task_actions SET error='task_control_failed' WHERE id=?",(key,))
                raise ValueError('下载器或追更服务尚未确认操作，请刷新查看实际状态后重试。') from None
            if action=='resume':
                with closing(sqlite3.connect(self.data/'uploads.sqlite3')) as db, db:
                    db.execute("UPDATE task_actions SET state='released',error=NULL WHERE id=?",(key,))
                    if resource:
                        if parent and parent['action']=='cancel':
                            db.execute("UPDATE task_actions SET state='released' WHERE id=?",(group['id'],))
                    if jobs:
                        db.executemany("UPDATE jobs SET state='pending',retry_at=0,failures=0,restart_count=0 WHERE id=? AND state='cancelled'",[(j['id'],) for j in jobs])
            if payload['delete_all']:
                message = '已提交删除所有；后台将逐项核实云端原件、清理索引并扫描 Emby，完成前保留此任务。'
            elif action == 'delete':
                message = ('已请求删除项目；确认上传及入库结束后删除 VPS 本地文件，云端影片保留。'
                           if payload['delete_files'] else '已请求移除条目；VPS 本地文件和云端影片均保留。')
            else:
                message = {'pause': '已暂停此资源下载。' if resource else '已暂停本项目下载。',
                           'resume': '已恢复下载。',
                           'cancel': '已请求取消下载，文件保留；正在核对并结束相关上传。'}[action]
            self.task_alerts = None
            return {'message': message}

    def uploader_status(self, config):
        missing = dict.fromkeys(service for key, service in UPLOADER_CONNECTIONS.items() if not config.get(key))
        if missing:
            action = '请先启用阿里云盘挂载，再点击' if 'OpenList' in missing else '请在设置中点击'
            return {'complete': False, 'message': f'上传服务缺少 {"、".join(missing)} 的连接配置。{action}“配置下载器与追剧”。'}
        try:
            heartbeat = json.loads((self.data / 'heartbeat.json').read_text(encoding='utf-8'))
            now = time.time()
            alive = 0 <= now - heartbeat['at'] < 300 and 0 <= now - heartbeat['activity']['at'] < 600
        except FileNotFoundError:
            return {'complete': False, 'message': '上传连接配置已保存，尚未收到心跳。首次接线后请稍候刷新，若仍无心跳，请检查 uploader 服务。'}
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return {'complete': False, 'message': '上传服务心跳无法读取，请检查 uploader 日志和状态文件。'}
        detail = '上传服务正常。'
        if not alive:
            detail = '上传服务心跳过期或主循环长时间没有进展，请检查 uploader 服务。'
        elif heartbeat.get('error'):
            detail = '已收到上传服务心跳。'
        if heartbeat.get('disk_paused'):
            detail += f" 空间保护已暂停 {heartbeat['disk_paused']} 个下载；空间恢复后自动继续。"
        if heartbeat.get('error'):
            detail += ' 空间检查暂不可用。'
        return {'complete': alive and not heartbeat.get('error'), 'message': detail}

    def status(self):
        config = self.config()
        mount = cloud_mount(config.get('cloud_mount', '/aliyun'))
        def client(service):
            value = self.client(service)
            value.timeout = 10
            return value
        def cloud():
            if not config.get('openlist_token'):
                return False, '尚未连接阿里云盘，请填写 Refresh Token 并连接。'
            try:
                ol = client('openlist')
                ol.opener.addheaders = [('Authorization', config['openlist_token'])]
                item = self.ol(ol, 'POST', '/api/fs/get', {'path': mount, 'password': ''})
                if not isinstance(item, dict) or not item.get('is_dir') or item.get('provider') != 'AliyundriveOpen':
                    return False, f'{mount} 尚未正确挂载阿里云盘 Open，请检查当前挂载。'
                return True, f'阿里云盘 {mount} 连接正常。'
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return False, '阿里云盘连接失败，请检查授权或在 OpenList 查看挂载。'
        def downloader():
            try:
                qb = self.qb(10) if getattr(self.qb, '__func__', None) is App.qb else self.qb()
                categories = qb.json('GET', '/api/v2/torrents/categories')
                if not isinstance(categories, dict):
                    return False, '下载器分类或保存目录未完成，请重新自动配置下载器。'
                for name, path in [('cinema-movies', '/media/downloads/movies'), ('cinema-tv', '/media/downloads/tv-manual'), ('sonarr-tv', '/media/downloads/tv')]:
                    if categories.get(name, {}).get('savePath', '').rstrip('/') != path:
                        return False, '下载器分类或保存目录未完成，请重新自动配置下载器。'
                clients = client('prowlarr').json('GET', '/api/v1/downloadclient')
                if not isinstance(clients, list):
                    return False, '下载器的电影或独立剧集连接未完成，请重新自动配置下载器。'
                for name, category in [('Cinema qB', 'cinema-movies'), ('Cinema qB TV', 'cinema-tv')]:
                    if not managed_download_client(clients, name, category):
                        return False, '下载器的电影或独立剧集连接未完成，请重新自动配置下载器。'
                return True, '下载器登录与电影、独立剧集、追更分类正常。'
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return False, '下载器尚未配置或登录失败，请检查账号并重新自动配置。'
        def indexers():
            try:
                prowlarr = client('prowlarr')
                listed = prowlarr.json('GET', '/api/v1/indexer')
                health = prowlarr.json('GET', '/api/v1/health')
                if not isinstance(listed, list) or not isinstance(health, list):
                    return False, 'Prowlarr 返回了意外格式，请检查服务后重试。', 0
                enabled = [i for i in listed if isinstance(i, dict) and i.get('enable')]
                warnings = any('Indexer' in h.get('source', '') for h in health if isinstance(h, dict))
                if not enabled:
                    return False, '尚未添加并启用搜索站点，请点击配置 Indexer。', 0
                return not warnings, (f'{len(enabled)} 个站点已启用，但 Prowlarr 报告站点异常，请逐个 Test。' if warnings else f'{len(enabled)} 个搜索站点已启用。'), len(enabled)
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return False, 'Prowlarr 连接失败，请检查服务后配置搜索站点。', 0
        def television():
            try:
                sonarr, prowlarr = client('sonarr'), client('prowlarr')
                roots = sonarr.json('GET', '/api/v3/rootfolder')
                downloads = sonarr.json('GET', '/api/v3/downloadclient')
                apps = prowlarr.json('GET', '/api/v1/applications')
                synced = sonarr.json('GET', '/api/v3/indexer')
                if not all(isinstance(v, list) for v in (roots, downloads, apps, synced)):
                    return False, 'Sonarr 或同步连接返回了意外格式，请检查服务并重试。'
                problems = []
                if not any(r.get('path', '').rstrip('/') == '/media/library/tv' for r in roots): problems.append('电视剧目录')
                if not managed_download_client(downloads, 'Cinema qB', 'sonarr-tv', 'tvCategory'):
                    problems.append('Sonarr 下载器或追剧分类')
                targets = [a for a in apps if a.get('name') == 'Cinema Sonarr']
                target = targets[0] if len(targets) == 1 else {}
                fields = {f['name']: f.get('value') for f in target.get('fields', [])}
                if (target.get('syncLevel') != 'fullSync' or target.get('implementation') != 'Sonarr'
                        or any((fields.get(k) or '').rstrip('/') != BASE[name]
                               for k, name in [('baseUrl', 'sonarr'), ('prowlarrUrl', 'prowlarr')])):
                    problems.append('Prowlarr 同步目标')
                if not any(i.get('enableAutomaticSearch') for i in synced):
                    problems.append('自动补集')
                if not any(i.get('enableRss') for i in synced):
                    problems.append('RSS 持续追新')
                if problems:
                    manual = '已启用手动搜索。' if any(i.get('enableInteractiveSearch') for i in synced) else ''
                    return False, manual + '请核对' + '、'.join(problems) + '。自定义连接请在原生后台核实。'
                return True, '追剧连接、自动补集和 RSS 追新已配置。'
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return False, 'Sonarr 或同步连接不可用，请检查服务并重新自动配置。'
        def playback():
            try:
                info = client('emby').json('GET', '/System/Info/Public')
                if isinstance(info, dict) and info.get('Id'):
                    return True, '已连接服务器 A 的 Emby。'
            except (OSError, ValueError):
                pass
            return False, '无法核实服务器 A 的 Emby，请检查地址和两台服务器之间的连接。'
        checks = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {name: pool.submit(work) for name, work in [('cloud', cloud), ('downloader', downloader), ('indexers', indexers), ('television', television)]}
            if self.worker:
                futures['playback'] = pool.submit(playback)
            for name, future in futures.items():
                value = future.result()
                checks[name] = {'complete': value[0], 'message': value[1]}
                if name == 'indexers': count = value[2]
        try:
            settings = self.settings()
            days = settings.get('retention_days')
            valid = type(days) is int and 0 <= days <= 3650
        except (ValueError, OSError):
            settings, valid = {'retention_days': 7}, False
        checks['retention'] = {'complete': valid, 'message': ('保留时间已设置。' if valid else '保留时间无效，请填写 0–3650 天并保存。')}
        if not self.worker:
            initialized = (self.state / 'emby-defaults.applied').is_file()
            checks['metadata'] = {'complete': initialized, 'message': 'Emby 中文默认配置已初始化，后续可自行调整。' if initialized else 'Emby 默认配置未完成，请点击“应用推荐刮削设置”重试并查看原因。'}
        checks['uploader'] = self.uploader_status(config)
        if not valid: settings = {'retention_days': 7}
        cleanup = {'pending': 0, 'done': 0, 'last': None}
        dbpath = self.state / 'data/uploads.sqlite3'
        if dbpath.exists():
            with closing(sqlite3.connect(dbpath.resolve().as_uri() + '?mode=ro', uri=True)) as db, db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='cleanups'").fetchone():
                    cleanup.update(dict(db.execute('SELECT state, count(*) FROM cleanups GROUP BY state')))
                    cleanup['last'] = db.execute('SELECT max(finished_at) FROM cleanups').fetchone()[0]
                    reasons = {'cleanup_not_archived':'有视频或字幕缺少归档凭证，已保留本地文件', 'cleanup_unsupported_disc':'原盘保留本地，暂不自动清理',
                               'cleanup_source_changed':'文件在核验后有变化，已保留，请核对本地内容',
                               'cleanup_unarchived_media':'资源含无法自动归档的文件，已保留本地；需要时在任务页手动删除',
                               'cleanup_subtitle_mapping_missing':'字幕关联未能确认，保留本地', 'cleanup_waiting_for_stop':'等待下载器停止做种',
                               'cleanup_waiting_for_removal':'等待下载器删除任务', 'cleanup_waiting_for_files':'等待导入文件删除完成',
                               'remote_size_mismatch':'云端文件校验未通过，保留本地', 'remote_hash_mismatch':'云端校验不一致，保留本地'}
                    if 'reason' in {r[1] for r in db.execute('PRAGMA table_info(cleanups)')}:
                        cleanup['reasons'] = [reasons.get(r[0],'安全复核尚未通过，保留本地并自动复查') for r in db.execute("SELECT DISTINCT reason FROM cleanups WHERE state!='done' AND reason IS NOT NULL LIMIT 5")]
        return {'settings': settings, 'configured': checks['cloud']['complete'], 'cleanup': cleanup, 'cloud_mount': mount,
                'credentials': {'openlist': not checks['cloud']['complete'], 'qb': not checks['downloader']['complete']},
                'indexers': count, 'prowlarr_ok': checks['indexers']['complete'],
                'sonarr_ok': checks['television']['complete'], 'checks': checks}


class CinemaServer(ThreadingHTTPServer):
    app: App


class Handler(BaseHTTPRequestHandler):
    server_version = "Cinema"
    # Client socket timeout: a stalled or partial request must not pin a worker thread forever.
    timeout = 30

    def log_message(self, *args):
        pass  # Paths and API exceptions can contain private search terms or credentials.

    def reply(self, value, status=200, cookie=None, mime="application/json; charset=utf-8"):
        raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            if cookie:
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                self.send_header('Set-Cookie', 'cinema=; Max-Age=0; Path=/discover/; HttpOnly; SameSite=Strict' + secure)
                self.send_header("Set-Cookie", cookie + "; Path=/; HttpOnly; SameSite=Strict" + secure)
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def do_GET(self):
        self.handle_request()

    def redirect(self, location):
        try:
            self.send_response(302)
            self.send_header('Location', location)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def do_POST(self):
        self.handle_request()

    def login_peer(self):
        peer = self.client_address[0]
        forwarded = self.headers.get('X-Forwarded-For', '').rsplit(',', 1)[-1].strip()
        if forwarded:
            try:
                if ipaddress.ip_address(peer).is_loopback or peer in socket.gethostbyname_ex('gateway')[2]:
                    return str(ipaddress.ip_address(forwarded))
            except (ValueError, OSError):
                pass
        return peer

    def handle_request(self):
        app = self.server.app
        try:
            url = urlsplit(self.path)
            path = url.path.removeprefix("/discover")
            if self.command == "GET" and path in {"/", "/index.html", "/app.js", "/theme.js", "/paint.js", "/style.css"}:
                name = "index.html" if path == "/" else path[1:]
                mime = {"html": "text/html", "js": "text/javascript", "css": "text/css"}[name.split(".")[-1]]
                content = (STATIC / name).read_bytes()
                if app.worker and name == "index.html":
                    address = html.escape(app.origins["emby"], quote=True).encode()
                    content = content.replace(b'data-playback-url=""', b'data-playback-url="' + address + b'"')
                return self.reply(content, mime=mime + "; charset=utf-8")
            if not path.startswith("/api/"):
                return self.reply({"error": "页面不存在。"}, 404)
            body = {}
            if self.command == "POST":
                origin = self.headers.get("Origin", "")
                parsed = urlsplit(origin)
                if parsed.netloc != self.headers.get("Host") or parsed.scheme not in {"http", "https"}:
                    return self.reply({"error": "请求来源无效，请刷新页面。"}, 403)
                content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 16384:
                    raise ValueError("请求大小无效。")
                raw = self.rfile.read(size)
                if content_type == "application/json":
                    body = json.loads(raw)
                elif path == "/api/emby-web-login" and content_type == "application/x-www-form-urlencoded":
                    form = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=16)
                    body = {k: v[0] for k, v in form.items() if len(v) == 1}
                else:
                    raise ValueError("请求格式无效。")
                if not isinstance(body, dict):
                    raise ValueError("请求格式无效。")
            sid = session_cookie(self.headers.get("Cookie", ""))
            if self.command == "GET" and path in {"/api/landing", "/api/first-run"}:
                pending = not app.worker and onboarding.claim_pending(app)
                if path == "/api/landing":
                    return self.redirect("/discover/" if pending else "/web/index.html")
                if pending:
                    info = {"pending": True, "countries": onboarding.METADATA_COUNTRIES}
                    record = onboarding.owner_record(app)
                    if record.get("phase") == "binding" and record.get("metadata_country") in info["countries"]:
                        info["metadata_country"] = record["metadata_country"]
                    return self.reply(info)
                return self.reply({"pending": pending})
            if path == "/api/emby-web-login" and self.command == "POST" and not app.worker:
                query = {k.lower(): v for k, v in parse_qs(url.query, max_num_fields=32).items()}
                try:
                    result, new_sid = app.web_login(body, self.headers, query, self.login_peer(), sid)
                except APIError as error:
                    return self.reply({"error": "Emby 登录失败。"}, error.status)
                cookie = "cinema=" + new_sid if new_sid else "cinema=; Max-Age=0"
                return self.reply(result, cookie=cookie)
            if path in {"/api/first-run", "/api/login"} and self.command == "POST":
                if path == "/api/first-run":
                    with app.mutation:
                        if app.worker or not onboarding.claim_pending(app):
                            return self.reply({"error": "首次设置已关闭，请使用现有管理员账号登录。"}, 409)
                        try:
                            onboarding.claim_owner(app, body)
                        except PermissionError:
                            return self.reply({"error": "设置码无效，请使用安装器提供的首次设置链接。"}, 403)
                sid, session = app.login(body, self.login_peer())
                return self.reply({"csrf": session["csrf"], "username": session["username"]}, cookie="cinema=" + sid)
            if path == "/api/logout" and self.command == "POST":
                # Logout must work while Emby is down, so it skips the remote admin check.
                if not app.logout(sid, self.headers.get("X-CSRF-Token", "")):
                    return self.reply({"error": "会话校验失败，请刷新页面。"}, 403)
                return self.reply({}, cookie="cinema=; Max-Age=0")
            session = app.authenticate(sid)
            if self.command == "POST" and not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
                return self.reply({"error": "会话校验失败，请刷新页面。"}, 403)
            query = parse_qs(url.query)
            if self.command == "GET":
                if path == "/api/session":
                    return self.reply({"csrf": session["csrf"], "username": session["username"]})
                if path == '/api/admin-check':
                    return self.reply({})
                if path == "/api/metrics":
                    return self.reply({**app.metrics.read(), 'task_alerts':task_views.alerts(app.data, app.task_alerts)})
                if path == "/api/status":
                    result = app.status()
                    if not app.worker:
                        result['onboarding'] = onboarding.state(app, result['checks'])
                        result['native_unavailable'] = [key for key, (_, ticket) in
                                                        session.get('native_sessions', {}).copy().items() if not ticket]
                    return self.reply(result)
                if path == "/api/onboarding" and not app.worker:
                    return self.reply(onboarding.state(app))
                if path == "/api/search":
                    return self.reply(app.search(session, query.get("q", [""])[0], query.get("kind", ["movie"])[0]))
                if path == '/api/recommendations':
                    return self.reply(app.recommendations())
                if path == "/api/series":
                    sonarr = app.client("sonarr")
                    values = sonarr.json("GET", "/api/v3/series")
                    removed_tags = {t['id'] for t in sonarr.json('GET', '/api/v3/tag') if t['label'] == 'cinema-unfollowed'}
                    values = [v for v in values if not removed_tags.intersection(v.get('tags', []))]
                    localized = app.list_titles(session, values)
                    profiles = sonarr.json('GET', '/api/v3/releaseprofile')
                    records = app.version_records()
                    versions = {}
                    for v in values:
                        try:
                            versions[v['tvdbId']] = {'valid': True, 'fields': app.require_version(sonarr, v, profiles, records)['fields']}
                        except ValueError:
                            # 'missing': no rule chosen yet; 'invalid': the saved rule no longer matches Sonarr.
                            versions[v['tvdbId']] = {'valid': False, 'reason': 'invalid' if str(v['tvdbId']) in records else 'missing'}
                    counts = archived_counts(app.data/'uploads.sqlite3', [v.get('tvdbId') for v in values])
                    pending = read_requests(app.data)
                    with app.lock:
                        updating = any(v['tvdbId'] in app.title_jobs or v['tvdbId'] in app.localized
                                       and localized[v['tvdbId']]['title'] != app.localized[v['tvdbId']].get('title', localized[v['tvdbId']]['title'])
                                       for v in values)
                    return self.reply({"titles_pending": updating, "items": [{**{k: v.get(k) for k in ("id", "tvdbId", "year", "monitored", "nextAiring", "statistics", "seasons")}, **localized[v['tvdbId']], 'version': versions[v['tvdbId']], 'archived': counts.get(v['tvdbId'], 0), 'preparing': str(v['tvdbId']) in pending} for v in values]})
                if path == "/api/tasks":
                    limit = query.get('limit',['50'])[0]
                    if not re.fullmatch(r'[0-9]{1,2}',limit):
                        raise ValueError('请使用 1–50 的分页大小。')
                    return self.reply(app.tasks(session, scope=query.get('scope',[''])[0],
                                                target=query.get('id',[''])[0], cursor=query.get('cursor',[''])[0],
                                                limit=int(limit), expanded=set(query.get('open',[]))))
                if path == '/api/playbacks':
                    return self.reply(app.playbacks(session))
            elif path == '/api/preview-version':
                return self.reply(app.preview_release(session, body))
            else:
                with app.mutation:
                    if not app.worker and path == "/api/onboarding-account":
                        result = onboarding.account(app, session, body)
                        if result.get("reauthenticate"):
                            return self.reply(result, cookie="cinema=; Max-Age=0")
                        return self.reply(result)
                    if not app.worker and path == "/api/onboarding-cloud":
                        return self.reply(onboarding.cloud(app, session, body))
                    if not app.worker and path == "/api/onboarding-indexer":
                        return self.reply(onboarding.indexers(app))
                    if path == "/api/settings":
                        days = integer(body.get("retention_days"), 0, 3650)
                        with watch_lock(app.data):
                            private_write(app.state / "settings.json", json.dumps({"retention_days": days}))
                        return self.reply({"message": "清理设置已保存。"})
                    if path == "/api/configure":
                        return self.reply(app.configure(session, body))
                    if path == "/api/cloud-mounts":
                        return self.reply(app.cloud_mounts(session, body))
                    if path == "/api/cloud-mount":
                        return self.reply(app.cloud_mount(session, body))
                    if path == '/api/download-release':
                        return self.reply(app.download_release(session, body))
                    if path == "/api/follow":
                        return self.reply(app.follow(session, body))
                    if path == '/api/episodes':
                        return self.reply(app.episodes(session, body))
                    if path == '/api/download-episodes':
                        return self.reply(app.download_episodes(body))
                    if path == '/api/retry-upload':
                        return self.reply(app.retry_upload(body))
                    if path == '/api/task-action':
                        return self.reply(app.task_action(session,body))
                    if path == '/api/watch-session':
                        return self.reply(app.watch_session(session))
                    if path == '/api/metadata-defaults':
                        return self.reply(app.metadata_defaults(session))
                    if path == "/api/remove-series":
                        return self.reply(app.remove_series(body))
                    if path == "/api/monitor":
                        return self.reply(app.monitor_series(body))
                    if path == "/api/download":
                        return self.reply(app.download_release(session, {'release_id': body.get('id')}, 'movie'))
            self.reply({"error": "接口不存在。"}, 404)
        except (TaskScopeChanged, CurrentMountChanged) as error:
            self.reply({'error':str(error)}, 409)
        except SessionCheckUnavailable:
            self.reply({'error':'Emby 暂时无法验证会话，请稍后重试。'}, 503)
        except PermissionError:
            if path == '/api/admin-check':
                return self.redirect('/discover/')
            self.reply({"error": "会话已失效，请使用 Emby 管理员账号登录。"}, 401)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
            # Never echo upstream payloads: they may embed tokens or signed URLs.
            message = "操作未完成，请检查输入、服务登录或配置后重试。"
            if isinstance(error, ValueError) and not isinstance(error, APIError) and str(error).startswith(USER_ERROR_PREFIXES):
                message = str(error)
            self.reply({"error": message}, 400)
        except Exception as error:  # noqa: BLE001 - last resort for unexpected upstream shapes
            # Without this the worker thread dies and the browser reports a network failure.
            # Log only the exception class and API path; messages and queries can hold private data.
            endpoint = self.path.split("?", 1)[0]
            endpoint = endpoint if re.fullmatch(r"/discover/api/[a-z-]{1,40}", endpoint) else "-"
            print(f"portal {self.command} {endpoint} {type(error).__name__}", file=sys.stderr, flush=True)
            self.reply({"error": "服务处理请求时出错，请稍后重试；如反复出现，请查看 portal 日志。"}, 500)


if __name__ == "__main__":
    os.umask(0o077)
    server = CinemaServer(("0.0.0.0", 8097), Handler)
    server.app = App()
    if not server.app.worker:
        from portal.native_auth import start_native_auth
        start_native_auth(server.app)
    server.serve_forever()
