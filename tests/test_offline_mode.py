"""Modo sem internet (LOC-52): conexão, gravação, whisper, voz e o servidor, tudo com fakes (sem microfone nem modelo)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from fastapi.testclient import TestClient

from jarvis.voice import offline_mode
from jarvis.voice.offline_mode import (
    ConnectivityMonitor,
    HudOnlyVoice,
    LocalAssistant,
    LocalModeUnavailable,
    MicRecorder,
    OfflineMode,
    SapiVoice,
    UtteranceSegmenter,
    WhisperTranscriber,
    doctor_lines,
    model_downloaded,
    pick_voice,
    probe_hosts,
)
from jarvis.day.focus import FocusSession
from jarvis.server.server import create_app
from jarvis.core.settings import Settings, SettingsError, load_settings
from jarvis.voice.wake_hub import WakeHub

FRAME = 1280
LIVEKIT_ENV = {
    "GOOGLE_API_KEY": "test-key",
    "LIVEKIT_URL": "wss://jarvis.livekit.cloud",
    "LIVEKIT_API_KEY": "APIkey",
    "LIVEKIT_API_SECRET": "a-very-long-test-secret-with-enough-entropy",
}
WAKE_ENV = {**LIVEKIT_ENV, "JARVIS_WAKE_WORD": "true", "JARVIS_WAKE_SECRET": "s3cret"}
DETECTOR = {"X-Jarvis-Wake": "s3cret"}
TAB = "tab-12345678"


def silence(level: int = 30) -> np.ndarray:
    rng = np.random.default_rng(level)
    return rng.integers(-level, level, FRAME).astype(np.int16)


def speech(level: int = 3000) -> np.ndarray:
    wave = np.sin(np.linspace(0, 80 * np.pi, FRAME)) * level
    return wave.astype(np.int16)


class FakeStream:
    def __init__(self, frames: list[np.ndarray]) -> None:
        self.frames = list(frames)
        self.closed = False

    def read(self, timeout: float):
        return self.frames.pop(0) if self.frames else None

    def close(self) -> None:
        self.closed = True


class FakeRecorder:
    def __init__(self, audio=b"audio") -> None:
        self.audio = audio
        self.calls = 0

    def record(self):
        self.calls += 1
        return self.audio


class FakeTranscriber:
    def __init__(self, text: str) -> None:
        self.text = text

    def transcribe(self, audio) -> str:
        return self.text


class FakeVoice:
    name = "voz de teste"

    def __init__(self, works: bool = True) -> None:
        self.works = works
        self.said: list[str] = []

    def speak(self, text: str) -> bool:
        self.said.append(text)
        return self.works


PC_ON = Settings(pc_control_enabled=True, offline_mode="auto")


class SegmenterTests(unittest.TestCase):
    def feed(self, frames: list[np.ndarray], **options) -> UtteranceSegmenter:
        segmenter = UtteranceSegmenter(**options)
        for frame in frames:
            if segmenter.feed(frame):
                break
        return segmenter

    def test_cuts_the_speech_between_the_silences(self) -> None:
        frames = [silence()] * 5 + [speech()] * 10 + [silence()] * 20
        segmenter = self.feed(frames)
        audio = segmenter.utterance()
        self.assertIsNotNone(audio)
        # A fala inteira, um pouco do silêncio de antes e quase nada do de depois.
        self.assertGreaterEqual(len(audio), 10 * FRAME)
        self.assertLess(len(audio), 18 * FRAME)
        self.assertLess(len(segmenter.frames), len(frames), "parou sozinho depois do silêncio")

    def test_nobody_spoke(self) -> None:
        segmenter = self.feed([silence()] * 100)
        self.assertIsNone(segmenter.utterance())
        self.assertLessEqual(len(segmenter.frames), 63)

    def test_a_click_is_not_speech(self) -> None:
        self.assertIsNone(self.feed([silence()] * 5 + [speech()] + [silence()] * 20).utterance())

    def test_noisy_room_raises_the_bar(self) -> None:
        noisy = [silence(1500)] * 5 + [silence(1500)] * 30
        self.assertIsNone(self.feed(noisy).utterance())
        self.assertIsNotNone(self.feed([silence(1500)] * 5 + [speech(12000)] * 8 + [silence(1500)] * 20).utterance())

    def test_long_speech_stops_at_the_limit(self) -> None:
        segmenter = self.feed([silence()] * 3 + [speech()] * 500, max_s=2.0)
        self.assertLessEqual(len(segmenter.frames), 26)

    def test_mic_recorder_uses_the_wake_word_microphone(self) -> None:
        stream = FakeStream([silence()] * 4 + [speech()] * 8 + [silence()] * 15)
        opened: list = []

        def open_mic(label):
            opened.append(label)
            return stream

        audio = MicRecorder(lambda: "Headset", open_mic=open_mic).record()
        self.assertEqual(opened, ["Headset"])
        self.assertTrue(stream.closed)
        self.assertIsNotNone(audio)


class WhisperTests(unittest.TestCase):
    def test_missing_dependency_has_a_clear_message(self) -> None:
        with patch.dict("sys.modules", {"faster_whisper": None}):
            with self.assertRaises(LocalModeUnavailable) as caught:
                WhisperTranscriber("small").load()
        self.assertIn("requirements-opcional.txt", str(caught.exception))

    def test_model_is_not_downloaded_without_internet(self) -> None:
        factory = MagicMock()
        with tempfile.TemporaryDirectory() as folder:
            transcriber = WhisperTranscriber("small", root=Path(folder), factory=factory)
            with self.assertRaises(LocalModeUnavailable) as caught:
                transcriber.transcribe(np.zeros(16000, dtype=np.int16))
            self.assertIn("--baixar", str(caught.exception))
            factory.assert_not_called()

    def test_transcribes_in_portuguese_on_the_cpu(self) -> None:
        model = MagicMock()
        model.transcribe.return_value = ([SimpleNamespace(text=" Volume "), SimpleNamespace(text="trinta. ")], None)
        factory = MagicMock(return_value=model)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            snapshot = offline_mode.model_dir("small", root) / "snapshots" / "abc"
            snapshot.mkdir(parents=True)
            (snapshot / "model.bin").write_bytes(b"x")
            self.assertTrue(model_downloaded("small", root))
            transcriber = WhisperTranscriber("small", root=root, factory=factory)
            text = transcriber.transcribe(np.full(16000, 16384, dtype=np.int16))
            transcriber.transcribe(np.zeros(10, dtype=np.int16))
        self.assertEqual(text, "Volume trinta.")
        factory.assert_called_once_with("small", device="cpu", compute_type="int8", download_root=str(root))
        samples = model.transcribe.call_args_list[0].args[0]
        self.assertEqual(samples.dtype, np.float32)
        self.assertAlmostEqual(float(samples[0]), 0.5)
        self.assertEqual(model.transcribe.call_args.kwargs["language"], "pt")


class VoiceTests(unittest.TestCase):
    def test_sapi_speaks_with_a_portuguese_voice(self) -> None:
        tokens = [SimpleNamespace(GetDescription=lambda: "Microsoft Zira - English"), SimpleNamespace(GetDescription=lambda: "Microsoft Maria - Portuguese (Brazil)")]
        voice = MagicMock()
        voice.GetVoices.return_value = SimpleNamespace(Count=2, Item=lambda index: tokens[index])
        com = MagicMock()
        sapi = SapiVoice(dispatch=lambda: voice, com=com)

        self.assertTrue(sapi.speak("Volume em 30%."))
        voice.Speak.assert_called_once_with("Volume em 30%.")
        self.assertIs(voice.Voice, tokens[1])
        com.CoInitialize.assert_called_once()
        com.CoUninitialize.assert_called_once()

    def test_sapi_failure_falls_back_to_the_hud(self) -> None:
        voice = MagicMock()
        voice.Speak.side_effect = OSError("sem áudio")
        self.assertFalse(SapiVoice(dispatch=lambda: voice, com=MagicMock()).speak("oi"))

    def test_pick_voice_per_platform(self) -> None:
        with patch("importlib.util.find_spec", return_value=None):
            self.assertIsInstance(pick_voice("linux"), HudOnlyVoice)
            self.assertIsInstance(pick_voice("win32"), HudOnlyVoice)
        with patch("importlib.util.find_spec", side_effect=lambda name: object() if name == "comtypes" else None):
            self.assertIsInstance(pick_voice("win32"), SapiVoice)
        with patch("importlib.util.find_spec", side_effect=lambda name: object() if name == "pyttsx3" else None):
            self.assertIsInstance(pick_voice("linux"), offline_mode.Pyttsx3Voice)
        self.assertFalse(HudOnlyVoice().speak("oi"))


class ConnectivityTests(unittest.TestCase):
    def test_hosts_follow_the_backend(self) -> None:
        gemini = load_settings({**LIVEKIT_ENV})
        self.assertEqual(probe_hosts(gemini), [("jarvis.livekit.cloud", 443), ("generativelanguage.googleapis.com", 443)])
        openai = load_settings({"JARVIS_BACKEND": "openai-realtime", "OPENAI_API_KEY": "k"})
        self.assertEqual(probe_hosts(openai), [("api.openai.com", 443)])
        local = load_settings({"JARVIS_BACKEND": "openai-compatible-pipeline", "OPENAI_BASE_URL": "http://192.168.0.10:11434/v1"})
        self.assertEqual(probe_hosts(local), [("192.168.0.10", 11434)])

    def test_two_failures_to_drop_one_success_to_come_back(self) -> None:
        up = {"ok": True}
        monitor = ConnectivityMonitor(reachable=lambda host, port: up["ok"])
        hosts = [("a.example", 443)]
        self.assertTrue(monitor.probe(hosts))
        up["ok"] = False
        self.assertTrue(monitor.probe(hosts), "um soluço não troca de modo")
        self.assertFalse(monitor.probe(hosts))
        self.assertEqual(monitor.down, ["a.example:443"])
        up["ok"] = True
        self.assertTrue(monitor.probe(hosts))
        self.assertIsNone(monitor.probe([]))

    def test_starting_without_internet_drops_at_once(self) -> None:
        monitor = ConnectivityMonitor(reachable=lambda host, port: False)
        self.assertFalse(monitor.probe([("a.example", 443)]))


class AssistantTests(unittest.TestCase):
    def assistant(self, heard: str, voice: FakeVoice | None = None, recorder: FakeRecorder | None = None) -> LocalAssistant:
        self.busy: list[bool] = []
        return LocalAssistant(
            recorder=recorder or FakeRecorder(),
            transcriber=FakeTranscriber(heard),
            voice=voice or FakeVoice(),
            set_busy=self.busy.append,
        )

    def test_known_command_runs_through_the_same_tool_and_is_spoken(self) -> None:
        voice = FakeVoice()
        assistant = self.assistant("Jarvis, volume trinta", voice)
        with patch("jarvis.pc.pc_control.change_volume", return_value=30) as change:
            exchange = asyncio.run(assistant.turn(PC_ON))
        change.assert_called_once_with("set", 30)
        self.assertEqual(voice.said, ["Volume em 30%."])
        self.assertEqual((exchange.heard, exchange.action, exchange.ok, exchange.spoken), ("Jarvis, volume trinta", "Volume em 30%", True, True))
        self.assertEqual(self.busy, [True, False])
        self.assertEqual(assistant.state, "idle")
        self.assertEqual(assistant.history[-1].as_dict()["reply"], "Volume em 30%.")

    def test_anything_else_needs_the_internet(self) -> None:
        voice = FakeVoice()
        exchange = asyncio.run(self.assistant("qual a previsão do tempo amanhã", voice).turn(PC_ON))
        self.assertEqual(voice.said, ["Sem internet não consigo fazer isso."])
        self.assertFalse(exchange.ok)
        self.assertIsNone(exchange.action)
        forced = asyncio.run(self.assistant("conta uma piada").turn(PC_ON, forced=True))
        self.assertEqual(forced.reply, offline_mode.FORCED_REPLY)

    def test_silence_and_missing_whisper_only_go_to_the_hud(self) -> None:
        voice = FakeVoice()
        quiet = asyncio.run(self.assistant("x", voice, FakeRecorder(audio=None)).turn(PC_ON))
        self.assertEqual(quiet.reply, "Não ouvi nada.")

        class Broken:
            def transcribe(self, audio):
                raise LocalModeUnavailable("falta o faster-whisper")

        assistant = LocalAssistant(recorder=FakeRecorder(), transcriber=Broken(), voice=voice)
        missing = asyncio.run(assistant.turn(PC_ON))
        self.assertIn("falta o faster-whisper", missing.reply)
        self.assertEqual(voice.said, [])

    def test_without_a_voice_the_reply_stays_on_the_hud(self) -> None:
        with patch("jarvis.pc.pc_control.press_media_key"):
            exchange = asyncio.run(self.assistant("pausa a música", FakeVoice(works=False)).turn(PC_ON))
        self.assertEqual(exchange.reply, "Pausado.")
        self.assertFalse(exchange.spoken)

    def test_one_turn_at_a_time(self) -> None:
        assistant = self.assistant("volume 10")
        assistant.busy = True
        self.assertIsNone(asyncio.run(assistant.turn(PC_ON)))


def offline(settings: Settings, *, online: bool | None = None, assistant: LocalAssistant | None = None) -> OfflineMode:
    monitor = ConnectivityMonitor(reachable=lambda host, port: True)
    monitor.online = online
    return OfflineMode(lambda: settings, monitor=monitor, assistant=assistant)


class OfflineModeTests(unittest.TestCase):
    def test_active_only_when_forced_or_without_internet(self) -> None:
        self.assertFalse(offline(Settings(offline_mode="off"), online=False).active())
        self.assertFalse(offline(Settings(offline_mode="auto"), online=True).active())
        self.assertFalse(offline(Settings(offline_mode="auto"), online=None).active())
        self.assertEqual(offline(Settings(offline_mode="auto"), online=False).reason(), "offline")
        self.assertEqual(offline(Settings(offline_mode="on"), online=True).reason(), "forced")

    def test_broken_env_means_off(self) -> None:
        def broken() -> Settings:
            raise SettingsError("ruim")

        mode = OfflineMode(broken)
        self.assertEqual(mode.mode(), "off")
        self.assertFalse(mode.start_turn())

    def test_run_forever_probes_and_comes_back_by_itself(self) -> None:
        up = {"ok": False}
        monitor = ConnectivityMonitor(reachable=lambda host, port: up["ok"], failures_to_drop=1)
        mode = OfflineMode(lambda: load_settings({**LIVEKIT_ENV, "JARVIS_OFFLINE": "auto"}), monitor=monitor, assistant=MagicMock())

        async def scenario() -> list[bool]:
            seen: list[bool] = []
            with patch("jarvis.voice.offline_mode.PROBE_OFFLINE_S", 0.01), patch("jarvis.voice.offline_mode.PROBE_ONLINE_S", 0.01):
                task = asyncio.create_task(mode.run_forever())
                await asyncio.sleep(0.05)
                seen.append(mode.active())
                up["ok"] = True
                mode.recheck()
                await asyncio.sleep(0.05)
                seen.append(mode.active())
                task.cancel()
            return seen

        self.assertEqual(asyncio.run(scenario()), [True, False])
        self.assertIsNone(mode.active_since)

    def test_snapshot_for_the_hud(self) -> None:
        mode = offline(Settings(offline_mode="on"), assistant=self_assistant())
        snapshot = mode.snapshot()
        self.assertEqual((snapshot["mode"], snapshot["active"], snapshot["reason"]), ("on", True, "forced"))
        self.assertEqual(snapshot["voice"], "voz de teste")
        self.assertEqual(snapshot["stt"]["model"], "small")
        self.assertTrue(snapshot["commands"])
        self.assertEqual(snapshot["history"], [])

    def test_doctor_lines(self) -> None:
        def lines(settings: Settings, installed: bool = True, downloaded: bool = True) -> str:
            return "\n".join(doctor_lines(settings, installed=lambda: installed, downloaded=lambda size: downloaded, voice=FakeVoice))

        self.assertIn("desligado", lines(Settings()))
        self.assertIn("requirements-opcional.txt", lines(Settings(offline_mode="auto"), installed=False))
        self.assertIn("--baixar", lines(Settings(offline_mode="auto"), downloaded=False))
        ready = lines(Settings(offline_mode="on", wake_word_enabled=True))
        self.assertIn("já baixado", ready)
        self.assertIn("voz de teste", ready)
        self.assertNotIn("botão Falar", ready)
        self.assertIn("não vale com gemini-realtime", lines(Settings(local_intents_enabled=True)))
        self.assertIn("ligados", lines(Settings(local_intents_enabled=True, backend="openai-compatible-pipeline")))


def self_assistant() -> LocalAssistant:
    return LocalAssistant(recorder=FakeRecorder(), transcriber=FakeTranscriber("volume 10"), voice=FakeVoice())


class ServerTests(unittest.TestCase):
    def client(self, env: dict[str, str], mode: OfflineMode | None = None) -> TestClient:
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.browser = MagicMock()
        return TestClient(create_app(reload_env=False, open_browser=self.browser, offline_mode=mode), base_url="http://127.0.0.1:8000")

    def test_off_by_default(self) -> None:
        client = self.client(LIVEKIT_ENV)
        self.assertEqual(client.get("/api/status").json()["local_mode"], {"mode": "off", "active": False})
        self.assertFalse(client.get("/api/local").json()["active"])
        self.assertEqual(client.post("/api/local/listen").status_code, 409)

    def test_wake_word_opens_the_link_while_online(self) -> None:
        mode = offline(Settings(offline_mode="auto", wake_word_enabled=True), online=True, assistant=self_assistant())
        client = self.client(WAKE_ENV, mode)
        body = client.post("/api/wake/trigger", json={"score": 0.9}, headers=DETECTOR).json()
        self.assertEqual(body, {"accepted": True, "opened_browser": True})
        self.browser.assert_called_once()

    def test_without_internet_the_server_answers_the_wake_word_itself(self) -> None:
        voice = FakeVoice()
        assistant = LocalAssistant(recorder=FakeRecorder(), transcriber=FakeTranscriber("volume trinta"), voice=voice)
        settings = Settings(offline_mode="auto", wake_word_enabled=True, pc_control_enabled=True)
        monitor = ConnectivityMonitor(reachable=lambda host, port: False, failures_to_drop=1)
        mode = OfflineMode(lambda: settings, monitor=monitor, assistant=assistant)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.dict(os.environ, WAKE_ENV, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.browser = MagicMock()
        app = create_app(
            reload_env=False,
            open_browser=self.browser,
            offline_mode=mode,
            calendar_reminders=False,
            focus_session=FocusSession(Path(folder.name) / "foco.json"),
        )
        hub: WakeHub = app.state.wake_hub
        mode._set_busy = assistant.set_busy = lambda busy: setattr(hub, "local_busy", busy)

        with TestClient(app, base_url="http://127.0.0.1:8000") as client, patch("jarvis.pc.pc_control.change_volume", return_value=30):
            hub.connect(TAB)
            deadline = time.monotonic() + 10
            while not mode.active() and time.monotonic() < deadline:
                time.sleep(0.01)
            body = client.post("/api/wake/trigger", json={"score": 0.9}, headers=DETECTOR).json()
            self.assertEqual(body, {"accepted": True, "opened_browser": False, "local": True})
            while not voice.said and time.monotonic() < deadline:
                time.sleep(0.01)
            state = client.get("/api/local").json()
            listen = client.get("/api/wake/detector", headers=DETECTOR).json()["listen"]
        self.assertEqual(voice.said, ["Volume em 30%."])
        self.assertTrue(hub.clients[TAB].queue.empty(), "o HUD não abre o link")
        self.browser.assert_not_called()
        self.assertTrue(state["active"])
        self.assertEqual(state["reason"], "offline")
        self.assertEqual(state["history"][-1]["heard"], "volume trinta")
        self.assertTrue(listen, "o detector volta a ouvir depois da resposta")

    def test_listen_button_is_only_for_this_pc(self) -> None:
        mode = offline(Settings(offline_mode="on"), assistant=self_assistant())
        client = self.client(LIVEKIT_ENV, mode)
        self.assertEqual(client.post("/api/local/listen", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(client.get("/api/local", headers={"Host": "evil.example"}).status_code, 403)
        body = client.post("/api/local/listen").json()
        self.assertTrue(body["accepted"])

    def test_hud_failure_asks_for_a_recheck(self) -> None:
        mode = offline(Settings(offline_mode="auto"), online=True)
        mode.recheck = MagicMock()
        client = self.client(WAKE_ENV, mode)
        client.post("/api/wake/result", json={"client": TAB, "result": "connected"})
        mode.recheck.assert_not_called()
        client.post("/api/wake/result", json={"client": TAB, "result": "failed"})
        mode.recheck.assert_called_once()


class WakeHubTests(unittest.TestCase):
    def test_detector_releases_the_mic_while_the_local_mode_talks(self) -> None:
        hub = WakeHub()
        self.assertTrue(hub.listening())
        hub.local_busy = True
        self.assertFalse(hub.listening())
        self.assertEqual(hub.detector_state()["listen"], False)


class SettingsTests(unittest.TestCase):
    def test_new_variables_are_off_by_default(self) -> None:
        settings = load_settings({})
        self.assertEqual((settings.offline_mode, settings.local_intents_enabled, settings.offline_stt_model), ("off", False, "small"))

    def test_offline_values(self) -> None:
        for raw, expected in (("auto", "auto"), ("ON", "on"), ("sempre", "on"), ("true", "auto"), ("false", "off"), ("", "off")):
            with self.subTest(raw=raw):
                self.assertEqual(load_settings({"JARVIS_OFFLINE": raw}).offline_mode, expected)
        with self.assertRaises(SettingsError):
            load_settings({"JARVIS_OFFLINE": "talvez"})

    def test_stt_model_and_local_intents(self) -> None:
        self.assertEqual(load_settings({"JARVIS_OFFLINE_STT_MODEL": "Base"}).offline_stt_model, "base")
        with self.assertRaises(SettingsError):
            load_settings({"JARVIS_OFFLINE_STT_MODEL": "large-v3"})
        self.assertTrue(load_settings({"JARVIS_LOCAL_INTENTS": "true"}).local_intents_enabled)


if __name__ == "__main__":
    unittest.main()
