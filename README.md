# 极极语音助手 — 小爱音箱 ↔ 家庭 NAS 自建语音链路

把一台小米小爱音箱变成真正的家庭语音入口：**唤醒 → 本地 ASR → 大模型理解 → 语音回复**，全程自建，不依赖任何公有语音云（小智/天猫精灵等）。

- **ASR**：`faster-whisper small`（本地，int8，中文）
- **LLM**：SenseNova 日日新 `sensenova-6.8-flash-lite`（直连，非网关）
- **TTS**：Microsoft edge-tts（`zh-CN-XiaoxiaoNeural`）
- **桥接**：Open-XiaoAI `examples/xiaozhi`（唤醒词 / VAD / 打断 / 回声处理）
- **大脑**：无工具（SenseNova 直连），天气等需要的数据由服务端直接查 `wttr.in` 喂给模型

> 项目名「极极」取自用户对助手呢称；整套链路在用户家庭 极空间 NAS 上跑通。

---

## 1. 系统架构

```
┌─────────────────────┐        ┌──────────────────────────────┐        ┌─────────────────────┐
│  小米小爱音箱 Pro     │  WS    │  Open-XiaoAI 桥接             │  小智   │  xiaozhi-server       │
│  (192.168.31.23)     │ :4399  │  examples/xiaozhi (Docker)    │  协议   │  (本仓库 server.py)   │
│  open-xiaoai client  │───────▶│  KWS/唤醒/VAD/打断/回声       │ :8000  │  ASR+LLM+TTS+天气     │
└─────────────────────┘        └──────────────────────────────┘────────▶└─────────────────────┘
                                                                                    │
                                                                          SenseNova 日日新 (LLM)
                                                                          wttr.in (天气数据)
                                                                          edge-tts (TTS)
```

- 音箱客户端连**桥接**（容器端口 4399，宿主映射到 `14399` 之类）。
- 桥接连**本仓库服务端**（`ws://<主机>:8000`）做 ASR / 回复。
- 服务端：本地 whisper 转写 → 日日新生成回答 → edge-tts 合成 → Opus 帧流回桥接 → 音箱播放。

---

## 2. 推荐硬件配置

| 组件 | 推荐型号 | 备注 |
|---|---|---|
| 智能音箱 | 小米小爱音箱 **Pro (LX06)** | Open-XiaoAI 兼容。⚠️ LX06 必须 `barge_in.echo_reference = False`（未验证回采声道，开着会「听不见」）。也可用 OH2P 等 |
| 计算节点 | 极空间 NAS（ZSpace）或任意 Docker 主机 | 跑桥接容器 + server。树莓派 4/5 亦可（需 ≥2GB 内存） |
| 网络 | 音箱与计算节点同一局域网 | 客户端→桥接 走局域网；桥接→server 走 Docker 内网 |
| 存储 | server 需要 ~500MB（whisper-small 模型） | 模型从 HF 下载（见 §5.2） |
| 音频采样 | 16kHz 单声道，Opus 60ms 帧 | 协议固定，勿改 |

---

## 3. 目录结构

```
xiaozhi-voice/
├── server.py            # 主服务：小智协议 + 本地 ASR + SenseNova LLM + edge-tts TTS + 天气查询
├── e2e_test.py          # 端到端自检（WS 握手/探活）
├── test_codec.py        # Opus/MP3 编解码自检
├── .serverenv.example   # 环境变量模板（API key 占位）
├── deploy/
│   ├── docker-bridge.md # 桥接容器构建与运行
│   └── speaker-init.sh  # 音箱端 client 守护自愈脚本（放 /data/init.sh）
└── README.md            # 本文件
```

模型目录（`models/small/`）不入库，见 §5.2 下载。

---

## 4. 快速开始

### 4.0 前置依赖（server 侧）

```bash
# Python ≥3.10，推荐 3.12
python -m venv .venv && . .venv/bin/activate
pip install faster-whisper edge-tts av numpy opencc-python-reimplemented websockets
```

- `faster-whisper`：ASR（中文，int8）
- `edge-tts`：TTS
- `av`：Opus 编解码（PyAV）
- `opencc-python-reimplemented`：繁体→简体（whisper 输出繁体）
- `websockets`：小智协议 WS
- `ffmpeg`：MP3↔PCM（`/usr/local/bin/ffmpeg`）

### 4.1 环境变量

```bash
# .serverenv（chmod 600）
export SENSENOVA_API_KEY=<你的日日新 API key>      # 必填
# export SENSENOVA_URL=https://token.sensenova.cn/v1/chat/completions   # 默认即可
# export SENSENOVA_MODEL=sensenova-6.8-flash-lite                        # 默认即可
# export XIAOZHI_PORT=8000                                              # 默认即可
# export TTS_VOICE=zh-CN-XiaoxiaoNeural                                 # 默认即可
```

### 4.2 启动服务端

```bash
cd xiaozhi-server
. ./.serverenv
python server.py > server.log 2>&1 &
# 等待日志出现 `[ASR] 模型就绪`（模型后台加载）
```

> ⚠️ **进程生命周期**：在 Hermes 这类 Agent 容器里用 `background=true` 起的进程会被后台清理（SIGKILL，不是 OOM）。长期跑用 `setsid` 独立会话：`setsid python server.py > server.log 2>&1 &`，或 `persist_on_release=true`。

### 4.3 桥接容器（Open-XiaoAI fork 镜像）

**必须用 fork 源码构建**（`layerboyzl/open-xiaoai`），不能省事用预构建 `idootop/open-xiaoai-xiaozhi:latest`——那只能解 idootop 客户端音频，fork 客户端的二进制帧音频它解不开，症状是「唤醒成功但 ASR 无声」。完整构建步骤见 `deploy/docker-bridge.md`。

```bash
docker run -d --name open-xiaoai-bridge --restart unless-stopped \
  -e PYTHONUNBUFFERED=1 \
  -p 192.168.31.233:14399:4399 \
  -v /opt/open-xiaoai/config.py:/app/config.py:ro \
  <你的fork镜像>
```

桥接 `config.py` 关键项：

```python
xiaozhi.WEBSOCKET_URL = "ws://172.18.0.6:8000/"   # 指向本 server
wakeup.keywords = ["天猫精灵"]                     # 唤醒词
barge_in.echo_reference = False                    # LX06 必须 False
vad.no_reply_timeout = 3600                        # 禁用「我没听清」抢先播报
```

改配置后 `docker restart open-xiaoai-bridge`（配置是挂载的，不重启不生效）。

### 4.4 音箱客户端

1. 音箱上 `/data/open-xiaoai/server.txt` = `ws://192.168.31.233:14399`（宿主映射端口）。
2. **改地址后必须重启 client 进程**（它不自动重读 server.txt）：
   ```sh
   ( cd /data/open-xiaoai; ./client "$(cat server.txt)" >/dev/null 2>&1 & )
   ```
3. **开机自愈**：把 `deploy/speaker-init.sh` 放 `/data/init.sh`（busybox 无 nohup/setsid，`/etc` 只读，`/data` 可写；`rc.local` 已挂接 `init.sh`）。

### 4.5 验证

```bash
# 服务端探活（HTTP 426 = WS 正常）
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8000/   # 期望 426
```

唤醒「天猫精灵」→ 音箱回「你好，主人」→ 提问。日志应依次出现：

```
🎤 开始监听 → 💬 我说：<你的话> → 🤖 极极：<回答> → [TTS] 帧#N 最近5帧均隔=60ms
```

---

## 5. 关键配置说明

| 配置 | 默认 | 说明 |
|---|---|---|
| `PORT` | 8000 | 服务端监听（`XIAOZHI_PORT`） |
| `SAMPLE_RATE` | 16000 | 音频采样率（协议固定） |
| `FRAME_MS` | 60 | 每帧时长（协议固定，桥接 `frame_duration=60`） |
| `OPUS_BITRATE` | 24000 | Opus 编码码率 |
| `MODEL_PATH` | `models/small` | whisper 模型目录 |
| `VAD_THRESHOLD` | 0.012 | 拾音 RMS 阈值 |
| `MIN_SPEECH_FRAMES` | 4 | ≥240ms 才认作一句 |
| `SILENCE_FRAMES` | 12 | 720ms 静音 → 句尾 |
| `TTS_VOICE` | `zh-CN-XiaoxiaoNeural` | edge-tts 音色 |

**模型下载**（`faster-whisper small`，`models/small/`）：

```bash
# 从 HF（国内用镜像）
HF_ENDPOINT=https://hf-mirror.com python -c "
from faster_whisper import WhisperModel
m = WhisperModel('small', device='cpu', compute_type='int8', download_root='models')
"
# 得到 models/small/{model.bin, config.json, tokenizer.json, vocabulary.txt}
```

---

## 6. 小智协议要点（server 需实现）

WebSocket + JSON 文本 + Opus 二进制帧，同一条连接：

- 客户端握手：`hello`（`transport=websocket`，`audio_params={format:opus, sample_rate:16000, channels:1, frame_duration:60}`）；服务端**必须回 `hello`**，否则客户端 10s 超时。
- 服务端→桥接：`hello`、`stt`、`tts`、`llm`、`abort_speaking`、`session_id`。
- 音频：16kHz 单声道 Opus **60ms 帧**。

---

## 7. 故障排障手册（按症状查）

### 7.1 唤醒词不响应（「天猫精灵」没反应）

**先查音箱客户端进程，不是桥接/服务端。** 客户端最容易自己死掉，死了就没人采麦克风→KWS 永远收不到音频。

```sh
# 音箱上
ps w | grep client        # 有 `./client ws://192.168.31.233:14399` 才活
tail -1 /data/open-xiaoai/logs/audio-health.jsonl   # 时间戳在涨 = 采音正常
```

- 无进程 / 时间戳停更 → 重启客户端（§4.4 第 2 步）。
- 客户端活着、音频在流，但桥接日志只有「等待用户说话」然后超时退出 → **桥接音频格式不兼容**（用错了预构建镜像，见 §4.3）。

### 7.2 KWS 在跑吗 / 音频在流吗

```sh
docker exec <桥接容器> cat /sys/class/net/eth0/statistics/rx_bytes   # 间隔5s
# ≈36 KB/s = 客户端在发音频；≈0 = 客户端没发/地址不对
docker stats <桥接容器>    # CPU 5-20% = KWS 在处理；1-2% = 格式不兼容
```

### 7.3 TTS 卡顿（「均衡卡顿」/音频被拉长）

**根因（本项目踩过）**：Opus 编码器默认 20ms 帧，`960 样本(60ms)` 会被拆成 3 个 20ms 包；而桥接按 `frame_duration=60ms` 播放**每个**包 → 音频被拉长 3 倍，听感即均匀卡顿。修复：编码器强制 60ms 帧。

```python
self.codec = av.CodecContext.create("libopus", "w")
self.codec.options = {"frame_duration": "60"}   # ← 关键
```

**次要**：MP3 用**流式块喂**给 ffmpeg 会在块边界重同步帧、音频被重复拉长（7.3s 变 22s）。修复：**按句累积完整 MP3 再一次性转码**（`_pcm_from_mp3`）。

**诊断**：日志 `[TTS] 帧#N 最近5帧均隔=XXms`——正常 ~60ms；>100ms 是生成侧欠载。

### 7.4 反复「我没听清」

两个来源，都要堵：

1. **桥接 `vad.no_reply_timeout:5`**：用户说完 5s 没收到 stt/tts 就播「我没听清，再说一遍？」并中断会话。改：
   ```sh
   sed -i 's/"no_reply_timeout": [0-9]*/"no_reply_timeout": 3600/' /opt/open-xiaoai/config.py
   docker restart open-xiaoai-bridge
   ```
2. **服务端空识别兜底**：ASR 空时**静默**（发空 stt/llm，不播 TTS），别播「抱歉没听清」。

### 7.5 不支持连续对话（追问收不到）

**根因**：回声抑制窗口在 TTS 播放结束后仍按「播放时长+800ms」多算一大段，用户紧接着的追问被当回环音频丢弃。

- 播放**被打断**（`abort`）时：**立即** `tts_playing=False` 并取消重置任务。
- 播放**自然结束**：只留 `1500ms` 短宽限吸收尾音。

### 7.6 LLM 超时（「抱歉，我这边出了点问题」）

SenseNova 直连延迟波动大（实测 1.5s 快 / 27.8s 慢）。服务端 `timeout=10s + 重试 1 次`；慢发时两次都超时就会播错误提示。可把单次 timeout 提到 25s 吃下慢发（代价是慢发时等更久），或保持现状（更快失败、用户重问）。

### 7.7 ASR 慢 / 误识地名

- `beam_size=1`（greedy）比 `5` 快 2-3 倍，但准确率略降（「路」可能听成「裁」）。
- whisper-**base** 中文准确率不足会空识别→反复「没听清」→**必须用 small**。
- 地名误识（贺州/柳州）：服务端 `weather_context` 检测到「天气」无地名时**默认按柳州**直接查，不反问（用户常驻地可改 `weather_context` 里 `city = "柳州"`）。

### 7.8 server 被杀 / 起不来

- **被杀**：Hermes 类 Agent 容器 `background=true` 起的会被清理（SIGKILL，**不是** OOM——`cat /sys/fs/cgroup/memory.events` 看 `oom_kill=0` 排除）。用 `setsid` 或 `persist_on_release=true`。
- **address already in use**：`kill` 后端口未释放。先 `ps aux | grep server.py | grep -v grep` 列残留，逐个 `kill -9`，确认 `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8000/` 不再返回连接再起。
- **日志空白**：进程 stdout 被父进程管道接走（如 gateway fork）。在 `server.py` 开头加：
  ```python
  sys.stdout = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.log"), "a", buffering=1)
  sys.stderr = sys.stdout
  ```

### 7.9 唤醒后立刻退出 / 唤醒成功但 ASR 无声

**镜像不匹配**：fork 客户端音频是二进制帧，预构建 `idootop/open-xiaoai-xiaozhi` 解不开。症状：文本通道通（「召唤小智」成功）、rx_bytes 持续流、KWS 低 CPU、唤醒后立刻退出。**必须构建 fork 镜像**（`deploy/docker-bridge.md`）。

### 7.10 客户端自愈（busybox 限制）

音箱 busybox 无 `nohup/setsid/disown`，`/etc` 只读（crontab、init.d 写不了），`/data`(ubifs) 可写。自愈只能靠 `/data/init.sh`（`rc.local` 挂接）：

```sh
#!/bin/sh
# /data/init.sh —— client 守护自愈
CLIENT_BIN=/data/open-xiaoai/client
SERVER_ADDRESS=$(cat /data/open-xiaoai/server.txt)
while true; do
  "$CLIENT_BIN" "$SERVER_ADDRESS" >/dev/null 2>&1
  sleep 5
done
```

---

## 8. 测试

```bash
python test_codec.py     # Opus/MP3 编解码自检
python e2e_test.py       # WS 探活（连 8000，应得 101/426）
```

---

## 9. License

MIT（本项目 `server.py`）。Open-XiaoAI 部分遵循其原仓库许可；SenseNova/edge-tts/whisper 各归其主。
