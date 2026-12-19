import numpy as np, asyncio, importlib.util
spec = importlib.util.spec_from_file_location("server", "/opt/data/workspace/xiaozhi-server/server.py")
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)

# 1. Opus 编解码往返
enc = srv.OpusEncoder()
pcm = (np.sin(np.arange(960*5)*0.02)*8000).astype(np.int16)
frames = enc.encode(pcm) + enc.flush()
print(f"1) encode: {len(pcm)} 样本 → {len(frames)} 帧 Opus")

# 2. opus_to_pcm16k_f32 (帧列表 → 16k float32)
pcmf = srv.opus_to_pcm16k_f32(frames)
print(f"2) opus→pcm16k_f32: {pcmf.size} 样本 @16kHz (≈{pcmf.size/16000:.2f}s), 峰值 {np.abs(pcmf).max():.3f}")

# 3. TTS 链路 (edge-tts → mp3 → pcm → opus)
async def t():
    fr = await srv.tts_to_opus("你好，我是极极。")
    d = srv.OpusDecoder()
    tot = sum(d.decode(f).size for f in fr)
    print(f"3) TTS: → {len(fr)} 帧 Opus, {sum(len(f) for f in fr)} 字节, 解码 {tot} 样本 ≈ {tot/48000:.1f}s")
asyncio.run(t())
