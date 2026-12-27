import os
import json
import base64
import asyncio
import threading
from flask import Flask, render_template_string
from flask_sock import Sock
from google import genai
from google.genai import types

app = Flask(__name__)
sock = Sock(app)

API_KEY = os.environ.get("GEMINI_API_KEY")
client = genai.Client(api_key=API_KEY, http_options={"api_version": "v1alpha"})

# Najbrži i najprecizniji model za razgovor i prevod uživo (Live API)
LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-09-2025"

HTML_STRANICA = """<!DOCTYPE html>
<html lang="sr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Live Prevodilac</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: #0f172a; color: #f8fafc; display: flex; flex-direction: column; height: 100vh; padding: 14px; }
  .top-bar { display: flex; gap: 10px; margin-bottom: 12px; }
  select {
    flex: 1; padding: 14px; border-radius: 14px; border: 1px solid #334155;
    background: #1e293b; color: #fff; font-size: 16px; font-weight: 600;
  }
  .chat-box {
    flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 10px;
    padding: 8px 2px; margin-bottom: 10px;
  }
  .msg {
    max-width: 85%; padding: 12px 16px; border-radius: 18px; font-size: 18px; line-height: 1.4;
    word-wrap: break-word;
  }
  .msg.ai { align-self: flex-end; background: #15803d; color: #fff; border-bottom-right-radius: 4px; }
  .status { text-align: center; color: #94a3b8; font-size: 14px; margin-bottom: 10px; min-height: 20px; }
  .btn-row { display: flex; gap: 10px; }
  button.talk {
    flex: 1; padding: 20px; border: none; border-radius: 30px; font-size: 20px; font-weight: 700;
    background: #22c55e; color: #052e16; cursor: pointer; transition: 0.15s;
  }
  button.talk.active { background: #ef4444; color: #fff; }
</style>
</head>
<body>

<div class="top-bar">
  <select id="lang1">
    <option value="Serbian" selected>Serbian</option>
    <option value="Russian">Russian</option>
    <option value="English">English</option>
    <option value="German">German</option>
    <option value="Hungarian">Hungarian</option>
    <option value="Chinese">Chinese</option>
    <option value="Italian">Italian</option>
    <option value="French">French</option>
    <option value="Spanish">Spanish</option>
  </select>
  <select id="lang2">
    <option value="Russian" selected>Russian</option>
    <option value="Serbian">Serbian</option>
    <option value="English">English</option>
    <option value="German">German</option>
    <option value="Hungarian">Hungarian</option>
    <option value="Chinese">Chinese</option>
    <option value="Italian">Italian</option>
    <option value="French">French</option>
    <option value="Spanish">Spanish</option>
  </select>
</div>

<div class="chat-box" id="chatBox"></div>
<div class="status" id="status">Spremno. Pritisni TALK i pričaj normalno.</div>

<div class="btn-row">
  <button class="talk" id="talkBtn" onclick="toggleLive()">🎤 TALK</button>
</div>

<script>
let ws = null;
let audioCtx = null;
let playCtx = null;
let mediaStream = null;
let processor = null;
let isRunning = false;
let currentBubble = null;
let nextPlayTime = 0;

function addOrAppendBubble(text) {
  const box = document.getElementById("chatBox");
  if (!currentBubble) {
    currentBubble = document.createElement("div");
    currentBubble.className = "msg ai";
    currentBubble.textContent = "";
    box.appendChild(currentBubble);
  }
  currentBubble.textContent += text;
  box.scrollTop = box.scrollHeight;
}

function playPcm24k(base64Data) {
  if (!playCtx) playCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
  const binary = atob(base64Data);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  const int16 = new Int16Array(bytes.buffer);
  const float32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768.0;

  const buffer = playCtx.createBuffer(1, float32.length, 24000);
  buffer.getChannelData(0).set(float32);

  const src = playCtx.createBufferSource();
  src.buffer = buffer;
  src.connect(playCtx.destination);

  const now = playCtx.currentTime;
  if (nextPlayTime < now) nextPlayTime = now;
  src.start(nextPlayTime);
  nextPlayTime += buffer.duration;
}

async function toggleLive() {
  if (isRunning) { stopLive(); return; }

  const btn = document.getElementById("talkBtn");
  const status = document.getElementById("status");
  const l1 = document.getElementById("lang1").value;
  const l2 = document.getElementById("lang2").value;

  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/live`);

  status.textContent = "Povezivanje...";

  ws.onopen = async () => {
    ws.send(JSON.stringify({ type: "init", lang1: l1, lang2: l2 }));
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          sampleRate: 16000
        }
      });
      audioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
      const source = audioCtx.createMediaStreamSource(mediaStream);
      processor = audioCtx.createScriptProcessor(4096, 1, 1);

      processor.onaudioprocess = (e) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) return;
        const input = e.inputBuffer.getChannelData(0);
        const pcm16 = new Int16Array(input.length);
        for (let i = 0; i < input.length; i++) {
          let s = Math.max(-1, Math.min(1, input[i]));
          pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
        }
        const bytes = new Uint8Array(pcm16.buffer);
        let bin = "";
        for (let i = 0; i < bytes.byteLength; i++) bin += String.fromCharCode(bytes[i]);
        ws.send(JSON.stringify({ type: "audio", data: btoa(bin) }));
      };

      source.connect(processor);
      processor.connect(audioCtx.destination);

      isRunning = true;
      btn.classList.add("active");
      btn.textContent = "⏹ STOP";
      status.textContent = "Slušam uživo... (" + l1 + " ↔ " + l2 + ")";
    } catch (err) {
      status.textContent = "Greška sa mikrofonom: dozvoli pristup.";
      stopLive();
    }
  };

  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === "text") {
      addOrAppendBubble(msg.data);
    } else if (msg.type === "audio") {
      playPcm24k(msg.data);
    } else if (msg.type === "turn_complete") {
      currentBubble = null;
    } else if (msg.type === "error") {
      status.textContent = "Greška: " + msg.data;
    }
  };

  ws.onclose = () => { stopLive(); };
}

function stopLive() {
  isRunning = false;
  currentBubble = null;
  if (processor) { processor.disconnect(); processor = null; }
  if (audioCtx) { audioCtx.close(); audioCtx = null; }
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  if (ws) { ws.close(); ws = null; }

  const btn = document.getElementById("talkBtn");
  btn.classList.remove("active");
  btn.textContent = "🎤 TALK";
  document.getElementById("status").textContent = "Zaustavljeno. Pritisni TALK za novi razgovor.";
}
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_STRANICA)

@sock.route("/live")
def live_socket(ws):
    init_raw = ws.receive()
    if not init_raw:
        return
    init = json.loads(init_raw)
    lang1 = init.get("lang1", "Serbian")
    lang2 = init.get("lang2", "Russian")

    system_prompt = (
        f"You are a strict, real-time two-way voice interpreter between {lang1} and {lang2}. "
        f"If the speaker speaks {lang1}, translate EVERY word accurately and naturally into {lang2}. "
        f"If the speaker speaks {lang2}, translate EVERY word accurately and naturally into {lang1}. "
        f"NEVER drop syllables, NEVER summarize, NEVER answer the speaker's question, and NEVER add commentary. "
        f"Output ONLY the exact translation."
    )

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=types.Content(parts=[types.Part(text=system_prompt)]),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )

    async def run_session():
        try:
            async with client.aio.live.connect(model=LIVE_MODEL, config=config) as session:
                stop_event = asyncio.Event()

                async def read_from_gemini():
                    try:
                        async for response in session.receive():
                            sc = response.server_content
                            if not sc:
                                continue
                            if sc.output_transcription and sc.output_transcription.text:
                                ws.send(json.dumps({"type": "text", "data": sc.output_transcription.text}))
                            if sc.model_turn:
                                for part in sc.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        b64 = base64.b64encode(part.inline_data.data).decode("ascii")
                                        ws.send(json.dumps({"type": "audio", "data": b64}))
                            if sc.turn_complete:
                                ws.send(json.dumps({"type": "turn_complete"}))
                    except Exception as e:
                        ws.send(json.dumps({"type": "error", "data": str(e)}))
                    finally:
                        stop_event.set()

                def read_from_browser():
                    loop = asyncio.get_event_loop()
                    try:
                        while not stop_event.is_set():
                            raw = ws.receive()
                            if raw is None:
                                break
                            msg = json.loads(raw)
                            if msg.get("type") == "audio":
                                pcm_bytes = base64.b64decode(msg["data"])
                                asyncio.run_coroutine_threadsafe(
                                    session.send_realtime_input(
                                        audio=types.Blob(data=pcm_bytes, mime_type="audio/pcm;rate=16000")
                                    ),
                                    loop
                                )
                    except Exception:
                        pass
                    finally:
                        loop.call_soon_threadsafe(stop_event.set)

                gemini_task = asyncio.create_task(read_from_gemini())
                browser_thread = threading.Thread(target=read_from_browser, daemon=True)
                browser_thread.start()

                await stop_event.wait()
                gemini_task.cancel()
        except Exception as e:
            try:
                ws.send(json.dumps({"type": "error", "data": str(e)}))
            except Exception:
                pass

    asyncio.run(run_session())

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
