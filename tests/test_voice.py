"""The speech edge and the host loop.

Speech is optional by design: `speak` prints and `listen` reads a line unless
`pyttsx3` / `SpeechRecognition` are installed. These tests drive both paths with
fake modules, so the fallback that keeps the demo running is actually exercised
instead of being trusted.
"""

from __future__ import annotations

import base64
import io
import sys
import types
import wave
from pathlib import Path

import httpx
import pytest

from agent import host, voice
from agent.api import InProcessApi


@pytest.fixture(autouse=True)
def _no_real_gemini_env(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("TRIP_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("TRIP_LLM_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)

SCRIPT = Path(__file__).resolve().parent.parent / "demo" / "voice_finale.txt"


class _Engine:
    def __init__(self) -> None:
        self.said: list[str] = []
        self.ran = False

    def say(self, text: str) -> None:
        self.said.append(text)

    def runAndWait(self) -> None:
        self.ran = True


class _Recognizer:
    def listen(self, source, timeout=None, phrase_time_limit=None):
        return "audio"

    def recognize_google(self, audio) -> str:
        return "  book the nine am flight  "


class _Microphone:
    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _fake_module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


# --------------------------------------------------------------------------- #
# speak
# --------------------------------------------------------------------------- #

class _Voice:
    def __init__(self) -> None:
        self.spoken: list[tuple[str, int]] = []

    def Speak(self, text: str, flags: int) -> None:  # noqa: N802 - SAPI's name
        self.spoken.append((text, flags))


def test_speak_uses_sapi_on_windows(monkeypatch, capsys):
    sapi = _Voice()
    client = _fake_module("win32com.client", Dispatch=lambda name: sapi)
    monkeypatch.setitem(sys.modules, "win32com", _fake_module("win32com", client=client))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    monkeypatch.setattr(voice, "_SAPI", None)
    monkeypatch.setattr(sys, "platform", "win32")

    voice.speak("Booked.", tts=True)

    # flags 0 = synchronous: return only once the sentence has been said.
    assert sapi.spoken == [("Booked.", 0)]
    assert "Agent: Booked." in capsys.readouterr().out


def test_speak_uses_pyttsx3_off_windows(monkeypatch, capsys):
    engine = _Engine()
    monkeypatch.setitem(sys.modules, "pyttsx3", _fake_module("pyttsx3", init=lambda: engine))
    monkeypatch.setattr(sys, "platform", "linux")

    voice.speak("Booked.", tts=True)

    assert engine.said == ["Booked."]
    assert engine.ran is True
    assert "Agent: Booked." in capsys.readouterr().out


def test_speak_prints_when_audio_is_unavailable(monkeypatch, capsys):
    # A None entry in sys.modules makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    monkeypatch.setitem(sys.modules, "pyttsx3", None)
    monkeypatch.setattr(voice, "_SAPI", None)
    monkeypatch.setattr(sys, "platform", "win32")

    voice.speak("Booked.", tts=True)

    assert "Agent: Booked." in capsys.readouterr().out


def test_speak_prints_without_the_flag(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "pyttsx3", None)

    voice.speak("No audio needed.")

    assert "Agent: No audio needed." in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# listen
# --------------------------------------------------------------------------- #

def test_listen_uses_the_microphone_when_available(monkeypatch, capsys):
    monkeypatch.setitem(
        sys.modules,
        "speech_recognition",
        _fake_module(
            "speech_recognition", Recognizer=_Recognizer, Microphone=_Microphone
        ),
    )

    assert voice.listen(mic=True) == "book the nine am flight"
    # A mic run has to show the traveler's words, or a wrong reply is
    # indistinguishable from bad recognition.
    assert "You: book the nine am flight" in capsys.readouterr().out


def test_listen_falls_back_to_typed_input(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "speech_recognition", None)
    prompts: list[str] = []

    def _input(prompt=""):
        prompts.append(prompt)
        return "  yes  "

    monkeypatch.setattr("builtins.input", _input)

    assert voice.listen(mic=True) == "yes"
    # The fallback says why it happened instead of quietly switching to a keyboard.
    assert "microphone unavailable" in capsys.readouterr().err
    # The mic branch never got as far as printing its prompt, so input prints it once.
    assert prompts == ["You: "]


def test_listen_does_not_repeat_the_prompt_after_a_silent_timeout(monkeypatch, capsys):
    class _Silent(_Recognizer):
        def listen(self, source, timeout=None, phrase_time_limit=None):
            raise TimeoutError("listening timed out while waiting for phrase to start")

    monkeypatch.setitem(
        sys.modules,
        "speech_recognition",
        _fake_module("speech_recognition", Recognizer=_Silent, Microphone=_Microphone),
    )
    prompts: list[str] = []

    def _input(prompt=""):
        prompts.append(prompt)
        return "quit"

    monkeypatch.setattr("builtins.input", _input)

    assert voice.listen(mic=True) == "quit"
    out = capsys.readouterr()
    # The mic branch already printed the prompt; input() must not print it again.
    assert out.out.count("You: ") == 1
    assert prompts == [""]
    assert "microphone unavailable" in out.err


def test_listen_does_not_print_the_prompt_twice(monkeypatch, capsys):
    class _DeadMic:
        def __enter__(self):
            raise RuntimeError("no input device")

        def __exit__(self, *exc) -> bool:
            return False

    monkeypatch.setitem(
        sys.modules,
        "speech_recognition",
        _fake_module("speech_recognition", Recognizer=_Recognizer, Microphone=_DeadMic),
    )
    prompts: list[str] = []

    def _input(prompt=""):
        prompts.append(prompt)
        return "quit"

    monkeypatch.setattr("builtins.input", _input)

    assert voice.listen(mic=True) == "quit"
    assert capsys.readouterr().err.count("microphone unavailable") == 1
    # Nothing was printed before the device failed, so input() still gets the prompt.
    assert prompts == ["You: "]


def test_listen_returns_none_at_end_of_input(monkeypatch):
    monkeypatch.setitem(sys.modules, "speech_recognition", None)

    def _eof(prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)

    assert voice.listen() is None


def test_configure_console_never_raises():
    voice.configure_console()


# --------------------------------------------------------------------------- #
# host
# --------------------------------------------------------------------------- #

def test_host_runs_a_script_through_the_agent(env, capsys):
    brain = host.run(InProcessApi(user="anna"), script=SCRIPT, echo=False)

    assert brain.trip_id is not None
    out = capsys.readouterr().out
    assert "Agent:" in out
    assert "Traveler:" not in out, "echo=False must not repeat the scripted lines"


def test_host_echoes_scripted_lines_by_default(env, capsys):
    host.run(InProcessApi(user="anna"), script=SCRIPT)

    out = capsys.readouterr().out
    assert "Traveler:" in out
    assert "Agent:" in out


def test_host_interactive_loop_says_goodbye(env, monkeypatch, capsys):
    lines = iter(
        [
            "Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.",
            "quit",
        ]
    )
    monkeypatch.setattr(host, "listen", lambda mic=False: next(lines, None))

    brain = host.run(InProcessApi(user="anna"), echo=False)

    assert brain.trip_id is not None
    assert "Goodbye." in capsys.readouterr().out


def test_host_cli_reports_an_unreachable_server(monkeypatch, capsys):
    class _Dead:
        def __init__(self, **kwargs) -> None:
            pass

        def initialize(self) -> None:
            raise RuntimeError("connection refused")

    monkeypatch.setattr(host, "HttpApi", _Dead)

    assert host.main(["--url", "http://127.0.0.1:1"]) == 2
    assert "Could not reach" in capsys.readouterr().err


def test_tts_chunks_stay_short_and_break_run_on_sentences():
    # A single long sentence must still be split, or the orb is silent until the
    # whole sentence has been synthesized.
    long_line = (
        "Your three night trip from Delhi to Mumbai is confirmed for two travelers, "
        "the flight leaves at seven in the morning from terminal two, "
        "the hotel is near the airport and includes breakfast every day."
    )
    chunks = voice._split_tts_chunks(long_line, max_words=18)
    assert len(chunks) > 1
    assert all(len(chunk.split()) <= 18 for chunk in chunks)
    assert " ".join(chunks) == long_line

    assert voice._split_tts_chunks("  ") == []
    assert voice._split_tts_chunks("Booked.", max_words=18) == ["Booked."]


def _tiny_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * 240)
    return buf.getvalue()


def test_speak_uses_gemini_neural_tts_when_key_set(monkeypatch, capsys):
    wav = _tiny_wav_bytes()
    b64 = base64.b64encode(wav).decode("ascii")
    played: list[bytes] = []
    seen_payloads: list[dict] = []

    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setattr(sys, "platform", "win32")

    def _fake_post(*a, **kw):
        seen_payloads.append(kw.get("json", {}))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": b64}}]}}
                ]
            },
        )

    monkeypatch.setattr(voice.httpx, "post", _fake_post)
    monkeypatch.setattr(voice, "_play_wav_windows", lambda data: played.append(data))

    voice.speak("Flight confirmed.", tts=True)

    assert played == [wav]
    sent_text = seen_payloads[0]["contents"][0]["parts"][0]["text"]
    assert sent_text == "Flight confirmed."
    assert "Speak clearly" not in sent_text
    assert "Agent: Flight confirmed." in capsys.readouterr().out


def test_speak_falls_back_to_sapi_when_gemini_tts_fails(monkeypatch):
    sapi = _Voice()
    client = _fake_module("win32com.client", Dispatch=lambda name: sapi)
    monkeypatch.setitem(sys.modules, "win32com", _fake_module("win32com", client=client))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    monkeypatch.setattr(voice, "_SAPI", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setattr(
        voice.httpx,
        "post",
        lambda *a, **kw: httpx.Response(503, json={"error": {"message": "busy"}}),
    )

    voice.speak("Fallback works.", tts=True)

    assert sapi.spoken == [("Fallback works.", 0)]


def test_listen_uses_gemini_stt_when_available_and_falls_back(monkeypatch, capsys):
    class _Audio:
        def get_wav_data(self) -> bytes:
            return _tiny_wav_bytes()

    class _AudioRecognizer(_Recognizer):
        def listen(self, source, timeout=None, phrase_time_limit=None):
            return _Audio()

    monkeypatch.setitem(
        sys.modules,
        "speech_recognition",
        _fake_module("speech_recognition", Recognizer=_AudioRecognizer, Microphone=_Microphone),
    )
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setattr(
        voice.httpx,
        "post",
        lambda *a, **kw: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Plan Jaipur to Udaipur"}]}}]},
        ),
    )

    assert voice.listen(mic=True) == "Plan Jaipur to Udaipur"
    assert "You: Plan Jaipur to Udaipur" in capsys.readouterr().out

    # When Gemini STT fails, it falls back cleanly to recognize_google.
    monkeypatch.setattr(
        voice.httpx,
        "post",
        lambda *a, **kw: httpx.Response(503, json={}),
    )
    assert voice.listen(mic=True) == "book the nine am flight"


def test_listen_retries_on_silence_and_wait_timeout_without_ghost_input(monkeypatch):
    class _WaitTimeout(Exception):
        pass

    class _UnknownValue(Exception):
        pass

    class _Audio:
        def get_wav_data(self) -> bytes:
            return _tiny_wav_bytes()

    calls = {"listen": 0, "gemini": 0}

    class _FlakyRecognizer(_Recognizer):
        UnknownValueError = _UnknownValue

        def listen(self, source, timeout=None, phrase_time_limit=None):
            assert timeout is None
            calls["listen"] += 1
            if calls["listen"] == 1:
                raise _WaitTimeout("timed out waiting for user")
            return _Audio()

        def recognize_google(self, audio) -> str:
            raise AssertionError("should retry on __NO_SPEECH__ instead of falling back")

    monkeypatch.setitem(
        sys.modules,
        "speech_recognition",
        _fake_module(
            "speech_recognition",
            Recognizer=_FlakyRecognizer,
            Microphone=_Microphone,
            WaitTimeoutError=_WaitTimeout,
            UnknownValueError=_UnknownValue,
        ),
    )
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")

    def _gem_post(*args, **kwargs):
        calls["gemini"] += 1
        reply = "__NO_SPEECH__" if calls["gemini"] == 1 else "Plan Delhi to Goa"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": reply}]}}]})

    monkeypatch.setattr(voice.httpx, "post", _gem_post)
    monkeypatch.setattr(voice.time, "sleep", lambda _s: None)

    assert voice.listen(mic=True, quiet_print=True) == "Plan Delhi to Goa"
    assert calls["listen"] == 3


def test_play_wav_windows_uses_temp_file_async_when_snd_filename_present(monkeypatch):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * 6000)  # 0.25s
    wav = buf.getvalue()

    calls: list[tuple[str | None, int]] = []

    class _WinSound:
        SND_MEMORY = 1
        SND_ASYNC = 2
        SND_PURGE = 4
        SND_FILENAME = 0x20000

        @staticmethod
        def PlaySound(sound, flags):  # noqa: N802
            calls.append((sound, flags))
            if flags & _WinSound.SND_MEMORY and flags & _WinSound.SND_ASYNC:
                raise RuntimeError("Cannot play asynchronously from memory")

    monkeypatch.setitem(sys.modules, "winsound", _WinSound)
    monkeypatch.setattr(voice.sys.stdin, "isatty", lambda: True)

    voice._play_wav_windows(wav)

    assert len(calls) == 1
    path_arg, first_flags = calls[0]
    assert isinstance(path_arg, str) and path_arg.endswith(".wav")
    assert first_flags == (_WinSound.SND_FILENAME | _WinSound.SND_ASYNC)
    assert not Path(path_arg).exists()


def test_host_voice_only_mode_hides_chat_transcript(env, monkeypatch, capsys):
    seq = iter(["quit"])
    monkeypatch.setattr(host, "listen", lambda mic=False, quiet_print=False: next(seq, None))
    spoken: list[tuple[str, bool, bool]] = []
    monkeypatch.setattr(
        host,
        "speak",
        lambda text, tts=False, quiet_print=False: spoken.append((text, tts, quiet_print)),
    )

    host.run(InProcessApi(user="anna"), voice_only=True)

    out = capsys.readouterr().out
    assert "Voice Trip Planner active" in out
    assert "Agent:" not in out
    assert spoken[-1] == ("Goodbye.", True, True)


def test_voice_orb_ui_and_live_session_endpoints(env, monkeypatch):
    from fastapi.testclient import TestClient

    from agent import llm_brain
    from app import config, voice_web
    from app.main import app

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(llm_brain, "load_dotenv", lambda *a, **kw: None)
    monkeypatch.setattr(config, "PUBLIC_MCP", False)
    with TestClient(app) as client:
        # 1. GET /voice serves the pure-black Gemini Live / Siri Orb HTML (zero chat transcript).
        page = client.get("/voice")
        assert page.status_code == 200
        assert "Start to Plan a Trip" in page.text
        assert 'id="orb"' in page.text
        assert 'id="statePill"' in page.text
        assert "Listening - Speak Now" in page.text
        assert "Thinking..." in page.text
        assert "Speaking" in page.text
        assert "Mic Muted" in page.text
        # Fallback is per session, not per line: once Gemini fails, the rest of the
        # conversation stays on the browser voice instead of alternating.
        assert "ttsCooldownUntil" not in page.text
        assert "TTS_ATTEMPT_DELAYS_MS" in page.text
        assert "ttsSessionFallback" in page.text
        assert "rest of this session" in page.text
        # A long prompt is captured whole instead of being cut into a second turn.
        assert "MAX_UTTERANCE_MS = 60000" in page.text
        assert "#000000" in page.text

        # Origin gate blocks untrusted origins; auth gate protects session endpoints when auth is enabled.
        assert client.get("/voice", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post("/voice/session").status_code == 401

        # Origin is attacker-controlled, so forged same-origin headers must not
        # waive auth. A real bearer token (or a cookie minted from one) is required.
        ui = {"Origin": "http://127.0.0.1:8000", "Host": "127.0.0.1:8000"}
        assert client.post("/voice/session", headers={**ui, "Origin": "http://evil.example"}).status_code == 403
        assert client.post("/voice/session", headers=ui).status_code == 401
        assert client.post("/voice/session", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 401

        # Opening the orb with a valid query token mints the signed UI cookie that
        # its own /voice/* calls then carry.
        assert client.get("/voice?token=dev-token").status_code == 200
        ui_sess = client.post("/voice/session")
        assert ui_sess.status_code == 200
        ui_sid = ui_sess.json()["session_id"]
        assert client.delete(f"/voice/session/{ui_sid}").status_code == 200

        auth = {"Authorization": "Bearer dev-token"}
        sess = client.post("/voice/session", headers=auth)
        assert sess.status_code == 200
        sdata = sess.json()
        sid = sdata["session_id"]
        assert sdata["mode"] == "rule"
        assert sdata["chunks"]
        assert "greeting_audio_b64" in sdata

        # Short silent audio is ignored gracefully (no_speech=True).
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 1600)  # 0.1s
        short_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        quiet = client.post("/voice/turn", json={"session_id": sid, "audio_b64": short_b64}, headers=auth)
        assert quiet.status_code == 200
        assert quiet.json()["no_speech"] is True

        # Spoken trip planning turn executes real MCP tools and sets trip_id + chunks.
        turn1 = client.post(
            "/voice/turn",
            json={
                "session_id": sid,
                "text": "Plan a three night trip from Delhi to Mumbai starting May 1, budget forty thousand rupees.",
            },
            headers=auth,
        )
        assert turn1.status_code == 200
        t1 = turn1.json()
        assert t1["no_speech"] is False
        assert t1["trip_id"]
        assert t1["chunks"]

        # TTS endpoint falls back cleanly to browser SpeechSynthesis when offline/no key.
        tts_off = client.post("/voice/tts", json={"text": "Booked."}, headers=auth)
        assert tts_off.status_code == 200
        assert tts_off.json()["fallback"] == "speech_synthesis"
        # The browser needs to know *why* it is falling back, or a missing key looks
        # identical to an exhausted quota and a bad model name.
        assert tts_off.json()["reason"] == "no_key"

        # Quit ends cleanly and DELETE cleans up session.
        turn_quit = client.post("/voice/turn", json={"session_id": sid, "text": "quite"}, headers=auth)
        assert turn_quit.json()["ended"] is True
        assert client.delete(f"/voice/session/{sid}", headers=auth).status_code == 200
        assert client.delete(f"/voice/session/{sid}", headers=auth).status_code == 404

    # 2. In TRIP_PUBLIC_MCP=1, /voice/session works with zero login/token.
    monkeypatch.setattr(config, "PUBLIC_MCP", True)
    with TestClient(app) as pub:
        s_pub = pub.post("/voice/session")
        assert s_pub.status_code == 200
        sid2 = s_pub.json()["session_id"]
        assert voice_web.delete_session(sid2) is True


def test_tts_fallback_reports_why_gemini_was_not_used(monkeypatch):
    from agent import voice as agent_voice
    from app import voice_web

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    no_key = voice_web.synthesize_tts_chunk("tts reason probe without a key")
    assert no_key["audio_b64"] is None
    assert no_key["fallback"] == "speech_synthesis"
    assert no_key["reason"] == "no_key"

    # A configured key whose every model fails must surface the model and status.
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setattr(agent_voice, "_synthesize_gemini_wav", lambda text, key: None)
    monkeypatch.setattr(agent_voice, "last_tts_failure", lambda: "gemini-3.8-flash-lite-tts:http_404")
    failed = voice_web.synthesize_tts_chunk("tts reason probe failed model")
    assert failed["audio_b64"] is None
    assert failed["reason"] == "gemini-3.8-flash-lite-tts:http_404"

    # Success carries audio and no reason.
    monkeypatch.setattr(agent_voice, "_synthesize_gemini_wav", lambda text, key: b"RIFF" + b"\x00" * 40)
    ok = voice_web.synthesize_tts_chunk("tts reason probe success")
    assert ok["audio_b64"]
    assert "reason" not in ok


def test_groq_whisper_stt_priority_silence_and_gemini_fallback(monkeypatch):
    wav = _tiny_wav_bytes()
    monkeypatch.setenv("GROQ_API_KEY", "gsk-fake")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-fake")

    seen_urls: list[str] = []

    def _fake_post(url, **kwargs):
        seen_urls.append(url)
        if "api.groq.com" in url:
            assert kwargs["headers"]["Authorization"] == "Bearer gsk-fake"
            assert kwargs["data"]["model"] in ("whisper-large-v3-turbo", "whisper-large-v3")
            assert "Akasa" in kwargs["data"]["prompt"]
            return httpx.Response(
                200,
                json={"text": "Hold Akasa QP101 to Delhi", "segments": [{"no_speech_prob": 0.05}]},
            )
        raise AssertionError("Gemini STT should not be called when Groq Whisper succeeds")

    monkeypatch.setattr(voice.httpx, "post", _fake_post)
    assert voice.transcribe_audio(wav) == "Hold Akasa QP101 to Delhi"
    assert seen_urls == ["https://api.groq.com/openai/v1/audio/transcriptions"]

    # High no_speech_prob returns __NO_SPEECH__ without calling Gemini.
    monkeypatch.setattr(
        voice.httpx,
        "post",
        lambda url, **kw: httpx.Response(200, json={"text": "Thank you.", "segments": [{"no_speech_prob": 0.92}]}),
    )
    assert voice.transcribe_audio(wav) == voice._NO_SPEECH_TOKEN

    # When Groq Whisper hits 429, it automatically falls back to Gemini STT.
    def _fallback_post(url, **kwargs):
        if "api.groq.com" in url:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Book morning flight"}]}}]})

    monkeypatch.setattr(voice.httpx, "post", _fallback_post)
    assert voice.transcribe_audio(wav) == "Book morning flight"


def test_voice_turn_speaks_when_transcription_fails(env, monkeypatch):
    from agent import voice as agent_voice
    from app import voice_web

    monkeypatch.setattr(agent_voice, "_gemini_key", lambda: "gem-test")
    monkeypatch.setattr(agent_voice, "_groq_key", lambda: None)
    # A transcription timeout used to end the turn silently, so the traveler's
    # words vanished with no reply at all.
    monkeypatch.setattr(agent_voice, "transcribe_audio", lambda wav: None)
    session = voice_web.create_session(principal="traveler")
    sid = session["session_id"]

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)  # 1 second
    audio_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    out = voice_web.process_turn(sid, audio_b64=audio_b64, principal="traveler")
    assert out["no_speech"] is False
    assert "did not catch" in out["reply"].lower()
    assert out["chunks"]
    voice_web.delete_session(sid, principal="traveler")
