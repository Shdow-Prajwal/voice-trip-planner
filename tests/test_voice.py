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

    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        voice.httpx,
        "post",
        lambda *a, **kw: httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": b64}}]}}
                ]
            },
        ),
    )
    monkeypatch.setattr(voice, "_play_wav_windows", lambda data: played.append(data))

    voice.speak("Flight confirmed.", tts=True)

    assert played == [wav]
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
