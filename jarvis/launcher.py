"""Inicializador do Jarvis: sobe o agente de voz e o HUD holográfico juntos.

Uso:
    python jarvis.py                 # agente (modo dev) + HUD em http://127.0.0.1:8000
    python jarvis.py --no-agent      # apenas o HUD (útil para o modo demonstração)
    python jarvis.py --gestures      # liga também o controle de janelas por gestos (webcam)
    python jarvis.py --port 8080 --no-browser
    python jarvis.py --lan           # também atende o celular em https://<ip-do-pc>:8000 (LAN-26)
    pythonw jarvis.py --tray         # ícone na bandeja do Windows, sem console e com logs em logs/ (BAN-41)
    python jarvis.py --backup [arquivo.zip]   # backup da pasta de dados (docs/dados.md)
    python jarvis.py --restore arquivo.zip    # restaura um backup (pede confirmação)

Com JARVIS_WAKE_WORD=true também sobe o detector local da palavra "Jarvis" (wake_word.py).
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from jarvis.core import data_dir
from jarvis.server import tray
from jarvis.core.settings import SettingsError, load_settings
from jarvis.paths import REPO_DIR

ROOT = REPO_DIR
WEB_DIR = ROOT / "web"
# Com os logs em arquivo (bandeja/pythonw), a saída do agente e do detector passa por este processo.
CHILD_OUTPUT: dict[str, object] = {}


def _print_banner() -> None:
    print(
        "\n"
        "      ╔═══════════════════════════════════════════╗\n"
        "      ║   J . A . R . V . I . S .   //   v2.0     ║\n"
        "      ║   Just A Rather Very Intelligent System   ║\n"
        "      ╚═══════════════════════════════════════════╝\n"
    )


# O que entra na compilação do HUD: mudou algo aqui depois do último build, ele está velho.
BUILD_INPUTS = ("src", "public", "index.html", "package.json", "vite.config.ts", "tsconfig.json")


def _build_stale(web_dir: Path | None = None) -> bool:
    """web/dist is missing or older than the HUD sources (a pull brought a new interface)."""
    web = web_dir or WEB_DIR
    built = web / "dist" / "index.html"
    if not built.exists():
        return True
    stamp = built.stat().st_mtime
    for name in BUILD_INPUTS:
        path = web / name
        files = [path] if path.is_file() else path.rglob("*") if path.is_dir() else []
        if any(file.is_file() and file.stat().st_mtime > stamp for file in files):
            return True
    return False


def _ensure_web_build(force: bool) -> bool:
    built = (WEB_DIR / "dist" / "index.html").exists()
    if built and not force and not _build_stale():
        return True

    npm = shutil.which("npm")
    if npm is None:
        if built:
            # Sem o Node dá para seguir com o HUD que já estava compilado.
            print("[HUD] A interface mudou, mas o Node.js/npm não foi encontrado: seguindo com a versão já compilada.")
            return True
        print("[HUD] Node.js/npm não encontrado. Instale o Node 20+ para compilar a interface.")
        return False

    print("[HUD] Compilando a interface web (primeira execução)..." if not built else "[HUD] A interface mudou desde a última compilação: recompilando...")
    try:
        if _dependencies_stale():
            subprocess.run([npm, "install"], cwd=WEB_DIR, check=True)
        subprocess.run([npm, "run", "build"], cwd=WEB_DIR, check=True)
    except (subprocess.CalledProcessError, OSError):
        if not built:
            raise
        print("[HUD] A compilação falhou: seguindo com a versão anterior. Rode `npm run build` em web/ para ver o erro.")
    return True


def _dependencies_stale(web_dir: Path | None = None) -> bool:
    """node_modules is missing or older than package-lock.json (a pull brought a new dependency).

    npm writes node_modules/.package-lock.json on every install, so its date is the last install.
    """
    web = web_dir or WEB_DIR
    installed = web / "node_modules" / ".package-lock.json"
    if not installed.exists():
        return True
    lock = web / "package-lock.json"
    return lock.exists() and lock.stat().st_mtime > installed.stat().st_mtime


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            # Como o uvicorn: uma porta ainda em TIME_WAIT (Jarvis recém-fechado) não conta como
            # ocupada. No Windows a opção deixaria tomar a porta de outro programa, então fica fora.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def _local_url(host: str, port: int) -> str:
    """Endereço do servidor do HUD visto deste computador (0.0.0.0 escuta, mas não é destino)."""
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def _start_agent(mode: str, hud_url: str) -> subprocess.Popen[bytes] | None:
    try:
        settings = load_settings()
        settings.validate_for_command(mode)
    except SettingsError as exc:
        print(f"[AGENTE] Não foi possível iniciar o agente:\n{exc}")
        print("[AGENTE] O HUD vai subir mesmo assim (modo demonstração disponível).")
        print("[AGENTE] Rode `python doctor.py` para um diagnóstico completo.\n")
        return None

    print(f"[AGENTE] Iniciando worker LiveKit ({mode}) com backend {settings.backend}...")
    # O worker é outro processo: pede a webcam e os avisos (donos: o servidor do HUD) por HTTP.
    env = {**os.environ, "JARVIS_HUD_URL": hud_url}
    return subprocess.Popen([sys.executable, str(ROOT / "agent.py"), mode], cwd=ROOT, env=env, **CHILD_OUTPUT)


def _lan_from_env() -> bool:
    try:
        return load_settings().lan_enabled
    except SettingsError:
        return False


def _start_wake_word(url: str) -> subprocess.Popen[bytes] | None:
    """Local detector of "Jarvis"; must start before the server is imported (it reads the secret)."""
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"[ATIVAÇÃO] Palavra de ativação desligada: {exc}")
        return None
    if not settings.wake_word_enabled:
        return None

    from jarvis.voice.wake_hub import SECRET_ENV

    os.environ[SECRET_ENV] = secrets.token_urlsafe(24)
    print("[ATIVAÇÃO] Iniciando o detector local da palavra “Jarvis” (o áudio não sai do PC)...")
    return subprocess.Popen([sys.executable, str(ROOT / "wake_word.py"), "--server", url], cwd=ROOT, **CHILD_OUTPUT)


def main() -> int:
    parser = argparse.ArgumentParser(description="Inicia o Jarvis com o HUD holográfico.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-agent", action="store_true", help="Não inicia o worker do agente.")
    parser.add_argument("--no-browser", action="store_true", help="Não abre o navegador.")
    parser.add_argument("--rebuild", action="store_true", help="Recompila a interface web.")
    parser.add_argument(
        "--gestures",
        action="store_true",
        help="Liga o controle de janelas por gestos das mãos (webcam) junto com o Jarvis.",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Atende também o celular na rede de casa, com HTTPS e pareamento (ou JARVIS_LAN=true).",
    )
    parser.add_argument(
        "--agent-mode",
        choices=("dev", "start"),
        default="dev",
        help="Modo do worker: dev (hot reload) ou start (produção).",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Ícone na bandeja do Windows, com os logs em logs/jarvis.log (ou JARVIS_TRAY=true).",
    )
    parser.add_argument(
        "--cadastrar-voz",
        action="store_true",
        help="Cadastra a sua voz para os códigos de confirmação (VID-51) e sai. Feche o Jarvis antes.",
    )
    parser.add_argument(
        "--backup",
        nargs="?",
        const="",
        metavar="ARQUIVO",
        help="Gera um .zip com a pasta de dados (padrão: backups/ dentro dela) e sai.",
    )
    parser.add_argument("--restore", metavar="ARQUIVO", help="Restaura um backup .zip na pasta de dados e sai.")
    parser.add_argument("--yes", action="store_true", help="Com --restore, não pergunta antes de restaurar.")
    args = parser.parse_args()
    if args.cadastrar_voz:
        from jarvis.voice import voiceprint

        return voiceprint.main(["--enroll"])

    if args.backup is not None or args.restore:
        return _data_command(args)

    tray_on = tray.wanted(args.tray)
    if tray_on or sys.stdout is None:
        # pythonw não tem console: sem o arquivo, tudo o que o Jarvis escreve se perde.
        tray.setup_file_logging()
        CHILD_OUTPUT.update(tray.child_output())
    if tray_on:
        tray.new_secret()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    _print_banner()
    moved = data_dir.migrate_all()
    print(f"[DADOS] Pasta de dados: {data_dir.root()}")
    if moved:
        print(f"[DADOS] Copiados da pasta do projeto (os originais viraram .migrado): {', '.join(moved)}")
    if not _port_is_free(args.host, args.port):
        print(
            f"[HUD] A porta {args.port} já está em uso — provavelmente outro Jarvis ou servidor "
            f"ainda está aberto.\n[HUD] Feche-o ou escolha outra porta: python jarvis.py --port {args.port + 1}"
        )
        return 1
    if not _ensure_web_build(args.rebuild):
        return 1

    if args.gestures:
        # O agente herda estas variáveis: a ferramenta gesture_control fica disponível e os
        # gestos ligam junto com a sessão de voz.
        os.environ["JARVIS_ENABLE_GESTURES"] = "true"
        os.environ["JARVIS_GESTURES_AUTOSTART"] = "true"
    url = _local_url(args.host, args.port)
    # O agente pede a câmera, a presença e os avisos proativos neste endereço; o servidor abre o HUD nele.
    os.environ["JARVIS_HUD_URL"] = url
    agent_process = None if args.no_agent else _start_agent(args.agent_mode, url)
    gestures_here = args.gestures and agent_process is None
    if gestures_here:
        # Sem agente de voz, os gestos rodam aqui mesmo, só com o overlay.
        from jarvis.gestures.gestures import SERVICE

        print(f"[GESTOS] {SERVICE.start()}")

    wake_process = _start_wake_word(url)
    for process, name in ((agent_process, "agente"), (wake_process, "ativacao")):
        if process is not None and CHILD_OUTPUT:
            tray.pump_output(process, name)
    print(f"[HUD] Interface disponível em {url}")
    if not args.no_browser:
        threading.Timer(1.5, webbrowser.open, args=(url,)).start()

    from jarvis.server.server import app, enable_lan, serve

    lan_ips = None
    if args.lan or _lan_from_env():
        try:
            lan_ips = enable_lan(app, args.port)
        except RuntimeError as exc:
            print(f"[LAN] {exc}")
        for lan in app.state.lan_urls:
            print(f"[LAN] Celular: {lan}  (pareie pelo painel CELULAR do HUD no PC)")

    controller = None
    icon = None
    if tray_on:
        controller = _tray_controller(app, url, args, agent_process)
        icon = tray.start_icon(controller)
        print("[BANDEJA] Ícone na bandeja ativo. Logs em logs/jarvis.log.")

    try:
        serve(app, host=args.host, port=args.port, log_level="warning", lan_ips=lan_ips)
    except KeyboardInterrupt:
        pass
    finally:
        if icon is not None:
            icon.stop()
        if controller is not None:
            controller.shutdown()
        if gestures_here:
            from jarvis.gestures.gestures import SERVICE

            print(f"[GESTOS] {SERVICE.stop()}")
        if wake_process is not None:
            _stop_wake_word(wake_process)
        if agent_process is not None:
            _stop_agent(agent_process)

    if controller is not None and controller.restart_requested:
        print("[BANDEJA] Reiniciando o Jarvis...")
        tray.relaunch()
    return 0


def _data_command(args: argparse.Namespace) -> int:
    """--backup e --restore: mexem só na pasta de dados e saem."""
    from jarvis.core import backup

    try:
        if args.backup is not None:
            data_dir.migrate_all()
            created = backup.create_backup(Path(args.backup) if args.backup else None)
            print(f"[BACKUP] Pasta de dados {data_dir.root()} guardada em {created}")
            return 0
        if not _port_is_free(args.host, args.port):
            print(f"[BACKUP] O Jarvis parece aberto (porta {args.port} em uso). Feche-o antes de restaurar.")
            return 1
        confirm = (lambda question: True) if args.yes else backup.ask_in_terminal
        before = backup.restore_backup(Path(args.restore), confirm=confirm)
    except backup.BackupError as exc:
        print(f"[BACKUP] {exc}")
        return 1
    print(f"[BACKUP] Backup restaurado em {data_dir.root()}.")
    if before is not None:
        print(f"[BACKUP] O que havia antes ficou em {before}")
    return 0


def _tray_controller(
    app: object, url: str, args: argparse.Namespace, agent_process: subprocess.Popen[bytes] | None
) -> tray.TrayController:
    def agent_alive() -> bool | None:
        if args.no_agent:
            return None
        return agent_process is not None and agent_process.poll() is None

    def gesture_service() -> object:
        from jarvis.gestures.gestures import SERVICE

        return SERVICE

    try:
        gestures_on = args.gestures or load_settings().gestures_enabled
    except SettingsError:
        gestures_on = args.gestures

    autostart = tray.Autostart()
    if autostart.refresh():
        print("[BANDEJA] Atualizei o início com o Windows para esta pasta.")
    return tray.TrayController(
        hud_url=url,
        secret=os.environ[tray.SECRET_ENV],
        agent=agent_alive,
        gestures=gesture_service if gestures_on else None,
        autostart=autostart,
        stop_server=lambda: tray.stop_server(app),
    )


def _stop_wake_word(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def _stop_agent(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return

    print("\n[AGENTE] Encerrando worker...")
    process.terminate()
    try:
        process.wait(timeout=8)
        return
    except subprocess.TimeoutExpired:
        pass

    # O worker em modo dev cria subprocessos; no Windows terminate() não os alcança.
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
    else:
        process.kill()
    process.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
