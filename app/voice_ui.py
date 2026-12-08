"""Self-contained zero-text Gemini Live + Siri Aurora Orb UI (`/voice`).

Zero chat log, zero transcripts, zero flight/hotel cards, zero prices rendered
visually: preserves Sub-Theme 01 (No Screens) strictly while delivering a rich,
voice-reactive ambient orb experience.
"""

from __future__ import annotations

VOICE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
<title>Voice Trip Planner</title>
<style>
  *, *::before, *::after { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: #000000;
    overflow: hidden;
    user-select: none;
    -webkit-user-select: none;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  .stage {
    position: relative;
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    background: radial-gradient(circle at 50% 48%, rgba(28, 36, 70, 0.22) 0%, #000000 62%);
  }
  #orb {
    width: min(72vw, 380px);
    height: min(72vw, 380px);
    cursor: pointer;
    touch-action: manipulation;
  }
  .start-wrap {
    position: absolute;
    bottom: clamp(48px, 11vh, 110px);
    display: flex;
    justify-content: center;
    transition: opacity 0.35s ease, transform 0.35s ease;
  }
  .start-wrap.hidden {
    opacity: 0;
    pointer-events: none;
    transform: translateY(12px);
  }
  .start-btn {
    appearance: none;
    border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgba(255, 255, 255, 0.08);
    backdrop-filter: blur(18px);
    color: #f8fafc;
    font-size: 16px;
    font-weight: 600;
    letter-spacing: 0.2px;
    padding: 15px 30px;
    border-radius: 999px;
    cursor: pointer;
    box-shadow: 0 0 36px rgba(99, 102, 241, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.18);
    transition: transform 0.18s ease, background 0.22s ease, box-shadow 0.22s ease;
  }
  .start-btn:hover {
    background: rgba(255, 255, 255, 0.14);
    transform: scale(1.025);
    box-shadow: 0 0 46px rgba(56, 189, 248, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.25);
  }
  .start-btn:active { transform: scale(0.98); }

  .controls {
    position: absolute;
    bottom: clamp(36px, 8vh, 84px);
    display: flex;
    align-items: center;
    gap: 28px;
    transition: opacity 0.35s ease, transform 0.35s ease;
  }
  .controls.hidden {
    opacity: 0;
    pointer-events: none;
    transform: translateY(14px);
  }
  .icon-btn {
    width: 60px;
    height: 60px;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.14);
    background: rgba(255, 255, 255, 0.08);
    backdrop-filter: blur(16px);
    color: #f8fafc;
    display: grid;
    place-items: center;
    cursor: pointer;
    transition: transform 0.15s ease, background 0.2s ease, border-color 0.2s ease;
  }
  .icon-btn:hover { background: rgba(255, 255, 255, 0.16); transform: scale(1.05); }
  .icon-btn:active { transform: scale(0.95); }
  .icon-btn.muted {
    background: rgba(245, 158, 11, 0.22);
    border-color: rgba(245, 158, 11, 0.55);
    color: #fcd34d;
  }
  .icon-btn.end {
    background: rgba(239, 68, 68, 0.88);
    border-color: rgba(252, 165, 165, 0.35);
    color: #ffffff;
    box-shadow: 0 0 28px rgba(239, 68, 68, 0.35);
  }
  .icon-btn.end:hover { background: rgba(248, 113, 113, 0.96); }
  svg { width: 24px; height: 24px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }

  .state-pill {
    position: absolute;
    bottom: clamp(114px, 19vh, 174px);
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 7px 15px;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.12);
    background: rgba(15, 23, 42, 0.65);
    backdrop-filter: blur(12px);
    color: #e2e8f0;
    font-size: 13px;
    font-weight: 600;
    letter-spacing: 0.3px;
    transition: opacity 0.25s ease, border-color 0.25s ease;
  }
  .state-pill.hidden { opacity: 0; pointer-events: none; }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #38bdf8;
    box-shadow: 0 0 10px currentColor;
  }
  .state-pill[data-mode="listening"] { border-color: rgba(16, 185, 129, 0.45); color: #6ee7b7; }
  .state-pill[data-mode="listening"] .dot { background: #10b981; animation: pulseDot 1.1s infinite; }
  .state-pill[data-mode="thinking"] { border-color: rgba(129, 140, 248, 0.45); color: #c7d2fe; }
  .state-pill[data-mode="thinking"] .dot { background: #818cf8; animation: pulseDot 0.65s infinite; }
  .state-pill[data-mode="speaking"] { border-color: rgba(56, 189, 248, 0.45); color: #bae6fd; }
  .state-pill[data-mode="speaking"] .dot { background: #38bdf8; }
  .state-pill[data-mode="confirm"] { border-color: rgba(251, 191, 36, 0.55); color: #fde68a; }
  .state-pill[data-mode="confirm"] .dot { background: #fbbf24; animation: pulseDot 1.0s infinite; }
  .state-pill[data-mode="muted"] { border-color: rgba(148, 163, 184, 0.35); color: #94a3b8; }
  .state-pill[data-mode="muted"] .dot { background: #64748b; }
  @keyframes pulseDot {
    0%, 100% { transform: scale(1); opacity: 1; }
    50% { transform: scale(1.45); opacity: 0.55; }
  }
</style>
</head>
<body>
<main class="stage">
  <canvas id="orb" width="760" height="760" aria-label="Voice assistant orb"></canvas>

  <div class="state-pill hidden" id="statePill" data-mode="listening">
    <span class="dot"></span>
    <span id="stateLabel">Listening</span>
  </div>

  <div class="start-wrap" id="startWrap">
    <button class="start-btn" id="startBtn" type="button">Start to Plan a Trip</button>
  </div>

  <div class="controls hidden" id="controls">
    <button class="icon-btn" id="muteBtn" type="button" aria-label="Toggle microphone">
      <svg id="micIcon" viewBox="0 0 24 24">
        <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/>
        <path d="M19 10v2a7 7 0 0 1-14 0v-2"/>
        <line x1="12" y1="19" x2="12" y2="22"/>
      </svg>
    </button>
    <button class="icon-btn end" id="endBtn" type="button" aria-label="End voice session">
      <svg viewBox="0 0 24 24">
        <line x1="18" y1="6" x2="6" y2="18"/>
        <line x1="6" y1="6" x2="18" y2="18"/>
      </svg>
    </button>
  </div>
</main>

<script>
(() => {
  const canvas = document.getElementById("orb");
  const ctx = canvas.getContext("2d");
  const startWrap = document.getElementById("startWrap");
  const startBtn = document.getElementById("startBtn");
  const controls = document.getElementById("controls");
  const statePill = document.getElementById("statePill");
  const stateLabel = document.getElementById("stateLabel");
  const muteBtn = document.getElementById("muteBtn");
  const endBtn = document.getElementById("endBtn");

  // State machine: idle | listening | thinking | speaking
  let orbState = "idle";
  let pendingApproval = false;
  let active = false;
  let muted = false;
  let sessionId = null;
  let hasGeminiStt = false;
  let hasGeminiTts = false;
  // Fallback is decided once per session: the first line Gemini cannot say puts
  // the rest of the conversation on the browser voice, so the traveler never
  // hears two voices alternate line by line. A new session tries Gemini again.
  // One quick retry still covers a single dropped request.
  const TTS_ATTEMPT_DELAYS_MS = [0, 500];
  let lockedWebVoice = null;
  let ttsSessionFallback = false;

  // Audio graph & capture state
  let audioCtx = null;
  let micStream = null;
  let micSource = null;
  let micAnalyser = null;
  let outAnalyser = null;
  let scriptNode = null;
  let currentAudioSrc = null;
  let playbackEpoch = 0;

  // VAD recording buffers (16kHz target PCM)
  let ambientFloor = 0.014;
  let speakingUser = false;
  let lastVoiceMs = 0;
  let speechFrames = [];
  let speechSamples = 0;
  let smoothLevel = 0;
  let ignoreMicUntilMs = 0;
  let bargeInFrames = 0;
  let webSpeechRec = null;

  // ------------------------------------------------------------------ //
  // Gemini Live + Siri Aurora Multi-Ribbon Orb Renderer
  // ------------------------------------------------------------------ //
  const PALETTES = {
    idle: [
      [56, 189, 248],
      [99, 102, 241],
      [168, 85, 247],
      [45, 212, 191],
    ],
    listening: [
      [52, 211, 153],
      [34, 211, 238],
      [59, 130, 246],
      [167, 139, 250],
    ],
    thinking: [
      [129, 140, 248],
      [192, 132, 252],
      [56, 189, 248],
      [244, 114, 182],
    ],
    speaking: [
      [56, 189, 248],
      [244, 114, 182],
      [139, 92, 246],
      [45, 212, 191],
    ],
    confirm: [
      [251, 191, 36],
      [245, 158, 11],
      [56, 189, 248],
      [244, 114, 182],
    ],
  };

  function sampleAudioLevel() {
    if (orbState === "speaking" && outAnalyser) {
      const bins = new Uint8Array(outAnalyser.frequencyBinCount);
      outAnalyser.getByteFrequencyData(bins);
      let sum = 0;
      const limit = Math.min(48, bins.length);
      for (let i = 0; i < limit; i++) sum += bins[i];
      return Math.min(1, (sum / (limit * 255)) * 2.1);
    }
    if (orbState === "speaking") {
      return 0.38 + 0.25 * Math.sin(performance.now() * 0.011);
    }
    if (orbState === "listening" && micAnalyser && !muted) {
      const bins = new Uint8Array(micAnalyser.frequencyBinCount);
      micAnalyser.getByteFrequencyData(bins);
      let sum = 0;
      const limit = Math.min(40, bins.length);
      for (let i = 0; i < limit; i++) sum += bins[i];
      return Math.min(1, (sum / (limit * 255)) * 2.4);
    }
    return 0;
  }

  function renderOrb(nowMs) {
    const t = nowMs * 0.001;
    const w = canvas.width;
    const h = canvas.height;
    const cx = w * 0.5;
    const cy = h * 0.5;

    const targetLevel = sampleAudioLevel();
    smoothLevel += (targetLevel - smoothLevel) * 0.16;

    ctx.clearRect(0, 0, w, h);

    const paletteKey = (pendingApproval && orbState !== "thinking") ? "confirm" : orbState;
    const colors = PALETTES[paletteKey] || PALETTES.idle;
    const baseRadius = orbState === "idle" ? 132 : (orbState === "thinking" ? 124 : 146);
    const amp = orbState === "idle" ? 8 : (orbState === "thinking" ? 12 : 16 + smoothLevel * 62);
    const spinSpeed = orbState === "thinking" ? 1.85 : (orbState === "speaking" ? 1.15 : 0.65);

    ctx.save();
    ctx.globalCompositeOperation = "lighter";

    // Outer ambient halo
    const halo = ctx.createRadialGradient(cx, cy, baseRadius * 0.2, cx, cy, baseRadius * 2.15);
    const [r0, g0, b0] = colors[0];
    const [r1, g1, b1] = colors[1];
    halo.addColorStop(0, `rgba(${r0}, ${g0}, ${b0}, ${0.24 + smoothLevel * 0.28})`);
    halo.addColorStop(0.5, `rgba(${r1}, ${g1}, ${b1}, ${0.12 + smoothLevel * 0.16})`);
    halo.addColorStop(1, "rgba(0, 0, 0, 0)");
    ctx.fillStyle = halo;
    ctx.beginPath();
    ctx.arc(cx, cy, baseRadius * 2.15, 0, Math.PI * 2);
    ctx.fill();

    // Siri-style flowing layered aurora petals
    const layers = 5;
    const steps = 110;
    for (let l = 0; l < layers; l++) {
      const [cr, cg, cb] = colors[l % colors.length];
      const phase = t * spinSpeed * (l % 2 === 0 ? 1 : -0.82) + l * 1.25;
      const layerRadius = baseRadius + (l - 2) * 7 + smoothLevel * (14 - l * 2);

      ctx.beginPath();
      for (let i = 0; i <= steps; i++) {
        const theta = (i / steps) * Math.PI * 2;
        const w1 = Math.sin(theta * 3 + phase) * amp * 0.55;
        const w2 = Math.cos(theta * 5 - phase * 1.35) * amp * 0.35;
        const w3 = Math.sin(theta * 2 + t * 1.4 + l) * (orbState === "idle" ? 4 : 8 + smoothLevel * 18);
        const rad = layerRadius + w1 + w2 + w3;
        const x = cx + Math.cos(theta) * rad;
        const y = cy + Math.sin(theta) * rad;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();

      const grad = ctx.createRadialGradient(
        cx + Math.cos(phase) * 28,
        cy + Math.sin(phase) * 28,
        layerRadius * 0.15,
        cx,
        cy,
        layerRadius + amp
      );
      grad.addColorStop(0, `rgba(255, 255, 255, ${0.12 + smoothLevel * 0.14})`);
      grad.addColorStop(0.55, `rgba(${cr}, ${cg}, ${cb}, ${0.26 + smoothLevel * 0.24})`);
      grad.addColorStop(1, `rgba(${cr}, ${cg}, ${cb}, 0.04)`);
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.lineWidth = 1.8 + smoothLevel * 1.4;
      ctx.strokeStyle = `rgba(${cr}, ${cg}, ${cb}, ${0.55 + smoothLevel * 0.35})`;
      ctx.stroke();
    }

    // Crisp luminous inner core ring
    const core = ctx.createRadialGradient(cx, cy, 4, cx, cy, baseRadius * 0.58);
    core.addColorStop(0, `rgba(255, 255, 255, ${0.34 + smoothLevel * 0.26})`);
    core.addColorStop(0.6, `rgba(${r0}, ${g0}, ${b0}, 0.14)`);
    core.addColorStop(1, "rgba(0, 0, 0, 0)");
    ctx.fillStyle = core;
    ctx.beginPath();
    ctx.arc(cx, cy, baseRadius * 0.58, 0, Math.PI * 2);
    ctx.fill();

    ctx.restore();
    requestAnimationFrame(renderOrb);
  }
  requestAnimationFrame(renderOrb);

  // ------------------------------------------------------------------ //
  // Audio Helpers (WAV Encoder, Confirmation Chime, Playback)
  // ------------------------------------------------------------------ //
  function encodeWav16k(chunks, srcRate) {
    let total = 0;
    for (const c of chunks) total += c.length;
    const merged = new Float32Array(total);
    let offset = 0;
    for (const c of chunks) {
      merged.set(c, offset);
      offset += c.length;
    }
    const targetRate = 16000;
    const ratio = srcRate / targetRate;
    const outLen = Math.max(1, Math.floor(merged.length / ratio));
    const buf = new ArrayBuffer(44 + outLen * 2);
    const view = new DataView(buf);
    const writeStr = (pos, s) => {
      for (let i = 0; i < s.length; i++) view.setUint8(pos + i, s.charCodeAt(i));
    };
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + outLen * 2, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, targetRate, true);
    view.setUint32(28, targetRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, "data");
    view.setUint32(40, outLen * 2, true);

    let byteOffset = 44;
    for (let i = 0; i < outLen; i++) {
      const idx = Math.min(merged.length - 1, Math.floor(i * ratio));
      const s = Math.max(-1, Math.min(1, merged[idx]));
      view.setInt16(byteOffset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      byteOffset += 2;
    }
    const bytes = new Uint8Array(buf);
    let bin = "";
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      bin += String.fromCharCode(...bytes.subarray(i, i + step));
    }
    return btoa(bin);
  }

  function playConfirmationChime() {
    if (!audioCtx) return;
    try {
      const now = audioCtx.currentTime;
      [523.25, 659.25].forEach((freq, idx) => {
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, now + idx * 0.085);
        gain.gain.setValueAtTime(0.0001, now + idx * 0.085);
        gain.gain.exponentialRampToValueAtTime(0.08, now + idx * 0.085 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.085 + 0.22);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(now + idx * 0.085);
        osc.stop(now + idx * 0.085 + 0.24);
      });
    } catch (_) {}
  }

  function stopPlayback() {
    playbackEpoch += 1;
    if (currentAudioSrc) {
      try { currentAudioSrc.stop(); } catch (_) {}
      currentAudioSrc = null;
    }
    if ("speechSynthesis" in window) {
      try { window.speechSynthesis.cancel(); } catch (_) {}
    }
  }

  function pickConsistentVoice() {
    if (lockedWebVoice) return lockedWebVoice;
    if (!("speechSynthesis" in window)) return null;
    const voices = window.speechSynthesis.getVoices() || [];
    const preferred = [
      "Microsoft Aria", "Microsoft Jenny", "Microsoft Zira",
      "Microsoft Neerja", "Microsoft Heera", "Google UK English Female",
      "Google US English", "Samantha", "female",
    ];
    for (const hint of preferred) {
      const match = voices.find((v) => v.name.toLowerCase().includes(hint.toLowerCase()));
      if (match) { lockedWebVoice = match; return match; }
    }
    const en = voices.find((v) => (v.lang || "").toLowerCase().startsWith("en"));
    if (en) lockedWebVoice = en;
    return lockedWebVoice;
  }

  function playListenTick() {
    if (!audioCtx || muted) return;
    try {
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, now);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(0.025, now + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.06);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start(now);
      osc.stop(now + 0.07);
    } catch (_) {}
  }

  function setOrbState(nextState) {
    const prev = orbState;
    orbState = nextState;
    console.log("[voice] setOrbState:", prev, "->", nextState);
    if (!active) {
      statePill.classList.add("hidden");
      return;
    }
    statePill.classList.remove("hidden");
    let mode = nextState;
    let label = "Listening";
    if (muted && nextState === "listening") {
      mode = "muted";
      label = "Mic Muted";
    } else if (nextState === "thinking") {
      label = "Thinking...";
      // Mic off while thinking
      stopMicStream();
    } else if (nextState === "speaking") {
      label = pendingApproval ? "Speaking - Confirm" : "Speaking";
      // Mic off while speaking
      stopMicStream();
    } else if (nextState === "listening") {
      mode = pendingApproval ? "confirm" : "listening";
      label = pendingApproval ? "Listening (Say Yes to Confirm)" : "Listening - Speak Now";
      if (prev === "speaking") {
        ignoreMicUntilMs = performance.now() + 350;
      }
      if (prev !== "listening") {
        speakingUser = false;
        bargeInFrames = 0;
        speechFrames = [];
        speechSamples = 0;
        playListenTick();
      }
      // Mic on when listening
      startMicStream();
    }
    statePill.setAttribute("data-mode", mode);
    stateLabel.textContent = label;
  }

  function speakWebSpeech(text, epoch) {
    return new Promise((resolve) => {
      if (!("speechSynthesis" in window) || epoch !== playbackEpoch) {
        resolve();
        return;
      }
      let done = false;
      let watchdog = null;
      const finish = () => {
        if (done) return;
        done = true;
        if (watchdog) clearTimeout(watchdog);
        resolve();
      };
      // Some engines never fire onend (paused synthesis, no installed voices), so a
      // greeting must never hang the session waiting for it.
      watchdog = setTimeout(finish, Math.max(4000, text.length * 95 + 2500));
      try {
        const utter = new SpeechSynthesisUtterance(text);
        const v = pickConsistentVoice();
        if (v) utter.voice = v;
        utter.rate = 1.02;
        utter.onend = finish;
        utter.onerror = finish;
        window.speechSynthesis.speak(utter);
      } catch (err) {
        console.warn("[voice] speechSynthesis failed:", err);
        finish();
      }
    });
  }

  async function playAudioB64(b64, epoch) {
    if (epoch !== playbackEpoch) return;
    if (!audioCtx) throw new Error("no audio context");
    console.log("[voice] playAudioB64 start, audioCtx.state:", audioCtx.state);
    if (audioCtx.state !== "running") {
      try { await audioCtx.resume(); } catch (_) {}
    }
    if (audioCtx.state !== "running") {
      // A blocked output device would queue the buffer forever; let the caller fall
      // back to Web Speech instead of stalling the orb in "speaking".
      throw new Error("audio context is " + audioCtx.state);
    }
    const raw = atob(b64);
    console.log("[voice] decoded base64, raw length:", raw.length);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    try {
      const decoded = await audioCtx.decodeAudioData(bytes.buffer.slice(0));
      console.log("[voice] decodeAudioData OK, duration:", decoded.duration, "sampleRate:", decoded.sampleRate, "channels:", decoded.numberOfChannels);
      if (epoch !== playbackEpoch) return;
      await new Promise((resolve) => {
        let done = false;
        let watchdog = null;
        const finish = () => {
          if (done) return;
          done = true;
          if (watchdog) clearTimeout(watchdog);
          resolve();
        };
        const src = audioCtx.createBufferSource();
        src.buffer = decoded;
        if (!outAnalyser) {
          outAnalyser = audioCtx.createAnalyser();
          outAnalyser.fftSize = 256;
        }
        src.connect(outAnalyser);
        outAnalyser.connect(audioCtx.destination);
        currentAudioSrc = src;
        src.onended = () => {
          if (currentAudioSrc === src) currentAudioSrc = null;
          console.log("[voice] playback ended");
          finish();
        };
        // BufferSource.onended never fires if the graph is interrupted; release anyway.
        watchdog = setTimeout(() => {
          console.warn("[voice] playback watchdog fired");
          try { src.stop(); } catch (_) {}
          finish();
        }, Math.max(2500, decoded.duration * 1000 + 1500));
        src.start(0);
      });
    } catch (e) {
      console.error("[voice] audio playback failed:", e);
      throw e;
    }
  }

  async function fetchTtsChunk(text, epoch) {
    // Try the same line twice over about half a second. Gemini occasionally drops
    // a single request (429, timeout, empty audio); a quick retry keeps that one
    // blip from switching the whole session to another voice.
    for (let attempt = 0; attempt < TTS_ATTEMPT_DELAYS_MS.length; attempt++) {
      if (!active || epoch !== playbackEpoch) return null;
      const delay = TTS_ATTEMPT_DELAYS_MS[attempt];
      if (delay) await new Promise((r) => setTimeout(r, delay));
      if (!active || epoch !== playbackEpoch) return null;
      try {
        const resp = await fetch("/voice/tts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text }),
        });
        if (resp.ok) {
          const data = await resp.json();
          if (data && data.audio_b64) return data.audio_b64;
          if (data && data.reason) {
            console.warn("[voice] Gemini TTS unavailable (attempt " + (attempt + 1) + "):", data.reason);
          }
        }
      } catch (_) {}
    }
    return null;
  }

  async function speakChunks(chunks, isApproval, preloadedB64 = null) {
    if (!active || !chunks || !chunks.length) return;
    stopPlayback();
    const myEpoch = playbackEpoch;
    setOrbState("speaking");
    if (isApproval) playConfirmationChime();

    if (!hasGeminiTts || ttsSessionFallback) {
      console.log("[voice] speakChunks: web voice for this session");
      for (const ch of chunks) {
        if (!active || myEpoch !== playbackEpoch) break;
        await speakWebSpeech(ch, myEpoch);
      }
      if (myEpoch === playbackEpoch && active) setOrbState("listening");
      return;
    }

    // Prefetch the next line while the current one plays, so the reply does not
    // pause between chunks. The session stays on one voice throughout.
    const startFetch = (index) =>
      index < chunks.length && !ttsSessionFallback
        ? fetchTtsChunk(chunks[index], myEpoch)
        : Promise.resolve(null);
    let pendingAudio = preloadedB64 ? Promise.resolve(preloadedB64) : startFetch(0);

    for (let i = 0; i < chunks.length; i++) {
      if (!active || myEpoch !== playbackEpoch) break;
      const b64 = await pendingAudio;
      if (!active || myEpoch !== playbackEpoch) break;
      pendingAudio = startFetch(i + 1);

      let spoke = false;
      if (b64) {
        try {
          await playAudioB64(b64, myEpoch);
          spoke = true;
        } catch (err) {
          console.warn("[voice] TTS playback failed, web voice for this line:", err);
        }
      } else {
        console.warn("[voice] no Gemini audio for this line, switching this session to web voice");
      }
      if (!spoke && active && myEpoch === playbackEpoch) {
        if (!ttsSessionFallback) {
          ttsSessionFallback = true;
          console.warn("[voice] Gemini voice unavailable; browser voice for the rest of this session");
        }
        await speakWebSpeech(chunks[i], myEpoch);
      }
    }
    if (myEpoch === playbackEpoch && active) {
      setOrbState("listening");
    }
  }

  // ------------------------------------------------------------------ //
  // Voice Turn Submission & Continuous VAD Loop
  // ------------------------------------------------------------------ //
  async function submitTurn(payload) {
    if (!active || !sessionId) return;
    const prevState = orbState;
    setOrbState("thinking");
    try {
      const resp = await fetch("/voice/turn", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, ...payload }),
      });
      if (!resp.ok) {
        if (active) setOrbState("listening");
        return;
      }
      const data = await resp.json();
      if (!active) return;
      if (data.no_speech) {
        setOrbState(prevState === "speaking" ? "speaking" : "listening");
        return;
      }
      pendingApproval = !!data.pending_approval;
      if (data.chunks && data.chunks.length) {
        await speakChunks(data.chunks, pendingApproval);
      } else {
        setOrbState("listening");
      }
      if (data.ended) {
        await endSession();
      }
    } catch (_) {
      if (active) setOrbState("listening");
    }
  }

  function flushCapturedSpeech(minMs = 300) {
    if (!speakingUser || !audioCtx) return false;
    speakingUser = false;
    const captured = speechFrames;
    const durMs = (speechSamples / audioCtx.sampleRate) * 1000;
    speechFrames = [];
    speechSamples = 0;
    if (durMs >= minMs && captured.length) {
      const wavB64 = encodeWav16k(captured, audioCtx.sampleRate);
      submitTurn({ audio_b64: wavB64 });
      return true;
    }
    return false;
  }

  function startWavVadPipeline() {
    micSource = audioCtx.createMediaStreamSource(micStream);
    micAnalyser = audioCtx.createAnalyser();
    micAnalyser.fftSize = 256;
    micSource.connect(micAnalyser);

    // Voice-band filter (250 Hz - 3400 Hz) strips room hum/AC rumble and high-frequency hiss.
    const hpFilter = audioCtx.createBiquadFilter();
    hpFilter.type = "highpass";
    hpFilter.frequency.value = 250;
    const lpFilter = audioCtx.createBiquadFilter();
    lpFilter.type = "lowpass";
    lpFilter.frequency.value = 3400;

    scriptNode = audioCtx.createScriptProcessor(2048, 1, 1);
    micSource.connect(hpFilter);
    hpFilter.connect(lpFilter);
    lpFilter.connect(scriptNode);
    scriptNode.connect(audioCtx.destination);

    let calibCount = 0;
    let calibSum = 0;
    // A long prompt must be captured in full. The old 25-second cap cut the
    // traveler off mid-sentence, and the truncated clip then timed out in
    // transcription, so everything said before the cut vanished.
    const SILENCE_MS = 2000;
    const MIN_SPEECH_MS = 380;
    const MAX_UTTERANCE_MS = 60000;
    let speechStartMs = 0;

    scriptNode.onaudioprocess = (ev) => {
      if (!active || muted) return;
      const now = performance.now();
      if (orbState === "thinking" || now < ignoreMicUntilMs) return;

      const input = ev.inputBuffer.getChannelData(0);
      let sq = 0;
      for (let i = 0; i < input.length; i++) sq += input[i] * input[i];
      const rms = Math.sqrt(sq / input.length);

      // Calibrate room noise during initial ~0.7s while actively listening.
      if (calibCount < 16 && orbState === "listening") {
        calibCount += 1;
        calibSum += rms;
        ambientFloor = Math.max(0.012, (calibSum / calibCount) * 1.8);
        return;
      }

      if (orbState === "speaking") {
        const bargeThreshold = Math.max(ambientFloor * 3.0, 0.08);
        if (rms >= bargeThreshold) {
          bargeInFrames += 1;
          if (bargeInFrames < 3) return;
          bargeInFrames = 0;
          stopPlayback();
          orbState = "listening";
        } else {
          bargeInFrames = 0;
          return;
        }
      }

      const startThreshold = Math.max(ambientFloor * 1.45, 0.022);
      const stopThreshold = Math.max(ambientFloor * 1.12, 0.014);

      if (!speakingUser) {
        // Continuously adapt noise floor during quiet frames so background chatter doesn't trap VAD.
        if (rms < startThreshold) {
          ambientFloor = Math.max(0.010, Math.min(0.08, ambientFloor * 0.96 + rms * 0.04));
        } else {
          speakingUser = true;
          speechStartMs = now;
          lastVoiceMs = now;
          speechFrames = [new Float32Array(input)];
          speechSamples = input.length;
        }
        return;
      }

      speechFrames.push(new Float32Array(input));
      speechSamples += input.length;
      if (rms >= stopThreshold) {
        lastVoiceMs = now;
      }
      const timedOut = now - speechStartMs >= MAX_UTTERANCE_MS;
      if (timedOut || now - lastVoiceMs >= SILENCE_MS) {
        const durMs = now - speechStartMs - (timedOut ? 0 : SILENCE_MS);
        speakingUser = false;
        const captured = speechFrames;
        speechFrames = [];
        speechSamples = 0;
        if (durMs >= MIN_SPEECH_MS && audioCtx) {
          const wavB64 = encodeWav16k(captured, audioCtx.sampleRate);
          submitTurn({ audio_b64: wavB64 });
        }
      }
    };
  }

  function startBrowserSpeechFallback() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) return;
    webSpeechRec = new SR();
    webSpeechRec.continuous = true;
    webSpeechRec.interimResults = false;
    webSpeechRec.lang = "en-IN";
    webSpeechRec.onresult = (ev) => {
      if (!active || muted) return;
      const last = ev.results[ev.results.length - 1];
      if (!last || !last.isFinal) return;
      const text = (last[0] && last[0].transcript ? last[0].transcript : "").trim();
      if (!text) return;
      if (orbState === "speaking") stopPlayback();
      submitTurn({ text });
    };
    webSpeechRec.onend = () => {
      if (active) {
        try { webSpeechRec.start(); } catch (_) {}
      }
    };
    try { webSpeechRec.start(); } catch (_) {}
  }

  async function startSession() {
    if (active) return;
    active = true;
    muted = false;
    pendingApproval = false;
    ttsSessionFallback = false;
    muteBtn.classList.remove("muted");
    startWrap.classList.add("hidden");
    controls.classList.remove("hidden");
    setOrbState("thinking");
    if ("speechSynthesis" in window) window.speechSynthesis.getVoices();

    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AudioCtx();
      if (audioCtx.state === "suspended") {
        try { await audioCtx.resume(); } catch (_) {}
      }
    } catch (err) {
      // No AudioContext must not abort the session; mic capture and Web Speech can
      // still run, and the greeting simply falls back to speech synthesis.
      console.warn("[voice] audio context unavailable:", err);
      audioCtx = null;
    }

    let sData = null;
    try {
      const sResp = await fetch("/voice/session", { method: "POST" });
      if (!sResp.ok) throw new Error("session failed: HTTP " + sResp.status);
      sData = await sResp.json();
    } catch (err) {
      console.error("[voice] startSession failed:", err);
      await endSession();
      return;
    }

    sessionId = sData.session_id;
    hasGeminiStt = !!sData.has_gemini_stt;
    hasGeminiTts = !!sData.has_gemini_tts;

    // A greeting playback problem (decode, output device, TTS quota) must never end
    // the session: speakChunks falls back to Web Speech, and we always continue to
    // listening so the traveler can talk.
    try {
      if (sData.chunks && sData.chunks.length) {
        await speakChunks(sData.chunks, false, sData.greeting_audio_b64 || null);
      }
    } catch (err) {
      console.warn("[voice] greeting failed; continuing to listen:", err);
    }
    if (active && orbState !== "listening") {
      setOrbState("listening");
    }
  }

  async function endSession() {
    active = false;
    pendingApproval = false;
    stopPlayback();
    setOrbState("idle");

    if (webSpeechRec) {
      try { webSpeechRec.onend = null; webSpeechRec.stop(); } catch (_) {}
      webSpeechRec = null;
    }
    stopMicStream();

    const sid = sessionId;
    sessionId = null;
    if (sid) {
      fetch(`/voice/session/${encodeURIComponent(sid)}`, { method: "DELETE" }).catch(() => {});
    }

    controls.classList.add("hidden");
    startWrap.classList.remove("hidden");
  }

  // Stop the microphone stream and VAD pipeline completely.
  function stopMicStream() {
    if (scriptNode) {
      try { scriptNode.disconnect(); } catch (_) {}
      scriptNode = null;
    }
    if (micSource) {
      try { micSource.disconnect(); } catch (_) {}
      micSource = null;
    }
    if (micStream) {
      try { micStream.getTracks().forEach((t) => t.stop()); } catch (_) {}
      micStream = null;
    }
    micAnalyser = null;
  }

  // Start the microphone stream and VAD pipeline (only during listening).
  async function startMicStream() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      console.warn("[voice] getUserMedia not available, falling back to browser speech recognition");
      startBrowserSpeechFallback();
      return;
    }
    if (micStream) return; // already running
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      // Apply current mute state to new tracks
      if (muted) {
        micStream.getAudioTracks().forEach((t) => { t.enabled = false; });
      }
      if (hasGeminiStt) {
        startWavVadPipeline();
      } else {
        micSource = audioCtx.createMediaStreamSource(micStream);
        micAnalyser = audioCtx.createAnalyser();
        micAnalyser.fftSize = 256;
        micSource.connect(micAnalyser);
        startBrowserSpeechFallback();
      }
      console.log("[voice] Mic stream started, orbState:", orbState);
    } catch (err) {
      console.warn("[voice] getUserMedia failed:", err.name, err.message, "- falling back to browser speech recognition");
      startBrowserSpeechFallback();
    }
  }

  startBtn.addEventListener("click", startSession);
  endBtn.addEventListener("click", endSession);
  muteBtn.addEventListener("click", async () => {
    muted = !muted;
    muteBtn.classList.toggle("muted", muted);
    if (micStream) {
      micStream.getAudioTracks().forEach((t) => { t.enabled = !muted; });
    }
    // If currently listening, restart the stream to apply mute state to new tracks
    if (active && orbState === "listening") {
      stopMicStream();
      await startMicStream();
    }
    if (active) setOrbState(orbState);
  });
  // Tapping the glowing orb while speaking interrupts cleanly, or while listening sends captured speech immediately.
  canvas.addEventListener("click", () => {
    if (!active) return;
    if (orbState === "speaking") {
      stopPlayback();
      setOrbState("listening");
    } else if (orbState === "listening" && speakingUser) {
      flushCapturedSpeech(250);
    }
  });
})();
</script>
</body>
</html>
"""
