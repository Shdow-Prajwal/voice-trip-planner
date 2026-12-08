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
import tempfile
import time
import wave
from typing import Callable

import httpx

_SAPI = None
# Fastest working model first. The 2.5 preview is kept as a last resort because it
# is frequently quota-exhausted (429) and would otherwise add a failed round-trip
# to every sentence.
_TTS_MODELS = ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts")
_STT_MODELS = ("gemini-flash-lite-latest", "gemini-3.5-flash-lite")
_GROQ_WHISPER_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")
_STT_VOCAB_PROMPT = (
    "Travel booking voice commands in Indian English: Delhi, Mumbai, Goa, Bengaluru, Chennai, "
    "Jaipur, Udaipur, Guwahati, Kochi, Pune, Patna, Akasa Air, IndiGo, Air India, SpiceJet, "
    "Vistara, 6E, DG101, QP101, rupees, thousand, hold, confirm, cancel, quit."
)
# A 404/400 means the model does not exist for this key -> disable it for the process.
# A 429, 5xx, or timeout is transient -> cool the model down so the next sentence tries
# the others, but let it back in later instead of permanently killing neural voice.
_EXHAUSTED_TTS_MODELS: set[str] = set()
_TTS_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_TTS_MODEL_COOLDOWN_SECONDS = 20.0
# Why the last neural TTS attempt produced no audio, so /voice/tts can tell the
# browser whether Gemini is unconfigured, rate-limited, or gone (bad model name).
_TTS_LAST_FAILURE: str | None = None


def last_tts_failure() -> str | None:
    """Reason string for the most recent failed `_synthesize_gemini_wav` call."""
    return _TTS_LAST_FAILURE


def _gemini_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or None


def _groq_key() -> str | None:
    return os.environ.get("GROQ_API_KEY") or None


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


def _default_mic_energy() -> float:
    """Best-effort short RMS sample from microphone when TRIP_MIC_BARGE_IN=1."""
    if os.environ.get("TRIP_MIC_BARGE_IN", "").strip().lower() not in ("1", "true", "yes"):
        return 0.0
    try:  # pragma: no cover - optional runtime audio dependency
        import sounddevice as sd
        import array
        import math

        frames = sd.rec(400, samplerate=16000, channels=1, dtype="int16", blocking=True)
        samples = array.array("h", frames.tobytes())
        if not samples:
            return 0.0
        rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
        return float(rms)
    except Exception:
        return 0.0


def _play_wav_windows(
    wav_bytes: bytes,
    *,
    on_interrupt: Callable[[], None] | None = None,
    energy_probe: Callable[[], float] | None = None,
    vad_threshold: float = 0.08,
) -> bool:
    import winsound

    interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())
    mic_barge = energy_probe is not None or os.environ.get("TRIP_MIC_BARGE_IN", "").strip().lower() in ("1", "true", "yes")
    duration = _wav_duration(wav_bytes)
    if (not interactive and not mic_barge) or duration <= 0.1:
        winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
        return False

    try:
        import msvcrt
    except ImportError:
        msvcrt = None  # type: ignore[assignment]

    probe = energy_probe or _default_mic_energy
    tmp_wav: str | None = None
    snd_filename = getattr(winsound, "SND_FILENAME", None)
    interrupted = False
    try:
        if msvcrt is not None:
            while msvcrt.kbhit():
                msvcrt.getwch()
        if snd_filename:
            fd, tmp_wav = tempfile.mkstemp(prefix="voice_tts_", suffix=".wav")
            os.close(fd)
            with open(tmp_wav, "wb") as f:
                f.write(wav_bytes)
            winsound.PlaySound(tmp_wav, snd_filename | winsound.SND_ASYNC)
        else:
            # Test fakes without SND_FILENAME still use SND_MEMORY | SND_ASYNC.
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_ASYNC)
        deadline = time.monotonic() + duration + (0.75 if snd_filename else 0.05)
        while time.monotonic() < deadline:
            if msvcrt is not None and msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in (" ", "\r", "\n"):
                    winsound.PlaySound(None, winsound.SND_PURGE)
                    print("  [interrupted]", flush=True)
                    if on_interrupt is not None:
                        on_interrupt()
                    interrupted = True
                    return True
            if mic_barge and probe() >= vad_threshold:
                winsound.PlaySound(None, winsound.SND_PURGE)
                print("  [voice barge-in]", flush=True)
                if on_interrupt is not None:
                    on_interrupt()
                interrupted = True
                return True
            time.sleep(0.05)
        if not snd_filename:
            winsound.PlaySound(None, winsound.SND_PURGE)
    finally:
        if tmp_wav and os.path.exists(tmp_wav):
            if interrupted:
                try:
                    winsound.PlaySound(None, winsound.SND_PURGE)
                except Exception:
                    pass
            for _ in range(5):
                try:
                    os.unlink(tmp_wav)
                    break
                except OSError:
                    time.sleep(0.1)
    return False


def _synthesize_gemini_wav(text: str, api_key: str) -> bytes | None:
    global _TTS_LAST_FAILURE
    _TTS_LAST_FAILURE = None
    voice_name = os.environ.get("TRIP_TTS_VOICE", "Kore")
    payload = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}},
        },
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    now = time.monotonic()
    attempted = 0
    for model in _TTS_MODELS:
        if model in _EXHAUSTED_TTS_MODELS:
            continue
        if now < _TTS_MODEL_COOLDOWN_UNTIL.get(model, 0.0):
            continue
        attempted += 1
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            # Short timeout: a TTS call that has not answered in a few seconds is
            # already useless to an interactive voice turn, so fail over to the next
            # model rather than making the traveler wait out a 12s stall.
            resp = httpx.post(url, headers=headers, json=payload, timeout=8.0)
        except Exception as exc:
            _TTS_LAST_FAILURE = f"{model}:network_{type(exc).__name__}"
            _TTS_MODEL_COOLDOWN_UNTIL[model] = time.monotonic() + _TTS_MODEL_COOLDOWN_SECONDS
            continue
        if resp.status_code in (400, 404):
            _EXHAUSTED_TTS_MODELS.add(model)
            _TTS_LAST_FAILURE = f"{model}:http_{resp.status_code}"
            continue
        if resp.status_code == 429:
            _TTS_LAST_FAILURE = f"{model}:rate_limited"
            _TTS_MODEL_COOLDOWN_UNTIL[model] = time.monotonic() + _TTS_MODEL_COOLDOWN_SECONDS
            continue
        if resp.status_code >= 500:
            _TTS_LAST_FAILURE = f"{model}:http_{resp.status_code}"
            _TTS_MODEL_COOLDOWN_UNTIL[model] = time.monotonic() + 5.0
            continue
        if resp.status_code >= 400:
            _TTS_LAST_FAILURE = f"{model}:http_{resp.status_code}"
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
        _TTS_LAST_FAILURE = f"{model}:empty_audio"
        _TTS_MODEL_COOLDOWN_UNTIL[model] = time.monotonic() + 5.0
    if _TTS_LAST_FAILURE is None and attempted == 0:
        _TTS_LAST_FAILURE = "all_models_cooling_down"
    return None


def _split_tts_chunks(text: str, max_words: int = 24) -> list[str]:
    """Split multi-sentence speech into short chunks so first-audio latency stays low.

    A long run-on sentence is also broken at commas/clauses: otherwise the orb
    stays silent until the whole sentence has been synthesized, which is what
    makes the voice sound late next to the reply.
    """
    import re as _re

    stripped = text.strip()
    if not stripped:
        return []
    sentences = [s.strip() for s in _re.split(r"(?<=[.!?])\s+", stripped) if s.strip()]
    pieces: list[str] = []
    for sentence in sentences:
        if len(sentence.split()) <= max_words:
            pieces.append(sentence)
            continue
        clause = ""
        for part in _re.split(r"(?<=[,;:])\s+", sentence):
            if clause and len(f"{clause} {part}".split()) > max_words:
                pieces.append(clause)
                clause = part
            else:
                clause = f"{clause} {part}".strip()
        if clause:
            pieces.append(clause)
    chunks: list[str] = []
    cur: list[str] = []
    cur_words = 0
    for piece in pieces:
        w = len(piece.split())
        if cur and cur_words + w > max_words:
            chunks.append(" ".join(cur))
            cur = [piece]
            cur_words = w
        else:
            cur.append(piece)
            cur_words += w
    if cur:
        chunks.append(" ".join(cur))
    return chunks or [stripped]


def _speak_neural(
    text: str,
    *,
    on_interrupt: Callable[[], None] | None = None,
    energy_probe: Callable[[], float] | None = None,
    on_play: Callable[[], None] | None = None,
) -> bool:
    if sys.platform != "win32":
        return False
    if os.environ.get("TRIP_NEURAL_TTS", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    api_key = _gemini_key()
    if not api_key:
        return False

    # Fires once, when the first sentence's audio is ready and about to play, so
    # the printed transcript and the voice appear together instead of the text
    # landing a second or two before the speech.
    started = False

    def _start_playback() -> None:
        nonlocal started
        if started:
            return
        started = True
        if on_play is not None:
            on_play()

    chunks = _split_tts_chunks(text)
    if len(chunks) <= 1:
        wav = _synthesize_gemini_wav(text, api_key)
        if not wav:
            return False
        _start_playback()
        try:
            if on_interrupt is not None or energy_probe is not None:
                _play_wav_windows(wav, on_interrupt=on_interrupt, energy_probe=energy_probe)
            else:
                _play_wav_windows(wav)
        except Exception:
            return False
        return True

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_synthesize_gemini_wav, chunk, api_key) for chunk in chunks]
        for fut in futures:
            wav = fut.result()
            if not wav:
                return False
            _start_playback()
            try:
                if on_interrupt is not None or energy_probe is not None:
                    interrupted = _play_wav_windows(wav, on_interrupt=on_interrupt, energy_probe=energy_probe)
                else:
                    interrupted = _play_wav_windows(wav)
                if interrupted:
                    return True
            except Exception:
                return False
    return True


def _play_confirmation_chime() -> None:
    try:  # pragma: no cover - optional hardware sound cue
        if sys.platform == "win32":
            import winsound

            winsound.Beep(880, 90)
    except Exception:
        pass


def speak(
    text: str,
    *,
    tts: bool = False,
    chime: bool = False,
    on_interrupt: Callable[[], None] | None = None,
    energy_probe: Callable[[], float] | None = None,
    quiet_print: bool = False,
) -> None:
    """Say a line, and print it so a spoken run still leaves a transcript unless quiet_print is True.

    Never raises because audio is unavailable. With neural speech the transcript
    is printed when playback starts, not when synthesis starts, so the text does
    not appear on screen a second or two before the voice is heard.
    """
    printed = False

    def _print_line() -> None:
        nonlocal printed
        if printed or quiet_print:
            return
        printed = True
        print(f"Agent: {text}", flush=True)

    if not tts:
        _print_line()
        return
    try:  # pragma: no cover - depends on optional system voices / API
        if chime:
            _play_confirmation_chime()
        if _speak_neural(
            text, on_interrupt=on_interrupt, energy_probe=energy_probe, on_play=_print_line
        ):
            return
        _print_line()
        if sys.platform == "win32":
            _sapi_voice().Speak(text, 0)
        else:
            import pyttsx3

            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
    except Exception:
        pass


_NO_SPEECH_TOKEN = "__NO_SPEECH__"


def _transcribe_gemini(wav_bytes: bytes, api_key: str) -> str | None:
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": (
                            "Listen to this audio clip. If there is NO clear human speech (only silence, "
                            "fan/room noise, clicks, or speaker echo), return EXACTLY __NO_SPEECH__. "
                            "Otherwise transcribe ONLY the exact spoken English words verbatim "
                            "(preserving Indian city names, flight numbers like DG101, and numbers). "
                            "Never guess or invent words that were not clearly spoken."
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
            # A long utterance takes longer than ten seconds to transcribe, and a
            # timeout there silently threw the traveler's words away.
            resp = httpx.post(url, headers=headers, json=payload, timeout=45.0)
            if resp.status_code >= 400:
                continue
            candidates = resp.json().get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            text = " ".join(str(p.get("text") or "").strip() for p in parts if p.get("text")).strip()
            if text:
                lower = text.lower().strip(" .![]()")
                if _NO_SPEECH_TOKEN.lower() in text.lower() or lower in ("silence", "no speech", "inaudible", "background noise"):
                    return _NO_SPEECH_TOKEN
                return text
        except Exception:
            continue
    return None


def _transcribe_groq_whisper(wav_bytes: bytes, api_key: str) -> str | None:
    override = os.environ.get("TRIP_WHISPER_MODEL", "").strip()
    models = (override,) if override else _GROQ_WHISPER_MODELS
    headers = {"Authorization": f"Bearer {api_key}"}
    for model in models:
        try:
            resp = httpx.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers=headers,
                data={
                    "model": model,
                    "language": "en",
                    "prompt": _STT_VOCAB_PROMPT,
                    "response_format": "verbose_json",
                    "temperature": "0",
                },
                files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                timeout=45.0,
            )
            if resp.status_code >= 400:
                continue
            payload = resp.json()
            segments = payload.get("segments") or []
            if segments and all(float(seg.get("no_speech_prob", 0.0)) >= 0.65 for seg in segments):
                return _NO_SPEECH_TOKEN
            text = str(payload.get("text") or "").strip()
            if not text:
                return _NO_SPEECH_TOKEN
            return text
        except Exception:
            continue
    return None


def transcribe_audio(wav_bytes: bytes) -> str | None:
    """Transcribe speech WAV via Groq Whisper first (if GROQ_API_KEY set), then Gemini STT."""
    stt_mode = os.environ.get("TRIP_STT_MODE", "auto").strip().lower()
    if stt_mode == "google":
        return None
    groq_key = _groq_key()
    gemini_key = _gemini_key()
    if stt_mode in ("auto", "whisper", "groq") and groq_key:
        out = (_transcribe_groq_whisper(wav_bytes, groq_key) or "").strip()
        if out:
            return out
        if stt_mode in ("whisper", "groq"):
            return None
    if stt_mode in ("auto", "gemini") and gemini_key:
        out = (_transcribe_gemini(wav_bytes, gemini_key) or "").strip()
        if out:
            return out
    return None


def listen(prompt: str = "You: ", *, mic: bool = False, quiet_print: bool = False) -> str | None:
    """Return the next utterance, or None at end of input. Never raises on audio."""
    prompted = False
    if mic:
        try:  # pragma: no cover - depends on a microphone
            import speech_recognition as sr

            recognizer = sr.Recognizer()
            if hasattr(recognizer, "pause_threshold"):
                recognizer.pause_threshold = 1.6
            if hasattr(recognizer, "non_speaking_duration"):
                recognizer.non_speaking_duration = 0.6
            if hasattr(recognizer, "dynamic_energy_threshold"):
                recognizer.dynamic_energy_threshold = True

            unknown_err = getattr(sr, "UnknownValueError", ())
            wait_err = getattr(sr, "WaitTimeoutError", ())
            real_mic = hasattr(sr, "UnknownValueError")

            with sr.Microphone() as source:
                if real_mic:
                    # Brief acoustic settle so speaker reverb after TTS does not trigger the mic.
                    time.sleep(0.25)
                if hasattr(recognizer, "adjust_for_ambient_noise"):
                    recognizer.adjust_for_ambient_noise(source, duration=0.6 if real_mic else 0.4)
                    if real_mic and hasattr(recognizer, "energy_threshold"):
                        recognizer.energy_threshold = max(float(recognizer.energy_threshold), 450.0)

                if not quiet_print:
                    print(prompt, end="", flush=True)
                prompted = True

                for _attempt in range(12):
                    try:
                        # No forced 15s cutoff on real mic: wait until the traveler finishes reading/thinking.
                        listen_timeout = None if real_mic else 15
                        audio = recognizer.listen(source, timeout=listen_timeout, phrase_time_limit=45)
                    except Exception as exc:
                        if wait_err and isinstance(exc, wait_err):
                            continue
                        raise

                    if real_mic and hasattr(audio, "frame_data") and hasattr(audio, "get_wav_data"):
                        # Ignore ultra-short clicks/pops (< 0.35s) that cannot carry a spoken request.
                        if _wav_duration(audio.get_wav_data()) < 0.35:
                            continue

                    heard = ""
                    if hasattr(audio, "get_wav_data"):
                        stt_out = (transcribe_audio(audio.get_wav_data()) or "").strip()
                        if stt_out == _NO_SPEECH_TOKEN:
                            if real_mic:
                                continue
                            heard = ""
                        else:
                            heard = stt_out
                    if not heard:
                        try:
                            heard = recognizer.recognize_google(audio).strip()
                        except Exception as exc:
                            if unknown_err and isinstance(exc, unknown_err):
                                continue
                            raise
                    if heard:
                        if not quiet_print:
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
