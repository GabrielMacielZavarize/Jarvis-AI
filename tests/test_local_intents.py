"""Reconhecedor local de comandos rápidos (LOC-52): o que ele entende e, mais importante, o que ele deixa para o modelo."""

from __future__ import annotations

import unittest

from jarvis.voice.local_intents import HELP_LINES, Intent, normalize, parse_monitor, parse_number, recognize

ROUTINES = {
    "bom dia": ["Bom dia", "bom dia jarvis", "rotina da manha", "manha"],
    "modo foco": ["Modo foco", "foco", "concentracao", "rotina foco"],
    "modo jogo": ["Modo jogo", "jogo", "hora do jogo", "gaming"],
    "boa noite": ["Boa noite", "boa noite jarvis", "dormir", "fim do dia"],
    "estudo": ["Estudo", "hora de estudar"],
}


def intent(text: str) -> Intent | None:
    return recognize(text, routines=ROUTINES)


class NormalizeTests(unittest.TestCase):
    def test_strips_wake_word_politeness_accents_and_punctuation(self) -> None:
        cases = {
            "Jarvis, volume 30, por favor.": "volume 30",
            "Ei Jarvis! Pausa a música aí": "pausa a musica",
            "Jarbas abre o Spotify": "abre o spotify",
            "Você pode abrir o Discord pra mim?": "abrir o discord",
            "Que horas são, Jarvis?": "que horas sao",
            "volume 30%": "volume 30 por cento",
            "me lembra às 10:30 de pagar": "me lembra as 10h30 de pagar",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize(raw), expected)

    def test_numbers_by_digits_and_words(self) -> None:
        cases = {"30": 30, "trinta": 30, "trinta e cinco": 35, "cem": 100, "zero": 0, "dez": 10, "quinze": 15, "noventa e nove": 99}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(parse_number(raw), expected)
        for raw in ("150", "mil", "trinta e", "e cinco", "vinte e vinte", ""):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_number(raw))

    def test_monitor_references(self) -> None:
        cases = {
            "monitor 2": "2",
            "o monitor dois": "2",
            "tela tres": "3",
            "segunda tela": "2",
            "primeiro monitor": "1",
            "notebook": "notebook",
            "monitor da esquerda": "da esquerda",
            "tela de cima": "de cima",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(parse_monitor(raw), expected)
        for raw in ("monitor 12", "cozinha", "tela grande", "monitor"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_monitor(raw))


class RecognizeTests(unittest.TestCase):
    def assertIntent(self, text: str, kind: str, action: str, **fields: object) -> Intent:
        result = intent(text)
        self.assertIsNotNone(result, f"não reconheceu {text!r}")
        assert result is not None
        self.assertEqual((result.kind, result.action), (kind, action), text)
        for name, value in fields.items():
            self.assertEqual(getattr(result, name), value, f"{name} em {text!r}")
        return result

    def test_volume(self) -> None:
        cases = [
            ("Jarvis, volume 30", "set", 30),
            ("volume trinta", "set", 30),
            ("volume trinta e cinco por cento", "set", 35),
            ("coloca o volume em 30%", "set", 30),
            ("bota o som no 50", "set", 50),
            ("deixa o volume em zero", "set", 0),
            ("aumenta o volume para 80", "set", 80),
            ("abaixa o volume pra vinte", "set", 20),
            ("aumenta o volume", "up", None),
            ("sobe o som um pouco", "up", None),
            ("aumenta o volume em 20", "up", 20),
            ("aumenta o volume em dez", "up", 10),
            ("volume mais alto", "up", None),
            ("abaixa o volume", "down", None),
            ("diminui o som", "down", None),
            ("baixa o volume em 15", "down", 15),
            ("som mais baixo", "down", None),
            ("muta", "mute", None),
            ("silencia o pc", "mute", None),
            ("tira o som", "mute", None),
            ("coloca no mudo", "mute", None),
            ("desmuta", "unmute", None),
            ("tira do mudo", "unmute", None),
            ("volta o som", "unmute", None),
        ]
        for text, action, value in cases:
            with self.subTest(text=text):
                self.assertIntent(text, "volume", action, value=value)

    def test_media(self) -> None:
        cases = [
            ("pausa a música", "stop"),
            ("Pausa.", "stop"),
            ("pause o vídeo", "stop"),
            ("para a música", "stop"),
            ("dá um pause na música", "stop"),
            ("continua a música", "play_pause"),
            ("retoma", "play_pause"),
            ("dá play", "play_pause"),
            ("volta a tocar", "play_pause"),
            ("próxima", "next"),
            ("próxima música", "next"),
            ("pula essa música", "next"),
            ("passa a faixa", "next"),
            ("música anterior", "previous"),
            ("volta a música", "previous"),
            ("a anterior", "previous"),
        ]
        for text, action in cases:
            with self.subTest(text=text):
                self.assertIntent(text, "media", action)

    def test_apps_known_only(self) -> None:
        cases = [
            ("abre o Spotify", "open", "Spotify"),
            ("Jarvis, abre o espotifai por favor", "open", "Spotify"),
            ("abrir o zap", "open", "WhatsApp"),
            ("inicia o discord", "open", "Discord"),
            ("abre a calculadora", "open", "Calculadora"),
            ("abre o vs code", "open", "VS Code"),
            ("fecha o Discord", "close", "Discord"),
            ("fecha o app do Spotify", "close", "Spotify"),
            ("sai do steam", "close", "Steam"),
        ]
        for text, action, target in cases:
            with self.subTest(text=text):
                self.assertIntent(text, "app", action, target=target)

    def test_windows(self) -> None:
        self.assertIntent("maximiza o Chrome", "window", "maximize", target="Google Chrome")
        self.assertIntent("maximiza a janela do Spotify", "window", "maximize", target="Spotify")
        self.assertIntent("minimiza o discord", "window", "minimize", target="Discord")
        self.assertIntent("manda o Spotify para o monitor 2", "window", "move", target="Spotify", where="2")
        self.assertIntent("move o discord pra tela dois", "window", "move", target="Discord", where="2")
        self.assertIntent("joga o chrome para a segunda tela", "window", "move", target="Google Chrome", where="2")
        self.assertIntent("leva o whatsapp pro notebook", "window", "move", target="WhatsApp", where="notebook")
        self.assertIntent("passa o spotify para o monitor da esquerda", "window", "move", target="Spotify", where="da esquerda")

    def test_time_and_date(self) -> None:
        for text in ("que horas são?", "Jarvis, que horas são agora", "me diz as horas", "são que horas"):
            with self.subTest(text=text):
                self.assertIntent(text, "time", "now")
        for text in ("que dia é hoje?", "qual a data de hoje", "hoje é que dia", "em que dia estamos"):
            with self.subTest(text=text):
                self.assertIntent(text, "date", "now")

    def test_focus(self) -> None:
        self.assertIntent("inicia o foco", "focus", "start", value=None)
        self.assertIntent("começa um pomodoro", "focus", "start")
        self.assertIntent("inicia um foco de 50 minutos", "focus", "start", value=50)
        self.assertIntent("liga a sessão de foco", "focus", "start")
        self.assertIntent("para o foco", "focus", "stop")
        self.assertIntent("encerra a sessão de foco", "focus", "stop")

    def test_reminders(self) -> None:
        self.assertIntent(
            "me lembra de tirar a roupa da máquina daqui a 20 minutos",
            "reminder",
            "set",
            target="tirar a roupa da maquina",
            when="daqui a 20 minutos",
        )
        self.assertIntent(
            "Jarvis, me lembra daqui a dez minutos de ligar pro contador",
            "reminder",
            "set",
            target="ligar pro contador",
            when="daqui a dez minutos",
        )
        self.assertIntent("me lembra amanhã às 10h de pagar o boleto", "reminder", "set", target="pagar o boleto", when="amanha as 10h")
        self.assertIntent("me lembra de pagar o boleto às 15:30", "reminder", "set", target="pagar o boleto", when="as 15h30")
        self.assertIntent("me lembra que tenho dentista sexta às 9", "reminder", "set", target="tenho dentista", when="sexta as 9")

    def test_routines(self) -> None:
        self.assertIntent("modo foco", "routine", "run", target="modo foco")
        self.assertIntent("ativa o modo foco", "routine", "run", target="modo foco")
        self.assertIntent("Bom dia, Jarvis!", "routine", "run", target="bom dia")
        self.assertIntent("roda a rotina boa noite", "routine", "run", target="boa noite")
        self.assertIntent("executa a rotina de estudo", "routine", "run", target="estudo")
        self.assertIntent("ativa o modo jogo", "routine", "run", target="modo jogo")
        self.assertIntent("roda o estudo", "routine", "run", target="estudo")
        # Com verbo, um apelido de uma palavra vale; sozinho ("foco"), não.
        self.assertIntent("liga o foco", "routine", "run", target="modo foco")

    def test_camera_and_gestures(self) -> None:
        self.assertIntent("liga a câmera", "camera", "show")
        self.assertIntent("desliga a webcam", "camera", "off")
        self.assertIntent("fecha a câmera", "camera", "hide")
        self.assertIntent("liga os gestos", "gestures", "on")
        self.assertIntent("ativa o controle por gestos", "gestures", "on")
        self.assertIntent("desliga os gestos", "gestures", "off")

    def test_conservative_leaves_the_rest_to_the_model(self) -> None:
        for text in (
            "",
            "Jarvis",
            "não pausa a música",
            "nunca abre o spotify",
            "pausa a música e abre o spotify",
            "abre o spotify no monitor 2",
            "toca Daft Punk",
            "abre o YouTube",
            "abre as configurações",
            "fecha o terminal",
            "abre o gerenciador de tarefas",
            "volume",
            "qual é o volume",
            "o volume está alto",
            "volume 150",
            "para",
            "pare",
            "que horas são em Tóquio?",
            "que dia é o jogo",
            "foco",
            "jogo",
            "dormir",
            "foca",
            "maximiza essa janela",
            "manda o spotify para a cozinha",
            "me lembra de pagar o boleto",
            "me lembra amanhã",
            "minimiza tudo",
            "abre o spotify e toca lo-fi",
            "como está o tempo hoje",
            "o que você acha da música",
            "manda um email para o João",
            "instala o Spotify",
            "confirmar 482913",
        ):
            with self.subTest(text=text):
                self.assertIsNone(intent(text))

    def test_no_routines_no_routine_match(self) -> None:
        self.assertIsNone(recognize("modo foco"))
        self.assertIsNone(recognize("roda a rotina boa noite", routines={}))

    def test_long_rambling_is_not_a_command(self) -> None:
        self.assertIsNone(intent("então jarvis eu estava pensando se dava pra você abrir o spotify depois de terminar aquilo"))

    def test_describe_is_short_portuguese(self) -> None:
        self.assertEqual(intent("volume 30").describe(), "Volume em 30%")
        self.assertEqual(intent("abre o spotify").describe(), "Abrir Spotify")
        self.assertEqual(intent("manda o spotify para o monitor 2").describe(), "Janela Spotify → 2")
        self.assertEqual(intent("me lembra de pagar daqui a 5 minutos").describe(), "Lembrete daqui a 5 minutos: pagar")
        self.assertTrue(all(line for line in HELP_LINES))


if __name__ == "__main__":
    unittest.main()
