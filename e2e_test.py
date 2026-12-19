import asyncio, json, websockets, numpy as np, importlib.util, time
spec = importlib.util.spec_from_file_location("server", "/opt/data/workspace/xiaozhi-server/server.py")
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)

async def test():
    print("生成测试语音...")
    speech, _ = await srv.tts_to_opus("你叫什么名字？能做什么？")
    enc = srv.OpusEncoder()
    silence = enc.encode(np.zeros(24000, np.int16)) + enc.flush()
    async with websockets.connect('ws://127.0.0.1:8000/', max_size=2**22) as ws:
        await ws.send(json.dumps({'type':'hello','version':1,'transport':'websocket',
            'audio_params':{'format':'opus','sample_rate':16000,'channels':1,'frame_duration':60}}))
        print("握手:", (await asyncio.wait_for(ws.recv(), 5))[:50])
        await ws.send(json.dumps({'type':'listen','state':'start','mode':'manual','session_id':'t1'}))
        t0=time.time()
        for f in speech + silence:
            await ws.send(f)
        # 等到 TTS stop 才关闭
        stt=None; llm=None; tts_frames=0; phase=[]
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=60)
            except asyncio.TimeoutError:
                print("⏱ 60s 超时"); break
            if isinstance(msg, bytes):
                tts_frames += 1; continue
            d = json.loads(msg); t=d.get('type')
            if t=='stt': stt=d.get('text'); print(f"[{time.time()-t0:.1f}s] 💬 STT: {stt}")
            elif t=='llm': llm=d.get('content',''); print(f"[{time.time()-t0:.1f}s] 🤖 LLM: {llm[:80]}")
            elif t=='tts' and d.get('state')=='start': print(f"[{time.time()-t0:.1f}s] 🔈 TTS 开始")
            elif t=='tts' and d.get('state')=='sentence_start': print(f"[{time.time()-t0:.1f}s] 📝 句: {d.get('text','')[:40]}")
            elif t=='tts' and d.get('state')=='stop':
                print(f"[{time.time()-t0:.1f}s] 🔈 TTS 结束"); break
        print(f"\n总耗时 {time.time()-t0:.1f}s | STT={stt!r} LLM={llm is not None} TTS帧={tts_frames}")
asyncio.run(test())
