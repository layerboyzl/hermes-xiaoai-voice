#!/usr/bin/env python3
"""
轻量 xiaozhi-esp32-server 兼容服务端（极极当大脑）。

链路: 小爱音箱 → Open-XiaoAI 桥接(fork) → 本服务器(WS) → Hermes(172.18.0.6:8642)

协议 (对齐桥接客户端 websocket_protocol.py / xiaozhi.py):
  桥接 → 服务端: hello, listen{state:start|stop}, abort, abort_speaking, ping, Opus 音频
  服务端 → 桥接: hello, stt{text}, llm{content}, tts{state:start|sentence_start|stop}, Opus 音频

Opus 解码: av(libopus) → 48kHz s16 → VAD 能量检测（与采样率无关）
Opus 编码: av(libopus) 将 PCM(16kHz s16p) 编码为 60ms Opus 帧
ASR: ffmpeg 将 raw Opus 批量解码为 16kHz float32 → faster-whisper
TTS: edge-tts → MP3 → ffmpeg → 16kHz PCM → av Opus 帧
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
import urllib.request
from fractions import Fraction

import av
import edge_tts
import numpy as np
from opencc import OpenCC
_cc = OpenCC("t2s")  # 繁体→简体（whisper 默认输出繁体）


def _now():
    return time.strftime("%H:%M:%S.") + f"{int((time.time() % 1) * 1000):03d}"
import websockets
from faster_whisper import WhisperModel

# 日志落盘:stdout/stderr → server.log(不依赖进程启动方式,任何进程 print 都落盘)
_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.log")
try:
    _logf = open(_LOG_PATH, "a", buffering=1)
    sys.stdout = _logf
    sys.stderr = _logf
except Exception:
    pass

# ── 配置 ──────────────────────────────────────────────────────────────
PORT = int(os.environ.get("XIAOZHI_PORT", "8000"))
SAMPLE_RATE = 16000          # 桥接音频 16kHz
FRAME_MS = 60                # 每帧 60ms
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 960
OPUS_BITRATE = 24000

# SenseNova 直连（快速 LLM，带极极人设，暂不带工具）
SENSENOVA_URL = os.environ.get("SENSENOVA_URL", "https://token.sensenova.cn/v1/chat/completions")
SENSENOVA_KEY = os.environ.get("SENSENOVA_API_KEY", "")
SENSENOVA_MODEL = os.environ.get("SENSENOVA_MODEL", "sensenova-6.8-flash-lite")
TTS_VOICE = os.environ.get("TTS_VOICE", "zh-CN-XiaoxiaoNeural")

FFMPEG = os.environ.get("FFMPEG", "/usr/local/bin/ffmpeg")

# whisper 模型：目录路径（model.bin 已下好）或 HF 模型名（联网下载）
MODEL_PATH = os.environ.get(
    "WHISPER_MODEL_PATH",
    "/opt/data/workspace/xiaozhi-server/models/small",
)

# VAD 参数（能量法，作用于 48kHz PCM）
VAD_THRESHOLD = 0.012         # RMS 阈值 (float32)
MIN_SPEECH_FRAMES = 4         # 至少 240ms 语音才认作一句
SILENCE_FRAMES = 12           # 720ms 静音 → 句尾
MAX_PHRASE_FRAMES = 300       # 18s 上限

SYSTEM_PROMPT = (
    "你是「极极」，一个跑在用户家庭 NAS 上的 AI 语音助手。"
    "用户通过智能音箱和你对话。请用中文、口语化、简洁地回答问题，"
    "一般不超过 3 句话。不要使用表情符号或 markdown 格式。"
    "你有能力直接回答用户的问题（天气、常识、日常事务等），"
    "务必直接给出答案，绝不要推诿或建议用户自己去查——"
    "不要建议「打开手机」「打开电脑」「自己查」「听广播」之类，"
    "用户就是要你直接告诉他。"
    "如果用户问家里设备状态或要求控制设备，直接给出实际可操作的回答。"
    "语音识别偶尔会听错地名（如贺州/柳州/来宾/昭平等）。"
    "问天气时按提到的地名直接回答；地名听不清时默认按柳州（用户常驻地）回答，不要反复反问确认地点。"
)

# ── Opus 编解码 (PyAV) ────────────────────────────────────────────────
class OpusEncoder:
    """PCM int16 (16kHz mono) → 60ms Opus 帧。"""
    def __init__(self):
        self.codec = av.CodecContext.create("libopus", "w")
        self.codec.options = {"frame_duration": "60"}  # 60ms 帧;默认 20ms 会让 960 样本拆成 3 包,桥接按 60ms 播 → 音频拉长 3 倍卡顿
        self.codec.bit_rate = OPUS_BITRATE
        self.codec.sample_rate = SAMPLE_RATE
        self.codec.layout = "mono"
        self.codec.format = "s16p"
        self.codec.open()
        self.pts = 0
        self.tb = Fraction(1, SAMPLE_RATE)

    def encode(self, pcm_int16):
        """pcm_int16: np.ndarray int16 (N,) → list[bytes] 每帧 Opus。"""
        out = []
        n = len(pcm_int16)
        for i in range(0, n, FRAME_SAMPLES):
            chunk = pcm_int16[i:i + FRAME_SAMPLES]
            if len(chunk) < FRAME_SAMPLES:
                chunk = np.pad(chunk, (0, FRAME_SAMPLES - len(chunk)))
            af = av.AudioFrame.from_ndarray(
                chunk.reshape(1, -1), format="s16p", layout="mono"
            )
            af.sample_rate = SAMPLE_RATE
            af.pts = self.pts
            af.time_base = self.tb
            self.pts += FRAME_SAMPLES
            for pkt in self.codec.encode(af):
                out.append(bytes(pkt))
        return out

    def flush(self):
        out = []
        for pkt in self.codec.encode(None):
            out.append(bytes(pkt))
        return out


class OpusDecoder:
    """Opus 帧 → PCM int16（libopus 原生 48kHz）。"""
    def __init__(self):
        self.codec = av.CodecContext.create("libopus", "r")

    def decode(self, opus_bytes):
        """opus_bytes → np.ndarray int16 (N,) @48kHz。"""
        pcm = []
        packet = av.Packet(opus_bytes)
        for frame in self.codec.decode(packet):
            pcm.append(frame.to_ndarray().ravel())
        if not pcm:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(pcm)


# ── 音频工具 ──────────────────────────────────────────────────────────
def mp3_to_pcm16k(mp3_bytes):
    """MP3 字节 → PCM int16 (16kHz mono)。"""
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", "-",
         "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"],
        input=mp3_bytes, capture_output=True, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg mp3→pcm 失败: {proc.stderr.decode(errors='ignore')[:200]}")
    return np.frombuffer(proc.stdout, dtype=np.int16)


def opus_to_pcm16k_f32(opus_frames):
    """Opus 帧列表 → PCM float32 (16kHz mono)。av 解码 48k → 重采样 16k。"""
    dec = av.CodecContext.create("libopus", "r")
    rs = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks = []
    for of in opus_frames:
        try:
            for frame in dec.decode(av.Packet(of)):
                for rf in rs.resample(frame):
                    chunks.append(rf.to_ndarray().ravel())
        except Exception:
            continue
    for rf in rs.resample(None):  # flush
        chunks.append(rf.to_ndarray().ravel())
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    pcm_i16 = np.concatenate(chunks).astype(np.int16)
    return pcm_i16.astype(np.float32) / 32768.0


async def tts_to_opus(text):
    """文本 → (60ms Opus 帧列表, 播放时长 ms)。edge-tts → mp3 → pcm → opus。"""
    mp3 = bytearray()
    comm = edge_tts.Communicate(text, TTS_VOICE)
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            mp3.extend(chunk["data"])
    if not mp3:
        raise RuntimeError("edge-tts 没有产生音频")
    pcm = await asyncio.to_thread(mp3_to_pcm16k, bytes(mp3))
    dur_ms = int(len(pcm) * 1000 / SAMPLE_RATE)
    enc = OpusEncoder()
    frames = enc.encode(pcm)
    frames.extend(enc.flush())
    return frames, dur_ms


# ── 流式 TTS（按句切分，首句最快返回，边合成边播）───────────────────────
SENT_SPLIT = re.compile(r"(?<=[。！？；!?\n])")


def split_sentences(text):
    """按中文句末标点切句（保留标点），过短的句合并到下一句。"""
    parts = [p.strip() for p in SENT_SPLIT.split(text) if p and p.strip()]
    merged = []
    for p in parts:
        # 过短的分片（如标点单独成段）并入上一句
        if merged and len(p) <= 1:
            merged[-1] += p
        else:
            merged.append(p)
    return merged or [text.strip()]


async def tts_stream(text):
    """逐句合成：yield (frames, sentence_text, dur_ms)。首句优先尽快产出。"""
    for sent in split_sentences(text):
        frames, dur_ms = await tts_to_opus(sent)
        yield frames, sent, dur_ms


async def _mp3_from_text(text):
    """单句文本 → MP3 字节（edge-tts 累积完整输出）。"""
    mp3 = bytearray()
    comm = edge_tts.Communicate(text, TTS_VOICE)
    async for c in comm.stream():
        if c["type"] == "audio":
            mp3.extend(c["data"])
    return mp3


async def _pcm_from_mp3(mp3):
    """完整 MP3 → 16kHz s16le PCM。

    一次性喂完整 MP3，避免流式块喂导致 ffmpeg MP3 帧重同步、音频被重复拉长。
    """
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-f", "mp3", "-i", "-",
        "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    proc.stdin.write(bytes(mp3))
    await proc.stdin.drain()
    proc.stdin.close()
    pcm = await proc.stdout.read()
    await proc.wait()
    return pcm


async def tts_to_opus_stream(text):
    """按句流式 TTS：每句 MP3 合成完整后一次性转码（时长正确），句内边发边播。

    修复：原「块喂 ffmpeg」会在 MP3 块边界重同步帧、音频被重复拉长（7.3s 变 22s），
    听感即「均衡卡顿」。改为按句完整转码后时长准确。
    """
    for sent in split_sentences(text):
        mp3 = await _mp3_from_text(sent)
        if not mp3:
            continue
        pcm = await _pcm_from_mp3(mp3)
        if not pcm:
            continue
        enc = OpusEncoder()
        frames = list(enc.encode(np.frombuffer(pcm, np.int16))) + list(enc.flush())
        for f in frames:
            yield f
            # 实时节流：发送速度 = 播放速度（60ms/帧），防止积压/丢帧
            await asyncio.sleep(FRAME_MS / 1000)


# ── SenseNova 直连 LLM ────────────────────────────────────────────────
def hermes_llm(history):
    """调用 SenseNova 直连端点，返回回复文本（极极人设，暂不带工具）。

    慢发保护：timeout=15s，超时/失败重试最多 2 次（SenseNova 波动大，
    实测快 1.5s / 慢 27.8s；重试比傻等快）。全失败才抛异常。
    """
    body = json.dumps({"model": SENSENOVA_MODEL, "messages": history, "stream": False}).encode()
    last_err = None
    for attempt in range(2):  # 首次 + 1 次重试
        try:
            req = urllib.request.Request(
                SENSENOVA_URL, data=body,
                headers={"Authorization": f"Bearer {SENSENOVA_KEY}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            content = data["choices"][0]["message"].get("content")
            if not content:  # SenseNova 偶尔返回空 content（键缺失/None）
                raise ValueError("SenseNova 返回空 content")
            return content
        except Exception as e:
            last_err = e
            print(f"[LLM] 第 {attempt + 1} 次失败: {e}", flush=True)
            time.sleep(0.5)
    raise last_err


# ── 天气查询（wttr.in 免费无 key）────────────────────────────────────
# 用户项目相关地名 + 常见城市；ASR 可能听错，多写几个别名
WEATHER_CITIES = [
    "柳州", "贺州", "来宾", "昭平", "八步", "桂东", "武宣",
    "融安", "融水", "鹿寨", "梧州", "桂林", "南宁", "贵港", "玉林",
    "广州", "深圳", "上海", "北京", "成都", "武汉", "西安",
    "天水", "兰州", "贺州",
]

def get_weather(city):
    """查 wttr.in 天气，返回中文天气描述（失败返回 None）。"""
    try:
        import urllib.parse
        city_q = urllib.parse.quote(city)
        with urllib.request.urlopen(
            f"https://wttr.in/{city_q}?format=%l:+%C+%t+%h+%w&lang=zh",
            timeout=8,
        ) as resp:
            raw = resp.read().decode("utf-8", "ignore").strip()
        return raw or None
    except Exception as e:
        print(f"[天气] {city} 查询失败: {e}", flush=True)
        return None

def weather_context(text):
    """检测天气问题并附加天气上下文。返回 (是否命中, 城市, 天气数据)。"""
    if "天气" not in text:
        return None, None, None
    city = None
    for c in WEATHER_CITIES:
        if c in text:
            city = c
            break
    if not city:
        # 没听清地名时默认柳州（用户常驻地），直接查，避免反复反问
        city = "柳州"
    w = get_weather(city)
    return True, city, w


# ── 会话 (每连接) ─────────────────────────────────────────────────────
class Session:
    def __init__(self, ws):
        self.ws = ws
        self.session_id = str(uuid.uuid4())[:32]
        self.listening = False
        self.history = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.decoder = OpusDecoder()
        # VAD 状态
        self.buf = []            # 当前短语的 raw Opus 字节
        self.speech_frames = 0   # 连续语音帧数
        self.silence_frames = 0  # 连续静音帧数
        self.in_speech = False
        self._asr_lock = asyncio.Lock()
        self._tts_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self.last_frame_time = time.time()   # 最近一帧音频时间（帧超时兜底）
        self._timeout_task = None
        self.tts_playing = False              # TTS 播放期（丢弃回声音频）
        self._tts_reset_task = None

    async def send_json(self, obj):
        async with self._send_lock:
            await self.ws.send(json.dumps(obj, ensure_ascii=False))

    async def send_audio(self, frames):
        async with self._send_lock:
            for f in frames:
                await self.ws.send(f)

    def feed_audio(self, opus_bytes):
        """接收桥接音频帧，VAD 判句尾。返回 True 表示一句完整。"""
        if self.tts_playing:
            return False  # TTS 播放期，丢弃回声音频
        self.last_frame_time = time.time()
        try:
            pcm_i16 = self.decoder.decode(opus_bytes)
        except Exception:
            return False
        if pcm_i16.size == 0:
            return False
        pcm_f = pcm_i16.astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(pcm_f ** 2))) if pcm_f.size else 0.0

        if rms >= VAD_THRESHOLD:
            self.speech_frames += 1
            self.silence_frames = 0
            if not self.in_speech:
                self.in_speech = True
                self.buf = []          # 新短语开始
            self.buf.append(opus_bytes)
        else:
            if self.in_speech:
                self.silence_frames += 1
                self.buf.append(opus_bytes)
                # 句尾判定：静音足够 → 短语结束
                if self.silence_frames >= SILENCE_FRAMES:
                    return True
                # 超长短语强制结束
                if len(self.buf) >= MAX_PHRASE_FRAMES:
                    return True
        # 语音太短不认（防止环境噪声误触发）
        if self.in_speech and self.speech_frames < MIN_SPEECH_FRAMES and self.silence_frames >= SILENCE_FRAMES:
            self.buf = []
            self.in_speech = False
            self.speech_frames = 0
            self.silence_frames = 0
        return False

    def take_phrase(self):
        """取走当前短语 Opus 帧列表并复位 VAD 状态。"""
        frames = self.buf
        self.buf = []
        self.in_speech = False
        self.speech_frames = 0
        self.silence_frames = 0
        return frames

    def flush_phrase(self):
        """把缓冲的短语提交 ASR（监听结束/帧超时时调用）。"""
        frames = self.take_phrase()
        if frames:
            asyncio.create_task(handle_phrase(self, frames))
        return bool(frames)

    def start_timeout_check(self):
        """开始帧超时兜底检查（桥接停止发音频时仍能触发 ASR）。"""
        if self._timeout_task is None:
            self._timeout_task = asyncio.create_task(self._check_frame_timeout())

    async def _check_frame_timeout(self):
        while self.listening:
            await asyncio.sleep(0.3)
            if self.in_speech and self.buf and (time.time() - self.last_frame_time) > 1.0:
                self.flush_phrase()
                return

    def stop_timeout_check(self):
        if self._timeout_task is not None:
            self._timeout_task.cancel()
            self._timeout_task = None

    def mark_tts_playing(self, playback_ms):
        """TTS 播放期：丢弃回声音频，播放结束后自动恢复。"""
        self.tts_playing = True
        if self._tts_reset_task is not None:
            self._tts_reset_task.cancel()
        self._tts_reset_task = asyncio.create_task(self._reset_tts_later(playback_ms))

    def extend_tts_playing(self, extra_ms):
        """流式 TTS：从当前起延长回声抑制窗口（在上一句播放中调用）。"""
        self.tts_playing = True
        if self._tts_reset_task is not None:
            self._tts_reset_task.cancel()
        self._tts_reset_task = asyncio.create_task(self._reset_tts_later(extra_ms))

    async def _reset_tts_later(self, ms):
        await asyncio.sleep(max(0.0, ms / 1000.0))
        self.tts_playing = False


# ── 核心处理 ──────────────────────────────────────────────────────────
async def speak(session, reply):
    """真流式播报：逐帧发 Opus（边合成边播）+ 回声抑制窗口。"""
    async with session._tts_lock:
        await session.send_json({"type": "tts", "state": "start", "session_id": session.session_id})
        await session.send_json({"type": "tts", "state": "sentence_start",
                                 "session_id": session.session_id, "text": reply})
        nframes = 0
        _ts = time.time()
        try:
            async for f in tts_to_opus_stream(reply):
                nframes += 1
                await session.ws.send(f)
                # 帧间隔诊断：正常应 ~60ms/帧；>100ms 说明生成侧欠载
                _tn = time.time()
                if nframes % 5 == 0:
                    print(f"[TTS] 帧#{nframes} 最近5帧均隔={(_tn - _ts) * 1000:.0f}ms", flush=True)
                _ts = _tn
        except Exception as e:
            print(f"[TTS 错误] {e}")
        await session.send_json({"type": "tts", "state": "stop", "session_id": session.session_id})
        # 回声抑制：播放已结束，仅留 1.5s 短宽限吸收尾音，避免把用户紧接着的追问当回环丢弃
        session.mark_tts_playing(1500)


async def handle_phrase(session, opus_frames):
    """一句语音：ASR → LLM → TTS → 发给桥接。"""
    async with session._asr_lock:
        if not opus_frames:
            return
        try:
            pcm_f = await asyncio.to_thread(opus_to_pcm16k_f32, opus_frames)
        except Exception as e:
            print(f"[解码错误] {e}")
            return
        if pcm_f.size < SAMPLE_RATE // 5:  # 少于 200ms 音频不认
            return
        try:
            text = await asyncio.to_thread(transcribe, pcm_f)
        except Exception as e:
            print(f"[ASR 错误] {e}")
            return
        text = _cc.convert((text or "").strip())  # 繁体→简体
        if not text:
            # 空识别：只发空 stt 让桥接结束本轮（不发 TTS），彻底不播「我没听清」
            print(f"[{_now()}] 空识别(静默,不播报)", flush=True)
            await session.send_json({"type": "stt", "text": ""})
            await session.send_json({"type": "llm", "content": "", "emotion": ""})
            return
        print(f"[{_now()}] 💬 我说：{text}", flush=True)
        await session.send_json({"type": "stt", "text": text})

        # LLM
        session.history.append({"role": "user", "content": text})
        # 天气问题：查 wttr.in 并把结果作为上下文喂给 LLM，让它真回答
        hit, city, wdata = await asyncio.to_thread(weather_context, text)
        if hit:
            if wdata:
                session.history.append({
                    "role": "system",
                    "content": f"【实时天气数据】{city}当前天气：{wdata}。"
                               f"用户问的是{city}天气，请直接用这个数据回答，简洁口语化。",
                })
                print(f"[天气] {city}: {wdata}", flush=True)
            else:
                session.history.append({
                    "role": "system",
                    "content": f"用户问的是{city}天气，但实时数据暂未获取到，"
                               f"请如实告诉用户暂时查不到，不要编造数字。",
                })
        try:
            reply = await asyncio.to_thread(hermes_llm, session.history)
        except Exception as e:
            print(f"[LLM 错误] {e}")
            reply = "抱歉，我这边出了点问题，请再说一次。"
        reply = (reply or "").strip()
        session.history.append({"role": "assistant", "content": reply})
        print(f"[{_now()}] 🤖 极极：{reply[:80]}{'...' if len(reply) > 80 else ''}", flush=True)

        await session.send_json({"type": "llm", "content": reply, "emotion": ""})

        # TTS（真流式播报）
        await speak(session, reply)


def transcribe(pcm_f):
    """PCM float32 → 文本 (faster-whisper, int8)。"""
    model = get_whisper()
    segments, info = model.transcribe(
        pcm_f, language="zh", beam_size=1, condition_on_previous_text=False, vad_filter=True,
        vad_parameters={
            "min_silence_duration_ms": 300,
            "speech_pad_ms": 200,
            "threshold": 0.3,   # 更灵敏，减少小声/短句空识别
        },
    )
    return "".join(s.text for s in segments)


_whisper = None
_whisper_lock = None
def get_whisper():
    global _whisper, _whisper_lock
    if _whisper is None:
        if os.path.isdir(MODEL_PATH) and not os.path.exists(os.path.join(MODEL_PATH, "model.bin")):
            raise FileNotFoundError(f"模型目录缺少 model.bin: {MODEL_PATH}")
        print(f"[ASR] 加载 whisper 模型: {MODEL_PATH}", flush=True)
        _whisper = WhisperModel(MODEL_PATH, device="cpu", compute_type="int8", cpu_threads=4)
        print("[ASR] 模型就绪", flush=True)
    return _whisper


# ── WS 处理器 ─────────────────────────────────────────────────────────
async def handler(ws):
    session = Session(ws)
    print(f"🔌 桥接接入: {ws.remote_address}", flush=True)
    try:
        async for message in ws:
            if isinstance(message, bytes):
                if session.listening:
                    if session.feed_audio(message):
                        raw = session.take_phrase()
                        if raw:
                            asyncio.create_task(handle_phrase(session, raw))
            else:
                try:
                    data = json.loads(message)
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type", "")
                if mtype == "hello":
                    print(f"👋 hello: transport={data.get('transport')} audio={data.get('audio_params')}", flush=True)
                    await session.send_json({"type": "hello", "transport": "websocket"})
                elif mtype == "listen":
                    state = data.get("state", "")
                    if state == "start":
                        session.listening = True
                        session.buf = []
                        session.in_speech = False
                        session.speech_frames = 0
                        session.silence_frames = 0
                        session.start_timeout_check()
                        print(f"[{_now()}] 🎤 开始监听", flush=True)
                    elif state == "stop":
                        session.listening = False
                        session.stop_timeout_check()
                        # 兜底：监听结束时如有缓冲短语，立即 ASR
                        if session.in_speech and session.buf:
                            session.flush_phrase()
                        session.buf = []
                        session.in_speech = False
                        session.speech_frames = 0
                        session.silence_frames = 0
                        print(f"[{_now()}] 🛑 停止监听", flush=True)
                elif mtype == "abort" or mtype == "abort_speaking":
                    print(f"[{_now()}] ⛔ 收到中断", flush=True)
                    session.buf = []
                    session.in_speech = False
                    # 用户打断播报=要追问,立即关闭回声抑制窗口,别把追问当回环丢
                    session.tts_playing = False
                    if session._tts_reset_task is not None:
                        session._tts_reset_task.cancel()
                        session._tts_reset_task = None
                elif mtype == "ping":
                    pass  # 心跳，无需响应
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        print(f"🔌 桥接断开: {ws.remote_address}", flush=True)


async def main():
    # 先监听 WS（协议立即可用），whisper 模型后台加载/下载
    async with websockets.serve(handler, "0.0.0.0", PORT, max_size=2 ** 22):
        print(f"🟢 xiaozhi-server 监听 0.0.0.0:{PORT} (LLM={SENSENOVA_URL})", flush=True)
        asyncio.create_task(_load_whisper_bg())
        await asyncio.Future()


async def _load_whisper_bg():
    while True:
        try:
            await asyncio.to_thread(get_whisper)
            return
        except Exception as e:
            print(f"[ASR] 模型未就绪，30s 后重试: {str(e)[:80]}", flush=True)
            await asyncio.sleep(30)


if __name__ == "__main__":
    if not SENSENOVA_KEY:
        print("❌ 缺少 SENSENOVA_API_KEY 环境变量", file=sys.stderr)
        sys.exit(1)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
