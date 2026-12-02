# miair-new

小米音箱（小爱）/ 小爱触屏音箱 → **AirPlay + DLNA 接收器** —— 本地 Docker 自托管版，带 Web 管理界面。

手机控制中心隔空播放、或用网易云 / QQ 音乐的「投放到设备」，声音就从音箱出来。不用刷固件，不动音箱本身。

> 核心结论与交互方式来自 [madrays/trackferry](https://github.com/madrays/trackferry)（给音箱完整文件、原生暂停、以真实拉流判定成功），
> 产品形态参考 [deerwan/miair-next](https://github.com/deerwan/miair-next)。代码是重写的，没有复制上游源码，详见 [致谢](#-致谢)。

---

## ✨ 功能特性

- **一句话原理**：给音箱的永远是「完整 mp3 文件」，不给直播流。小爱 ROM 里的播放器是文件播放器，拿到 `Content-Length` 正确、支持 Range、会正常 EOF 的 mp3 就稳；拿到 chunked 无限流就会报「播放失败，请换一个试试」
- **AirPlay 接收**：每台音箱一个 `shairport-sync` 实例，iPhone / iPad / Mac 在控制中心里直接能看到并投放
- **DLNA DMR（MediaRenderer）**：自带 SSDP 发现 + SOAP `AVTransport` / `RenderingControl` / `ConnectionManager` + GENA 事件，手机上的 DLNA 控制点能发现设备、投放、**暂停、继续、拖进度、调音量**
- **暂停与续播**：优先用音箱自己的 `player_play_operation pause`，位置由它记住、恢复时原位接上；固件不认这条指令才退到「停止 + 按 MP3 帧边界裁剪重推」。DLNA 的暂停由控制点显式下发，网页按钮走同一条路径
- **被打断后自动续播**：小爱播天气预报 / 整点报时 / 响闹钟会抢走播放器。轮询音箱状态发现它没在放了 → 记住断点 → 等它说完 → 从断点接上，不用手动点继续
- **小米账号登录**：扫码登录（推荐）与账号密码登录两种，登录态持久化，容器重启自动恢复
- **多音箱**：任意台小爱，逐台添加 / 改名 / 单独设段长 / 音量 / 停播；DLNA 里按名字区分
- **Web 管理界面**：账号密码登录（失败 5 次锁 2 分钟）、亮 / 暗主题、手机单列布局
- **每台音箱两个开关**：卡片上直接开 / 关 AirPlay 和 DLNA，不必改配置、不用重启；关掉的音箱不在手机里出现，但云端登录和播放能力都还在
- **设置页（可改参数）**：对外地址、两个总开关、段长 / 码率、暂停判定、打断续播都放到网页里，存在 SQLite 里并覆盖 compose 里的同名环境变量；标「立即生效」的改完就用，标「重启后生效」的才需要重启容器
- **管理员账号由编排指定**：没有内置默认账号，`.env` 里不填就起不来；账号建好后可在网页里改用户名和密码，改完其它设备上的会话立即失效
- **数据全在本地**：SQLite + 小米登录态 + 临时分段都在 `./data`，备份这个目录就等于备份全部状态

## 🖼️ 界面预览

| 登录页 | 音箱页（亮） | 音箱页（暗） |
| --- | --- | --- |
| ![登录页](docs/screenshots/login.png) | ![音箱页-亮](docs/screenshots/speakers-light.png) | ![音箱页-暗](docs/screenshots/speakers-dark.png) |
| 账号密码由编排时设置 | 每台一张卡：AirPlay / DLNA 开关与状态、进度、音量、暂停 / 继续 / 停止 | 跟随系统主题 |

| 设置页 | 系统状态与实时日志 | 暂停中 |
| --- | --- | --- |
| ![设置页](docs/screenshots/settings.png) | ![系统状态](docs/screenshots/system.png) | ![暂停状态](docs/screenshots/state-paused.png) |
| 分组表单，标了「立即生效」的改完就用 | 自检 ffmpeg / shairport-sync / 端口 / SSDP，日志不用进容器看 | 原生暂停，继续时原位接上 |

> 截图里的 `192.168.23.250` 就是部署机的局域网 IP，也就是下面 `MIAIR_PUBLIC_HOST` 要填的值。

## 🚀 快速开始（Docker Compose）

镜像已通过 GitHub Actions 自动构建并发布到 GitHub Container Registry（公开可见），**拉取即用，无需在服务器上构建**：

```yaml
services:
  miair-new:
    image: ghcr.io/ranqingwen/miair-new:latest   # 想自己编译就换成 build: .
    container_name: miair-new
    restart: unless-stopped
    network_mode: host           # ⚠️ 必须：AirPlay 靠 mDNS、DLNA 靠 SSDP，bridge 不转发组播
    init: true                   # 回收 ffmpeg / shairport-sync 子进程
    stop_grace_period: 20s       # 留时间发 ssdp:byebye、给音箱发 stop
    environment:
      - MIAIR_ADMIN_USER=yourname              # ⚠️ 后台登录用户名，首次启动必填
      - MIAIR_ADMIN_PASSWORD=换成你的密码        # ⚠️ 至少 8 位，首次启动必填
      - MIAIR_PUBLIC_HOST=192.168.23.250       # 和音箱同网段的宿主 IP，换机器要改
      - TZ=Asia/Shanghai
    volumes:
      - ./data:/data             # 数据库、小米登录态、临时分段都在这
```

```bash
docker compose up -d           # 拉镜像并启动，几十秒
```

之后更新只要 `docker compose pull && docker compose up -d`。

打开 `http://<宿主IP>:8090`，用上面设的账号密码登录。**首次进入按顺序做四件事**：

1. **小米账号** → 扫码登录（米家 App 扫一下就行，比输密码稳）
2. **音箱** → 添加音箱（会自动列出账号下的小爱设备）
3. 点该音箱的 **测试音**，能听到 10 秒 440Hz「嘟——」就说明推送链路通了
4. 看卡片上的 **AirPlay / DLNA 两个开关**：不需要的那一路直接关掉，手机里就不会再出现这台音箱；要用的保持打开即可

然后在手机 / 电脑上：

- **AirPlay**：控制中心 → 隔空播放 → 选音箱名
- **DLNA**：网易云音乐 / QQ 音乐 / BubbleUPnP 的「投放到设备」→ 选同名设备

### 本地构建（改了代码 / 想自己编译 shairport-sync）

```bash
git clone https://github.com/ranqingwen/miair-new.git
cd miair-new
cp .env.example .env          # 填好 MIAIR_ADMIN_USER / MIAIR_ADMIN_PASSWORD
docker compose up -d --build  # 首次构建 1~3 分钟
```

把 compose 里的 `image:` 换成 `build: .` 就是本地构建，效果和镜像一样。没有 git 也可以把整个目录打包上传到服务器解压，在目录内执行同样的命令（可视化工具里选该路径创建编排同理，`build: .` 需要构建上下文）。

compose 默认 `BUILD_SHAIRPORT=1`：构建时从源码编译 `shairport-sync`，一次拿到三样东西——stdout 后端、型号补丁（AirPlay 报 `Xiaomi L15A` 而不是 ShairportSync）、内置 mDNS 兜底（容器里 avahi 起不来也能广播）。多花 2~3 分钟。

### 直接拉镜像（不想本地构建）

GHCR 上的镜像同样用 `BUILD_SHAIRPORT=1` 构建，三样东西全都有。把 compose 里的 `image:` 换成 `ghcr.io/ranqingwen/miair-new:latest` 并注释掉整个 `build:` 块，然后：

```bash
docker compose pull && docker compose up -d --force-recreate
```

首次拉取报 `denied` 的话：GitHub 仓库右侧 Packages → miair-new → Package settings → Change visibility → Public（新推的镜像默认私有）；或在部署机上 `docker login ghcr.io`。

## 🧩 更多部署方式（NAS / 可视化工具 / 命令行通用）

只要环境里有 Docker（或 Docker Compose），把上面的 yaml 存成 `docker-compose.yml`、改好账号密码即可：

- **命令行**：`docker compose up -d`
- **群晖 Container Manager**：控制面板 → 终端机开 SSH → 项目放到 `/volume1/docker/miair-new` → `sudo docker compose up -d`。host 网络在群晖上正常工作
- **威联通 Container Station**：用「应用程序 → 创建」粘贴 compose，或 SSH 进去执行
- **unRAID / TrueNAS**：Docker 页面里以 Compose 方式添加，注意开 `--network host`
- **树莓派 4/5**：镜像已含 arm64，直接拉取即可；本地构建首次 3~5 分钟。AirPlay 的 mDNS 依赖容器内 avahi，保持 `MIAIR_MDNS=1`
- **其他可视化容器工具**：用「自定义 compose / 编排」功能粘贴部署
- **1Panel（Debian / Ubuntu）**：容器 → 编排 → 创建编排，粘贴 compose 全文，在下方「环境变量」里填账号密码（`MIAIR_PUBLIC_HOST` compose 里已经写死成 `192.168.23.250`，换机器记得改）；项目目录建议放到 `/opt/1panel/apps/miair-new`（这样 `./data` 就在 1Panel 的数据盘上）。启动后到「主机 → 防火墙」放行 **8091/tcp、8200/tcp、1900/udp、5353/udp**，否则音箱拉不到段文件、手机也发现不了设备

**裸 docker（不用 compose）**：

```bash
docker run -d --name miair-new \
  --network host --init --restart unless-stopped \
  -e MIAIR_ADMIN_USER=yourname \
  -e MIAIR_ADMIN_PASSWORD='换成你的密码' \
  -e MIAIR_PUBLIC_HOST=192.168.23.250 \
  -v "$PWD/data:/data" \
  ghcr.io/ranqingwen/miair-new:latest
```

自己编译的话把最后一行换成 `miair-new:latest`，前面先 `docker build -t miair-new:latest .`。

**为什么一定要 host 网络**

| 功能 | 依赖 | bridge 网络下的结果 |
| --- | --- | --- |
| iPhone 发现 AirPlay 设备 | mDNS（5353/udp 组播） | 手机里永远看不到设备 |
| 手机发现 DLNA 设备 | SSDP（1900/udp 组播） | 控制点搜不到设备 |
| 音箱来拉段文件 | 8091/tcp 直连 | 映射端口能通，但必须写死 `MIAIR_PUBLIC_HOST` |

Docker 的 bridge 默认不转发组播，也不做 mDNS 反射，所以 Linux / 群晖 / 树莓派 / unRAID 一律用 host。

> Docker Desktop（Mac / Windows）的 host 模式同样不给组播，只能用「网页 → 播放直链 / 测试音」的降级玩法：那是我们主动把 URL 推给音箱，不需要发现。compose 文件末尾留了 bridge 版的注释。

## ⚙️ 配置说明

### 环境变量（`.env` / `docker-compose.yml`）

这里的值是**首次启动的默认值**；下面这些项在网页「设置」页里改过之后，以设置页存的值为准（见下一节）。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MIAIR_ADMIN_USER` | 无 | **首次启动必填**，后台登录用户名（2~32 位，字母数字 `_ . - @`） |
| `MIAIR_ADMIN_PASSWORD` | 无 | **首次启动必填**，至少 8 位。建库后这两项就不再生效，改密码用网页 |
| `MIAIR_PUBLIC_HOST` | `192.168.23.250`（compose 里写死） | **本机局域网 IP**（音箱/手机要能直连它），如 `192.168.23.250`。不是公网映射地址，也不是 Docker 的 `172.x`。默认值按本项目部署机写好，**换机器 / 换网段必须改**；留空才会退回自动探测（有 WSL / VPN / docker0 时会探错） |
| `MIAIR_PORT` | `8090` | 网页后台端口 |
| `MIAIR_STREAM_PORT` | `8091` | 段文件服务端口，**音箱要能直连，防火墙必须放行** |
| `MIAIR_DLNA_PORT` | `8200` | DLNA 描述 / 控制 / 事件端口 |
| `MIAIR_DLNA_SSDP_PORT` | `1900` | SSDP 发现端口，被其它 UPnP 服务占用时才改 |
| `MIAIR_CHUNK_SECONDS` | `20` | 每段秒数：越小延迟越低、切段越频繁；音箱对长段更稳 |
| `MIAIR_FIRST_CHUNK_SECONDS` | `3` | 首段与恢复后第一段时长，决定「多久出声」 |
| `MIAIR_MP3_BITRATE` | `160k` | 编码码率 |
| `MIAIR_MAX_STORAGE_MB` | `512` | 临时分段占用上限，超了清旧段 |
| `MIAIR_PAUSE_NATIVE` | `1` | 优先让音箱原生暂停；`0` = 一律停止 + 重推 |
| `MIAIR_PAUSE_IDLE_SEC` | `0.8` | AirPlay 完全断流多少秒判定为暂停 |
| `MIAIR_PAUSE_SILENCE_SEC` | `2.0` | AirPlay 持续静音多少秒判定为暂停；`0` = 关掉自动暂停 |
| `MIAIR_PAUSE_REWIND_SEC` | `1.0` | 重推方案恢复时往回退一点，抵消缓冲误差 |
| `MIAIR_PAUSE_MAX_SEC` | `1800` | 暂停超过这么久先放掉音箱（位置仍记着） |
| `MIAIR_INTERRUPT_RESUME` | `1` | 被打断（小爱播报/整点报时/闹钟）后自动从断点续播 |
| `MIAIR_INTERRUPT_POLL_SEC` | `1.5` | 问一次音箱状态的间隔 |
| `MIAIR_INTERRUPT_CONFIRM` | `2` | 连续读到几次「没在播」才判定为打断 |
| `MIAIR_INTERRUPT_WAIT_SEC` | `5.0` | 判定后先等多久再续（按它说话的长度估） |
| `MIAIR_INTERRUPT_RETRY_GAP` | `5.0` | 续不上时隔多久重试 |
| `MIAIR_INTERRUPT_RETRIES` | `6` | 最多重试几次 |
| `MIAIR_INTERRUPT_MAX_WAIT` | `180` | 总等待上限，超了就停手保持暂停 |
| `MIAIR_AIRPLAY` | `1` | 是否启用 AirPlay 接收 |
| `MIAIR_SHAIRPORT_BIN` | `shairport-sync` | shairport-sync 可执行文件路径 |
| `MIAIR_DLNA` | `1` | 是否启用 DLNA DMR |
| `MIAIR_DLNA_NAME_SUFFIX` | 空 | DLNA 名字后缀。留空 = 与 AirPlay 同名（MA 里合成一台）；填 `DLNA` = 名字变成「客厅音响 DLNA」并且**换新 UDN**，控制点里是独立的一台 |
| `MIAIR_MDNS` | `1` | 容器内起 dbus + avahi（AirPlay 广播依赖）。宿主已跑 avahi 时，把 `/run/dbus` 挂进容器让它复用宿主的 avahi，或 `BUILD_SHAIRPORT=1` 用镜像内置 mDNS |
| `MIAIR_SECRET` | 自动生成 | 会话签名密钥，留空则首次启动写入 `./data/secret` |
| `BUILD_SHAIRPORT` | `1` | 构建时从源码编译 shairport-sync（stdout 后端 + 型号补丁 + 内置 mDNS 兜底）；改 `0` 用发行版包，省构建时间但型号显示 ShairportSync、且必须能起 avahi |

### 网页里的配置项

| 位置 | 说明 |
| --- | --- |
| 小米账号 | 扫码登录（推荐）或账号密码登录；登录态存在 `data/mi.token`，重启自动恢复 |
| 音箱 → 添加 | 从账号下的设备列表里选，可改名；「播放接口」可选 `music`（`player_play_music`）或 `url`（`player_play_url`），后者对部分型号更兼容 |
| 音箱 → AirPlay 开关 | 开 = 为这台音箱拉起 `shairport-sync`，手机会在隔空播放里看到它；关 = 停掉这个实例。每台独立 |
| 音箱 → DLNA 开关 | 开 = 把这个音箱注册成 DLNA 渲染器并进 SSDP 通告表；关 = 从通告表里摘掉，控制点里就看不到它。每台独立 |
| 音箱 → 段长 / 音量 | 段长单台覆盖全局 `MIAIR_CHUNK_SECONDS`，卡顿或报「播放失败」时先调到 30s 以上；音量直接调小米音箱，不走 DLNA 也能调 |
| 音箱 → 测试音 / 播放 | 测试音是本地生成的 10 秒正弦音；「播放」可以填任意音频 URL 或宿主上的本地路径 |
| 音箱 → DLNA 描述地址 | 「更多设置」里可复制 `…/dlna/<id>/desc.xml`，给不支持自动发现的控制点手动添加 |
| 设置 → 网络 | 对外地址（`public_host`）。改完标「重启后生效」，因为段文件 URL 已经发给过音箱 |
| 设置 → 服务开关 | AirPlay 总开关、DLNA 总开关、DLNA 名称后缀。总开关关掉后所有音箱都不再对外提供服务，单台开关的状态会保留；后缀决定 DLNA 在控制点里是一台独立设备（填了）还是与 AirPlay 同名的同一台（留空），保存即生效 |
| 设置 → 输出 | 默认每段时长、首段时长、MP3 码率。只影响**新开的播放会话 / 新加的音箱**，不动正在播的那一路 |
| 设置 → 播放与暂停 | 是否优先用原生暂停、静音判定秒数、暂停最长挂起时间 |
| 系统状态 → 清空旧设备 | 关掉 DLNA 后控制点里还挂着旧设备时点它：给最近下线的那几台补发三遍 `ssdp:byebye`，不用重启 Music Assistant |
| 设置 → 打断续播 | 被打断后是否自动接上、等它说完的秒数、最多重试次数 |
| 账号安全 | 改用户名 / 密码；改完其它设备上的登录会话立即失效 |

> 设置页的值存在 `data/miair.db` 里，**优先级高于 compose / `.env` 的同名变量**：改过之后，再改 `.env` 不会覆盖它，得在设置页「恢复默认」才会退回环境变量的值。账号密码和端口不在设置页里——那两类改错了会把自己关在门外。

## 🎛️ 使用说明

### AirPlay

音箱卡片上把 **AirPlay** 开关打开，会为它拉起一个 `shairport-sync` 实例（端口从 7100 起）。手机控制中心里出现对应名称即可投放；关掉开关就停掉这个实例，手机里立即消失。每台音箱各自一份，互不影响。

`shairport-sync` 的 stdout 后端是可选编译项，compose 和 GHCR 镜像都默认从源码编译（`BUILD_SHAIRPORT=1`）确保带上；只有你自己改成 `BUILD_SHAIRPORT=0` 用发行版包且缺后端时，「系统状态」页才会标红并给出重建命令。

### DLNA

每台音箱卡片上都有独立的 **DLNA** 开关：打开时注册成 **DLNA MediaRenderer（DMR）** 并进入 SSDP 通告表，关掉就从通告表里摘掉、控制点里看不到它。设置页还有一个 DLNA **总开关**，关掉等于一次性停掉所有音箱的 DLNA（单台开关的状态会记着，总开关重新打开就恢复）。

**怎么用**

1. 手机和主机在同一网段（不要开 AP 隔离）
2. 打开支持投放的 App：网易云音乐、QQ 音乐、BubbleUPnP、Windows 媒体播放器
3. 选「投放到设备 / Cast」→ 选中 `<音箱名>`（可用设置页的「DLNA 名称后缀」加后缀，例如「客厅音响 (DLNA)」）
4. 播放、暂停、继续、停止、拖进度、调音量都由控制点直接控制

**实现了什么**

| 能力 | 说明 |
| --- | --- |
| SSDP 发现 | 监听 1900，响应 `M-SEARCH`；每台音箱三个通告目标（rootdevice / uuid / MediaRenderer:1），每 5 分钟发一次 `ssdp:alive`，退出发 `byebye` |
| 设备描述 | `/dlna/<id>/desc.xml`，含 `DMR-1.50` 标记与三个服务 |
| AVTransport | `SetAVTransportURI` / `Play` / `Pause` / `Stop` / `Seek` / `GetTransportInfo` / `GetPositionInfo` / `GetMediaInfo` |
| RenderingControl | `GetVolume` / `SetVolume` / `GetMute`，音量映射到小米音箱 |
| ConnectionManager | `GetProtocolInfo`（Sink 声明 mp3 / aac / flac / wav / ogg…） |
| GENA 事件 | `SUBSCRIBE` / `UNSUBSCRIBE` + `LastChange` 推送（播放中每 2 秒推一次进度） |

**Seek 是真的**：文件式推送让「从某个位置切一段新文件」成为可能。拖动进度时会关掉当前会话，用 `ffmpeg -ss <秒>` 从新位置重新拉流，再走同一条推送链路。所以拖进度会有 1~2 秒的重新起步，不是假的进度条。

### 暂停（DLNA 和 AirPlay 都能，机制不同）

音箱拿到的是「一个 mp3 文件」，播放器按暂停它并不知道，所以要自己做。**DLNA 与 AirPlay 的判定方式不同**：

- **DLNA：能暂停，而且是显式的。** 控制点发的是标准 `SOAP Pause`，不用猜。收到后先停掉 ffmpeg 拉流（不空转、不再产生新段），把编码器里不足一段的帧封成尾段排队，再让音箱暂停，同时把传输状态切到 `PAUSED_PLAYBACK` 并通过 GENA 通知控制点——控制点上的按钮会跟着变。继续时发 `SOAP Play`，从冻住的位置原位接上，并重新从断点拉流，不会重复也不会丢一秒。
- **DLNA 也能从网页暂停。** 网页卡片上的「暂停 / 继续」对 DLNA 会话走的是**同一条**路径（`renderer.pause()`），所以两边状态不会打架：网页点了暂停，手机上的控制点也会显示已暂停。
- **AirPlay：只能猜。** 播放器按暂停不会通知我们。`shairport-sync` 暂停后要么**一个字节都不再输出**，要么**持续送全零静音**，两者都盯：断流超过 `MIAIR_PAUSE_IDLE_SEC`（0.8s）或连续静音超过 `MIAIR_PAUSE_SILENCE_SEC`（2s）就认定暂停。

认定之后分两级，和 trackferry 一样**优先用音箱自己的暂停**：

**一级：原生暂停（默认）**
发 `player_play_operation` 的 `{"action":"pause","media":"app_ios"}`，音箱停在原地，位置由它记住；恢复时发 `play` 原样接上。不重下载、不重编码、没有静音缝。因为存在「应了暂停照放」的固件，下发后 0.35 秒会回查 `player_get_play_status`，不信它就再喊一次，两次都不认才降级。

**二级：停止 + 裁剪重推（固件不认 pause 时）**
封尾段 → 停推送 → `stop` 音箱 → 记住「正在播的段 + 已播秒数」；恢复时按 MP3 帧边界裁掉已播部分、往回退 `MIAIR_PAUSE_REWIND_SEC`，生成 `resume-NN.mp3` 先推，再推没推完的段。

### 被打断后自动续播（`MIAIR_INTERRUPT_RESUME`，默认开）

小爱会自己说话：整点报时、播天气预报、响闹钟、回你一句话——这期间播放器被它抢走，歌就断了。trackferry 会在打断后接着放，这里也做了一样的事，但判定方式必须换一个：

**为什么不能沿用「静音/断流」的判定**：AirPlay 的播放器被抢走时，手机毫无察觉，还在照常送 PCM。输入侧一切正常（没有静音、也没有断流），只有问音箱才知道它已经不在放我们的歌了。所以要**轮询 `player_get_play_status`**：

1. 每 `MIAIR_INTERRUPT_POLL_SEC`（默认 1.5s）问一次音箱；连续 `MIAIR_INTERRUPT_CONFIRM`（默认 2）次都回「没在播」才动手，躲开切段瞬间的中间态
2. 立刻把推送时钟冻住、把正在播的段和待推队列收进「续播计划」，网页标签变成**「被打断·等续播」**
3. 等 `MIAIR_INTERRUPT_WAIT_SEC`（默认 5s，按它说话的长度估），然后按 MP3 帧边界裁一段 `resume-NN.mp3` 推上去
4. 音箱真的来 GET 了才算续上；没来（说明还在说）就隔 `MIAIR_INTERRUPT_RETRY_GAP` 再试，最多 `MIAIR_INTERRUPT_RETRIES` 次、总时长不超过 `MIAIR_INTERRUPT_MAX_WAIT`
5. 试到头就停手，保持暂停，位置留着——网页点「继续」还能接上

两种来源的处理不一样，因为源的性子不同：

| 来源 | 打断期间的输入 | 续播行为 |
| --- | --- | --- |
| AirPlay | 音乐还在源源不断送来 | **丢弃**（否则越积越多、永远落后手机），续播时从断点接一段，然后回到实时 |
| DLNA | ffmpeg 正在拉那个文件 | **反压卡住**（不读管道，ffmpeg 自己就停在 write 上），续播后从同一个字节继续，文件时间轴不跳 |

几个边界：用户**主动按的暂停不会**被自动续播拉回来（手机不知道我们停了，会一直送音乐，这个必须区分：看门狗判的暂停等音频回来就恢复，用户按的暂停等用户自己按继续）。关掉这个功能设 `MIAIR_INTERRUPT_RESUME=0`。

### 用 Music Assistant / 其他控制点播，能看到进度吗

**能看到**，前提是走 DLNA。DLNA 这条路我们把渲染器该有的都实现了：

- `GetPositionInfo` 返回 `RelTime` / `TrackDuration`（进度来自推送时钟：已下发段时长 − 当前段时长 + 段内位置）
- `GetTransportInfo` 返回 `PLAYING` / `PAUSED_PLAYBACK` / `STOPPED`
- `SUBSCRIBE` 之后每 2 秒推一次 `LastChange` 事件，控制点不轮询也能收到状态变化

所以 Music Assistant、BubbleUPnP、网易云的投屏面板都能显示滚动的进度条，也能拖进度（Seek 是真的：关会话 → `ffmpeg -ss` 重拉）。

**AirPlay 这条路则取决于发送端**：RAOP 协议里进度是发送端自己的时钟，我们只是把 PCM 收下来转给音箱，不上报任何东西。MA 用 AirPlay 播时，进度条是 MA 自己算的（大致准，因为音频是它一包一包发的）；但拖动进度要靠发送端发 FLUSH，那种情况下我们会把它当成一次断流再重新接。

一个已知偏差：DLNA 报的进度有 1~2 秒的滞后（推段本身有网络与启动延迟，加上 20 秒的段粒度）。控制点显示 3:20 时，实际可能刚到 3:18~3:19。

### 多音箱

一台音箱同一时间只能有一个来源（AirPlay 或 DLNA），后开始的接管，旧的会被干净地关掉。不同音箱之间互不影响，可以各自同时播不同的东西（多房间同步暂不支持）。

## 🏗️ 它是怎么工作的

```
                          ┌─ shairport-sync (-o stdout) ─┐
AirPlay (iPhone/Mac) ─────┤                              │
                          └─ 每台音箱一个实例，PCM 44.1k ─┤
                                                         ├─> 统一 PCM 输入 ─> ffmpeg(libmp3lame)
DLNA 控制点 ── SOAP ──> DlnaRenderer ── ffmpeg 拉流 ─────┘        │
                                                                  ▼
                                                    按 MP3 帧切段（首段 3s，之后 20s）
                                                                  │
                                                    .part 写入 → rename（原子发布）
                                                                  ▼
                                    段文件服务器 8091（HEAD / Range / 精确 Content-Length）
                                                                  │
                                              推送调度 ChainPusher ─> ubus 下发 URL
                                                                  │
                                                     判定：音箱真的来 GET 了吗
```

两个关键决定：

- **自己按 MP3 帧切段，不用 ffmpeg 的 `-f segment`**：segment muxer 要等下一段开始才封上一段，凭空多一个段长的延迟。这里解析帧头自己切，凑满就原子发布，`Content-Length` 与字节数天然一致。
- **判定成功只看音箱有没有来拉流**：小米云的 ubus 是纯代理，永远返回 `code 0`——它只代表「指令送到了」，不代表「音箱出声了」。所以不看返回码，只看段文件服务器有没有收到这个段的 `GET`。

### 为什么没有「WAV / MP3 格式」这个选项

有些同类项目（如 miair-next）在设置里提供 `自动 / WAV / MP3` 三选一，因为它的输出是**一条永不结束的直播流**：

| | miair-next WAV 模式 | miair-next MP3 模式 | 本项目 |
| --- | --- | --- | --- |
| HTTP 形态 | `chunked`，无 `Content-Length` | 同样 `chunked`，无 `Content-Length` | 一个个完整 `.mp3` 文件，长度精确 |
| RIFF 头里的长度 | 写死 `0x7FFFFF00`（≈2GB） | 不适用（MP3 无头） | 真实字节数 |
| 流会不会结束 | 不会，靠客户端断开 | 不会，靠客户端断开 | 会，每段都有自然 EOF |
| Range / HEAD | 不支持 | 不支持 | 支持 |

小米带屏机型（触屏音箱 / 智能家庭屏）的 ROM 播放器**拒绝「无长度的无限 WAV」**，但对「无限 MP3」是接受的。所以 miair-next 的 `自动` 实际上是「按型号换容器」：只在 `AIRPLAY_MP3_HARDWARE` 那十几个触屏型号上转 MP3，其余一律 WAV。这不是格式偏好，而是在同一个直播流模型里挑一个能过关的壳。

本项目换掉了模型本身：音箱拿到的永远是**一个长度已知、能正常结束的完整文件**，所以 WAV 那条死路根本不会走到，也就没有 WAV/MP3 可切。代价是多一次转码（MP3，默认 160k，CPU 占用可忽略），换来的是不再依赖「哪几个型号吃哪种流」这张表。

日志里可以直接确认（两边日志可以对起来看）：

```
miair-new 已就绪，网页端口 8090，段文件端口 8091，DLNA 端口 8200
音频输出模型: 完整 MP3 文件（每段 ≤20s / 160k），不是 wav/mp3 直播流 …
会话 3f2a 输出: 完整 MP3 分片（每段最多 20s，160k，带 Content-Length/Range/HEAD）
```


## 🗂️ 数据与备份

只有一个目录：`./data`

```
data/
  miair.db      管理员、音箱、设置（SQLite）
  mi.token      小米登录态
  secret        会话签名密钥（或由 MIAIR_SECRET 提供）
  media/        转码中的媒体
  tmp/          投流临时分段（随时可删）
```

备份 `./data` 就等于备份全部状态；`tmp/` 可以不备。恢复时把目录放回去、容器起来即可，账号密码与小米登录态都还在。

```bash
tar czf miair-data-$(date +%F).tgz data          # 备份
docker compose down && tar xzf miair-data-2026-12-02.tgz   # 恢复
docker compose up -d
```

## 🔒 公网部署安全建议

- **不要直接把 8090 暴露到公网**。要远程用就走 VPN（WireGuard / Tailscale），或套一层带认证的 Nginx 反向代理 + HTTPS
- 管理员账号没有默认值：不填 `MIAIR_ADMIN_USER` / `MIAIR_ADMIN_PASSWORD` 容器根本起不来，不存在「admin / admin」这种一扫就中的后台
- 登录接口带失败限流：同一来源连续错 5 次锁 2 分钟
- 会话 Cookie 里带了密码指纹，**改密码后其它设备上的登录立即失效**
- **8091 不要反代**：路径里带一次性 token 已经是访问控制，加一层认证会让音箱拉不到流
- **8200 / 1900 不要反代**：DLNA 控制点在局域网内直连，地址写死在设备描述里
- 所有数据只存在本地 `./data`，不上传任何第三方（除了小米自己的云接口）

## ❓ 常见问题

**点了播放但没声音**
先看日志里有没有「段 xxx 已开始拉流」。没有 = 音箱根本没来取：检查 `MIAIR_PUBLIC_HOST` 是否是音箱能访问的地址、8091 是否放行、是否同网段且没开 AP 隔离。

**有「已开始拉流」但还是没声音**
音箱拿到文件但解不动：把该音箱的段长调到 30 秒以上，或在音箱设置里把播放接口切成 `url`（`player_play_url`）兼容模式。

**Music Assistant 里 AirPlay 那条显示「AirPlay / ShairportSync」，能显示成小爱真实型号吗**
可以。compose 和 GHCR 镜像现在都默认源码编译（`BUILD_SHAIRPORT=1`），拉现成镜像或本地构建都行。原因：AirPlay 广播里的型号（`am=` TXT 字段和 `/info` 的 `model`）是 shairport-sync 编译进二进制的常量 `config.model`，上游没有开放配置项。镜像构建时会自动给源码打一行补丁，让它改读环境变量 `SHAIRPORT_MODEL`，本项目按每台音箱的硬件代号传值：

| 音箱 | DLNA（本来就对） | AirPlay（打补丁后） |
| --- | --- | --- |
| 客厅（L15A） | `Xiaomi / L15A` | `AirPlay / Xiaomi L15A` |
| 次卧（LX06） | `Xiaomi / LX06` | `AirPlay / Xiaomi LX06` |

- 硬件代号取自米家设备列表里的 `hardware` 字段（添加音箱时已经存下来了），不同型号自然不同
- 前面的「`AirPlay`」是 Music Assistant 给 AirPlay provider 的固定标签，改不了；DLNA 那边的「`Xiaomi`」来自我们自己的设备描述
- 用 apt 包（`BUILD_SHAIRPORT=0`）时这行补丁不生效，型号仍是 `ShairportSync`，其它功能不受影响
- 换完镜像后，MA 里那条是旧记录，删掉重新搜一次才会显示新型号

**AirPlay 搜不到：日志里「启动 AirPlay 接收器」后紧接「输出已结束」，一两秒一轮**

```text
[entrypoint] avahi-daemon 未启动（宿主可能已有 mDNS 服务），继续
INFO  miair.airplay: 启动 AirPlay 接收器: /usr/bin/shairport-sync -o stdout -a 客厅音响 --port 7100
WARN  miair.airplay: shairport-sync 输出已结束，1s 后重启接收器（第 1 次）
```

这说明 shairport-sync 进程刚起来就退了，不是网络问题。当前版本（0.2.0）起，日志会紧接着打出**退出码、它最后说的话、以及该去改什么**：

```text
WARN miair.airplay: shairport-sync 启动后 0.3s 就退出（退出码 1）
WARN miair.airplay: shairport-sync 最后的输出：Fatal error: Could not bind to port 7100 | ...
WARN miair.airplay: 可能的原因：端口被别的进程占着：多半还有另一份 miair-new 在跑
```

按报错对号入座：

| 日志关键字 | 原因 | 处理 |
| --- | --- | --- |
| `Address already in use` / `Could not bind` | 7100 起被占：还有另一份实例（旧目录起的容器、NAS 上那份） | `docker ps -a --filter name=miair` 看有没有两个，`docker compose ls -a` 看有几个项目，把多余的 `down` 掉 |
| `couldn't create avahi client: Daemon not running` | dbus 通了，但 **avahi-daemon 进程没起来**（这是容器里最常见的一种） | 看 entrypoint 打出的 avahi 报错：多半是宿主已有 avahi 占了 5353 → 挂 `/run/dbus` 用宿主的，或 `BUILD_SHAIRPORT=1` 重建（见下） |
| `dbus` 相关 / `Could not acquire` | dbus 没起来或权限不对 | 确认 `MIAIR_MDNS=1`；entrypoint 现在会补 machine-id 并打印 dbus 的真实报错 |
| `avahi` / `mDNS` / `Could not establish mDNS advertisement` | 容器里 mDNS 底座整体没起来，设备广播不出去 | 同上两条；或直接 `BUILD_SHAIRPORT=1` 重建（见下） |
| `Invalid output` / `output device` | 这个 shairport-sync 没编译 stdout 后端（发行版包常见） | `BUILD_SHAIRPORT=1` 重建镜像 |
| 什么都没有就退出 | 二进制跑不起来（缺库 / 架构不符） | 「系统状态」页会直接写「shairport-sync 无法运行（退出码 …）」 |

手动看一遍最直接（前台运行，报错原样打印）：

```bash
docker compose exec miair-new shairport-sync -o stdout -a 测试 --port 7199 -v
```

avahi 本身的报错也一样：**别用 `--daemonize` 去试**，那个模式把报错转去 syslog，stderr 是空的。entrypoint 已经改成前台模式拉起并把原因打出来，重跑 `docker compose up -d` 后看 `docker compose logs | grep entrypoint` 即可。

重建时**加一个参数**就同时解决 mDNS 和型号两件事：

```yaml
build:
  context: .
  args:
    BUILD_SHAIRPORT: "1"
```

源码版编译了 `avahi` + 内置 `tinysvcmdns` 两个 mDNS 后端：容器里 avahi 起不来（宿主占了 5353、dbus 不通）时 shairport 会自动退回内置 mDNS，AirPlay 照样能广播，不再依赖 `/run/dbus`。

另外重启退避改成了 1→2→4→8→16→32→60 秒封顶（以前封顶 10 秒，起不来时每分钟刷 6 行），真的投屏成功一次就清零重新计。系统状态页也会把每台接收器的最近一次错误列出来，不用再翻容器日志。

**AirPlay 设备时有时无 / 投完一首就断**
如果日志里是「输出已结束」**但紧接着就重启成功、还能继续投**，那是 stdout 后端在会话结束时关了管道，属于正常现象，项目会自动拉起来。只有连续多次、每次都活不过两秒，才按上面那张表查。


**DLNA 里看不到设备**

1. 「系统状态」看 SSDP 是否「监听 1900」；没监听说明端口被占（群晖媒体服务器、miniupnpd、Windows 的 SSDP 服务等）
2. `docker compose logs | grep SSDP` 确认有「已监听」；网页里 DLNA 指标应显示「已广播」
3. 控制点与主机是否同网段、是否开了 AP 隔离 / VLAN
4. 部分控制点支持手动添加设备：网页 DLNA 指标点一下可复制**设备描述地址**（`…/dlna/<id>/desc.xml`）

**DLNA 能发现但一投就失败**
看日志里 ffmpeg 的报错。常见是源 URL 需要特定 UA / Referer，或控制点给的是需要登录的地址。

**暂停后音箱还响两三秒**
AirPlay 正常，这是判定窗口（默认 2s）+ 指令往返；觉得久可把 `MIAIR_PAUSE_SILENCE_SEC` 调到 1.2，代价是歌曲里的长静音段可能被误判。DLNA 是显式指令，几乎立刻停。

**为什么第一次启动就报错退出**
日志里会说清楚了：`还没有管理员账号，必须先设置：MIAIR_ADMIN_USER / MIAIR_ADMIN_PASSWORD`。填进 `.env` 再 `up -d` 即可。账号建好之后这两项可以删掉。

**扫码成功了，网页却提示「换取播放凭据失败」**
二维码确认只代表小米那边认了人，之后还要拿 `passToken` 去换一张 `micoapi` 的 `serviceToken`、再拉一次设备列表。这一步失败时，网页会把小米返回的原因一并显示出来（形如 `serviceLogin 被拒（code=70016，登录验证失败）`），不是笼统的「失败」。对照着看：

| 提示 | 原因 | 怎么办 |
| --- | --- | --- |
| `code=70016` / `code=70014` | passToken 已失效，或这次登录被风控拦了 | 重新获取二维码再扫一次；同账号别在多台机器上反复扫码 |
| `serviceLogin HTTP 5xx` / `请求 account.xiaomi.com 失败` | 容器出不了网，或 DNS 不通 | 进容器 `curl -sI https://account.xiaomi.com` 试一下，检查 1Panel 的出站规则 |
| `小米没有下发 serviceToken` | 换票第二步被拒（设备指纹/会话过期） | 重新扫码；仍不行就把 `data/mi.token` 删掉重来 |
| `获取设备列表失败 / 超时` | 换票成功，但连不上 `api2.mina.mi.com` | 放行出站 443；换网络后重启容器 |

扫码成功后凭据会存进 `data/mi.token`（含 `deviceId` / `userId` / `passToken` / `micoapi` 的 `[ssecurity, serviceToken]`），容器重启会直接复用；`serviceToken` 过期时会自动用 `passToken` 再换一次，不用重新扫码。

**改了 `.env` 里的密码，为什么登录还是旧的**
环境变量只在**建库那一次**起作用，之后以 `data/miair.db` 里的为准——这是有意的，否则每次改配置都可能把你锁在外面。改密码请用网页「账号安全」。

**网页「设置」里改的值，和 `.env` 哪个算**
设置页的值存在 `data/miair.db`，**优先级高于 compose / `.env` 的同名变量**。所以「改了 `.env` 没反应」通常是因为设置页里存过一份，去设置页「恢复默认」就会退回环境变量的值。标「立即生效」的项保存后下一次判断即生效；标「新的播放生效」的要等下一条播放开始；只有「对外地址」标「重启后生效」——段文件 URL 已经发给过音箱，必须重启（`docker compose restart`）让缓存整体换一遍。

**关了某台音箱的 AirPlay，手机控制中心里还能看到一会儿**
控制中心的设备列表是缓存过的，最长几分钟才刷新；想让名字立刻消失，把手机 Wi-Fi 关一下再开（或重启控制中心）。DLNA 控制点同理，重新搜索一次就没了。

**关了 DLNA，Music Assistant / TrackFerry 里还挂着那台设备**
先分清两头是谁的账：

- **我们这一头**：关掉后不再回应 M-SEARCH，也不发 `ssdp:alive`，设备描述地址直接 404。可以自己验：`python tools/probe_dlna.py --iface <本机网卡 IP>` 发一条真的 M-SEARCH，关掉的设备一条应答都不会有（`tests/test_dlna_visibility.py` 也是这么测的）
- **控制点那一头**：设备是它自己缓存的。收到 `ssdp:byebye` 才立刻删；收不到就等 `CACHE-CONTROL: max-age` 到期（本项目已从 30 分钟调到 **10 分钟**）
- byebye 是**单包 UDP**，丢一次控制点就得多等一轮。所以关设备时我们连发三遍；要是还是残留，点「系统状态 → **清空旧设备**」，会把最近下线的那几台再喊三遍，不用重启控制点（Music Assistant 也可以直接在「设置 → 播放器」里删掉那一条）

怎么判断是缓存：看那条设备**显示的名字和型号**。还写着 `miair-new / miair-new`（旧版本写死的）或名字里没有你设的后缀，就是旧记录，删掉重新搜即可；显示 `Xiaomi / L15A` 且名字对得上，才可能是真有人在广播——这时候用 `tools/probe_dlna.py` 看 `SERVER` 头，`UPnP/1.0 miair-new` 之外的名字说明是**别的程序**（比如同时跑着的 miair-next）在替这台音箱广播，关我们这边的开关对它无效。

**容器都停了，MA 里删掉设备、刷新一下又回来**
删掉还能回来，说明**网络上确实还有东西在应答** —— 控制点不会凭空造设备。常见是这两种，用一条命令就能分清：

```bash
python tools/probe_dlna.py --iface 192.168.1.10      # 换成同网段一台电脑的 IP
```

- **有应答**：看输出里的 `来自`（IP）和 `描述`（厂商/型号/版本/sid）。
  - 两台设备出现**两套不同的版本号/型号**（比如一组 `miair-new / miair-new`，一组 `Xiaomi / L15A`），说明**两份实例同时在线**：多半是上次从旧目录起的容器没停（Compose 的项目名跟着目录走，在新目录 `docker compose stop` 停不到它），或者 NAS / 另一台机器上还跑着一份。到那台机器上 `docker ps -a | grep -i miair` 找出来 `docker compose down` 掉。
  - 只有一台、且 `version` 和你刚构建的对不上，说明跑的是旧镜像。
- **0 台应答**：网络上确实没广播了。这时是控制点把自己的「已发现设备」写进了配置（MA 删 player 只删这一条记录，provider 一重载又会按配置重建），去「设置 → 播放器提供程序」把 DLNA/UPnP 那个 provider 关掉或删掉，就不会再回来。

顺带一提：在「系统状态」页现在会列出**本机正在广播的名字和 UDN**，把它和探针输出对一遍，多出来的那条一定不是本机发的。

**Music Assistant 里 AirPlay 和 DLNA 是两台设备 / 合成了一台，能控制吗**
能，用「设置 → 服务开关 → **DLNA 名称后缀**」这一项就够：

| 后缀 | 控制点里的样子 |
| --- | --- |
| 留空 | DLNA 名字和 AirPlay 完全一样（都叫「客厅音响」）。Music Assistant 这类按名字归并播放器的，会显示成**一台**，同时挂 AIRPLAY / DLNA 两个徽标 |
| 填 `DLNA` | DLNA 叫「客厅音响 DLNA」，AirPlay 仍叫「客厅音响」，就是**两台**，各自能单独投放 |

后缀不是「只改个显示名」：**填了后缀会换一个新 UDN**。控制点是按 UDN 记设备的，UDN 一变它才会重新去读设备描述（名字、型号一起刷新），旧的那条会收到 `ssdp:byebye` 自动下线；清空后缀又回到原来的 UDN，于是重新合成一台。所以「填了后缀没变化」几乎都是这一步没发生——看下面那条。

**填了后缀、Music Assistant 里还是旧名字，还和 AirPlay 并在一起**
那是 MA 里**很早以前存下的旧记录**在顶着：控制点按 UDN 缓存设备信息，只要 UDN 不变就一直用第一次读到的名字。判断办法很简单——列表里如果还写着 `miair-new / miair-new`（旧版本写死的厂商型号），而现在的设备描述是 `Xiaomi / L15A`，就说明这条记录是旧的。清理一次即可：

1. MA →「设置 → 播放器」，在旧条目右侧三点菜单里**删除播放器**（不是关开关）
2. 回网页「设置」确认后缀已保存（保存后设备描述里的 `<friendlyName>` 立刻变化，浏览器打开 `…/dlna/<id>/desc.xml` 能核对）
3. MA 里重新搜索/添加播放器，会按新名字、新 UDN 重新登记

顺带一提：MA 里出现 `MiAir / MiAir Speaker` 这种厂商名的，不是本项目发的——我们的 AirPlay 走 shairport-sync，型号固定显示 `Apple / AirPort Express`。如果同一台音箱出现两条不同厂商的 AirPlay，说明局域网里还有另一个投屏程序在跑。

**切段时能听到短暂空白**
当前是「上一段播完前 1 秒下发下一段」，`REPLACE_ALL` 会打断当前段，段交界处有 0.3~1 秒静音。彻底无缝需要音箱支持 `REPLACE_ENQUEUE` 入队，`tools/probe_xiaomi_player.py` 就是验证这一点的探针。

## ⚠️ 免责声明

本项目仅供学习交流与自用，请勿用于商业用途。它依赖小米云的 ubus 转发来控制音箱，接口随时可能变动；使用本项目产生的一切后果由使用者自行承担。请自行评估对设备保修、账号风控的影响。

## 🙏 致谢

这个项目站在几个开源项目和一个前作上。**代码是重写的**（Go / TypeScript → Python），但思路、协议结论和产品形态确实来自下面这些项目，应当写明。

- **[madrays/trackferry](https://github.com/madrays/trackferry)** —— 最核心的那个结论：小米音箱只吃完整文件、不吃无限流。还借了「段文件三要素」（精确 `Content-Length`、支持 `Range`/`HEAD`、路径不带 query）、`player_play_music` 与 `player_play_url` 两种下发接口的差异、以「音箱真来拉流」判定成功、原生暂停并回查状态。原项目用 Go 的 `http.ServeContent`，这里用 aiohttp 手写了 `HEAD`/`Range`/`206`/`Content-Range`，并加了段名 generation 绕开 ROM 的 URL 缓存
- **[deerwan/miair-next](https://github.com/deerwan/miair-next)** —— 产品形态（网页后台管音箱 / 账号 / AirPlay）、网页信息架构、小米扫码登录的协议流程（`serviceLogin` → `longPolling/loginUrl`）、登录态持久化思路。**没有沿用**它的自研 RAOP 栈与「永不结束的 WAV」输出（那正是「播放失败」的来源）
- **[mikebrady/shairport-sync](https://github.com/mikebrady/shairport-sync)** —— AirPlay 1 接收端，以独立进程 `-o stdout` 方式调用，不改不链接其源码
- **[miservice-fork](https://pypi.org/project/miservice-fork/)**（MIT）—— 小米账号登录与 MiNA / ubus 转发，收在 `backend/app/xiaomi/client.py` 一层里，方便以后替换
- **[FFmpeg](https://ffmpeg.org/) / libmp3lame** —— PCM → mp3、任意源格式解码、`-ss` 定位、时长探测，全部以子进程方式调用
- **UPnP Device Architecture 1.0 / DLNA `MediaRenderer:1`** —— DLNA 部分没有引入第三方 UPnP 栈，设备描述、SCPD、SOAP 信封、GENA 事件、SSDP 报文都按规范手写（`backend/app/sources/dlna/`）；只需要 DMR 的一小块，通用栈反而要迁就它的设备树与异步模型
- 界面布局参考了 miair-next 的风格，图标用内联 SVG，无第三方前端依赖

## 🧪 开发与自测

不需要真音箱、不需要真手机，全部可离线跑：

```bash
cd backend
python tests/test_pipeline.py       # 帧切分 / HEAD / Range / 404 / 连推两段
python tests/test_dlna.py           # 设备描述 / SOAP 状态机 / 错误码 / SSDP / HTTP 端点 / 网页按钮衔接
python tests/test_pause.py          # 暂停判定 / 停止 / 续播段裁剪
python tests/test_pause_native.py   # 原生暂停 / 原位续播 / 固件不认 pause 时降级
python tests/test_interrupt.py      # 被打断续播：状态判定 / 重试 / 放弃 / 反压 / 不抢用户暂停
python tests/test_settings.py       # 网页设置层：校验 / 覆盖环境变量 / 每台音箱开关落库与广播
python tests/test_airplay_args.py   # AirPlay 广播参数：服务名 / 端口 / 型号（Xiaomi L15A）
python tests/test_login_token.py    # 扫码换票：clientSign 拼装 / 错误码文案 / serviceToken 刷新与落盘 / 设备列表回落
python tests/test_dlna_e2e.py       # 需 ffmpeg：真拉流→编码→切段→假音箱真的来 GET→暂停/Seek/Stop
python tests/test_e2e_encoder.py    # 需 ffmpeg：喂 PCM 出段，校验时长与合规
python tests/test_dlna_visibility.py # 真发一条 M-SEARCH：关掉 DLNA 后确认一条应答都没有（组播回环不通会自动跳过）
python tools/probe_dlna.py --iface 192.168.1.10  # 在别的机器上问「现在还有谁在广播 DLNA」
python tests/test_settings_ui.py    # 需 playwright + 在跑的服务：设置页点「保存」真落库、总开关真停 DLNA
python tests/shot_states.py         # 需 playwright：截四种状态 + 亮暗主题到 tests/.shots
python tests/shot_readme.py         # 需 playwright + 运行中的服务：重生成 docs/screenshots 里 README 的截图
```

没装 ffmpeg 时可以借 `imageio-ffmpeg` 自带的二进制：

```bash
MIAIR_FFMPEG=$(python -c "import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())") \
MIAIR_FFPROBE=$MIAIR_FFMPEG python tests/test_e2e_encoder.py
```

## 📁 目录结构

```
backend/app/
  api/            登录、小米账号、音箱、AirPlay、DLNA、系统自检
  core/           fileserver(段文件) / encoder(帧切分) / pusher(调度) / session(会话)
  sources/
    airplay.py    shairport-sync 适配
    dlna/         ssdp(发现) / descriptions(描述与 SOAP) / renderer(状态机) / manager(宿主)
  xiaomi/         client(播放控制) / qr(扫码登录) / token(passToken 换 serviceToken)
web/              单页前端（原生 JS，无构建）
docker/           entrypoint（dbus + avahi）
tools/            probe_xiaomi_player.py（验证入队播放）/ probe_dlna.py（M-SEARCH 探测谁在应答）
backend/tests/    不依赖真机的自测
docs/screenshots/ README 用的截图
```

## 📄 License

[MIT](LICENSE)
