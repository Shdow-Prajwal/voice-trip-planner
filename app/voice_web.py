"""Session manager and audio bridge for the screenless `/voice` Live Orb UI.

Zero visual text or option lists are exposed in the traveler UI; all bookings,
approvals, and ledger invariants execute through the same `InProcessApi` +
`LLMBrain`/`Brain` MCP pipeline, while optional voice turns are mirrored to `/xray`
so judges can audit backstage integrity.
"""

from __future__ import annotations

import base64
import os
import sys
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from . import db

_MAX_SESSIONS = 32
_GREETING = "Tell me where you want to go, the dates, and your budget."
_QUIT_WORDS = frozenset({"quit", "quite", "exit", "bye", "stop", "goodbye"})


@dataclass
class _LiveSession:
    session_id: str
    principal: str | None
    mode: str
    brain: Any
    closed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_SESSIONS_LOCK = threading.Lock()
_SESSIONS: OrderedDict[str, _LiveSession] = OrderedDict()
_GREETING_WAV_LOCK = threading.Lock()
_GREETING_WAV_B64: str | None = None
# Text-only TTS results are deterministic, so cache recent sentences. A retry or a
# repeated approval phrase then costs no Gemini call and cannot trip the quota again.
_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE: OrderedDict[str, tuple[str, str]] = OrderedDict()
_TTS_CACHE_MAX = 64
_NO_KEY_WARNED = False


def _warn_missing_voice_key() -> None:
    """Say once, on stderr, why the orb is about to use the browser's voice."""
    global _NO_KEY_WARNED
    if _NO_KEY_WARNED or "PYTEST_CURRENT_TEST" in os.environ:
        return
    _NO_KEY_WARNED = True
    print(
        "[voice] No GEMINI_API_KEY/GOOGLE_API_KEY: /voice will use the browser's speech "
        "synthesis and recognition. Put the key in .env (or the host's env) for Gemini's voice.",
        file=sys.stderr,
        flush=True,
    )


def _load_brain(user: str) -> tuple[Any, str]:
    from agent.api import InProcessApi
    from agent.brain import Brain
    from agent.llm_brain import LLMBrain, LLMConfigError, load_dotenv

    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv()
    api = InProcessApi(user=user)
    try:
        # Voice turns pay this round-trip once per tool step, and a two- or
        # three-step Gemini turn often needs more than twelve seconds. The old cap
        # surfaced as a "connection hiccup" on requests that were still healthy.
        return LLMBrain(api, timeout=30.0), "llm"
    except LLMConfigError:
        return Brain(api), "rule"


def _evict_if_full() -> None:
    while len(_SESSIONS) >= _MAX_SESSIONS:
        _, oldest = _SESSIONS.popitem(last=False)
        if hasattr(oldest.brain, "close"):
            try:
                oldest.brain.close()
            except Exception:
                pass


def prewarm_greeting() -> None:
    """Pre-synthesize and cache the opening greeting audio on server startup."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        from agent.llm_brain import load_dotenv

        load_dotenv()
        synthesize_tts_chunk(_GREETING)
    except Exception:
        pass


def create_session(*, principal: str | None = None) -> dict[str, Any]:
    from agent import voice as agent_voice

    user = principal or "traveler"
    brain, mode = _load_brain(user)
    session_id = f"vs_{uuid.uuid4().hex[:16]}"
    sess = _LiveSession(session_id=session_id, principal=principal, mode=mode, brain=brain)
    with _SESSIONS_LOCK:
        _evict_if_full()
        _SESSIONS[session_id] = sess

    has_whisper = bool(agent_voice._groq_key())
    has_gem = bool(agent_voice._gemini_key())
    if not has_gem:
        _warn_missing_voice_key()
    try:
        db.audit("voice.turn", trip_id=None, speaker="Agent", text=_GREETING)
    except Exception:
        pass
    chunks = agent_voice._split_tts_chunks(_GREETING, max_words=48)
    cached_greeting_b64: str | None = None
    if has_gem and "PYTEST_CURRENT_TEST" not in os.environ:
        with _GREETING_WAV_LOCK:
            cached_greeting_b64 = _GREETING_WAV_B64
        if cached_greeting_b64 is None:
            res = synthesize_tts_chunk(_GREETING)
            cached_greeting_b64 = res.get("audio_b64")
    return {
        "session_id": session_id,
        "mode": mode,
        "greeting": _GREETING,
        "greeting_audio_b64": cached_greeting_b64,
        "chunks": chunks,
        "has_whisper_stt": has_whisper,
        "has_gemini_stt": has_whisper or has_gem,
        "has_gemini_tts": has_gem,
        "pending_approval": False,
    }


def _get_session(session_id: str, *, principal: str | None) -> _LiveSession | None:
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(session_id)
        if sess is None:
            return None
        # Exact binding: a session created anonymously is only reachable by an
        # anonymous caller, and a named session only by that principal. Never let
        # a missing caller identity inherit access to someone else's session.
        if sess.principal != principal:
            return None
        _SESSIONS.move_to_end(session_id)
        return sess


def delete_session(session_id: str, *, principal: str | None = None) -> bool:
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(session_id)
        if sess is None:
            return False
        if sess.principal != principal:
            return False
        sess.closed = True
        _SESSIONS.pop(session_id, None)
    with sess.lock:
        if hasattr(sess.brain, "close"):
            try:
                sess.brain.close()
            except Exception:
                pass
    return True


def process_turn(
    session_id: str,
    *,
    audio_b64: str | None = None,
    text: str | None = None,
    principal: str | None = None,
) -> dict[str, Any]:
    from agent import voice as agent_voice

    sess = _get_session(session_id, principal=principal)
    if sess is None:
        raise KeyError("voice session not found")

    transcript = (text or "").strip()
    if audio_b64 and not transcript:
        try:
            wav_bytes = base64.b64decode(audio_b64)
        except Exception:
            wav_bytes = b""
        if not wav_bytes or agent_voice._wav_duration(wav_bytes) < 0.35:
            return {
                "no_speech": True,
                "ended": False,
                "chunks": [],
                "pending_approval": bool(getattr(sess.brain, "pending", None)),
            }
        if not (agent_voice._groq_key() or agent_voice._gemini_key()):
            return {
                "no_speech": True,
                "ended": False,
                "chunks": [],
                "pending_approval": bool(getattr(sess.brain, "pending", None)),
            }
        heard = agent_voice.transcribe_audio(wav_bytes)
        if heard is None:
            # A transcription error (usually a timeout on a long utterance) used to
            # end the turn in silence, so the traveler's words simply vanished. Say
            # so and ask again instead of pretending nothing was said.
            reply = "I did not catch that. Please say it again."
            chunks = agent_voice._split_tts_chunks(reply, max_words=18)
            return {
                "no_speech": False,
                "ended": False,
                "reply": reply,
                "chunks": chunks,
                "pending_approval": bool(getattr(sess.brain, "pending", None)),
            }
        heard = heard.strip()
        if not heard or heard == agent_voice._NO_SPEECH_TOKEN:
            return {
                "no_speech": True,
                "ended": False,
                "chunks": [],
                "pending_approval": bool(getattr(sess.brain, "pending", None)),
            }
        transcript = heard

    if not transcript:
        return {
            "no_speech": True,
            "ended": False,
            "chunks": [],
            "pending_approval": bool(getattr(sess.brain, "pending", None)),
        }

    with sess.lock:
        if sess.closed:
            return {"no_speech": True, "ended": True, "chunks": [], "pending_approval": False}
        trip_id = getattr(sess.brain, "trip_id", None)
        try:
            db.audit("voice.turn", trip_id=trip_id, speaker="Traveler", text=transcript[:1000])
        except Exception:
            pass

        if transcript.lower().strip(" .,!?") in _QUIT_WORDS:
            reply = "Goodbye."
            ended = True
        else:
            reply = sess.brain.turn(transcript)
            ended = False

        trip_id = getattr(sess.brain, "trip_id", None)
        try:
            db.audit("voice.turn", trip_id=trip_id, speaker="Agent", text=str(reply)[:1000])
        except Exception:
            pass

        pending = bool(getattr(sess.brain, "pending", None))
        # Short chunks: the first one is spoken as soon as it is synthesized, so a
        # long reply no longer leaves the orb silent while the whole sentence set
        # is rendered. The browser prefetches the next chunk while this one plays.
        chunks = agent_voice._split_tts_chunks(str(reply), max_words=18)

    return {
        "no_speech": False,
        "ended": ended,
        "transcript": transcript,
        "reply": reply,
        "chunks": chunks,
        "pending_approval": pending,
        "trip_id": trip_id,
    }


def synthesize_tts_chunk(text: str) -> dict[str, Any]:
    global _GREETING_WAV_B64
    from agent import voice as agent_voice

    clean = str(text or "").strip()
    if not clean:
        return {"audio_b64": None, "fallback": "speech_synthesis", "reason": "empty_text"}
    with _TTS_CACHE_LOCK:
        cached = _TTS_CACHE.get(clean)
        if cached is not None:
            _TTS_CACHE.move_to_end(clean)
            return {"audio_b64": cached[0], "mime": cached[1]}
    if clean == _GREETING:
        with _GREETING_WAV_LOCK:
            if _GREETING_WAV_B64 is not None:
                return {"audio_b64": _GREETING_WAV_B64, "mime": "audio/wav"}
    key = agent_voice._gemini_key()
    if not key:
        return {"audio_b64": None, "fallback": "speech_synthesis", "reason": "no_key"}
    wav = agent_voice._synthesize_gemini_wav(clean, key)
    if not wav:
        # no_key / rate_limited / http_404 / empty_audio, so the operator can tell
        # an unconfigured server from an exhausted quota or a bad model name.
        return {
            "audio_b64": None,
            "fallback": "speech_synthesis",
            "reason": agent_voice.last_tts_failure() or "tts_failed",
        }
    b64 = base64.b64encode(wav).decode("ascii")
    with _TTS_CACHE_LOCK:
        _TTS_CACHE[clean] = (b64, "audio/wav")
        _TTS_CACHE.move_to_end(clean)
        while len(_TTS_CACHE) > _TTS_CACHE_MAX:
            _TTS_CACHE.popitem(last=False)
    if clean == _GREETING:
        with _GREETING_WAV_LOCK:
            _GREETING_WAV_B64 = b64
    return {"audio_b64": b64, "mime": "audio/wav"}
