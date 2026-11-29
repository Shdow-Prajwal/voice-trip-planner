"""The speech edge: Gemini neural voice/STT with offline SAPI and text fallback.

No audio dependency is required to run the agent: `listen()` reads a line and
`speak()` prints. When `--tts` or `--mic` is passed:
- If `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) is configured, `speak()` uses
  Gemini Neural TTS (`gemini-3.8-flash-lite-tts`) played in-memory via Windows
  `winsound` (with Space/Enter barge-in on interactive TTYs), falling back to
  SAPI / `pyttsx3` if offline.
- If `GEMINI_API_KEY` is configured, `listen(mic=True)` can transcribe captured
  microphone WAV audio via `gemini-flash-lite-latest` (which handles Indian
  city names and flight codes cleanly), falling back to `recognize_google`,
  and finally to keyboard input with a clear stderr notice.
"""

from __future__ import annotations

import base64
import io
import os
import sys
import time
import wave

import httpx

_SAPI = None
_TTS_MODELS = ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts")
_STT_MODELS = ("gemini-flash-lite-latest", "gemini-3.5-flash-lite")


def _gemini_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or None


def _sapi_voice():
    """One SAPI voice per process; creating it is the expensive part."""
    global _SAPI
    if _SAPI is None:
        import win32com.client

        voice = win32com.client.Dispatch("SAPI.SpVoice")
        raw_rate = os.environ.get("TRIP_TTS_RATE")
        if raw_rate is not None:
            try:
                voice.Rate = max(-10, min(10, int(raw_rate)))
            except Exception:
                pass
        _SAPI = voice
    return _SAPI


_NON_PCM_MAGIC = (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"OggS", b"fLaC", b"\x1aE\xdf\xa3")


def _ensure_wav(raw_audio: bytes, mime_type: str) -> bytes:
    """Wrap raw PCM L16 audio in a WAV container when the API returns raw PCM."""
    lower = mime_type.lower()
    mime_base = lower.split(";", 1)[0].strip()
    if "wav" in lower or raw_audio[:4] == b"RIFF":
        return raw_audio
    if any(raw_audio.startswith(sig) for sig in _NON_PCM_MAGIC):
        return raw_audio
    if mime_base and mime_base not in ("audio/pcm", "audio/l16", "audio/raw", "application/octet-stream") and "pcm" not in mime_base and "l16" not in mime_base:
        return raw_audio
    rate = 24000
    for part in mime_type.split(";"):
        if part.strip().startswith("rate="):
            try:
                rate = int(part.split("=", 1)[1])
            except ValueError:
                pass
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(raw_audio)
    return buf.getvalue()


def _wav_duration(wav_bytes: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 24000
            return frames / float(rate)
    except Exception:
        return 0.0


def _play_wav_windows(wav_bytes: bytes) -> None:
    import winsound

    interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())
    duration = _wav_duration(wav_bytes)
    if not interactive or duration <= 0.1:
        winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
        return

    import msvcrt

    winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_ASYNC)
    deadline = time.monotonic() + duration + 0.05
    while time.monotonic() < deadline:
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in (" ", "\r", "\n"):
                winsound.PlaySound(None, winsound.SND_PURGE)
                print("  [interrupted]", flush=True)
                return
        time.sleep(0.05)


def _synthesize_gemini_wav(text: str, api_key: str) -> bytes | None:
    voice_name = os.environ.get("TRIP_TTS_VOICE", "Kore")
    payload = {
        "contents": [{"parts": [{"text": f"Speak clearly and naturally: {text}"}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}},
        },
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for model in _TTS_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=12.0)
            if resp.status_code >= 400:
                continue
            candidates = resp.json().get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            for part in parts:
                inline = part.get("inlineData") or {}
                b64 = inline.get("data")
                if b64:
                    raw = base64.b64decode(b64)
                    wav = _ensure_wav(raw, str(inline.get("mimeType") or "audio/wav"))
                    if wav[:4] == b"RIFF":
                        return wav
        except Exception:
            continue
    return None


def _speak_neural(text: str) -> bool:
    if sys.platform != "win32":
        return False
    if os.environ.get("TRIP_NEURAL_TTS", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    api_key = _gemini_key()
    if not api_key:
        return False
    wav = _synthesize_gemini_wav(text, api_key)
    if not wav:
        return False
    _play_wav_windows(wav)
    return True


def speak(text: str, *, tts: bool = False) -> None:
    """Say a line, and print it so a spoken run still leaves a transcript.

    Never raises because audio is unavailable.
    """
    print(f"Agent: {text}", flush=True)
    if not tts:
        return
    try:  # pragma: no cover - depends on optional system voices / API
        if _speak_neural(text):
            return
        if sys.platform == "win32":
            _sapi_voice().Speak(text, 0)
        else:
            import pyttsx3

            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
    except Exception:
        pass


def _transcribe_gemini(wav_bytes: bytes, api_key: str) -> str | None:
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": (
                            "Transcribe the spoken travel request accurately in plain English "
                            "(preserve Indian city names, flight numbers like DG101, and numbers). "
                            "Return only the transcript text."
                        )
                    },
                    {"inlineData": {"mimeType": "audio/wav", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.0},
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for model in _STT_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=10.0)
            if resp.status_code >= 400:
                continue
            candidates = resp.json().get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            text = " ".join(str(p.get("text") or "").strip() for p in parts if p.get("text")).strip()
            if text:
                return text
        except Exception:
            continue
    return None


def listen(prompt: str = "You: ", *, mic: bool = False) -> str | None:
    """Return the next utterance, or None at end of input. Never raises on audio."""
    prompted = False
    if mic:
        try:  # pragma: no cover - depends on a microphone
            import speech_recognition as sr

            recognizer = sr.Recognizer()
            with sr.Microphone() as source:
                if hasattr(recognizer, "adjust_for_ambient_noise"):
                    recognizer.adjust_for_ambient_noise(source, duration=0.4)
                print(prompt, end="", flush=True)
                prompted = True
                audio = recognizer.listen(source, timeout=15, phrase_time_limit=20)

            heard = ""
            stt_mode = os.environ.get("TRIP_STT_MODE", "auto").strip().lower()
            api_key = _gemini_key()
            if stt_mode in ("auto", "gemini") and api_key and hasattr(audio, "get_wav_data"):
                heard = (_transcribe_gemini(audio.get_wav_data(), api_key) or "").strip()
            if not heard:
                heard = recognizer.recognize_google(audio).strip()
            print(heard, flush=True)
            return heard
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}".strip(": ")
            print(f"\n[microphone unavailable ({reason}); type instead]", file=sys.stderr, flush=True)
    try:
        line = input(prompt if not prompted else "")
    except EOFError:
        return None
    return line.strip()


def configure_console() -> None:
    """Make rupee signs and arrows printable on a Windows console."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
