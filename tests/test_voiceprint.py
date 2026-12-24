"""Voz do dono (VID-51): o código de confirmação só vale na voz cadastrada. Tudo com embeddings falsos."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np

from jarvis.pc import computer_use as cu
from jarvis.core import confirmation
from jarvis.voice import voiceprint
from jarvis.core.confirmation import voice_refusal, wait_for_user_confirmation
from jarvis.core.settings import SettingsError, load_settings
from test_tools import FakeHistory, FakeMessage, FakeRunContext, FakeSMTP, email_tools
from jarvis.tools import PENDING_EMAIL_KEY
from jarvis.voice.voiceprint import SpeechBuffer, VoiceGuard, VoiceProfile, VoiceprintUnavailable

RATE = 16_000
OWNER, STRANGER = 1000, 3000  # amplitude constante que o embedder falso reconhece


class FakeEmbedder:
    """A "voz" é a amplitude do trecho: perto de OWNER aponta para um lado, perto de STRANGER para outro."""

    model_id = voiceprint.MODEL_ID

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        self.calls += 1
        level = float(np.abs(np.asarray(samples, dtype=np.float32)).mean())
        if abs(level - OWNER) < abs(level - STRANGER):
            return np.array([1.0, 0.1, 0.0], dtype=np.float32)
        return np.array([0.1, 1.0, 0.0], dtype=np.float32)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def speak(guard: VoiceGuard, clock: Clock, voice: int, seconds: float = 2.0) -> None:
    """Uma fala inteira: o VAD marca o começo, chegam quadros de 100 ms e o VAD marca o fim."""
    guard.buffer.speech_started(clock.now)
    for _ in range(int(seconds * 10)):
        clock.now += 0.1
        guard.buffer.add(np.full(RATE // 10, voice, dtype=np.int16), RATE, clock.now)
    clock.now += 0.3
    guard.buffer.speech_ended(clock.now)


def enroll_owner(path: Path) -> None:
    VoiceProfile(embedding=voiceprint._unit(np.array([1.0, 0.1, 0.0]))).save(path)


class VoiceprintCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile_path = Path(folder.name) / "voz_dono.json"
        for target, name, value in (
            (voiceprint, "PROFILE_PATH", self.profile_path),
            (confirmation, "CONFIRMATION_POLL_SECONDS", 0.01),
            (confirmation, "CONFIRMATION_WAIT_SECONDS", 0.05),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        publish = patch.object(voiceprint, "_publish", AsyncMock())
        self.published = publish.start()
        self.addCleanup(publish.stop)
        self.addCleanup(voiceprint.set_guard, None)
        self.clock = Clock()
        self.embedder = FakeEmbedder()
        self.guard = VoiceGuard(0.5, embedder=lambda: self.embedder, clock=self.clock)
        voiceprint.set_guard(self.guard)

    def confirming(self, code: str = "482913") -> FakeRunContext:
        return FakeRunContext(messages=[FakeMessage(role="user", text_content=f"Confirmar {code}")])


class ConfirmationVoiceTests(VoiceprintCase):
    async def test_without_profile_behaves_as_before(self) -> None:
        speak(self.guard, self.clock, STRANGER)
        context = self.confirming()
        self.assertEqual(await wait_for_user_confirmation(context, "email", "482913", timeout=0), (True, "Confirmar 482913"))
        self.assertIsNone(voice_refusal(context))
        self.assertEqual(self.embedder.calls, 0)

    async def test_without_guard_behaves_as_before(self) -> None:
        voiceprint.set_guard(None)
        enroll_owner(self.profile_path)
        confirmed, _ = await wait_for_user_confirmation(self.confirming(), "email", "482913", timeout=0)
        self.assertTrue(confirmed)

    async def test_owner_voice_confirms(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, OWNER)
        context = self.confirming()
        confirmed, _ = await wait_for_user_confirmation(context, "email", "482913", timeout=0)
        self.assertTrue(confirmed)
        self.assertIsNone(voice_refusal(context))
        self.published.assert_awaited_once()
        self.assertEqual(self.published.await_args.args[1].status, "verified")

    async def test_other_voice_is_refused_and_the_code_stays_valid(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, STRANGER)
        context = self.confirming()
        confirmed, heard = await wait_for_user_confirmation(context, "email", "482913", timeout=0)
        self.assertFalse(confirmed)
        self.assertEqual(heard, "Confirmar 482913")
        self.assertIn("Não reconheci a sua voz", voice_refusal(context))
        self.assertIn("2 restantes", voice_refusal(context))
        self.assertEqual(self.published.await_args.args[1].status, "rejected")

        self.clock.now += 30
        speak(self.guard, self.clock, OWNER)
        confirmed, _ = await wait_for_user_confirmation(context, "email", "482913", timeout=0)
        self.assertTrue(confirmed)
        self.assertIsNone(voice_refusal(context))

    async def test_short_noise_after_the_phrase_does_not_count(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, STRANGER)
        speak(self.guard, self.clock, OWNER, seconds=0.3)  # o dono tosse logo depois
        confirmed, _ = await wait_for_user_confirmation(self.confirming(), "email", "482913", timeout=0)
        self.assertFalse(confirmed)

    async def test_retry_window_expires(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, STRANGER)
        context = self.confirming()
        self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.clock.now += voiceprint.RETRY_WINDOW_S + 1
        speak(self.guard, self.clock, OWNER)
        self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertIn("tempo para tentar de novo acabou", voice_refusal(context))
        # Um código novo (a ação pedida de novo) volta a valer.
        speak(self.guard, self.clock, OWNER)
        self.assertTrue((await wait_for_user_confirmation(self.confirming("111222"), "email", "111222", timeout=0))[0])

    async def test_code_blocked_after_max_failures(self) -> None:
        enroll_owner(self.profile_path)
        context = self.confirming()
        for _ in range(voiceprint.MAX_FAILURES):
            speak(self.guard, self.clock, STRANGER)
            self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertIn("Código bloqueado", voice_refusal(context))
        speak(self.guard, self.clock, OWNER)
        self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertIn("Código bloqueado", voice_refusal(context))

    async def test_nothing_heard_is_refused_without_burning_attempts(self) -> None:
        enroll_owner(self.profile_path)
        context = self.confirming()
        self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertIn("Não consegui ouvir", voice_refusal(context))
        self.assertNotIn("482913", self.guard._attempts)

    async def test_missing_dependency_behaves_as_before(self) -> None:
        enroll_owner(self.profile_path)

        def missing() -> FakeEmbedder:
            raise VoiceprintUnavailable("Falta o sherpa-onnx.")

        voiceprint.set_guard(VoiceGuard(0.5, embedder=missing, clock=self.clock))
        speak(voiceprint.active_guard(), self.clock, STRANGER)
        context = self.confirming()
        self.assertTrue((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertEqual(self.published.await_args.args[1].status, "off")

    async def test_wrong_phrase_never_reaches_the_voice_check(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, OWNER)
        context = FakeRunContext(messages=[FakeMessage(role="user", text_content="pode mandar")])
        self.assertFalse((await wait_for_user_confirmation(context, "email", "482913", timeout=0))[0])
        self.assertIsNone(voice_refusal(context))
        self.assertEqual(self.embedder.calls, 0)


class SherpaEmbedderTests(unittest.TestCase):
    def test_missing_package_is_reported(self) -> None:
        with patch.dict(sys.modules, {"sherpa_onnx": None}):
            with self.assertRaises(VoiceprintUnavailable) as raised:
                voiceprint.SherpaEmbedder()
        self.assertIn("sherpa-onnx", str(raised.exception))

    def test_extracts_with_the_sherpa_api(self) -> None:
        streams = []

        class Stream:
            def accept_waveform(self, rate, audio):
                streams.append((rate, audio))

            def input_finished(self):
                pass

        class Extractor:
            def __init__(self, config):
                self.config = config

            def create_stream(self):
                return Stream()

            def is_ready(self, stream):
                return True

            def compute(self, stream):
                return [0.5, 0.5]

        fake = SimpleNamespace(SpeakerEmbeddingExtractorConfig=lambda **kwargs: kwargs, SpeakerEmbeddingExtractor=Extractor)
        with patch.dict(sys.modules, {"sherpa_onnx": fake}):
            embedder = voiceprint.SherpaEmbedder(Path("modelo.onnx"))
        vector = embedder.embed(np.full(24_000, 1000, dtype=np.int16), 24_000)
        self.assertEqual(vector.tolist(), [0.5, 0.5])
        rate, audio = streams[0]
        self.assertEqual((rate, audio.size), (16_000, 16_000))
        self.assertAlmostEqual(float(audio.mean()), 1000 / 32768, places=3)

    def test_model_download_failure_is_unavailable(self) -> None:
        fake = SimpleNamespace(SpeakerEmbeddingExtractorConfig=dict, SpeakerEmbeddingExtractor=object)
        with patch.dict(sys.modules, {"sherpa_onnx": fake}), patch("jarvis.vision.presence.ensure_model", side_effect=OSError("sem rede")):
            with self.assertRaises(VoiceprintUnavailable):
                voiceprint.SherpaEmbedder()


class ProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "voz_dono.json"

    def test_round_trip_keeps_only_the_mean(self) -> None:
        profile = VoiceProfile.from_embeddings([np.array([1.0, 0.0]), np.array([0.9, 0.1]), np.array([1.0, 0.05])])
        profile.save(self.path)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"version", "model", "created", "samples", "embedding"})
        loaded = VoiceProfile.load(self.path)
        self.assertEqual(loaded.samples, 3)
        self.assertAlmostEqual(loaded.similarity(np.array([1.0, 0.03])), 1.0, places=3)

    def test_other_model_or_garbage_is_ignored(self) -> None:
        VoiceProfile(embedding=np.array([1.0, 0.0], dtype=np.float32), model="outro").save(self.path)
        self.assertIsNone(VoiceProfile.load(self.path))
        self.path.write_text("{", encoding="utf-8")
        self.assertIsNone(VoiceProfile.load(self.path))
        self.assertIsNone(VoiceProfile.load(self.path.with_name("nada.json")))

    def test_mixed_voices_are_refused(self) -> None:
        vectors = [np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, 1.0])]
        with self.assertRaises(ValueError):
            VoiceProfile.from_embeddings(vectors)
        with self.assertRaises(ValueError):
            VoiceProfile.from_embeddings(vectors[:2])

    def test_a_stray_voice_is_left_out(self) -> None:
        owner = [np.array([1.0, 0.1, 0.0]), np.array([0.95, 0.15, 0.0]), np.array([1.0, 0.0, 0.1]), np.array([0.9, 0.1, 0.1])]
        profile = VoiceProfile.from_embeddings([*owner, np.array([0.0, 1.0, 0.0])])
        self.assertEqual(profile.samples, 4)
        self.assertGreater(profile.similarity(np.array([1.0, 0.1, 0.05])), 0.99)

    def test_forget(self) -> None:
        self.assertFalse(voiceprint.forget_profile(self.path))
        enroll_owner(self.path)
        self.assertTrue(voiceprint.forget_profile(self.path))
        self.assertFalse(self.path.exists())


class SpeechBufferTests(unittest.TestCase):
    def test_last_utterance_cuts_the_spoken_part(self) -> None:
        clock = Clock()
        buffer = SpeechBuffer(clock=clock)
        for value in (5, 7):
            buffer.speech_started(clock.now)
            for _ in range(15):
                clock.now += 0.1
                buffer.add(np.full(1600, value, dtype=np.int16), RATE, clock.now)
            buffer.speech_ended(clock.now)
            for _ in range(10):  # silêncio entre as falas
                clock.now += 0.1
                buffer.add(np.zeros(1600, dtype=np.int16), RATE, clock.now)
        clip = buffer.last_utterance()
        # Só a última fala, com o recuo do começo (o VAD avisa atrasado) pegando um pouco do silêncio.
        self.assertEqual(int(np.count_nonzero(clip == 7)), 15 * 1600)
        self.assertEqual(int(np.count_nonzero(clip == 0)), int(voiceprint.PAD_BEFORE_S * RATE))
        self.assertNotIn(5, clip)

    def test_buffer_keeps_only_the_last_seconds(self) -> None:
        clock = Clock()
        buffer = SpeechBuffer(seconds=1.0, clock=clock)
        for _ in range(30):
            clock.now += 0.1
            buffer.add(np.ones(1600, dtype=np.int16), RATE, clock.now)
        self.assertLessEqual(len(buffer._chunks), 11)
        self.assertIsNone(buffer.clip(clock.now - 3, clock.now - 2))

    def test_frames_from_livekit_are_mixed_to_mono(self) -> None:
        buffer = SpeechBuffer()
        stereo = np.array([100, 300] * 480, dtype=np.int16)
        buffer.add_frame(SimpleNamespace(data=stereo.tobytes(), sample_rate=48_000, num_channels=2))
        self.assertEqual(buffer.sample_rate, 48_000)
        self.assertEqual(buffer._chunks[0][1].tolist(), [200] * 480)

    def test_no_speech_marked_means_nothing_to_check(self) -> None:
        buffer = SpeechBuffer()
        buffer.add(np.ones(16_000, dtype=np.int16), RATE)
        self.assertIsNone(buffer.last_utterance())

    def test_resample_keeps_duration(self) -> None:
        self.assertEqual(voiceprint.resample(np.zeros(48_000, dtype=np.float32), 48_000).size, 16_000)
        self.assertEqual(voiceprint.resample(np.zeros(8_000, dtype=np.float32), 8_000).size, 16_000)


class ScreenAndEmailTests(VoiceprintCase):
    async def test_screen_click_keeps_waiting_then_expires(self) -> None:
        enroll_owner(self.profile_path)
        context = FakeRunContext(messages=[FakeMessage("user", "confirmar clique 482913")], userdata={})
        context.userdata[cu.PENDING_KEY] = {"code": "482913", "created": time.monotonic(), "kind": "click"}
        speak(self.guard, self.clock, STRANGER)
        result = await cu.confirm_screen_action(context, code="482913")
        self.assertIn("Não reconheci a sua voz", result)
        self.assertIsNotNone(context.userdata[cu.PENDING_KEY])

        context.userdata[cu.PENDING_KEY]["created"] -= cu.PENDING_TTL_SECONDS + 1
        speak(self.guard, self.clock, OWNER)
        result = await cu.confirm_screen_action(context, code="482913")
        self.assertIn("expirou", result)
        self.assertIsNone(context.userdata[cu.PENDING_KEY])

    async def test_email_waits_for_the_owner(self) -> None:
        tools = email_tools()
        context = FakeRunContext()
        await tools["draft_email"](context, to_email="jarvis@example.com", subject="Oi", message="Teste.")
        code = context.userdata[PENDING_EMAIL_KEY]["code"]
        context.session.history = FakeHistory([FakeMessage(role="user", text_content=f"confirmar {code}")])
        enroll_owner(self.profile_path)

        speak(self.guard, self.clock, STRANGER)
        with patch("jarvis.tools.mail.smtplib.SMTP", FakeSMTP):
            refused = await tools["confirm_email_send"](context, code=code)
        self.assertIn("Não reconheci a sua voz", refused)
        self.assertIsNotNone(context.userdata[PENDING_EMAIL_KEY])

        speak(self.guard, self.clock, OWNER)
        with patch("jarvis.tools.mail.smtplib.SMTP", FakeSMTP):
            sent = await tools["confirm_email_send"](context, code=code)
        self.assertIn("Email enviado com sucesso", sent)


class EnrollmentToolTests(VoiceprintCase):
    def said(self, text: str) -> FakeRunContext:
        return FakeRunContext(messages=[FakeMessage(role="user", text_content=text)])

    async def test_enrolls_by_voice(self) -> None:
        with patch.object(voiceprint, "dependency_missing", return_value=False):
            started = await voiceprint.owner_voice(self.said("Jarvis, aprende a minha voz"), action="start")
        self.assertIn("Cadastro da voz iniciado", started)
        self.assertIn(voiceprint.ENROLL_PHRASES[0], started)

        speak(self.guard, self.clock, OWNER, seconds=2.5)
        early = await voiceprint.owner_voice(self.said("pronto"), action="finish")
        self.assertIn("Ainda não dá para salvar", early)
        self.assertFalse(self.profile_path.exists())

        for _ in range(4):
            speak(self.guard, self.clock, OWNER, seconds=2.5)
        speak(self.guard, self.clock, OWNER, seconds=0.5)  # "próxima" curto não entra
        done = await voiceprint.owner_voice(self.said("pronto"), action="finish")
        self.assertIn("Voz cadastrada (5 frases", done)
        self.assertIsNotNone(VoiceProfile.load(self.profile_path))
        self.assertFalse(self.guard.enrolling)

    async def test_only_on_the_users_request(self) -> None:
        result = await voiceprint.owner_voice(self.said("abre o navegador"), action="start")
        self.assertIn("Nada mudou", result)
        self.assertFalse(self.guard.enrolling)

    async def test_replacing_or_forgetting_needs_the_owner_voice(self) -> None:
        enroll_owner(self.profile_path)
        speak(self.guard, self.clock, STRANGER)
        with patch.object(voiceprint, "dependency_missing", return_value=False):
            replaced = await voiceprint.owner_voice(self.said("aprende a minha voz"), action="start")
        self.assertIn("não reconheci", replaced)
        self.assertFalse(self.guard.enrolling)
        forgot = await voiceprint.owner_voice(self.said("esquece a minha voz"), action="forget")
        self.assertIn("Nada mudou", forgot)
        self.assertTrue(self.profile_path.exists())

        speak(self.guard, self.clock, OWNER)
        forgot = await voiceprint.owner_voice(self.said("esquece a minha voz"), action="forget")
        self.assertIn("Voz apagada", forgot)
        self.assertFalse(self.profile_path.exists())

    async def test_status_and_off(self) -> None:
        self.assertIn("não cadastrada", await voiceprint.owner_voice(self.said("e a voz?"), action="status"))
        voiceprint.set_guard(None)
        self.assertIn("JARVIS_VOICE_ID=true", await voiceprint.owner_voice(self.said("e a voz?"), action="status"))


class AttachTests(unittest.IsolatedAsyncioTestCase):
    async def test_taps_the_session_audio_and_follows_the_vad(self) -> None:
        handlers: dict[str, object] = {}

        class Source:
            def __init__(self) -> None:
                self.frames = [SimpleNamespace(data=np.full(160, OWNER, dtype=np.int16).tobytes(), sample_rate=RATE, num_channels=1)]

            async def __anext__(self):
                return self.frames.pop()

            def on_attached(self) -> None:
                pass

            def on_detached(self) -> None:
                pass

        source = Source()
        session = SimpleNamespace(input=SimpleNamespace(audio=source))
        session.on = lambda name: lambda handler: handlers.setdefault(name, handler) or handler
        self.addCleanup(voiceprint.set_guard, None)
        with TemporaryDirectory() as folder, patch.object(voiceprint, "PROFILE_PATH", Path(folder) / "voz.json"):
            guard = voiceprint.attach(session, 0.6)
        self.assertIs(voiceprint.active_guard(), guard)
        self.assertEqual(guard.threshold, 0.6)
        self.assertIs(session.input.audio.source, source)

        handlers["user_state_changed"](SimpleNamespace(old_state="listening", new_state="speaking"))
        frame = await session.input.audio.__anext__()
        self.assertEqual(frame.sample_rate, RATE)
        self.assertTrue(guard.buffer.speaking)
        handlers["user_state_changed"](SimpleNamespace(old_state="speaking", new_state="listening"))
        self.assertFalse(guard.buffer.speaking)
        self.assertEqual(guard.buffer._chunks[0][1].size, 160)

        handlers["close"](None)
        self.assertIsNone(voiceprint.active_guard())

    def test_session_without_audio(self) -> None:
        self.assertIsNone(voiceprint.attach(SimpleNamespace(input=SimpleNamespace(audio=None))))


class SettingsTests(unittest.TestCase):
    def test_off_by_default(self) -> None:
        settings = load_settings({})
        self.assertFalse(settings.voiceprint_enabled)
        self.assertEqual(settings.voiceprint_threshold, voiceprint.DEFAULT_THRESHOLD)

    def test_on_with_threshold(self) -> None:
        settings = load_settings({"JARVIS_VOICE_ID": "true", "JARVIS_VOICE_ID_THRESHOLD": "0,62"})
        self.assertTrue(settings.voiceprint_enabled)
        self.assertAlmostEqual(settings.voiceprint_threshold, 0.62)
        with self.assertRaises(SettingsError):
            load_settings({"JARVIS_VOICE_ID_THRESHOLD": "2"})


if __name__ == "__main__":
    unittest.main()
