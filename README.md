# AI Camera · 本地 AI 监控摄像头

把一台普通电脑 + 一个摄像头，变成一个**完全离线**的智能监控摄像头：7×24 小时连续录像（带声音）、
录像按大小自动分段、磁盘不足时按策略自动清理、检测到人像自动截图与录制事件短片，
还能通过网页和远端电脑**实时对讲**。全部在本机 CPU 上完成，不依赖任何云服务。

> 📖 **完整使用手册：[docs/使用指南.md](docs/使用指南.md)** —— 安装、启停、界面逐块说明、配置文件全表、
> 接口清单、调优与故障排查。下面只是快速上手。
>
> 💾 **Windows 一键安装包**：[下载 v1.0.0](https://github.com/lzx109913/ai-camera/releases/download/v1.0.0/ai-camera-windows-v1.0.0.zip) —— 解压后双击 `install.bat` 即可。

```
    ┌────────────┐    ┌──────────────┐    ┌──────────────────────────────────┐
    │  USB 摄像头 │──▶│  采集线程     │──┬─▶│ 录像 recordings/YYYY-MM-DD_partN.mp4 │
    │ /dev/video0│    │  1280×720    │  │  └──────────────────────────────────┘
    └────────────┘    └──────┬───────┘  │  ┌──────────────────────────────────┐
                             │          ├─▶│ 预览 MJPEG  /stream.mjpg         │
                             ▼          │  └──────────────────────────────────┘
                    ┌────────────────┐  │  ┌──────────────────────────────────┐
                    │ 离线检测 3 fps │◀─┘  │ 事件（截图 + 10s 短片）           │
                    │ SSD 人体 + YuNet│────▶│ SQLite + events/YYYY-MM-DD/      │
                    └────────────────┘     └──────────────────────────────────┘

    麦克风 ──▶ ffmpeg AAC 音轨 ──▶ 收尾时与画面合成 ──▶ 带声音的 MP4
    浏览器麦克风 ──▶ WebSocket ──▶ 本机扬声器（网页对讲，半双工）
```

## 功能

- **一键开关**：Web 界面开关控制整个管线；关闭后摄像头停止采集（指示灯熄灭），不做任何录制。
- **持续录像（带声音）**：固定帧率时钟写入，画面时间轴与真实时间严格一致；麦克风实时编码为 AAC，
  收尾时与画面合成为带声音的 MP4，几小时录像也只需几秒合成。
- **自动分段**：录像每满设定大小（可选 20 / 50 / 100 / 200 / 500 MB / 1 GB，在「单独控制」里选）自动换新文件，
  段越小、断电丢失越少，便于管理和回放。
- **存储自清理**：磁盘剩余低于阈值时按策略处理：`low_space` 删除最旧一天并提示；
  `overwrite` 满额静默覆盖最旧录像（像行车记录仪一样循环，不提示空间不足）。
- **独立子开关**：摄像头、录音、人像检测、画面预览均可单独开关，互不影响；关掉预览可省 CPU 而录像照常。
- **离线人像检测**：MobileNet-SSD 检测人体 + YuNet 检测人脸，纯 CPU、约 3 次/秒、无网络请求；
  可随时关闭检测（只连续录像、更省 CPU）。
- **事件留证**：检测到人像立刻保存带检测框的全分辨率截图，并录制一段可配置长度的 MP4 短片。
- **人脸提示音（可选）**：开启后检测到新的人脸时由程序直接播放内置中文语音，默认关闭、完全离线、有冷却去抖。
- **网页对讲**：浏览器采集麦克风 → 16 kHz PCM 经 WebSocket → 本机扬声器播放。半双工（点一下开始、再点一下停止）；
  对讲期间可临时暂停人像检测（默认开启）以释放 CPU，结束自动恢复。配合 UU 远程的「麦克风直连」，
  异地也能用手机/远端电脑对讲。
- **实时预览**：浏览器内 MJPEG 直播，叠加检测框、时间戳、当前人数。
- **事件与录像回放**：按日期筛选事件、弹窗播放事件短片与整日录像、直接下载。
- **安全退出**：页面右上角红色「退出」按钮，先停采集、写完录像、合成音轨，全部完成后再关闭标签页并结束程序；
  即使 Web 服务卡在长连接上也有兜底强制结束，不会留下合成到一半的文件。
- **崩溃/断电安全**：画面与音轨各自落盘，正常收尾时合成。直接关命令行窗口会在几秒内收尾成可播放状态；
  断电时只有正在写的那个分段打不开（已写完的不受影响），下次启动会自动把完好音轨单独封装保住录音。
- **零前端依赖 / 跨平台**：单页 UI 用原生 JS/CSS，无需构建；支持 Linux 与 Windows。

## 快速开始

### Linux / macOS

```bash
# 1. 依赖：Python 3.10+、ffmpeg、可用的 /dev/videoX
sudo apt install ffmpeg python3-venv

# 2. 安装
git clone https://github.com/lzx109913/ai-camera.git
cd ai-camera
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 3. 运行（首次启动会自动下载约 23 MB 检测模型）
.venv/bin/python -m app.main
```

### Windows

```bat
:: 1. 安装 Python 3.10+ 与 ffmpeg（加入 PATH），准备摄像头与麦克风
:: 2. 在项目目录打开命令行
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt

:: 3. 双击「启动-AI监控.bat」，或手动运行：
.venv\Scripts\python -m app.main
```

打开 <http://localhost:8080> 即可。默认 `autostart: true`，启动服务就开始监控。
同一局域网内的手机访问 `http://<本机IP>:8080`。

> **对讲前提**：浏览器只在 `localhost` 或 HTTPS 下允许使用麦克风。用局域网 IP 的 http 地址打开时无法对讲，
> 请在监控本机用 `http://localhost:8080` 打开页面。远端对讲需在 UU 远程里开启「麦克风直连」，
> 并在页面的「对讲麦克风」下拉里选中 UU 虚拟麦克风。

### 安装为开机自启服务（Linux）

```bash
sudo ./scripts/install.sh /opt/ai-camera      # 复制到 /opt 并注册 systemd
sudo systemctl status aicam
```

## 启动 / 停止 / 重启

### 方式 A：systemd 常驻服务（推荐，7×24 监控）

```bash
sudo ./scripts/install.sh /opt/ai-camera   # 首次安装：复制到 /opt、建 venv、注册并启用 aicam.service

sudo systemctl start aicam                 # 启动
sudo systemctl stop aicam                  # 停止（会优雅收尾 ffmpeg，已录内容可播放）
sudo systemctl restart aicam               # 重启（改完 config.json 用这个生效）
sudo systemctl status aicam                # 查看运行状态
journalctl -u aicam -f                     # 实时日志（Ctrl+C 退出，不影响服务）

sudo systemctl enable aicam                # 开机自启（install.sh 默认已执行）
sudo systemctl disable aicam               # 取消开机自启
```

### 方式 B：临时后台运行（开发调试用）

```bash
cd ~/projects/ai-camera
nohup .venv/bin/python -m app.main > /tmp/aicam.log 2>&1 &   # 启动
tail -f /tmp/aicam.log                                       # 看日志
pkill -f "[a]pp.main$"                                       # 停止
```

### 方式 C：前台运行

```bash
cd ~/projects/ai-camera
.venv/bin/python -m app.main        # Ctrl+C 停止
```

> 小坑：`pkill -f "app.main"` 会连自己这条 shell 命令一起匹配到，所以要写成 `pkill -f "[a]pp.main$"`（正则里的字符类绕过自匹配），
> 或者直接用 `ps -ef | grep [a]pp.main` 查 PID 再 `kill <PID>`。
> 优雅停止请优先用页面红色「退出」按钮、`systemctl stop` 或 Web 开关。直接 `kill -9`、任务管理器强制结束或断电
> 会让正在写的那个分段缺少索引（moov）而打不开，只能丢弃；直接关掉命令行窗口是安全的（见下方常见问题）。

### 只开关监控，不停止服务

Web 界面右上角的开关，等价于这两个接口：

```bash
curl -X POST http://127.0.0.1:8080/api/monitor/start   # 开始监控（摄像头开始采集、录制、检测）
curl -X POST http://127.0.0.1:8080/api/monitor/stop    # 停止监控（摄像头指示灯熄灭，不再录制）
```

### 安全退出（保存录像并关闭程序）

页面右上角红色「退出」按钮，或：

```bash
curl -X POST http://127.0.0.1:8080/api/exit
```

接口立即返回，后台依次执行：停止采集与检测 → 等录像分段写完 → 合成音轨 → 关闭 Web 服务并结束进程。
当天若关过总开关或满过分段阈值，各段保持独立文件、不再合并回去。
期间页面显示当前阶段并禁用所有开关；完成后页面自动关闭（浏览器不允许时提示"可以关闭此页面"）。
进度可用 `curl -s http://127.0.0.1:8080/api/status` 查看 `exiting` / `exit_stage` / `exit_done`。

注意区别：`/api/monitor/stop` 只停/启采集与录制管线，Web 服务本身仍在运行，页面还能打开；
而 `systemctl stop aicam` 是把整个服务停掉，8080 端口也不再有响应。

### 健康检查

```bash
curl -s http://127.0.0.1:8080/api/health                       # {"ok":true,"running":true,...}
curl -s http://127.0.0.1:8080/api/status | python3 -m json.tool # 摄像头帧率、录像文件、事件数、磁盘
```

## 目录结构

```
app/
  main.py          FastAPI 路由（状态、开关、直播、事件、录像、对讲 WebSocket）
  camera.py        摄像头采集线程 + 订阅分发
  recorder.py      ffmpeg 编码器、分段、事件短片、音轨合成
  detector.py      MobileNet-SSD 人体检测 + YuNet 人脸检测
  monitor.py       检测循环、事件状态机、预览叠加、存储策略、对讲暂停检测
  intercom.py      对讲播放：sounddevice RawOutputStream 播放浏览器推来的 PCM
  voice.py         人脸警示语音播放
  storage.py       SQLite 事件表
  model_manager.py 模型自动下载
  config.py        配置加载（原子写、损坏备份与逐字段回退）
  console_guard.py 关闭命令行窗口时的紧急收尾
  static/          单页 Web UI（原生 JS/CSS，无构建步骤）
tests/             无需摄像头的单元测试
scripts/           模型下载、systemd 安装脚本
install.bat        Windows 一键安装（建 venv、装依赖、下模型）
启动-AI监控.bat    Windows 一键启动
data/              录像、截图、事件库（不进入 git）
models/            检测模型（不进入 git，自动下载）
```

## 配置

首次运行会生成 `config.json`（完整示例见 `config.example.json`）。修改后重启服务生效。
也可在 Web 界面「单独控制」里调整分段大小、检测开关、对讲暂停检测等，无需手改文件。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `host` / `port` | `0.0.0.0` / `8080` | 监听地址与端口 |
| `camera_index` | `0` | `/dev/video0` 对应 0 |
| `camera_enabled` | `true` | 摄像头/画面子开关（独立控制） |
| `capture_width` / `capture_height` | `1280` / `720` | 采集分辨率 |
| `capture_fps` | `30` | 请求的摄像头帧率（见下方 FAQ） |
| `record_width` / `record_height` | `1280` / `720` | 录像分辨率（0 表示不缩放） |
| `record_fps` | `8` | 录像帧率 |
| `record_crf` / `record_maxrate` | `30` / `600k` | H.264 质量与码率上限 |
| `record_max_file_mb` | `100` | 录像超过该大小就新开分段；界面可选 20/50/100/200/500/1024 MB |
| `cleanup_mode` | `low_space` | `low_space` 删除最旧一天并提示；`overwrite` 满额静默覆盖最旧录像 |
| `min_free_gb` | `0.5` | 磁盘剩余低于该值时触发清理/覆盖 |
| `audio_enabled` | `true` | 录像同时录麦克风声音 |
| `audio_device` | `""` | 麦克风名（留空自动探测；Windows 下按 DirectShow 名称） |
| `audio_bitrate` | `64k` | AAC 音轨码率 |
| `person_detect_enabled` | `true` | 人像/人脸检测总开关（关闭后只录像、更省 CPU） |
| `pause_detect_on_talk` | `true` | 对讲期间临时暂停检测，结束自动恢复 |
| `detect_fps` | `3` | 检测频率（次/秒），降低可省 CPU |
| `detect_size` | `256` | SSD 检测输入边长，越小越省 CPU |
| `person_conf` | `0.65` | 人体检测置信度阈值 |
| `face_enabled` / `face_conf` | `true` / `0.6` | 是否检测人脸 |
| `face_input_width` | `320` | YuNet 输入宽度，调小可省人脸检测耗时 |
| `face_warning_enabled` | `false` | 检测到新的人脸时播报警示语（默认关闭） |
| `event_clip_seconds` | `10` | 事件短片长度，0 表示只截图 |
| `event_gap_seconds` | `2.5` | 画面中无人多久后结束事件 |
| `autostart` | `true` | 服务启动时自动开始监控 |
| `data_dir` | `data` | 录像/事件/日志数据目录（相对路径基于项目根目录） |

### 存储估算

1280×720 / 8 fps / CRF 30 在安静室内约 150–300 kbps；画面剧烈运动时最高 600 kbps。
用 `df -h` 关注剩余空间，或调低 `record_maxrate` / `record_fps` 进一步压缩。
分段大小建议：断电风险高就选 20–50 MB（丢失少、文件多），长期无人值守可选 100–500 MB。

## 检测模型

| 模型 | 用途 | 体积 | 许可 |
| --- | --- | --- | --- |
| MobileNet-SSD (VOC) | 人体检测 | 23 MB | MIT |
| YuNet 2023mar | 人脸检测 | 232 KB | MIT |
| YOLOv8n / YOLO11n（可选） | 人体检测（更准） | ~12 MB | AGPL-3.0（自行放置） |

首次启动会自动下载前两个模型到 `models/`（约 23 MB），也可运行 `scripts/download_models.sh` 手动下载。
把任意 `yolov8n.onnx`、`yolo11n.onnx` 或 `yolov5n.onnx` 放进 `models/`，程序会自动优先使用，无需改代码。

**隐私**：所有推理都在本机进程内完成，没有云端调用，也不做身份识别（只判断"有人/有人脸"）。
录像、截图、事件库全部写入本地 `data/`，不会上传。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 运行状态、帧率、检测延迟、存储占用 |
| POST | `/api/monitor/start` \| `/stop` \| `/toggle` | 开关监控 |
| POST | `/api/monitor/options` | 独立开关与阈值（摄像头/录音/检测/预览/对讲暂停/分段大小） |
| GET | `/stream.mjpg` | MJPEG 实时画面（带检测框） |
| GET | `/api/snapshot.jpg` | 当前画面单帧截图 |
| GET | `/api/intercom/status` | 对讲扬声器是否就绪 |
| WS | `/api/intercom` | 对讲：接收浏览器的 16 kHz PCM 并播放 |
| GET | `/api/events?day=&limit=` | 事件列表 |
| GET | `/api/events/{id}` | 单条事件详情 |
| GET | `/api/events/{id}/snapshot` \| `/clip` | 事件截图 / 短片 |
| DELETE | `/api/events/{id}` | 删除事件及其文件 |
| GET | `/api/recordings` | 录像文件列表 + 存储统计 |
| GET | `/api/recordings/{name}` | 播放/下载整日录像（支持 Range） |
| POST | `/api/storage/open` | 在文件管理器中打开录像目录 |
| GET | `/api/config` | 生效中的关键配置 |
| POST | `/api/exit` | 安全退出：保存录像、合成音轨后关闭页面和程序 |
| GET | `/api/health` | 健康检查 |

## 测试

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest tests -q
```

测试用假的 sounddevice 与摄像头，不依赖真实硬件，可在本机及 CI 上直接跑。

## 常见问题

**打不开摄像头**：确认 `/dev/video0` 存在，且当前用户在 `video` 组：
`sudo usermod -aG video $USER` 后重新登录。Windows 下确认摄像头未被其他程序占用。

**帧率只有 8 fps**：部分 UVC 摄像头在请求 15 fps 时只协商到低帧率；本项目默认请求 30 fps，
实际得到的通常是 15 fps。可用 `ffmpeg -f v4l2 -list_formats all -i /dev/video0` 查看设备能力。

**录制文件能播一半吗**：分几种情况。点页面「退出」或关监控：完整带声音。
直接关掉命令行窗口（Windows）：约 2 秒内收尾，画面可播放，声音下次启动自动补合成（旧版本留下的
`.video.mp4` / `.audio.wav` 同样自动修复）。当天只要关过总开关或满过分段阈值，各段就保持独立文件、不再合并。
`Ctrl+C` / `systemctl stop` 走的是同一条收尾逻辑。`kill -9`、任务管理器强制结束、断电：正在写的那个分段没有 MP4 索引，
打不开，只能丢弃（已写完的分段都正常；若音轨文件完好，下次启动会把声音单独封装成 `<日期>_rescued_audio.mp4`）——所以关程序请用「退出」按钮。

**能收到声音吗**：可以。在 `config.json` 的 `audio_device` 里填 DirectShow 麦克风名称（留空则自动探测），并在页面上打开"录音"开关。
声音在采集时实时编码为 AAC（CPU 占用约 3–6% 单核），收尾时用流复制合成为带音轨的 MP4；
麦克风打不开或被拔掉时页面会提示具体原因。

**对讲没声音 / 只响一下 / 卡顿**：
1. 必须用 `http://localhost:8080` 打开页面（局域网 IP 的 http 地址浏览器不给用麦克风）。
2. 在「对讲麦克风」下拉里选中正确的麦克风；UU 远程场景选 UU 虚拟麦克风并开启「麦克风直连」。
3. 点一下开始说话、再点一下停止（半双工）；CPU 紧张时建议关闭「人像检测」或保持「对讲时暂停检测」开启。
4. 对讲是独立通道，与是否正在录像无关，关掉录像/总开关也能对讲。

**OpenCV 5 报错 `readNetFromCaffe` 不存在**：Caffe 导入器在 OpenCV 5 中被移除，
`requirements.txt` 已固定 `opencv-python-headless<5`。

## 合法使用

请仅在你拥有或已获授权的场所使用本软件，并遵守当地关于隐私与监控的法律法规
（例如在办公场所明确告知员工、不在浴室/更衣室等私密区域安装）。作者不对滥用行为负责。

## License

MIT © david4034647（原作者）；lzx109913（修改）

本项目基于 [david4034647/ai-camera](https://github.com/david4034647/ai-camera) 修改而来，原作者保留 MIT 版权声明，修改部分同样遵循 MIT 协议。

---

> 声明：本仓库由 AI 代为上传至 GitHub。
