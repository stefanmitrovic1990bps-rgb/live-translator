import io
import os
import socket
import time
import wave
from flask import Flask, request, jsonify, render_template_string
from google import genai
from google.genai import types

# API ključ se čita iz bezbednih podešavanja servera (Environment Variables)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
client = genai.Client(api_key=GEMINI_API_KEY)

app = Flask(__name__)
@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "Live Translator",
        "short_name": "Translator",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b0f19",
        "theme_color": "#0b0f19",
        "icons": [
            {
                "src": "https://cdn-icons-png.flaticon.com/512/3898/3898082.png",
                "sizes": "512x512",
                "type": "image/png"
            }
        ]
    })

# Pamćenje konteksta u memoriji
istorija_izvor = []

# Redosled: Engleski prvi, Nemački drugi, Kineski treći, pa ostali jezici
LANGUAGES = [
    ("English", "en-US"),
    ("German", "de-DE"),
    ("Chinese (Mandarin)", "zh-CN"),
    ("Serbian", "sr-RS"),
    ("Spanish", "es-ES"),
    ("French", "fr-FR"),
    ("Italian", "it-IT"),
    ("Portuguese", "pt-PT"),
    ("Russian", "ru-RU"),
    ("Arabic", "ar-SA"),
    ("Hindi", "hi-IN"),
    ("Japanese", "ja-JP"),
    ("Korean", "ko-KR"),
    ("Turkish", "tr-TR"),
    ("Dutch", "nl-NL"),
    ("Polish", "pl-PL"),
    ("Hungarian", "hu-HU"),
    ("Romanian", "ro-RO"),
    ("Bulgarian", "bg-BG"),
    ("Croatian", "hr-HR"),
    ("Bosnian", "bs-BA"),
    ("Montenegrin", "sr-ME"),
    ("Slovenian", "sl-SI"),
    ("Macedonian", "mk-MK"),
    ("Albanian", "sq-AL"),
    ("Greek", "el-GR"),
    ("Czech", "cs-CZ"),
    ("Slovak", "sk-SK"),
    ("Ukrainian", "uk-UA"),
    ("Swedish", "sv-SE"),
    ("Norwegian", "nb-NO"),
    ("Danish", "da-DK"),
    ("Finnish", "fi-FI"),
    ("Hebrew", "he-IL"),
    ("Vietnamese", "vi-VN"),
    ("Thai", "th-TH"),
    ("Indonesian", "id-ID"),
    ("Malay", "ms-MY"),
    ("Filipino", "fil-PH"),
    ("Persian", "fa-IR"),
    ("Urdu", "ur-PK"),
    ("Bengali", "bn-BD"),
    ("Punjabi", "pa-IN"),
    ("Tamil", "ta-IN"),
    ("Telugu", "te-IN"),
    ("Marathi", "mr-IN"),
    ("Gujarati", "gu-IN"),
    ("Kannada", "kn-IN"),
    ("Malayalam", "ml-IN"),
    ("Swahili", "sw-KE"),
    ("Afrikaans", "af-ZA"),
    ("Amharic", "am-ET"),
    ("Armenian", "hy-AM"),
    ("Azerbaijani", "az-AZ"),
    ("Basque", "eu-ES"),
    ("Belarusian", "be-BY"),
    ("Burmese", "my-MM"),
    ("Catalan", "ca-ES"),
    ("Chinese (Cantonese)", "zh-HK"),
    ("Estonian", "et-EE"),
    ("Galician", "gl-ES"),
    ("Georgian", "ka-GE"),
    ("Icelandic", "is-IS"),
    ("Irish", "ga-IE"),
    ("Kazakh", "kk-KZ"),
    ("Khmer", "km-KH"),
    ("Kurdish", "ku-TR"),
    ("Kyrgyz", "ky-KG"),
    ("Lao", "lo-LA"),
    ("Latvian", "lv-LV"),
    ("Lithuanian", "lt-LT"),
    ("Luxembourgish", "lb-LU"),
    ("Maltese", "mt-MT"),
    ("Mongolian", "mn-MN"),
    ("Nepali", "ne-NP"),
    ("Pashto", "ps-AF"),
    ("Sinhala", "si-LK"),
    ("Somali", "so-SO"),
    ("Tajik", "tg-TJ"),
    ("Uzbek", "uz-UZ"),
    ("Welsh", "cy-GB"),
    ("Yoruba", "yo-NG"),
    ("Zulu", "zu-ZA"),
    ("Assamese", "as-IN"),
    ("Aymara", "ay-BO"),
    ("Bambara", "bm-ML"),
    ("Bashkir", "ba-RU"),
    ("Bhojpuri", "bho-IN"),
    ("Cebuano", "ceb-PH"),
    ("Chichewa", "ny-MW"),
    ("Chuvash", "cv-RU"),
    ("Corsican", "co-FR"),
    ("Dhivehi", "dv-MV"),
    ("Dogri", "doi-IN"),
    ("Esperanto", "eo"),
    ("Ewe", "ee-GH"),
    ("Faroese", "fo-FO"),
    ("Frisian", "fy-NL"),
    ("Guarani", "gn-PY"),
    ("Haitian Creole", "ht-HT"),
    ("Hausa", "ha-NG"),
    ("Hawaiian", "haw-US"),
    ("Hmong", "hmn"),
    ("Igbo", "ig-NG"),
    ("Ilocano", "ilo-PH"),
    ("Inuktitut", "iu-CA"),
    ("Javanese", "jv-ID"),
    ("Kinyarwanda", "rw-RW"),
    ("Konkani", "kok-IN"),
    ("Krio", "kri-SL"),
    ("Latin", "la"),
    ("Lingala", "ln-CD"),
    ("Luganda", "lg-UG"),
    ("Maithili", "mai-IN"),
    ("Malagasy", "mg-MG"),
    ("Maori", "mi-NZ"),
    ("Meiteilon", "mni-IN"),
    ("Mizo", "lus-IN"),
    ("Odia", "or-IN"),
    ("Oromo", "om-ET"),
    ("Quechua", "qu-PE"),
    ("Samoan", "sm-WS"),
    ("Sanskrit", "sa-IN"),
    ("Scots Gaelic", "gd-GB"),
    ("Sepedi", "nso-ZA"),
    ("Sesotho", "st-ZA"),
    ("Shona", "sn-ZW"),
    ("Sindhi", "sd-PK"),
    ("Sundanese", "su-ID"),
    ("Tatar", "tt-RU"),
    ("Tibetan", "bo-CN"),
    ("Tigrinya", "ti-ER"),
    ("Tsonga", "ts-ZA"),
    ("Turkmen", "tk-TM"),
    ("Twi", "ak-GH"),
    ("Uyghur", "ug-CN"),
    ("Wolof", "wo-SN"),
    ("Xhosa", "xh-ZA"),
    ("Yiddish", "yi"),
]

# Pomoćna funkcija sa automatskim ponovnim pokušajem kod 503 greške
def pozovi_gemini(contents):
    for pokusaj in range(3):
        try:
            return client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents
            )
        except Exception as e:
            if pokusaj < 2 and ("503" in str(e) or "UNAVAILABLE" in str(e) or "429" in str(e)):
                time.sleep(1.2)
                continue
            raise e

HTML_STRANICA = """
<!DOCTYPE html>
<html lang="en" translate="no" class="notranslate">
<head>
<link rel="manifest" href="/manifest.json">
<meta charset="UTF-8">
<meta name="google" content="notranslate">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Live Translator</title>
<style>
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { margin: 0; background: #0f172a; color: #f8fafc; display: flex; flex-direction: column; height: 100dvh; overflow: hidden; padding: 16px; }
  .top-bar { display: flex; align-items: center; justify-content: space-between; background: #1e293b; padding: 12px 12px; border-radius: 16px; margin-bottom: 16px; gap: 8px; }
  .lang { font-size: 16px; font-weight: 600; flex: 1; text-align: center; background: #0f172a; color: #f8fafc; padding: 10px 8px; border-radius: 10px; border: 1px solid #334155; cursor: pointer; }
  .swap-btn { background: #3b82f6; color: white; border: none; border-radius: 50%; width: 46px; height: 46px; font-size: 20px; cursor: pointer; flex-shrink: 0; }
  .swap-btn:active { background: #2563eb; transform: scale(0.95); }
  .chat-box { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; padding-bottom: 16px; }
  .bubble { padding: 14px 16px; border-radius: 16px; line-height: 1.4; font-size: 17px; }
  .src { background: #1e293b; color: #cbd5e1; align-self: flex-start; max-width: 90%; }
  .dst { background: #065f46; color: #ecfdf5; align-self: flex-end; max-width: 90%; font-weight: 500; }
  .speak-btn { background: transparent; border: none; color: #a7f3d0; font-size: 14px; cursor: pointer; padding: 6px 0 0 0; margin-top: 4px; display: inline-flex; align-items: center; gap: 6px; }
  .speak-btn:active { transform: scale(0.95); opacity: 0.8; }
  .status { text-align: center; color: #94a3b8; font-size: 14px; margin-bottom: 10px; min-height: 20px; }
  .controls { display: flex; gap: 10px; align-items: center; justify-content: center; padding-bottom: 10px; }
  .mic-btn { flex: 1; max-width: 240px; height: 64px; border-radius: 32px; border: none; background: #22c55e; color: #052e16; font-size: 19px; font-weight: 700; cursor: pointer; transition: 0.2s; }
  .mic-btn.recording { background: #ef4444; color: white; animation: pulse 1.2s infinite; }
  .icon-btn { width: 52px; height: 52px; border-radius: 26px; border: none; background: #334155; color: #f8fafc; font-size: 20px; cursor: pointer; flex-shrink: 0; }
  .icon-btn:active { background: #475569; transform: scale(0.95); }
  @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.7; } 100% { opacity: 1; } }

  /* Prozor sa lupom za izbor jezika */
  .modal { display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.92); z-index: 999; flex-direction: column; padding: 16px; }
  .modal.open { display: flex; }
  .modal-header { display: flex; gap: 8px; margin-bottom: 12px; }
  .search-input { flex: 1; padding: 12px 14px; border-radius: 12px; border: 1px solid #3b82f6; background: #1e293b; color: white; font-size: 16px; outline: none; }
  .close-btn { padding: 0 16px; border-radius: 12px; border: none; background: #334155; color: white; font-size: 18px; cursor: pointer; }
  .lang-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }
  .lang-item { padding: 14px 16px; background: #1e293b; border-radius: 10px; font-size: 16px; cursor: pointer; }
  .lang-item:active { background: #2563eb; }
</style>
</head>
<body>

<div class="top-bar">
  <button class="lang" id="srcLabel" onclick="otvoriPretragu('src')">🔍 English</button>
  <button class="lang" id="dstLabel" onclick="otvoriPretragu('dst')">🔍 German</button>
</div>

<div class="chat-box" id="chatBox"></div>
<div class="status" id="status">Ready. Tap microphone to speak.</div>
<div style="display:flex; align-items:center; gap:8px; margin-bottom:8px;">
  <button class="icon-btn" id="muteBtn" onclick="toggleMute()" title="Mute/Unmute" style="flex-shrink:0;">🔊</button>
  <input id="manualTextInput" type="text" placeholder="Upiši tekst za prevod..." style="flex:1; padding:12px 14px; border-radius:20px; border:none; background:#1e293b; color:white; font-size:15px; outline:none;">
  <button onclick="posaljiTekst()" style="width:44px; height:44px; border-radius:50%; border:none; background:#22c55e; color:#052e16; font-size:18px; flex-shrink:0;">➤</button>
</div>
<div class="controls" style="display:flex; align-items:center; gap:8px;">
  <button class="icon-btn" onclick="novaPrica()" title="Clear history">🗑️</button>
  <button class="icon-btn" onclick="podeliAplikaciju()" title="Share app">📤</button>
  <button class="icon-btn" onclick="document.getElementById('imgMenu').style.display='flex'" title="Camera or Gallery">📷</button>
  <input type="file" id="cameraInput" accept="image/*" capture="environment" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
  <input type="file" id="galleryInput" accept="image/*" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
  <div id="imgMenu" onclick="this.style.display='none'" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,0.6); z-index:9999; align-items:center; justify-content:center; gap:15px;">
    <button onclick="event.stopPropagation(); document.getElementById('cameraInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#16a34a; color:white;">📷 Kamera</button>
    <button onclick="event.stopPropagation(); document.getElementById('galleryInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#2563eb; color:white;">🖼️ Galerija</button>
</div>
  <button class="mic-btn" id="micBtn" onclick="toggleSnimanje()" style="flex:1;">🎤 TALK</button>
</div>

<div class="modal" id="langModal">
  <div class="modal-header">
    <input type="text" class="search-input" id="searchInput" placeholder="🔍 Search language..." oninput="filtrirajJezike()">
    <button class="close-btn" onclick="zatvoriPretragu()">✕</button>
  </div>
  <div class="lang-list" id="langList"></div>
</div>

<script>
  const SVI_JEZICI_DEFAULT = {{ languages | tojson }};
  let listaJezika = [...SVI_JEZICI_DEFAULT];

  // Učitaj sačuvani redosled jezika (poslednji kliknut ide na 1. mesto)
  try {
    const saved = JSON.parse(localStorage.getItem("redosled_jezika") || "null");
    if (Array.isArray(saved) && saved.length > 0) {
      const mapa = new Map(SVI_JEZICI_DEFAULT.map(x => [x[0], x]));
      const uredjena = saved.map(ime => mapa.get(ime)).filter(Boolean);
      const ostali = SVI_JEZICI_DEFAULT.filter(x => !saved.includes(x[0]));
      listaJezika = [...uredjena, ...ostali];
    }
  } catch (e) {}

  let srcLang = localStorage.getItem("zadnji_src") || "English";
  let dstLang = localStorage.getItem("zadnji_dst") || "German";
  let aktivnaStrana = "src";

  let autoMode = false;
  let snimam = false;
  let mediaRecorder = null;
  let audioChunks = [];
  let globalStream = null;
  let audioCtx = null;
  let analyser = null;
  let vadInterval = null;
  let spokeInCycle = false;
  let lastVoiceTime = 0;
  let cycleStartTime = 0;

  // Podešavanja za pauzu i gašenje (u milisekundama)
  const SILENCE_TO_TRANSLATE_MS = 3000;   // 3 sekunde pauze -> šalje na prevod
  const NO_SPEECH_AUTO_OFF_MS = 10000;    // 10 sekundi tišine -> gasi se samo
  const VOICE_THRESHOLD = 18;             // Prag jačine glasa (veći broj = ignoriše tiši šum)

  function nadjiKod(ime) {
    const found = SVI_JEZICI_DEFAULT.find(x => x[0] === ime);
    return found ? found[1] : "en-US";
  }

  function pomeriNaVrh(ime) {
    const idx = listaJezika.findIndex(x => x[0] === ime);
    if (idx > -1) {
      const [izabrani] = listaJezika.splice(idx, 1);
      listaJezika.unshift(izabrani);
      try {
        localStorage.setItem("redosled_jezika", JSON.stringify(listaJezika.map(x => x[0])));
      } catch (e) {}
    }
  }

  function osveziEkran() {
    localStorage.setItem("zadnji_src", srcLang);
    localStorage.setItem("zadnji_dst", dstLang);
    document.getElementById("srcLabel").innerText = "🔍 " + srcLang;
    document.getElementById("dstLabel").innerText = "🔍 " + dstLang;
  }

  function otvoriPretragu(strana) {
    aktivnaStrana = strana;
    document.getElementById("searchInput").value = "";
    prikaziListu(listaJezika);
    document.getElementById("langModal").classList.add("open");
    setTimeout(() => document.getElementById("searchInput").focus(), 100);
  }

  function zatvoriPretragu() {
    document.getElementById("langModal").classList.remove("open");
  }

  function prikaziListu(lista) {
    const container = document.getElementById("langList");
    container.innerHTML = "";
    lista.forEach(item => {
      const div = document.createElement("div");
      div.className = "lang-item";
      div.innerText = item[0];
      div.onclick = async () => {
        if (aktivnaStrana === "src") srcLang = item[0];
        else dstLang = item[0];
        pomeriNaVrh(item[0]);
        osveziEkran();
        zatvoriPretragu();
        document.getElementById("chatBox").innerHTML = "";
        document.getElementById("status").innerText = `${srcLang} ↔ ${dstLang}`;
        await fetch("/reset", { method: "POST" });
      };
      container.appendChild(div);
    });
  }

  function filtrirajJezike() {
    const upit = document.getElementById("searchInput").value.toLowerCase();
    const filtrirani = listaJezika.filter(item => item[0].toLowerCase().includes(upit));
    prikaziListu(filtrirani);
  }

  async function zameniJezike() {
    let temp = srcLang;
    srcLang = dstLang;
    dstLang = temp;
    osveziEkran();
    document.getElementById("chatBox").innerHTML = "";
    document.getElementById("status").innerText = `${srcLang} ↔ ${dstLang}`;
    await fetch("/reset", { method: "POST" });
  }

  async function novaPrica() {
    document.getElementById("chatBox").innerHTML = "";
    document.getElementById("status").innerText = "Cleared.";
    await fetch("/reset", { method: "POST" });
  }

  // Deljenje aplikacije na Viber, WhatsApp, Telegram i društvene mreže
  async function podeliAplikaciju() {
    const shareData = {
      title: "Live Translator AI",
      text: "Check out this awesome real-time AI voice & camera translator! Works great for travel, work and daily conversations.",
      url: window.location.href
    };
    if (navigator.share) {
      try {
        await navigator.share(shareData);
      } catch (e) {}
    } else {
      try {
        await navigator.clipboard.writeText(shareData.text + " " + shareData.url);
        document.getElementById("status").innerText = "Link copied! Paste in Viber/WhatsApp/Telegram.";
      } catch (e) {
        alert("Copy this link: " + shareData.url);
      }
    }
  }

  function dodajPoruku(tekst, klasa, jezik = null) {
    const div = document.createElement("div");
    div.className = "bubble " + klasa;

    const span = document.createElement("div");
    span.innerText = tekst;
    div.appendChild(span);

    // Dugme za ponovno slušanje ispod svakog prevoda
    if (klasa === "dst" && jezik) {
      const btn = document.createElement("button");
      btn.className = "speak-btn";
      btn.innerHTML = "🔊 Listen again";
      btn.onclick = () => procitaj(tekst, jezik);
      div.appendChild(btn);
    }

    const box = document.getElementById("chatBox");
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  }

  function procitaj(tekst, jezik, onDone = null) {
    if (utisano || !("speechSynthesis" in window)) {
      if (onDone) onDone();
      return;
    }
    window.speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(tekst);
    u.lang = nadjiKod(jezik);
    u.rate = 1.0;
    u.volume = 1.0;
    if (onDone) {
      u.onend = () => onDone();
      u.onerror = () => onDone();
    }
    window.speechSynthesis.speak(u);
  }

  // Slanje slike za prevod teksta (fotoaparat)
  async function posaljiSliku(input) {
    if (!input.files || !input.files[0]) return;
    const file = input.files[0];
    const status = document.getElementById("status");
    status.innerText = "Reading & translating photo...";
    const formData = new FormData();
    formData.append("image", file);
    formData.append("dst", dstLang);

    try {
      const res = await fetch("/translate_image", { method: "POST", body: formData });
      const data = await res.json();
      if (data.error) {
        status.innerText = "Error: " + data.error;
        return;
      }
      if (!data.translated) {
        status.innerText = "No text found in image.";
        return;
      }
      dodajPoruku("📷 " + (data.original || "Photo text"), "src");
      dodajPoruku(data.translated, "dst", dstLang);
      status.innerText = "Done.";
      procitaj(data.translated, dstLang);
    } catch (err) {
      status.innerText = "Photo error: " + err.message;
    } finally {
      input.value = "";
    }
  }

  async function pripremiMikrofon() {
    if (!globalStream) {
      globalStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1
        }
      });
    }
    if (!audioCtx) {
      const AudioContextClass = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioContextClass();
      const source = audioCtx.createMediaStreamSource(globalStream);
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 512;
      source.connect(analyser);
    }
    if (audioCtx.state === "suspended") {
      await audioCtx.resume();
    }
    return globalStream;
  }

  function zaustaviVad() {
    if (vadInterval) {
      clearInterval(vadInterval);
      vadInterval = null;
    }
  }

  function ugasiSve(poruka = "Stopped.") {
    autoMode = false;
    snimam = false;
    zaustaviVad();
    if (window.speechSynthesis) window.speechSynthesis.cancel();
    if (mediaRecorder && mediaRecorder.state === "recording") {
      try { mediaRecorder.stop(); } catch (e) {}
    }
    if (mediaRecorder && mediaRecorder.stream) {
            mediaRecorder.stream.getTracks().forEach(t => t.stop());
            mediaRecorder = null;
        }
    const btn = document.getElementById("micBtn");
    btn.classList.remove("recording");
    btn.innerText = "🎤 TALK";
    document.getElementById("status").innerText = poruka;
  }

  async function pokreniCiklus() {
    if (!autoMode) return;
    const btn = document.getElementById("micBtn");
    const status = document.getElementById("status");

    try {
      const stream = await pripremiMikrofon();
      mediaRecorder = new MediaRecorder(stream);
      audioChunks = [];
      spokeInCycle = false;
      cycleStartTime = Date.now();
      lastVoiceTime = Date.now();

      mediaRecorder.ondataavailable = e => {
        if (e.data && e.data.size > 0) audioChunks.push(e.data);
      };

      mediaRecorder.onstop = async () => {
        zaustaviVad();
        // Ako nije bilo glasa ili je snimak prazan, samo prekini
        if (!spokeInCycle || audioChunks.length === 0) {
          if (autoMode && !spokeInCycle) {
            ugasiSve("No voice detected for 10s. Stopped.");
          }
          return;
        }

        const blob = new Blob(audioChunks, { type: "audio/webm" });
        status.innerText = "Translating with Gemini AI...";
        const formData = new FormData();
        formData.append("audio", blob, "govor.webm");
        formData.append("src", srcLang);
        formData.append("dst", dstLang);

        try {
          const res = await fetch("/translate", { method: "POST", body: formData });
          const data = await res.json();

          if (data.error) {
            status.innerText = "Error: " + data.error;
            if (autoMode) setTimeout(() => { if (autoMode) pokreniCiklus(); }, 1000);
            return;
          }

          if (!data.original || !data.translated) {
            if (autoMode) {
              status.innerText = "Listening again...";
              pokreniCiklus();
            } else {
              status.innerText = "Stopped.";
            }
            return;
          }

          const targetLang = data.target_lang || dstLang;
          dodajPoruku(data.original, "src");
          dodajPoruku(data.translated, "dst", targetLang);
          status.innerText = "Speaking...";

          // Čim završi izgovaranje prevoda, automatski ponovo pali TALK (ako nije ručno zaustavljeno)
          procitaj(data.translated, targetLang, () => {
            if (autoMode) {
              setTimeout(() => { if (autoMode) pokreniCiklus(); }, 250);
            } else {
              status.innerText = "Done.";
            }
          });
        } catch (err) {
          status.innerText = "Network error: " + err.message;
          if (autoMode) {
            setTimeout(() => { if (autoMode) pokreniCiklus(); }, 1200);
          }
        }
      };

      mediaRecorder.start();
      snimam = true;
      btn.classList.add("recording");
      btn.innerText = "⏹ STOP";
      status.innerText = `Listening (${srcLang} ↔ ${dstLang})...`;

      const dataArray = new Uint8Array(analyser.frequencyBinCount);
      zaustaviVad();
      vadInterval = setInterval(() => {
        if (!autoMode || !snimam) {
          zaustaviVad();
          return;
        }
        analyser.getByteFrequencyData(dataArray);
        let sum = 0;
        for (let i = 0; i < dataArray.length; i++) sum += dataArray[i];
        const avg = sum / dataArray.length;
        const now = Date.now();

        if (avg > VOICE_THRESHOLD) {
          spokeInCycle = true;
          lastVoiceTime = now;
          status.innerText = "Speaking...";
        } else {
          if (spokeInCycle) {
            const silentMs = now - lastVoiceTime;
            if (silentMs >= SILENCE_TO_TRANSLATE_MS) {
              snimam = false;
              zaustaviVad();
              if (mediaRecorder && mediaRecorder.state === "recording") {
                mediaRecorder.stop();
              }
            }
          } else {
            const waitingMs = now - cycleStartTime;
            if (waitingMs >= NO_SPEECH_AUTO_OFF_MS) {
              ugasiSve("No voice for 10s. Stopped.");
            }
          }
        }
      }, 150);
    } catch (err) {
      ugasiSve("Microphone error: " + err.message);
    }
  }
document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
        try { ugasiSve("Paused (app in background)."); } catch (e) {}
        try { window.speechSynthesis.cancel(); } catch (e) {}
    }
});

window.addEventListener("pagehide", () => {
    try { ugasiSve("Paused."); } catch (e) {}
    try { window.speechSynthesis.cancel(); } catch (e) {}
});

window.addEventListener("blur", () => {
    try { ugasiSve("Paused."); } catch (e) {}
    try { window.speechSynthesis.cancel(); } catch (e) {}
});
  async function toggleSnimanje() {
    if (!autoMode) {
      autoMode = true;
      await pokreniCiklus();
    } else {
      // Ako si već pričao, ručni klik na STOP zaustavlja snimanje i odmah šalje na prevod!
      const bioJeGlas = spokeInCycle;
      autoMode = false;
      snimam = false;
      zaustaviVad();
      if (mediaRecorder && mediaRecorder.state === "recording") {
        try { mediaRecorder.stop(); } catch (e) {}
      }
      const btn = document.getElementById("micBtn");
      btn.classList.remove("recording");
      btn.innerText = "🎤 TALK";
      if (!bioJeGlas) {
        if (window.speechSynthesis) window.speechSynthesis.cancel();
        document.getElementById("status").innerText = "Stopped.";
      } else {
        document.getElementById("status").innerText = "Translating with Gemini AI...";
      }
    }
  }

  osveziEkran();

  async function posaljiTekst() {
    const input = document.getElementById("manualTextInput");
    const tekst = input.value.trim();
    if (!tekst) return;
    input.value = "";
    const status = document.getElementById("status");
    status.innerText = "Translating...";
    try {
      const res = await fetch("/translate_text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: tekst, src: srcLang, dst: dstLang })
      });
      const data = await res.json();
      if (data.error) { status.innerText = "Error: " + data.error; return; }
      dodajPoruku(tekst, "src");
      dodajPoruku(data.translated, "dst", dstLang);
      status.innerText = "Done.";
      procitaj(data.translated, dstLang);
    } catch (e) {
      status.innerText = "Error: " + e.message;
    }
  }

  let utisano = false;
  function toggleMute() {
    utisano = !utisano;
    const btn = document.getElementById("muteBtn");
    btn.innerText = utisano ? "🔇" : "🔊";
    if (utisano && window.speechSynthesis) {
      window.speechSynthesis.cancel();
    }
  }
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_STRANICA, languages=LANGUAGES)

@app.route("/reset", methods=["POST"])
def reset():
    istorija_izvor.clear()
    return jsonify({"ok": True})

@app.route("/translate", methods=["POST"])
def translate():
    audio_file = request.files.get("audio")
    src = request.form.get("src", "English")
    dst = request.form.get("dst", "German")

    if not audio_file:
        return jsonify({"error": "No audio file."}), 400

    audio_bytes = audio_file.read()
    mime = audio_file.content_type or "audio/webm"
    try:
        prompt = (
            f"Listen very carefully to this audio recording. "
            f"Only two languages are allowed in this conversation: '{src}' and '{dst}'. "
            f"1. Detect which of these two languages ({src} or {dst}) the speaker is actually speaking. "
            f"If the audio contains only background noise, silence, music, or speech in any OTHER language besides {src} and {dst}, "
            f"return empty strings for all fields. "
            f"2. Transcribe every spoken word verbatim as natural, grammatically correct speech in the detected language, using its standard native script. "
            f"Reconstruct words by full sentence context rather than splitting them into nonsensical syllables. "
            f"Keep product names and proper nouns verbatim as spoken. "
            f"3. If the detected language is '{src}', translate accurately and naturally into '{dst}' with perfect native grammar and exact meaning. "
            f"If the detected language is '{dst}', translate accurately and naturally into '{src}' with perfect native grammar and exact meaning. "
            f"Use ONLY the clean native script of the target language. "
            f"Never invent words, never skip words, and keep the exact intended meaning. "
            f"Never mix scripts or letters between '{src}' and '{dst}'. "
            f"Translate every word with its exact literal meaning, never replacing specific nouns with broader or different categories. "
            f"Return ONLY valid JSON with three keys: \"original\", \"translated\", and \"target_lang\". "
            f"No markdown, no backticks, no extra text."
    )
         
        odgovor = pozovi_gemini([
            types.Part.from_bytes(data=audio_bytes, mime_type=mime),
            prompt
        ])

        raw_text = (odgovor.text or "").strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.replace("```json", "").replace("```", "").strip()

        import json
        rezultat = json.loads(raw_text)
        novi_tekst = str(rezultat.get("original", "")).strip()
        prevod = str(rezultat.get("translated", "")).strip()
        target_lang = str(rezultat.get("target_lang", dst)).strip() or dst

        return jsonify({
            "original": novi_tekst,
            "translated": prevod,
            "target_lang": target_lang
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/translate_image", methods=["POST"])
def translate_image():
    image_file = request.files.get("image")
    dst = request.form.get("dst", "German")

    if not image_file:
        return jsonify({"error": "No image file."}), 400

    image_bytes = image_file.read()
    mime = image_file.content_type or "image/jpeg"

    try:
        odgovor_ocr = pozovi_gemini([
            types.Part.from_bytes(data=image_bytes, mime_type=mime),
            "Extract all visible text from this image accurately. Return ONLY the extracted text, nothing else. If there is no text, return empty."
        ])
        tekst = (odgovor_ocr.text or "").strip()
        if not tekst:
            return jsonify({"original": "", "translated": ""})

        odgovor_prevod = pozovi_gemini(
            f"Translate the following text into natural, fluent {dst} (if {dst} is Serbian, use Latin script). "
            f"Output ONLY the translation.\n\n{tekst}"
        )
        prevod = (odgovor_prevod.text or "").strip()
        return jsonify({"original": tekst, "translated": prevod})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/translate_text", methods=["POST"])
def translate_text():
    data = request.get_json() or {}
    tekst = (data.get("text") or "").strip()
    src = data.get("src", "English")
    dst = data.get("dst", "German")
    if not tekst:
        return jsonify({"error": "Empty text."}), 400
    try:
        odgovor = pozovi_gemini(
           f"You are an expert human translator. Silently fix any typos, missing letters, slang, or keyboard mistakes in the source text and translate the intended natural meaning from {src} into {dst} (use Latin script if Serbian). Never translate idioms or words like 'i vi' literally if they mean 'also/too'. Output ONLY the final translation.\n\n{tekst}"
        )
        return jsonify({"translated": (odgovor.text or "").strip()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
