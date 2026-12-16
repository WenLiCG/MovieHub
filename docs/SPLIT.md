# 把播放与下载上传部署到两台服务器

| 服务器 | 容器 | 本机保存的数据 |
| --- | --- | --- |
| A · `playback` | Emby、OpenList | Emby 用户、片库、OpenList 设置，以及指向已发布影片的 STRM 文件和字幕 |
| B · `worker` | Prowlarr、Sonarr、qBittorrent、uploader、OpenList、管理门户 | 下载和做种文件、上传缓存、队列、云盘写入凭据 |

B 通过本机 OpenList 上传、校验并发布到云盘的 `Movies` 和 `TV`。A 从这两个目录生成播放索引，观众始终连接 A 的原生 Emby。视频可能经 A 串流或转码，带宽和转码能力按实际客户端规划。两台服务器各自保存配置和数据库。[Emby STRM 说明](https://emby.media/support/articles/Strm-Files.html)

## 1. 安装 A 并建立播放入口

两台服务器均使用 Debian 12/13。在源码目录运行 `python scripts/build_all_in_one.py`，把 `dist/cinema-all-in-one.sh` 和同名 `.sha256` 复制到两台服务器。分别先执行 `sha256sum -c cinema-all-in-one.sh.sha256`。下文以默认安装目录 `/opt/cinema` 为例。

```bash
# A，安装两个播放容器
sudo bash cinema-all-in-one.sh --role playback
```

从管理电脑打开 SSH 隧道，将示例中的 `user@A` 换成实际 SSH 目标。

```bash
ssh -NT -L 127.0.0.1:8096:127.0.0.1:8096 -L 127.0.0.1:15244:127.0.0.1:5244 user@A
```

打开 `http://127.0.0.1:8096` 完成 Emby 首次向导并设置管理员密码，媒体库可以留到第 4 步创建。在 `http://127.0.0.1:15244/openlist/` 初始化 A 的 OpenList 管理员。

B 的管理门户需要访问 A 的 Emby 来验证管理员身份。可以将已有 HTTPS 反向代理指向 A 的 `127.0.0.1:8096`，或者通过两台服务器之间的私网/VPN 连接。使用私网时，在 A 的 `/opt/cinema/.env` 加上下面一行，改为 **A 已分配的私网 IPv4 地址**，随后在该目录再次运行 `sudo bash install.sh install`。

```dotenv
CINEMA_EMBY_BIND=10.20.0.1
```

此时 Emby 的宿主监听地址变为 `10.20.0.1:8096`。观众和管理电脑可通过 VPN 访问此地址，也可把上面 SSH 命令中 Emby 的转发目标从 `127.0.0.1:8096` 改为 `10.20.0.1:8096`。只向需要访问 Emby 的客户端和 B 开放该入口。

## 2. 安装 B 并设置下载上传

```bash
# B，安装时输入上一步的 A 地址，例如 https://cinema.example.com 或 http://10.20.0.1:8096
sudo bash cinema-all-in-one.sh --role worker
```

输入的地址要同时能从 B 的门户容器和管理员浏览器访问。门户用它验证 A 的 Emby 管理员账号，“去看片”也会打开该地址。A 离线时，B 已配置的下载、做种和上传任务继续运行，管理员仍可通过隧道使用 B 的原生管理界面。

从管理电脑另外打开一个 SSH 隧道。

```bash
ssh -NT -L 127.0.0.1:8097:127.0.0.1:8097 -L 127.0.0.1:5244:127.0.0.1:5244 -L 127.0.0.1:9696:127.0.0.1:9696 -L 127.0.0.1:8989:127.0.0.1:8989 -L 127.0.0.1:8080:127.0.0.1:8080 user@B
```

B 没有单机首次领取链接。请通过上面的隧道逐项初始化。

1. 访问 `http://127.0.0.1:5244/openlist/`，按 OpenList 向导完成管理员设置。
2. 访问 `http://127.0.0.1:9696/search/` 和 `http://127.0.0.1:8989/sonarr/`，分别完成 Prowlarr 与 Sonarr 原生账号及认证设置。
3. 访问 `http://127.0.0.1:8080/`，完成 qB 登录并保存正式凭据。临时密码获取方式见[手工接线说明](SETUP.md)。
4. 打开 `http://127.0.0.1:8097/discover/`，使用 A 的 Emby 管理员账号登录。进入“设置”，在 B 的 OpenList 启用阿里云盘 Open 挂载，例如 `/aliyun`，执行“核验当前挂载”。这会准备并核对 `Movies`、`TV` 和 `.cinema-upload` 三个云端目录。继续“配置下载器与追剧”，添加搜索站点。BT 入站端口在 B，为 56881/TCP 和 UDP。

## 3. 让 A 读到 B 发布的成品

一种接法是在 A 的 OpenList 新建 **OpenList 驱动**，通过私网或受信任的 HTTPS 读取 B 的归档。这样只需在 B 授权一次阿里云盘。B 的 OpenList 需要在观影时在线。

1. 在 B 的 OpenList 新建普通账号，将基本路径限定为 B 的归档挂载（如 `/aliyun`），使用默认的只读权限，保持游客禁用。B 的 uploader 使用自己的管理凭据。
2. 将 B 的 OpenList 入口提供给 A。已有反代可以转发到 B 的 `127.0.0.1:5244/openlist/`。如果使用私网，亦可在 B 的 `/opt/cinema/compose.override.yaml` 增加下面的映射，在 B 的 `.env` 将 `COMPOSE_FILE` 改为 `compose.worker.yaml:compose.override.yaml`，然后在该目录执行 `sudo bash install.sh install`。示例 IP 要替换为 B 已配置的 VPN 地址，并将私网端口的访问来源限定为 A。

   ```yaml
   services:
     openlist:
       ports:
         - "10.20.0.2:5244:5244"
   ```

3. 在 A 的 OpenList 添加 OpenList 驱动。挂载路径填 `/aliyun`，服务地址填 B 的入口，例如 `http://10.20.0.2:5244/openlist`，填入上一步的普通读取账号。该账号已限定基本路径，所以根文件夹路径填 `/`。保存后，在 A 的 OpenList 中打开 `/aliyun/Movies`、`/aliyun/TV` 确认目录可读。按驱动及上游设置，读取视频时也可能使用 B 的带宽。[OpenList 远程挂载说明](https://doc.oplist.org/guide/drivers/openlist)

如果 A 已有可独立读取同一成品目录的存储，可以直接作为 A 的源挂载。这种接法允许 B 停机后继续播放已发布的影片。应按存储提供方允许的账号和网络方式授权，尤其注意阿里云盘 Open 的多 IP 限制。两端的 OpenList 数据库、管理 Token 和刷新令牌各自管理。[阿里云盘 Open 驱动说明](https://doc.oplist.org/guide/drivers/aliyundrive_open)

## 4. 建立片库并验收

在 A 的 Emby 管理面板创建一个用于设置的 API 密钥。在 A 的安装目录执行下列命令，按提示输入 **A** 的 OpenList 管理 Token、A 上的源挂载路径和 Emby API 密钥。Emby 密钥只用于本次操作。

```bash
cd /opt/cinema
sudo bash install.sh setup
sudo bash install.sh verify
```

A 建立 `/cinema-strm` 驱动以及电影、电视剧媒体库。OpenList 生成带签名的 STRM 并保存匹配类型的字幕，Emby 只读挂载索引目录。A 的 systemd 定时器在首次接线后立即请求一次扫描，此后每 10 分钟检查一次。A 的 verify 核对接线与扫描请求，实际播放仍需在客户端验证。媒体库路径固定为 `/library/aliyun/Movies`、`/library/aliyun/TV`，即使 A 的 OpenList 源挂载名称不同也使用这两个本地路径。保留 Emby 的媒体库扫描计划。OpenList 更新索引时保留已存在的文件，云端删除的旧条目可在核对后由管理员清理。[OpenList STRM 驱动说明](https://doc.oplist.org/guide/drivers/strm)

在 B 的安装目录执行 `sudo bash install.sh verify`，查看站点、下载器、归档挂载、A 的连接以及上传心跳。要验收真实链路，在 B 下载一段有权使用的小视频，等待任务显示已发布。在 A 的片库里打开同一视频，播放并拖动进度条。首次建库时也可以在 A 的 Emby 中手动扫描媒体库。

两端都可用 `sudo bash install.sh status` 查看本机服务，`stop` 停止本机，`install` 重新启动并沿用已存角色。源码安装等价命令是 `sudo bash install.sh install playback` 和 `sudo bash install.sh install worker`。已有单机实例继续使用单机角色。要在同一台机器上改用其他角色，需要新的部署目录。
