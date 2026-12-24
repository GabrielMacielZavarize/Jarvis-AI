"""Execução dos comandos rápidos (LOC-52) pelas ferramentas de sempre e o atalho do pipeline compatível."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from livekit.agents import StopResponse, llm

from partes import TOOLS, in_all
from jarvis.voice import local_actions
from jarvis.voice.local_actions import LocalContext, execute, missing_requirement, needs_link, quick_command, routine_names, spoken_date, spoken_time
from jarvis.voice.local_intents import Intent, recognize
from jarvis.core.settings import Settings, load_settings

ALL_ON = Settings(
    pc_control_enabled=True,
    day_enabled=True,
    proactive_enabled=True,
    routines_enabled=True,
    camera_enabled=True,
    gestures_enabled=True,
)


def run(intent: Intent, settings: Settings = ALL_ON, *, online: bool = False):
    return asyncio.run(execute(intent, settings, LocalContext(), online=online))


class RequirementTests(unittest.TestCase):
    def test_each_kind_needs_the_same_flag_as_its_tool(self) -> None:
        off = Settings(day_enabled=False, routines_enabled=False)
        expected = {
            "volume": "JARVIS_ENABLE_PC_CONTROL",
            "media": "JARVIS_ENABLE_PC_CONTROL",
            "app": "JARVIS_ENABLE_PC_CONTROL",
            "window": "JARVIS_ENABLE_PC_CONTROL",
            "focus": "JARVIS_ENABLE_DAY",
            "reminder": "JARVIS_PROACTIVE",
            "routine": "JARVIS_ENABLE_ROUTINES",
            "camera": "JARVIS_ENABLE_CAMERA",
            "gestures": "JARVIS_ENABLE_GESTURES",
            "time": None,
            "date": None,
        }
        for kind, flag in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(missing_requirement(Intent(kind, "x"), off), flag)  # type: ignore[arg-type]
                self.assertIsNone(missing_requirement(Intent(kind, "x"), ALL_ON))  # type: ignore[arg-type]

    def test_disabled_feature_goes_to_the_model_online_and_is_explained_offline(self) -> None:
        intent = Intent("volume", "set", value=30)
        self.assertIsNone(run(intent, Settings(), online=True))
        result = run(intent, Settings(), online=False)
        self.assertFalse(result.ok)
        self.assertIn("JARVIS_ENABLE_PC_CONTROL", result.reply)

    def test_camera_panel_and_gestures_need_the_link(self) -> None:
        self.assertTrue(needs_link(Intent("camera", "show")))
        self.assertTrue(needs_link(Intent("gestures", "on")))
        self.assertFalse(needs_link(Intent("camera", "off")))
        result = run(Intent("gestures", "on"))
        self.assertEqual(result.reply, local_actions.OFFLINE_REPLY)


class ExecuteTests(unittest.TestCase):
    def test_volume_goes_through_set_volume(self) -> None:
        with patch("jarvis.pc.pc_control.change_volume", return_value=30) as change:
            result = run(Intent("volume", "set", value=30))
        change.assert_called_once_with("set", 30)
        self.assertEqual(result.reply, "Volume em 30%.")
        self.assertTrue(result.ok)
        with patch("jarvis.pc.pc_control.change_volume", return_value=40) as change:
            self.assertEqual(run(Intent("volume", "mute")).reply, "Som silenciado.")
        change.assert_called_once_with("mute", None)

    def test_volume_failure_is_reported(self) -> None:
        from jarvis.pc.pc_control import PCControlError

        with patch("jarvis.pc.pc_control.change_volume", side_effect=PCControlError("Controlar o volume só está disponível no Windows.")):
            result = run(Intent("volume", "up"))
        self.assertFalse(result.ok)
        self.assertIn("Windows", result.reply)

    def test_media_keys_and_short_replies(self) -> None:
        for action, reply in (("stop", "Pausado."), ("play_pause", "Play."), ("next", "Próxima."), ("previous", "Anterior.")):
            with self.subTest(action=action), patch("jarvis.pc.pc_control.press_media_key") as press:
                self.assertEqual(run(Intent("media", action)).reply, reply)
                press.assert_called_once_with(action)

    def test_apps_and_windows_use_the_same_functions_and_protections(self) -> None:
        with patch("jarvis.pc.pc_control.launch_app", return_value="Spotify aberto.") as launch:
            self.assertEqual(run(Intent("app", "open", target="Spotify")).reply, "Spotify aberto.")
        launch.assert_called_once_with("Spotify", None)
        with patch("jarvis.pc.pc_control.close_app_processes", return_value="Discord fechado.") as close:
            self.assertEqual(run(Intent("app", "close", target="Discord")).reply, "Discord fechado.")
        close.assert_called_once_with("Discord")
        with patch("jarvis.pc.pc_control.window_action", return_value="Spotify no monitor 2.") as window:
            result = run(Intent("window", "move", target="Spotify", where="2"))
        window.assert_called_once_with("Spotify", "move", "2")
        self.assertEqual(result.reply, "Spotify no monitor 2.")
        with patch("jarvis.pc.pc_control.window_action", return_value="Chrome maximizado.") as window:
            run(Intent("window", "maximize", target="Google Chrome"))
        window.assert_called_once_with("Google Chrome", "maximize", None)

    def test_time_and_date_are_local(self) -> None:
        with in_all(TOOLS, "show_card", AsyncMock()) as card:
            self.assertTrue(run(Intent("time", "now")).reply.startswith(("São ", "É uma")))
            self.assertTrue(run(Intent("date", "now")).reply.startswith("Hoje é "))
        self.assertEqual(card.await_count, 2)
        import datetime as dt

        self.assertEqual(spoken_time(dt.datetime(2026, 12, 14, 9, 5)), "São 09:05.")
        self.assertEqual(spoken_time(dt.datetime(2026, 12, 14, 1, 0)), "É uma hora.")
        self.assertEqual(spoken_date(dt.datetime(2026, 12, 14)), "Hoje é segunda-feira, 14 de dezembro de 2026.")

    def test_focus_asks_the_server_session(self) -> None:
        local_actions._BUILT.clear()
        with patch("jarvis.day.briefing.focus_request", return_value={"running": True}) as request:
            result = run(Intent("focus", "start", value=50))
        self.assertTrue(result.reply.startswith("Foco iniciado"))
        payload = request.call_args.args[1]
        self.assertEqual((payload["command"], payload["work"]), ("start", 50))
        with patch("jarvis.day.briefing.focus_request", return_value=None):
            self.assertFalse(run(Intent("focus", "stop")).ok)

    def test_reminder_is_saved_like_the_tool_does(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "lembretes.json"
            with patch("jarvis.alerts.reminders.REMINDERS_FILE", path):
                result = run(Intent("reminder", "set", target="tirar a roupa", when="daqui a 20 minutos"))
                self.assertTrue(result.ok, result.reply)
                self.assertTrue(result.reply.startswith("Lembrete marcado para hoje"))
                from jarvis.alerts import proactive

                self.assertEqual([item["text"] for item in proactive.load_state()["reminders"]], ["tirar a roupa"])
                bad = run(Intent("reminder", "set", target="pagar", when="quando der"))
        self.assertEqual(bad.reply, "Não entendi o horário do lembrete.")

    def test_routine_runs_safe_steps_and_leaves_the_dangerous_ones_offline(self) -> None:
        routine = {"name": "Boa noite", "aliases": [], "steps": ["volume: 10", "lock"], "schedule": None}
        with patch("jarvis.alerts.routines.load_routines", return_value={"boa noite": routine}), patch("jarvis.pc.pc_control.change_volume", return_value=10), patch(
            "jarvis.pc.pc_control.lock_workstation"
        ) as lock:
            result = run(Intent("routine", "run", target="boa noite"))
        lock.assert_not_called()
        self.assertIn("1 de 2 passos", result.reply)
        self.assertIn("bloquear o pc", result.reply)

    def test_routine_with_content_or_confirmation_stays_with_the_model_online(self) -> None:
        cases = {
            "conteúdo": ["greet", "volume: 10"],
            "confirmação": ["volume: 10", "lock"],
        }
        for label, steps in cases.items():
            routine = {"name": "Teste", "aliases": [], "steps": steps, "schedule": None}
            with self.subTest(label), patch("jarvis.alerts.routines.load_routines", return_value={"teste": routine}), patch("jarvis.pc.pc_control.change_volume") as change:
                self.assertIsNone(run(Intent("routine", "run", target="teste"), online=True))
                change.assert_not_called()
        routine = {"name": "Jogo", "aliases": [], "steps": ["volume: 60"], "schedule": None}
        with patch("jarvis.alerts.routines.load_routines", return_value={"jogo": routine}), patch("jarvis.pc.pc_control.change_volume", return_value=60):
            result = run(Intent("routine", "run", target="jogo"), online=True)
        self.assertEqual(result.reply, "Rotina Jogo: 1 de 1 passos feitos.")

    def test_camera_off_works_offline_through_the_server(self) -> None:
        response = MagicMock()
        response.json.return_value = {"active": False}
        with patch("jarvis.vision.vision.camera_request", return_value=response) as request:
            result = run(Intent("camera", "off"))
        request.assert_called_once_with("POST", "off")
        self.assertTrue(result.reply.startswith("Câmera desligada"))

    def test_gestures_online_use_gesture_control(self) -> None:
        local_actions._BUILT.clear()
        with patch("jarvis.gestures.gestures.voice_action", return_value="Gestos ligados.") as action:
            result = run(Intent("gestures", "on"), online=True)
        action.assert_called_once_with("on")
        self.assertEqual(result.reply, "Gestos ligados.")

    def test_routine_names_come_from_the_file(self) -> None:
        with patch("jarvis.alerts.routines.load_routines", return_value={"modo foco": {"name": "Modo foco", "aliases": ["foco"], "steps": [], "schedule": None}}):
            self.assertEqual(routine_names(ALL_ON), {"modo foco": ["Modo foco", "foco"]})
        self.assertEqual(routine_names(Settings(routines_enabled=False)), {})


class FakeSession:
    def __init__(self) -> None:
        self.userdata: dict = {}
        self.said: list[str] = []
        self.history: list = []

    def say(self, text: str) -> None:
        self.said.append(text)

    def _conversation_item_added(self, message) -> None:
        self.history.append(message)


class FakeAgent:
    def __init__(self) -> None:
        self.session = FakeSession()
        self.chat_ctx = llm.ChatContext()
        self.updated: list = []

    async def update_chat_ctx(self, chat_ctx) -> None:
        self.updated.append(chat_ctx)
        self.chat_ctx = chat_ctx


def message(text: str) -> llm.ChatMessage:
    return llm.ChatMessage(role="user", content=[text])


class QuickCommandTests(unittest.TestCase):
    def test_known_command_is_done_and_answered_without_the_llm(self) -> None:
        agent = FakeAgent()
        with patch("jarvis.pc.pc_control.change_volume", return_value=30):
            handled = asyncio.run(quick_command(agent, message("Jarvis, volume trinta"), settings=ALL_ON))
        self.assertTrue(handled)
        self.assertEqual(agent.session.said, ["Volume em 30%."])
        self.assertEqual([item.text_content for item in agent.chat_ctx.items], ["Jarvis, volume trinta"])
        self.assertEqual(len(agent.session.history), 1)

    def test_unknown_or_disabled_goes_to_the_llm(self) -> None:
        agent = FakeAgent()
        self.assertFalse(asyncio.run(quick_command(agent, message("me conta uma piada"), settings=ALL_ON)))
        self.assertFalse(asyncio.run(quick_command(agent, message("volume 30"), settings=Settings())))
        self.assertEqual(agent.session.said, [])
        self.assertEqual(agent.updated, [])

    def test_dictation_mode_never_runs_commands(self) -> None:
        agent = FakeAgent()
        agent.session.userdata["dictation"] = SimpleNamespace(active=True)
        with patch("jarvis.pc.pc_control.press_media_key") as press:
            self.assertFalse(asyncio.run(quick_command(agent, message("pausa a música"), settings=ALL_ON)))
        press.assert_not_called()

    def test_a_failing_tool_falls_back_to_the_llm(self) -> None:
        agent = FakeAgent()
        with patch("jarvis.voice.local_actions.execute", AsyncMock(side_effect=RuntimeError("boom"))):
            self.assertFalse(asyncio.run(quick_command(agent, message("volume 30"), settings=ALL_ON)))
        self.assertEqual(agent.session.said, [])


class AgentHookTests(unittest.TestCase):
    def test_hook_stops_the_llm_reply_only_when_enabled_and_handled(self) -> None:
        from jarvis.core.backends import JarvisAgent

        agent = JarvisAgent("instruções")
        with patch("jarvis.voice.local_actions.quick_command", AsyncMock(return_value=True)) as quick:
            asyncio.run(agent.on_user_turn_completed(None, message("volume 30")))
        quick.assert_not_called()
        agent.local_intents = True
        with patch("jarvis.voice.local_actions.quick_command", AsyncMock(return_value=True)):
            with self.assertRaises(StopResponse):
                asyncio.run(agent.on_user_turn_completed(None, message("volume 30")))
        with patch("jarvis.voice.local_actions.quick_command", AsyncMock(return_value=False)):
            asyncio.run(agent.on_user_turn_completed(None, message("me conta uma piada")))

    def test_only_the_compatible_pipeline_turns_it_on(self) -> None:
        from jarvis.core.backends import build_runtime

        async def build(env: dict[str, str]):
            return build_runtime(load_settings(env), load_vad=False)

        base = {"OPENAI_API_KEY": "test-key", "JARVIS_LOCAL_INTENTS": "true", "JARVIS_ENABLE_MEMORY": "false"}
        with patch("jarvis.core.backends._monitor_layout", return_value=None):
            pipeline = asyncio.run(build({**base, "JARVIS_BACKEND": "openai-compatible-pipeline"}))
            realtime = asyncio.run(build({**base, "JARVIS_BACKEND": "openai-realtime"}))
            off = asyncio.run(build({**base, "JARVIS_BACKEND": "openai-compatible-pipeline", "JARVIS_LOCAL_INTENTS": "false"}))
        self.assertTrue(pipeline.agent.local_intents)
        self.assertFalse(realtime.agent.local_intents)
        self.assertFalse(off.agent.local_intents)

    def test_recognizer_and_executor_agree_on_every_help_example(self) -> None:
        # Cada exemplo do HUD (HELP_LINES) precisa ser um comando que o reconhecedor entende.
        import re

        from jarvis.voice.local_intents import HELP_LINES

        routines = {"modo foco": ["Modo foco"], "boa noite": ["Boa noite"]}
        for line in HELP_LINES:
            for example in re.findall(r"“([^”]+)”", line):
                with self.subTest(example=example):
                    self.assertIsNotNone(recognize(example, routines=routines))


if __name__ == "__main__":
    unittest.main()
