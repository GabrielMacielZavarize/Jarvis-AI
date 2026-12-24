from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
from pathlib import Path
from typing import Any

from jarvis.core.backends import build_backend_components
from jarvis.core.settings import SettingsError, load_settings
from jarvis.paths import REPO_DIR


def _print_section(title: str) -> None:
    print(f"\n{title}")
    print("-" * len(title))


def print_push(settings: Any) -> None:
    """CEL-48: canais, o endereço para assinar no app do ntfy e o que falta configurar."""
    if not settings.push_enabled:
        print("Avisos no celular (CEL-48): desativados")
        return
    from jarvis.alerts.push import PushNotifier

    notifier = PushNotifier(settings)
    print("Avisos no celular (CEL-48): ativados" + (", pausados por voz" if notifier.paused() else ""))
    for channel in notifier.channels():
        if channel["name"] == "ntfy":
            print(f"- ntfy: assine {channel['detail']} no app do ntfy (o nome do tópico é a senha: não compartilhe)")
            if settings.push_ntfy_server.startswith("http://"):
                print("  Aviso: servidor do ntfy sem HTTPS; os avisos passam sem criptografia.")
            if settings.push_ntfy_topic and len(settings.push_ntfy_topic) < 16:
                print("  Aviso: tópico curto é fácil de adivinhar. Use 16 caracteres ou mais, ou deixe vazio para o Jarvis gerar.")
        else:
            print(f"- Telegram: {channel['detail']}")
    print(f"Vai ao celular com você longe do PC (presença, tela bloqueada ou {settings.push_idle_minutes:g} min sem teclado e mouse)" + (" e também com você no PC (JARVIS_PUSH_ALWAYS)" if settings.push_always else ""))
    if not settings.proactive_enabled:
        print("Aviso: sem JARVIS_PROACTIVE=true só o aviso de reunião e o fim das tarefas em segundo plano chegam ao celular.")


def check_data(folder: Path | None = None) -> tuple[list[str], list[str]]:
    """Pasta de dados e jarvis.db (docs/dados.md): (linhas para mostrar, problemas). Não cria nada."""
    from jarvis.core import backup
    from jarvis.core import data_dir
    from jarvis.core import store

    folder = folder or data_dir.root()
    lines = [f"Pasta de dados: {folder}"]
    problems: list[str] = []
    if not folder.is_dir():
        lines.append("Ainda não criada: nasce na primeira execução do Jarvis.")
    elif not os.access(folder, os.W_OK):
        problems.append(f"Sem permissão de escrita em {folder}.")
    db = folder / store.DB_NAME
    ok, summary = store.integrity(db)
    lines.append(f"Banco {store.DB_NAME} (PRAGMA integrity_check): {summary}")
    if not ok:
        problems.append(f"{db} com problema ({summary}). Restaure um backup: python jarvis.py --restore <arquivo.zip>")
    elif db.exists():
        counts = store.counts(db)
        lines.append("Conteúdo: " + ", ".join(f"{counts.get(table, 0)} {label}" for table, label in store.TABLES.items() if table != "kv"))
    left = data_dir.leftovers()
    if left:
        lines.append(f"Ainda na pasta do projeto (o Jarvis copia na próxima execução): {', '.join(left)}")
    copies = sorted(backup.backups_dir(folder).glob("*.zip"), key=lambda path: path.stat().st_mtime) if folder.is_dir() else []
    lines.append(f"Último backup: {copies[-1].name}" if copies else "Nenhum backup ainda: python jarvis.py --backup")
    return lines, problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validação local e não destrutiva do projeto.")
    parser.add_argument(
        "--fontes",
        action="store_true",
        help="consulta de verdade cada serviço externo (IP, DNS, CNPJ, cotações, clima, teste de internet...) e mostra ok, falha ou sem rede",
    )
    parser.add_argument("--ignorar", default="", help="com --fontes: nomes (ou pedaços) de fontes a não contar, separados por vírgula, ex.: reddit,crt.sh")
    args = parser.parse_args(argv)
    if args.fontes:
        from jarvis.osint import fontes

        return fontes.run(ignore=args.ignorar.split(","))

    print("Jarvis Doctor")
    print("Validação local e não destrutiva do projeto.")

    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"\nERRO: {exc}")
        return 1

    problems = [
        *settings.backend_validation_errors(),
        *settings.email_validation_errors(),
    ]
    warnings = settings.livekit_validation_errors()

    _print_section("Configuração")
    print(f"Backend selecionado: {settings.backend}")
    if settings.backend == "gemini-realtime":
        from jarvis.core.model_pool import pool_for

        print(f"Modelo Gemini: {settings.google_model}")
        if settings.google_fallback_models:
            rotation = "rodízio a cada link" if settings.model_rotation == "rotate" else "reservas só quando o principal falha"
            print(f"Modelos ({rotation}):")
            for line in pool_for(settings).describe():
                print(f"- {line}")
        else:
            print("Modelos de reserva: nenhum (GOOGLE_FALLBACK_MODELS vazio)")
        if "thinking" in settings.google_model:
            print("Aviso: modelos 'extended-thinking' pensam antes de falar e respondem mais devagar.")
        end = f"{settings.end_of_speech_ms} ms de silêncio" if settings.end_of_speech_ms else "padrão do Google"
        print(f"Fim da sua fala (JARVIS_END_OF_SPEECH_MS): {end}")
    silence = f"após {settings.wake_silence_seconds} s de silêncio" if settings.wake_silence_seconds else "nunca"
    print(f"Link fecha sozinho (JARVIS_WAKE_SILENCE_SECONDS): {silence}")
    print(
        "Ferramenta de email: "
        f"{'ativada' if settings.email_tool_enabled else 'desativada'}"
    )
    if settings.email_tool_enabled:
        allowed = ", ".join(settings.effective_allowed_emails) or "nenhum"
        print(f"Destinatários permitidos: {allowed}")
    print(
        "Instalação de apps (winget): "
        f"{'ativada' if settings.app_install_enabled else 'desativada'}"
    )
    print(
        "Gestos das mãos (webcam): "
        f"{'ativados' if settings.gestures_enabled else 'desativados'}"
    )
    if settings.app_install_enabled and not shutil.which("winget"):
        print("Aviso: winget não encontrado; instale o 'App Installer' pela Microsoft Store.")
    print(
        "Mouse e teclado (MOU-20): "
        f"{'ativado, visão com ' + settings.computer_use_model if settings.computer_use_enabled else 'desativado'}"
    )

    if not settings.memory_enabled:
        print("Memória (MEM-23): desativada")
    elif not settings.memory_embeddings:
        print("Memória (MEM-23): busca só por palavras (JARVIS_MEMORY_EMBEDDINGS=false)")
    elif not settings.google_api_key:
        print("Memória (MEM-23): busca só por palavras; a busca pelo sentido precisa da GOOGLE_API_KEY")
    else:
        print(
            f"Memória (MEM-23): busca pelo sentido com {settings.memory_embedding_model}, "
            f"limiar {settings.memory_min_similarity:.2f}"
        )

    if settings.calendar_enabled:
        from jarvis.alerts.calendar_tools import CREDENTIALS_FILE, is_connected

        reminder = settings.calendar_reminder_minutes
        print(
            "Google Agenda (AGD-27): ativado, "
            + ("conectado" if is_connected() else "SEM LOGIN")
            + (f", aviso {reminder} min antes das reuniões" if reminder else ", sem aviso de reuniões")
        )
        if not is_connected():
            step = "python calendar_tools.py --login" if CREDENTIALS_FILE.exists() else "veja docs/agenda.md"
            print(f"Aviso: conecte a agenda com: {step}")
    else:
        print("Google Agenda (AGD-27): desativado")

    print(
        "Palavra de ativação (WAK-22): "
        f"{'ativada' if settings.wake_word_enabled else 'desativada'}"
    )
    if settings.wake_word_enabled:
        from jarvis.voice.wake_word import WORD_MODELS, available_words, word_label

        print("Palavras e limiares: " + ", ".join(f"{word_label(word)} {limit:.2f}" for word, limit in settings.wake_thresholds))
        for word in available_words(settings.wake_words)[1]:
            print(
                f"Aviso: modelo de “{word_label(word)}” não encontrado em {WORD_MODELS[word]}; "
                "o detector segue só com as outras palavras. Veja docs/voz.md."
            )
        missing = [name for name in ("openwakeword", "sounddevice") if importlib.util.find_spec(name) is None]
        if missing:
            problems.append(f"Palavra de ativação ligada, mas falta instalar: pip install {' '.join(missing)}")
            print(f"Aviso: {problems[-1]}")
        else:
            print("Calibre a sensibilidade com: python wake_word.py --test")

    if settings.voiceprint_enabled:
        from jarvis.voice.voiceprint import INSTALL_HINT, VoiceProfile, dependency_missing

        enrolled = VoiceProfile.load() is not None
        cadastro = "voz cadastrada" if enrolled else "SEM VOZ CADASTRADA"
        print(f"Voz do dono (VID-51): ativada, {cadastro}, limiar {settings.voiceprint_threshold:.2f}")
        if dependency_missing():
            print(f"Aviso: falta o sherpa-onnx; as confirmações seguem sem conferir a voz. {INSTALL_HINT}")
        elif not enrolled:
            print("Aviso: sem voz cadastrada as confirmações seguem sem conferir a voz. Cadastre com: python jarvis.py --cadastrar-voz")
    else:
        print("Voz do dono (VID-51): desativada")
    print_push(settings)
    print("Tarefas em segundo plano (SEG-49): " + ("ativadas" if settings.background_jobs_enabled else "desativadas"))
    if settings.weekly_enabled:
        when = f"sai sozinho na sexta às {settings.weekly_time // 60:02d}:{settings.weekly_time % 60:02d}" if settings.weekly_auto else "só quando pedir"
        print(f"Resumo da semana (SEM-50): ativado, {when}")
        if settings.weekly_auto and not settings.proactive_enabled:
            print("Aviso: o resumo da sexta sai pelos avisos proativos; ligue JARVIS_PROACTIVE=true.")
    else:
        print("Resumo da semana (SEM-50): desativado")
    from jarvis.voice.offline_mode import doctor_lines

    for line in doctor_lines(settings):
        print(line)

    if settings.mcp_enabled:
        import asyncio

        from jarvis.integrations.mcp_client import check_servers

        _print_section("Integrações MCP (MCP-32)")
        for line in asyncio.run(check_servers(settings)):
            print(line)

    _print_section("Backend")
    if problems:
        print("Falhas encontradas:")
        for item in problems:
            print(f"- {item}")
    else:
        try:
            components = build_backend_components(settings)
            print(f"Backend carregado com sucesso: {components.backend}")
            print(
                "Modo: "
                f"{'realtime' if components.is_realtime else 'pipeline compatível'}"
            )
            llm_name = type(components.llm).__name__ if components.llm else "nenhum"
            stt_name = type(components.stt).__name__ if components.stt else "nenhum"
            tts_name = type(components.tts).__name__ if components.tts else "nenhum"
            print(f"LLM: {llm_name}")
            print(f"STT: {stt_name}")
            print(f"TTS: {tts_name}")
        except Exception as exc:
            problems.append(f"Falha ao instanciar o backend localmente: {exc}")
            print("Falhas encontradas:")
            print(f"- {problems[-1]}")

    _print_section("LiveKit")
    if warnings:
        print("Avisos:")
        for item in warnings:
            print(f"- {item}")
        print("Sem essas variáveis, os comandos dev/start/connect não vão subir.")
    else:
        print("LIVEKIT_URL, LIVEKIT_API_KEY e LIVEKIT_API_SECRET estão configuradas.")

    _print_section("Dados")
    data_lines, data_problems = check_data()
    for line in data_lines:
        print(line)
    if settings.backup_daily:
        print(f"Backup diário ligado (guarda os últimos {settings.backup_keep}).")
    for item in data_problems:
        print(f"ERRO: {item}")
    problems.extend(data_problems)

    _print_section("HUD holográfico")
    web_dir = REPO_DIR / "web"
    if (web_dir / "dist" / "index.html").exists():
        print("Interface compilada em web/dist.")
    elif shutil.which("npm"):
        print("Interface ainda não compilada; `python jarvis.py` compila na primeira execução.")
    else:
        print("Node.js/npm não encontrado: instale o Node 20+ para compilar a interface.")

    _print_section("Próximos passos")
    if problems:
        print("Corrija os problemas acima e rode `python3 doctor.py` novamente.")
        return 1

    print("HUD + agente: python3 jarvis.py")
    print("Console: python3 agent.py console")
    print("Checagem rápida: python3 agent.py --help")
    if warnings:
        print("Dev/Start/Connect: disponíveis após configurar as variáveis LIVEKIT_*.")
    else:
        print("Dev: python3 agent.py dev")
        print("Start: python3 agent.py start")
        print("Connect: python3 agent.py connect --room <nome-da-sala>")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
