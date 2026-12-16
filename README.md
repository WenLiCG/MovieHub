# Cinema · 私人影院

在自己的 Debian 服务器上搜索影片、管理下载和追剧，把完成的内容归档到阿里云盘，通过 Emby 观看。单机快速安装只需要输入**域名、管理员账号和密码**。

[快速安装](#快速安装) · [首次连接](#首次连接) · [日常管理](#日常管理) · [升级与恢复](#升级与恢复) · [双机部署](docs/SPLIT.md) · [发行包](https://github.com/WenLiCG/cinema/releases)

## 快速安装

适用于**全新单机**，默认安装到 `/opt/cinema`。已有实例请看[升级与恢复](#升级与恢复)。

1. 准备 Debian 12 或 13（amd64 / arm64），建议从 2 核、4 GB 内存起步。为下载、继续做种和云盘上传缓存预留空间。已在 Debian 12 amd64 上验证单机安装流程。
2. 将域名的 A 记录指向服务器。若有 AAAA 记录，也要指向可访问的服务器 IPv6。确认 80、443/TCP 可用，BT 入站使用 56881/TCP 和 UDP。保留 SSH 访问。
3. 使用 SSH 登录，在 **root 的 Bash 终端**中进入一个空目录，执行下面这条命令。它会下载固定版本的安装包和校验文件，校验通过后启动安装。

```bash
curl -fLsS --retry 3 --fail-early -O 'https://github.com/WenLiCG/cinema/releases/download/v1.0.0/cinema-quick-install.sh{,.sha256}' && sha256sum -c cinema-quick-install.sh.sha256 && bash cinema-quick-install.sh
```

若系统缺少 `curl`，先执行 `apt-get update && apt-get install -y curl ca-certificates`。普通用户可以将最后的 `bash cinema-quick-install.sh` 换成 `sudo bash cinema-quick-install.sh`。

| 终端提示 | 填写内容 |
| --- | --- |
| 影院域名 | 例如 `movie.example.com`，省略协议和路径 |
| 管理员账号 | 自选用户名，用于管理后台和 Emby |
| 管理员密码 | 输入一次，终端不显示字符 |

安装器检查端口、安装缺少的 Docker 依赖、启动九个服务、创建管理员和中文媒体库，并验证 HTTPS 登录入口。已有 Docker 需正常运行并提供 Compose v2。依赖、镜像和播放服务的构建需要联网。脚本不会修改 DNS、防火墙或清空已有数据。

请保留本次安装包。下载失败可从 [v1.0.0 发行页](https://github.com/WenLiCG/cinema/releases/tag/v1.0.0) 取得 `cinema-quick-install.sh` 和同名 `.sha256`，上传到服务器后执行 `sha256sum -c cinema-quick-install.sh.sha256 && bash cinema-quick-install.sh`。安装器会读取自身文件和终端输入，请勿使用 `curl | bash`。

## 首次连接

将示例域名换成自己的域名。打开 **`https://movie.example.com/discover/`**，用刚才创建的管理员账号登录。快速版无需领取设置码。

| 在「设置」中操作 | 预期结果 |
| --- | --- |
| 打开[授权页](https://api.oplist.org)，取得阿里云盘 Open 的 Refresh Token，填写后点击「连接并验证云盘」 | 验证挂载并配置下载、追剧和归档服务 |
| 打开 Prowlarr，在 Indexers 添加自己的站点，依次点击 Test、Save | 站点保存并启用 |
| 回到影院点击「验证已保存的站点」 | 确认搜索可用并核对 Sonarr 同步 |

云盘和 PT 站点需要各自授权。可以暂时跳过，稍后从设置页继续。未连接时上传器会等待配置，完整检查会报告未完成项。绑定完成后，在服务器执行以下检查。

```bash
cd /opt/cinema
sudo bash install.sh verify
```

检查涵盖云盘、下载器、搜索站点、追剧连接、本地保留时间、Emby 资料和上传服务。确认上传心跳最多需要 75 秒。建议再用一份有权使用的小视频验证下载、归档和播放，详见[完整流程验收](docs/SETUP.md)。

## 日常管理

| 入口 | 用途 |
| --- | --- |
| `/` | Emby 电影墙。普通观众使用各自的 Emby 账号，客户端服务器地址填完整 HTTPS 域名 |
| `/discover/` | 管理员找片、追剧、查看下载与归档、播放记录和设置 |
| `/search/`、`/sonarr/` | Prowlarr 搜索站点、Sonarr 追剧管理 |
| `/qb/`、`/openlist/` | qBittorrent 下载管理、OpenList 云盘挂载 |

同一浏览器登录管理后台后可直接打开四个原生管理入口。内部服务使用独立凭据。退出管理后台后，这些入口需要重新认证。

- 电影和独立剧集通过 **qBittorrent** 下载。加入追剧的剧集由 Sonarr 监控、补集和导入。只想下载某个版本时，选「下载此资源」即可。
- **上传器**先将文件放入隔离暂存区，校验完成后发布到 Movies 或 TV。单机版通过虚拟索引更新 Emby 的片库，视频默认由客户端直连云盘。直连失败时不会自动用 VPS 转发原片。
- **本地保留期默认 7 天**，设为 0 可关闭自动清理。自动清理需要先核验归档。移除追剧会保留文件和已开始的下载。手动删除前请确认目标是单个资源还是整个项目，参见[操作与数据边界](docs/DISCOVER.md)。

## 升级与恢复

在安装目录中运行以下命令。停止服务会保留配置、数据库和媒体。

| 操作 | 命令 |
| --- | --- |
| 查看容器状态 | `sudo bash install.sh status` |
| 停止本项目 | `sudo bash install.sh stop` |
| 启动已停止的单机容器 | `sudo docker compose --profile public start` |
| 查看上传器最近日志 | `sudo docker compose logs --tail=100 uploader` |

- **安装中断时**，核实 DNS、端口、磁盘和镜像下载后，用原安装包、原目录及原账号重试。已完成安装时重跑只检查服务、登录和 HTTPS，不重置密码。
- **升级时**，在部署目录之外解压新版本源码，进入新源码根目录执行 `sudo bash scripts/update_portal.sh /opt/cinema`。升级前检查备份空间。升级快照包含配置和数据库，不包含媒体。失败回滚恢复代码和应用镜像，数据库保留当前状态。详见[已有部署升级](docs/DISCOVER.md#更新已有部署)。
- **迁移时**，停机后保存完整安装目录，包括隐藏配置、`state/`、本机代理配置和需要保留的 `media/`。备份包含私人凭据，请妥善保管。避免两台上传器同时写入相同的成品目录。

## 其他安装方式

| 需求 | 使用方式 |
| --- | --- |
| 在网页创建管理员、选择资料地区 | 使用 `cinema-all-in-one.sh`，打开终端显示的首次设置链接。见[网页领取版](docs/NEW-VPS.md#2-网页领取版安装) |
| 播放与下载分开部署 | 同一个 `cinema-all-in-one.sh` 分别加 `--role playback` 和 `--role worker`。见[双机部署](docs/SPLIT.md) |
| 已有宿主 Caddy、指定安装路径或自动化输入 | 查看[新机部署说明](docs/NEW-VPS.md#单机快速安装) |
| 从完整源码快速安装 | 在新的源码目录执行 `sudo bash install.sh quick` |

## 构建与测试

使用 Python 3.11 或更高版本构建。两个安装器及各自的 SHA-256 校验文件生成到 `dist/`。

```bash
python3 scripts/build_all_in_one.py --quick
python3 scripts/build_all_in_one.py
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.cjs
for file in install.sh scripts/*.sh; do bash -n "$file"; done
```

安装 Playwright 和 Chrome 后，还可运行 `node tests/check_ui.cjs` 与 `node tests/independent-ui-flows.cjs`。浏览器回归使用模拟服务。真实站点和云盘需单独验收。

入口为 `install.sh` 和 `compose.yaml`，管理后台位于 `portal/`，归档与保留策略位于 `uploader/`，播放代理和上游补丁位于 `relay/`。第三方软件的固定版本、来源与许可见[来源清单](SOURCES.md)。
