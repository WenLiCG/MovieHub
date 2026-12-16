"""Configure and refresh the two-container playback host's native STRM library."""
import argparse
import getpass
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from archive import SUBTITLES, VIDEO, cloud_mount
from configure import deployment_role, private_write
from integration import Client, emby_defaults
from portal.server import App

INDEX = "/cinema-strm"
LIBRARY = "/library/aliyun"
OPENLIST = "http://127.0.0.1:5244/openlist"
TOKEN = ROOT / "state/openlist-runtime/scan-token"


def strm_settings(mount):
    return {
        "paths": f"{mount}/Movies\n{mount}/TV", "siteUrl": "http://openlist:5244/openlist",
        "PathPrefix": "/d", "encodePath": True, "withSign": True, "withoutUrl": False,
        "SaveStrmToLocal": True, "SaveStrmLocalPath": LIBRARY, "SaveLocalMode": "update",
        "filterFileTypes": ",".join(sorted(ext[1:] for ext in VIDEO)),
        "downloadFileTypes": ",".join(sorted(ext[1:] for ext in SUBTITLES)),
        # v4.2.9 otherwise migrates the extension lists and adds remote .strm files.
        "Version": 5,
    }


def configure_index(ol, mount, create):
    mount = cloud_mount(mount)
    if mount.casefold() == INDEX:
        raise ValueError("云盘源目录与影院 STRM 挂载同名。")
    app = App()
    settings = strm_settings(mount)
    for path in settings["paths"].splitlines():
        item = app.ol(ol, "POST", "/api/fs/get", {"path": path})
        if not isinstance(item, dict) or not item.get("is_dir"):
            raise ValueError(f"请先确认 A 的 OpenList 可读 {path}。")
    stores = list(app.mount_pages(ol))
    matches = [s for s in stores if s["mount_path"].split(".balance", 1)[0].rstrip("/").casefold() == INDEX
               or s["mount_path"].casefold().startswith(INDEX + "/")]
    if not matches and create:
        if any(item["name"].casefold() == INDEX[1:] for item in app.mount_pages(ol, "/")):
            raise ValueError(f"OpenList 根目录已包含 {INDEX}，请检查现有存储。")
        app.ol(ol, "POST", "/api/admin/storage/create", {
            "mount_path": INDEX, "driver": "Strm", "addition": json.dumps(settings),
            "web_proxy": True, "webdav_policy": "use_proxy", "disabled": False,
        })
        return configure_index(ol, mount, create=False)
    if len(matches) == 1:
        store = matches[0]
        if store["mount_path"] == INDEX and store.get("driver") == "Strm" and not store.get("disabled"):
            addition = json.loads(store["addition"])
            if all(addition.get(key) == value for key, value in settings.items()):
                return
    raise ValueError(f"请在 A 的 OpenList 核对 {INDEX} 的驱动、源路径及本地保存设置。")


def scan(ol):
    progress = App.ol(ol, "GET", "/api/admin/scan/progress")
    if not isinstance(progress, dict) or type(progress.get("is_done")) is not bool:
        raise ValueError("OpenList 未返回有效的扫描状态。")
    if progress["is_done"]:
        App.ol(ol, "POST", "/api/admin/scan/start", {"path": INDEX, "limit": 2})


def library_ready(emby):
    folders = emby.json("GET", "/Library/VirtualFolders/Query")["Items"]
    return all(any(lib.get("CollectionType") == kind and LIBRARY + "/" + folder in lib["Locations"]
                   for lib in folders) for kind, folder in (("movies", "Movies"), ("tvshows", "TV")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true")
    mode.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    ol = Client(OPENLIST)
    if args.scan:
        ol.opener.addheaders = [("Authorization", TOKEN.read_text(encoding="utf-8").strip())]
        scan(ol)
        return
    if deployment_role(ROOT) != "playback":
        raise ValueError("此命令用于播放端 A。")
    saved = TOKEN.read_text(encoding="utf-8").strip() if TOKEN.is_file() else ""
    token = saved if args.verify else getpass.getpass("A 的 OpenList 管理 Token（留空沿用）: ").strip() or saved
    if not token or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
        raise ValueError("请用 setup 设置有效的 OpenList 管理 Token。")
    ol.opener.addheaders = [("Authorization", token)]
    mount = cloud_mount(input("A 的 OpenList 归档源挂载 [/aliyun]: ").strip() or "/aliyun")
    address = subprocess.check_output(["docker", "compose", "port", "emby", "8096"], text=True).strip()
    emby = Client("http://" + address)
    key = getpass.getpass("A 的 Emby API 密钥（仅本次使用）: ").strip()
    if not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise ValueError("需要 Emby API 密钥核对媒体库。")
    emby.opener.addheaders = [("X-Emby-Token", key)]
    ready = library_ready(emby)
    configure_index(ol, mount, create=not args.verify)
    if args.verify:
        if not ready:
            raise ValueError("Emby 电影或电视剧媒体库路径尚未接入。")
        print("已核对 A 的云端目录、STRM 驱动和 Emby 媒体库。")
    else:
        if not ready:
            emby_defaults(emby)
        private_write(TOKEN, token + "\n")
        print("已连接云盘和 Emby 媒体库。首次扫描会在启用定时器时启动。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"播放端设置未完成：{error}") from None
