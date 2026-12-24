"""Avisos no celular (CEL-48): o que vai, quando vai, o texto e o envio pelo ntfy e pelo Telegram."""

from __future__ import annotations

import datetime as dt
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import requests
from fastapi.testclient import TestClient

from jarvis.alerts import proactive
from jarvis.alerts import push
from jarvis.alerts.proactive import Notice, ProactiveEngine
from jarvis.alerts.push import (
    GENERIC_BODY,
    MIN_GAP_S,
    AwayProbe,
    PushNotifier,
    batch_text,
    ensure_topic,
    load_state,
    meeting_notice,
    phone_text,
    proactive_gate,
    set_paused,
    user_away,
    wants_phone,
)
from jarvis.server.server import PUSH_TOOL_NAMES, create_app
from jarvis.core.settings import SettingsError, load_settings
from jarvis.tools import build_tools

from test_tools import FakeRunContext

BASE_ENV = {"GOOGLE_API_KEY": "k", "JARVIS_PUSH": "true"}


class Response:
    def __init__(self, status: int = 200) -> None:
        self.status_code = status


class Http:
    """requests de mentira: guarda cada POST e devolve o status pedido (ou falha)."""

    def __init__(self, status: int = 200, fail: bool = False) -> None:
        self.status = status
        self.fail = fail
        self.posts: list[dict[str, Any]] = []

    def post(self, url: str, json: Any = None, headers: Any = None, timeout: float | None = None) -> Response:
        self.posts.append({"url": url, "json": json, "headers": headers or {}})
        if self.fail:
            raise requests.ConnectionError(f"falhou ao conectar em {url}")
        return Response(self.status)


def notice(topic: str = "reminders", priority: str = "high", title: str = "Lembrete", message: str = "Ligar pro contador") -> dict[str, Any]:
    return {"id": "n1", "topic": topic, "priority": priority, "title": title, "message": message}


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class SettingsTests(unittest.TestCase):
    def test_off_by_default_and_ntfy_is_the_default_channel(self) -> None:
        settings = load_settings({})
        self.assertFalse(settings.push_enabled)
        self.assertEqual(settings.push_via, ("ntfy",))
        self.assertEqual(settings.push_ntfy_server, "https://ntfy.sh")
        self.assertIsNone(settings.push_ntfy_topic)
        self.assertFalse(settings.push_details)
        self.assertFalse(settings.background_jobs_enabled)
        self.assertFalse(settings.weekly_enabled)

    def test_channels_server_and_topic_are_checked(self) -> None:
        settings = load_settings({"JARVIS_PUSH_VIA": "telegram, ntfy", "JARVIS_PUSH_NTFY_SERVER": "https://ntfy.exemplo.com/"})
        self.assertEqual(settings.push_via, ("telegram", "ntfy"))
        self.assertEqual(settings.push_ntfy_server, "https://ntfy.exemplo.com")
        for env in ({"JARVIS_PUSH_VIA": "sms"}, {"JARVIS_PUSH_NTFY_SERVER": "ntfy.sh"}, {"JARVIS_PUSH_NTFY_TOPIC": "meu topico"}, {"JARVIS_WEEKLY_TIME": "25:00"}):
            with self.subTest(env=env), self.assertRaises(SettingsError):
                load_settings(env)

    def test_secrets_stay_out_of_the_repr(self) -> None:
        settings = load_settings({"JARVIS_TELEGRAM_BOT_TOKEN": "123:segredo", "JARVIS_PUSH_NTFY_TOKEN": "tk_segredo"})
        self.assertNotIn("segredo", repr(settings))


class RuleTests(unittest.TestCase):
    def test_only_important_notices_go_to_the_phone(self) -> None:
        self.assertTrue(wants_phone(notice("battery", "high")))
        self.assertTrue(wants_phone(notice("battery", "critical")))
        self.assertTrue(wants_phone(notice("jobs", "normal")))
        self.assertTrue(wants_phone(notice("watch", "normal")))
        self.assertTrue(wants_phone(notice("certs", "normal")))
        self.assertFalse(wants_phone(notice("downloads", "normal")))
        self.assertFalse(wants_phone(notice("focus", "normal")))
        self.assertFalse(wants_phone(notice("tasks", "normal")))

    def test_away_means_locked_presence_away_or_idle_without_a_camera(self) -> None:
        self.assertTrue(user_away(None, True, 0, 600))
        self.assertTrue(user_away("away", False, 0, 600))
        self.assertFalse(user_away("present", False, 9999, 600))
        self.assertTrue(user_away(None, False, 601, 600))
        self.assertTrue(user_away("unknown", False, 601, 600))
        self.assertFalse(user_away(None, False, 30, 600))
        self.assertFalse(user_away(None, False, None, 600))

    def test_away_probe_reads_presence_lock_and_idle(self) -> None:
        system = SimpleNamespace(locked=lambda: False, idle_seconds=lambda: 700.0)
        self.assertTrue(AwayProbe(lambda: None, lambda: 600.0, system)())
        self.assertFalse(AwayProbe(lambda: "present", lambda: 600.0, system)())
        broken = SimpleNamespace(locked=lambda: 1 / 0, idle_seconds=lambda: 1 / 0)
        self.assertFalse(AwayProbe(lambda: 1 / 0, lambda: 600.0, broken)())


class TextTests(unittest.TestCase):
    def test_without_details_only_the_title_and_the_short_reminder_go(self) -> None:
        self.assertEqual(phone_text(notice("certs", "high", "Certificado", "loja.exemplo.com vence em 9 dias"), False), ("Certificado", GENERIC_BODY))
        self.assertEqual(phone_text(notice(), False), ("Lembrete", "Ligar pro contador"))
        late = notice(message="Ligar pro contador (era para ontem às 10:00; o Jarvis estava desligado)")
        self.assertEqual(phone_text(late, False)[1], "Ligar pro contador")
        long = notice(message="x" * 200)
        self.assertLessEqual(len(phone_text(long, False)[1]), push.SAFE_REMINDER_CHARS)

    def test_a_reminder_with_a_secret_never_leaves_the_pc(self) -> None:
        secret = notice(message="senha do banco é hunter2")
        self.assertEqual(phone_text(secret, False)[1], GENERIC_BODY)

    def test_details_send_the_whole_message(self) -> None:
        self.assertEqual(phone_text(notice("certs", "high", "Certificado", "loja.exemplo.com vence em 9 dias"), True)[1], "loja.exemplo.com vence em 9 dias")

    def test_batches_list_a_few_and_count_the_rest(self) -> None:
        items = [push.Pending("jobs", "normal", f"Aviso {index}", GENERIC_BODY) for index in range(6)]
        items[2] = push.Pending("battery", "critical", "Bateria em 10%", GENERIC_BODY)
        title, body, priority = batch_text(items)
        self.assertEqual(title, "6 avisos do Jarvis")
        self.assertEqual(priority, "critical")
        self.assertEqual(body.count("•"), push.BATCH_LISTED)
        self.assertIn("e mais 2.", body)
        self.assertEqual(batch_text(items[:1])[:2], ("Aviso 0", GENERIC_BODY))

    def test_meeting_reminder_title_has_only_the_time(self) -> None:
        item = meeting_notice({"id": "e1", "title": "Consulta médica", "start": "2026-12-14T14:00:00-03:00", "location": "Centro"})
        self.assertEqual(item["title"], "Reunião às 14:00")
        self.assertEqual(item["topic"], "calendar")
        self.assertEqual(phone_text(item, False), ("Reunião às 14:00", GENERIC_BODY))
        self.assertEqual(phone_text(item, True)[1], "Consulta médica (Centro)")


class TopicTests(unittest.TestCase):
    def test_topic_is_random_and_kept(self) -> None:
        first = ensure_topic()
        self.assertTrue(first.startswith("jarvis-"))
        self.assertGreaterEqual(len(first), 24)
        self.assertEqual(ensure_topic(), first)
        self.assertEqual(json.loads(push.PUSH_FILE.read_text(encoding="utf-8"))["topic"], first)
        set_paused(True)
        self.assertEqual(load_state(), {"topic": first, "paused": True})

    def test_topic_from_the_env_wins(self) -> None:
        notifier = PushNotifier(load_settings({**BASE_ENV, "JARVIS_PUSH_NTFY_TOPIC": "meu-topico-bem-longo-123"}))
        self.assertEqual(notifier.channels()[0]["detail"], "https://ntfy.sh/meu-topico-bem-longo-123")
        self.assertFalse(push.PUSH_FILE.exists())

    def test_broken_file_is_read_as_default(self) -> None:
        push.PUSH_FILE.write_text("{nada", encoding="utf-8")
        self.assertEqual(load_state(), {"topic": None, "paused": False})


class NotifierTests(unittest.TestCase):
    def make(self, env: dict[str, str] | None = None, *, away: bool = True, gate: Any = None, http: Http | None = None) -> PushNotifier:
        self.http = http or Http()
        self.clock = Clock()
        self.away = away
        settings = load_settings({**BASE_ENV, **(env or {})})
        return PushNotifier(settings, away=lambda: self.away, gate=gate or (lambda _notice: None), http=self.http, clock=self.clock)

    def test_disabled_in_the_env_sends_nothing(self) -> None:
        notifier = PushNotifier(load_settings({}), away=lambda: True, gate=lambda _n: None, http=Http())
        self.assertEqual(notifier.offer(notice()), "desligado")
        self.assertIsNone(notifier.flush())

    def test_sends_only_when_away(self) -> None:
        notifier = self.make(away=False)
        self.assertEqual(notifier.offer(notice()), "você está no PC")
        self.away = True
        self.assertEqual(notifier.offer(notice("downloads", "normal")), "não é importante")
        self.assertEqual(notifier.offer(notice(), route="speak"), "o Jarvis já está falando")
        self.assertEqual(notifier.offer(notice()), "fila")
        results = notifier.flush()
        self.assertEqual(results, [{"channel": "ntfy", "ok": True}])
        post = self.http.posts[0]
        self.assertEqual(post["url"], "https://ntfy.sh/")
        self.assertEqual(post["json"]["topic"], ensure_topic())
        self.assertEqual(post["json"]["title"], "Lembrete")
        self.assertEqual(post["json"]["message"], "Ligar pro contador")
        self.assertEqual(post["json"]["priority"], 4)
        self.assertEqual(post["headers"], {})

    def test_always_sends_even_at_the_pc(self) -> None:
        notifier = self.make({"JARVIS_PUSH_ALWAYS": "true"}, away=False)
        self.assertEqual(notifier.offer(notice()), "fila")

    def test_gate_blocks_quiet_hours_and_muted_topics(self) -> None:
        notifier = self.make(gate=lambda item: "horário de silêncio" if item["priority"] != "critical" else None)
        self.assertEqual(notifier.offer(notice()), "horário de silêncio")
        self.assertEqual(notifier.offer(notice(priority="critical")), "fila")

    def test_paused_by_voice_sends_nothing(self) -> None:
        notifier = self.make()
        set_paused(True)
        self.assertEqual(notifier.offer(notice()), "desligado")
        set_paused(False)
        self.assertEqual(notifier.offer(notice()), "fila")

    def test_rate_limit_groups_what_arrives_in_the_gap(self) -> None:
        notifier = self.make()
        notifier.offer(notice())
        notifier.flush()
        for index in range(3):
            notifier.offer(notice("jobs", "normal", f"Pesquisa {index}", "x"))
        self.assertIsNone(notifier.flush())  # menos de um minuto depois do último envio
        self.clock.now += MIN_GAP_S
        notifier.flush()
        self.assertEqual(len(self.http.posts), 2)
        self.assertEqual(self.http.posts[1]["json"]["title"], "3 avisos do Jarvis")
        self.assertIn("• Pesquisa 2", self.http.posts[1]["json"]["message"])

    def test_critical_does_not_wait_but_the_hour_has_a_cap(self) -> None:
        notifier = self.make()
        notifier.offer(notice())
        notifier.flush()
        notifier.offer(notice("battery", "critical", "Bateria em 10%"))
        self.assertIsNotNone(notifier.flush())
        for _ in range(push.MAX_PER_HOUR):
            self.clock.now += MIN_GAP_S
            notifier.offer(notice())
            notifier.flush()
        self.clock.now += MIN_GAP_S
        notifier.offer(notice())
        self.assertIsNone(notifier.flush())  # passou do limite da hora: espera
        self.clock.now += 3600
        self.assertIsNotNone(notifier.flush())

    def test_telegram_error_never_shows_the_token(self) -> None:
        env = {"JARVIS_PUSH_VIA": "telegram", "JARVIS_TELEGRAM_BOT_TOKEN": "123:TOKENSECRETO", "JARVIS_TELEGRAM_CHAT_ID": "42"}
        notifier = self.make(env, http=Http(fail=True))
        notifier.offer(notice())
        with self.assertLogs("jarvis-push", "WARNING") as logs:
            results = notifier.flush()
        self.assertFalse(results[0]["ok"])
        self.assertNotIn("TOKENSECRETO", json.dumps(results) + "".join(logs.output) + str(notifier.last_error))
        self.assertEqual(self.http.posts[0]["url"], "https://api.telegram.org/bot123:TOKENSECRETO/sendMessage")
        self.assertEqual(self.http.posts[0]["json"]["chat_id"], "42")
        self.assertEqual(self.http.posts[0]["json"]["text"], "Lembrete\nLigar pro contador")

    def test_telegram_without_token_is_not_ready(self) -> None:
        notifier = self.make({"JARVIS_PUSH_VIA": "telegram"})
        self.assertEqual(notifier.channels(), [{"name": "telegram", "ready": False, "detail": "falta JARVIS_TELEGRAM_BOT_TOKEN e JARVIS_TELEGRAM_CHAT_ID"}])
        self.assertFalse(notifier.active())
        self.assertFalse(notifier.test()["ok"])

    def test_both_channels_and_an_ntfy_token(self) -> None:
        env = {"JARVIS_PUSH_VIA": "ntfy,telegram", "JARVIS_PUSH_NTFY_TOKEN": "tk_abc", "JARVIS_TELEGRAM_BOT_TOKEN": "1:a", "JARVIS_TELEGRAM_CHAT_ID": "7"}
        notifier = self.make(env, http=Http(status=403))
        notifier.offer(notice())
        results = notifier.flush()
        self.assertEqual([item["channel"] for item in results], ["ntfy", "telegram"])
        self.assertEqual(results[0]["error"], "o ntfy respondeu 403")
        self.assertEqual(self.http.posts[0]["headers"], {"Authorization": "Bearer tk_abc"})
        self.assertEqual(notifier.status()["last_error"], "ntfy: o ntfy respondeu 403; telegram: o Telegram respondeu 403")

    def test_voice_test_goes_now_but_not_twice_in_a_row(self) -> None:
        notifier = self.make(away=False)
        result = notifier.test()
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Teste enviado pelo ntfy.")
        self.assertEqual(self.http.posts[0]["json"]["title"], push.TEST_TITLE)
        self.assertFalse(notifier.test()["ok"])
        self.clock.now += push.TEST_GAP_S
        self.assertTrue(notifier.test()["ok"])

    def test_status_for_the_hud(self) -> None:
        notifier = self.make()
        status = notifier.status()
        self.assertTrue(status["enabled"] and status["active"] and status["away"])
        self.assertEqual(status["ntfy_url"], f"https://ntfy.sh/{ensure_topic()}")
        self.assertIn("ligados", push.describe(status))


class GateTests(unittest.TestCase):
    def test_reads_quiet_hours_and_muted_topics_of_the_proactive_engine(self) -> None:
        gate = proactive_gate(None)
        self.assertIsNone(gate(notice()))
        proactive.set_muted(["reminders"], None)
        self.assertEqual(gate(notice()), "assunto silenciado")
        now = dt.datetime.now().astimezone()
        start = now.hour * 60 + now.minute
        proactive.set_quiet_hours(((start - 30) % 1440, (start + 30) % 1440))
        self.assertEqual(gate(notice("battery", "high")), "horário de silêncio")
        self.assertIsNone(gate(notice("battery", "critical")))


class EngineTests(unittest.TestCase):
    def test_engine_hands_every_routed_notice_to_its_listeners(self) -> None:
        hub = SimpleNamespace(notify=lambda event: None, trigger=lambda score, reason="wake": {"accepted": True, "opened_browser": False})
        engine = ProactiveEngine(hub, [], quiet_hours=None)
        seen: list[Any] = []
        engine.listeners.append(seen.append)
        engine.listeners.append(lambda routed: 1 / 0)  # um ouvinte que falha não derruba o motor
        with self.assertLogs("jarvis-proactive", "ERROR"):
            routed = engine.dispatch([Notice("reminders", "high", "Lembrete", "Ligar")])
        self.assertEqual(seen, [routed])
        self.assertEqual(routed[0][1], "wake")

        notifier = PushNotifier(load_settings(BASE_ENV), away=lambda: True, gate=lambda _n: None, http=Http())
        notifier.listen(routed)
        self.assertEqual(len(notifier.pending), 1)


class RouteTests(unittest.TestCase):
    def client(self, notifier: PushNotifier | None, env: dict[str, str] | None = None, base_url: str = "http://127.0.0.1") -> TestClient:
        patcher = patch.dict(os.environ, {"GOOGLE_API_KEY": "k", **(env or {})}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = TestClient(create_app(reload_env=False, calendar_reminders=False, push_notifier=notifier), base_url=base_url)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_off_by_default(self) -> None:
        client = self.client(None)
        self.assertEqual(client.get("/api/push").json(), {"enabled": False})
        self.assertFalse(client.post("/api/push", json={"action": "test"}).json()["ok"])
        self.assertFalse(client.get("/api/status").json()["push"])

    def test_status_test_and_pause(self) -> None:
        http = Http()
        notifier = PushNotifier(load_settings(BASE_ENV), away=lambda: False, gate=lambda _n: None, http=http)
        client = self.client(notifier, BASE_ENV)
        self.assertTrue(client.get("/api/push").json()["active"])
        body = client.post("/api/push", json={"action": "test"}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(http.posts), 1)
        self.assertEqual(body["recent"][0]["title"], push.TEST_TITLE)
        body = client.post("/api/push", json={"action": "off"}).json()
        self.assertTrue(body["paused"])
        self.assertFalse(body["active"])
        self.assertTrue(client.post("/api/push", json={"action": "on"}).json()["active"])
        self.assertEqual(client.post("/api/push", json={"action": "x"}).status_code, 422)
        self.assertEqual(client.get("/api/push", headers={"sec-fetch-site": "cross-site"}).status_code, 403)
        status = client.get("/api/status").json()
        self.assertTrue(status["push"])
        self.assertIn("phone_alerts", status["tools"])

    def test_engine_of_the_server_feeds_the_phone(self) -> None:
        notifier = PushNotifier(load_settings(BASE_ENV), away=lambda: True, gate=lambda _n: None, http=Http())
        engines: list[ProactiveEngine] = []

        def build(hub: Any) -> ProactiveEngine:
            engines.append(ProactiveEngine(hub, [], quiet_hours=None))
            return engines[0]

        patcher = patch.dict(os.environ, {**BASE_ENV, "JARVIS_PROACTIVE": "true"}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        with TestClient(create_app(reload_env=False, calendar_reminders=False, proactive=build, push_notifier=notifier), base_url="http://127.0.0.1"):
            self.assertIn(notifier.listen, engines[0].listeners)
            engines[0].dispatch([Notice("certs", "normal", "Certificado", "x")])
            self.assertEqual(len(notifier.pending), 1)


class DoctorTests(unittest.TestCase):
    def test_doctor_shows_the_topic_to_subscribe_and_what_is_missing(self) -> None:
        import contextlib
        import io

        from jarvis.core import doctor

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor.print_push(load_settings({"JARVIS_PUSH": "true", "JARVIS_PUSH_VIA": "ntfy,telegram"}))
        text = out.getvalue()
        self.assertIn(f"assine https://ntfy.sh/{ensure_topic()} no app do ntfy", text)
        self.assertIn("Telegram: falta JARVIS_TELEGRAM_BOT_TOKEN e JARVIS_TELEGRAM_CHAT_ID", text)
        self.assertIn("sem JARVIS_PROACTIVE=true", text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor.print_push(load_settings({}))
        self.assertEqual(out.getvalue().strip(), "Avisos no celular (CEL-48): desativados")


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_only_when_enabled_and_asks_the_server(self) -> None:
        names = [tool.__name__ for tool in build_tools(load_settings({"GOOGLE_API_KEY": "k"}))]
        self.assertNotIn("phone_alerts", names)
        tools = {tool.__name__: tool for tool in build_tools(load_settings(BASE_ENV))}
        self.assertEqual([name for name in tools if name in PUSH_TOOL_NAMES], PUSH_TOOL_NAMES)
        with patch("jarvis.alerts.push.tool_status", AsyncMock()), patch("jarvis.alerts.push.push_request", return_value={"ok": True, "message": "Teste enviado pelo ntfy."}) as request:
            reply = await tools["phone_alerts"](FakeRunContext(), "test")
        self.assertEqual(reply, "Teste enviado pelo ntfy.")
        self.assertEqual(request.call_args.args[1], "test")
        with patch("jarvis.alerts.push.tool_status", AsyncMock()), patch("jarvis.alerts.push.push_request", return_value=None):
            self.assertIn("não respondeu", await tools["phone_alerts"](FakeRunContext(), "status"))

    def test_push_request_posts_the_action(self) -> None:
        class JsonHttp(Http):
            def post(self, url: str, json: Any = None, headers: Any = None, timeout: float | None = None) -> Any:
                super().post(url, json=json)
                return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        http = JsonHttp()
        self.assertEqual(push.push_request("http://127.0.0.1:8000/", "on", http=http), {"ok": True})
        self.assertEqual(http.posts[0]["url"], "http://127.0.0.1:8000/api/push")
        self.assertEqual(http.posts[0]["json"], {"action": "on"})
        self.assertIsNone(push.push_request("http://127.0.0.1:8000", "on", http=Http(fail=True)))


if __name__ == "__main__":
    unittest.main()
