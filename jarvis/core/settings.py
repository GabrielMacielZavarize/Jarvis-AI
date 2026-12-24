from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping

from dotenv import load_dotenv

load_dotenv()

SUPPORTED_BACKENDS = (
    "gemini-realtime",
    "openai-realtime",
    "openai-compatible-pipeline",
)
DEFAULT_GOOGLE_MODEL = "gemini-3.8-live"
# Outros modelos Live da API Gemini, tentados quando o principal falha (cota, sobrecarga).
# O extended-thinking fica de fora: pensa antes de falar e responde mais devagar.
DEFAULT_GOOGLE_FALLBACK_MODELS = ("gemini-3.1-flash-live-preview", "gemini-2.5-flash-native-audio-preview-12-2025")
# fallback: começa sempre pelo GOOGLE_MODEL; rotate: cada link novo começa pelo próximo da lista.
MODEL_ROTATIONS = ("fallback", "rotate")
# Servidor do HUD (server.py). O worker do agente pede a câmera a ele por HTTP;
# o jarvis.py passa a porta certa em JARVIS_HUD_URL.
DEFAULT_HUD_URL = "http://127.0.0.1:8000"
# Modelo de visão (API normal, não Live) que acha na tela o que o Jarvis vai clicar.
DEFAULT_COMPUTER_USE_MODEL = "gemini-3.8-flash"
# "gemini-3.8-live", "gemini-3.8-live-extended-thinking", "gemini-live-2.5-flash-native-audio",
# "gemini-2.5-flash-native-audio-preview-12-2025"...
GOOGLE_LIVE_MODEL_PATTERN = re.compile(r"(^|-)live(-|$)|-native-audio")
# Valores de exemplo do .env.example que ainda não foram trocados por credenciais reais.
PLACEHOLDER_PREFIXES = ("your-", "sua-", "seu-", "wss://your-project", "wss://seu-projeto")

RUNTIME_COMMANDS = {"console", "dev", "start", "connect"}
LIVEKIT_COMMANDS = {"dev", "start", "connect"}
HELP_FLAGS = {"-h", "--help"}
TRUTHY_VALUES = {"1", "true", "yes", "on"}
FALSY_VALUES = {"0", "false", "no", "off"}
DEFAULT_WAKE_THRESHOLD = 0.5
# Palavras de ativação que o detector conhece. "friday" precisa de um modelo treinado à parte
# (.cache/models/friday.onnx, veja docs/voz.md) e acorda a F.R.I.D.A.Y.
WAKE_WORDS = ("jarvis", "friday")
# "Friday" é palavra comum em inglês (música, TV): começa mais exigente que o "Jarvis".
DEFAULT_WAKE_WORD_THRESHOLDS = {"friday": 0.7}
# 0: o link só fecha com "tchau, Jarvis" ou o botão, nunca por silêncio.
DEFAULT_WAKE_SILENCE_SECONDS = 0
# Voz do Gemini Live: grave e calma, a mais parecida com o Jarvis do filme (lista em voices.py).
DEFAULT_VOICE = "Charon"
DEFAULT_CALENDAR_REMINDER_MINUTES = 10
# Horário de silêncio dos avisos proativos (PRO-28): só o crítico fala.
DEFAULT_QUIET_HOURS = "23:00-07:00"
CLOCK_RANGE = re.compile(r"^\s*(\d{1,2})(?:[:h](\d{2}))?h?\s*(?:-|a|as|às|até|ate)\s*(\d{1,2})(?:[:h](\d{2}))?h?\s*$", re.IGNORECASE)
DEFAULT_PRESENCE_AWAY_MINUTES = 5
# Voz do dono (VID-51): cosseno mínimo entre a fala da confirmação e a voz cadastrada.
DEFAULT_VOICE_ID_THRESHOLD = 0.5
DEFAULT_CONTEXT_COOLDOWN_MINUTES = 30
# Integrações MCP (MCP-32): quanto esperar cada servidor conectar quando o link abre.
DEFAULT_MCP_TIMEOUT = 8.0
# Busca pelo sentido da memória (MEM-23): modelo de embeddings da API Gemini e quanto a pergunta
# precisa parecer com o fato para ele entrar no recall (cosseno de -1 a 1).
DEFAULT_MEMORY_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_MEMORY_MIN_SIMILARITY = 0.6
DEFAULT_MEMORY_TOP_K = 8
# Avisos no celular (push.py): servidor do ntfy e quanto tempo sem teclado e mouse conta como "saiu do PC".
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
PUSH_CHANNELS = ("ntfy", "telegram")
DEFAULT_PUSH_IDLE_MINUTES = 10
NTFY_TOPIC = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Resumo da semana (weekly.py): hora em que ele sai sozinho na sexta.
DEFAULT_WEEKLY_TIME = "17:00"
# Modo sem internet (LOC-52): off (nunca), auto (quando a internet ou o LiveKit caem) ou on (sempre).
OFFLINE_MODES = ("off", "auto", "on")
# Modelos do faster-whisper para transcrever a fala sem internet; "small" entende bem o português.
OFFLINE_STT_MODELS = ("tiny", "base", "small", "medium")
DEFAULT_OFFLINE_STT_MODEL = "small"
DEFAULT_BACKUP_KEEP = 7


class SettingsError(ValueError):
    """Raised when the environment configuration is invalid."""


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None

    cleaned = value.strip()
    if cleaned.lower().startswith(PLACEHOLDER_PREFIXES):
        return None
    return cleaned or None


def _parse_bool(raw_value: str | None, env_name: str, default: bool = False) -> bool:
    if raw_value is None:
        return default

    normalized = raw_value.strip().lower()
    if normalized in TRUTHY_VALUES:
        return True
    if normalized in FALSY_VALUES:
        return False

    raise SettingsError(
        f"Valor inválido em {env_name}: {raw_value!r}. "
        "Use true/false, yes/no, on/off ou 1/0."
    )


def _briefing_news(raw_value: str | None) -> str | None:
    """JARVIS_BRIEFING_NEWS: assunto das manchetes; vazio, "false" ou "off" tira as manchetes."""
    if raw_value is None:
        return "principais notícias do Brasil hoje"
    cleaned = " ".join(raw_value.split())[:80]
    return None if cleaned.lower() in FALSY_VALUES or not cleaned else cleaned


def _parse_tool_routing(raw_value: str | None) -> str:
    """JARVIS_TOOL_ROUTING: "auto" (default), or any true/false spelling."""
    normalized = (raw_value or "").strip().lower()
    if not normalized or normalized == "auto":
        return "auto"
    if normalized in TRUTHY_VALUES:
        return "true"
    if normalized in FALSY_VALUES:
        return "false"
    raise SettingsError(f"Valor inválido em JARVIS_TOOL_ROUTING: {raw_value!r}. Use auto, true ou false.")


def _parse_number(
    raw_value: str | None, env_name: str, default: float, minimum: float, maximum: float
) -> float:
    cleaned = _clean_optional(raw_value)
    if cleaned is None:
        return default
    try:
        value = float(cleaned.replace(",", "."))
    except ValueError:
        raise SettingsError(f"Valor inválido em {env_name}: {raw_value!r}. Use um número.") from None
    if not minimum <= value <= maximum:
        raise SettingsError(f"{env_name} precisa estar entre {minimum:g} e {maximum:g} (veio {value:g}).")
    return value


def _parse_wake_words(raw_value: str | None) -> tuple[str, ...]:
    """JARVIS_WAKE_WORDS: CSV of WAKE_WORDS; empty or missing means only "jarvis"."""
    words = _parse_csv(raw_value)
    unknown = [word for word in words if word not in WAKE_WORDS]
    if unknown:
        raise SettingsError(
            f"Palavra de ativação desconhecida em JARVIS_WAKE_WORDS: {', '.join(unknown)}. "
            f"Use {', '.join(WAKE_WORDS)}."
        )
    return words or ("jarvis",)


def _parse_wake_thresholds(env_map: Mapping[str, str], words: tuple[str, ...], default: float) -> tuple[tuple[str, float], ...]:
    """JARVIS_WAKE_THRESHOLD_<PALAVRA> per word; "jarvis" falls back to JARVIS_WAKE_THRESHOLD."""
    thresholds = []
    for word in words:
        env_name = f"JARVIS_WAKE_THRESHOLD_{word.upper()}"
        fallback = default if word == "jarvis" else DEFAULT_WAKE_WORD_THRESHOLDS.get(word, default)
        thresholds.append((word, _parse_number(env_map.get(env_name), env_name, fallback, 0.05, 0.99)))
    return tuple(thresholds)


def _parse_wake_silence(raw_value: str | None) -> int:
    """0 keeps the link open until "tchau, Jarvis" or the button, as without the wake word."""
    env_name = "JARVIS_WAKE_SILENCE_SECONDS"
    seconds = int(_parse_number(raw_value, env_name, DEFAULT_WAKE_SILENCE_SECONDS, 0, 3600))
    if 0 < seconds < 10:
        raise SettingsError(f"{env_name} precisa ser 0 (nunca encerrar) ou pelo menos 10 segundos.")
    return seconds


def _parse_end_of_speech(raw_value: str | None) -> int:
    """Silence (ms) that ends the user's turn in Gemini Live; 0 keeps Google's default."""
    env_name = "JARVIS_END_OF_SPEECH_MS"
    value = int(_parse_number(raw_value, env_name, 0, 0, 3000))
    if 0 < value < 200:
        raise SettingsError(f"{env_name} precisa ser 0 (padrão do Google) ou de 200 a 3000 ms.")
    return value


def _parse_rotation(raw_value: str | None) -> str:
    env_name = "JARVIS_MODEL_ROTATION"
    value = (_clean_optional(raw_value) or "fallback").lower()
    if value not in MODEL_ROTATIONS:
        raise SettingsError(f"Valor inválido em {env_name}: {raw_value!r}. Use fallback ou rotate.")
    return value


def _parse_fallback_models(raw_value: str | None, primary: str) -> tuple[str, ...]:
    """GOOGLE_FALLBACK_MODELS: CSV; empty turns the fallback off. The primary model is never repeated."""
    models = DEFAULT_GOOGLE_FALLBACK_MODELS if raw_value is None else _parse_csv(raw_value)
    return tuple(model for model in models if model != primary)


def _parse_voice(env_map: Mapping[str, str]) -> str:
    """JARVIS_VOICE (VOZ-30) wins over the older GOOGLE_VOICE; names are fixed to the exact case."""
    raw = _clean_optional(env_map.get("JARVIS_VOICE")) or _clean_optional(env_map.get("GOOGLE_VOICE"))
    if raw is None:
        return DEFAULT_VOICE
    from jarvis.voice.voices import canonical_voice

    return canonical_voice(raw) or raw


def parse_clock_range(raw_value: str) -> tuple[int, int] | None:
    """"23:00-07:00", "23h-7h" or "23-7" -> (1380, 420) in minutes; None when it is not a range."""
    match = CLOCK_RANGE.match(raw_value)
    if not match:
        return None
    start_h, start_m, end_h, end_m = (int(group or 0) for group in match.groups())
    if start_h > 23 or end_h > 23 or start_m > 59 or end_m > 59:
        return None
    start, end = start_h * 60 + start_m, end_h * 60 + end_m
    return (start, end) if start != end else None


def _parse_offline(raw_value: str | None) -> str:
    """JARVIS_OFFLINE: off, auto ou on; true/false também valem (true = auto)."""
    normalized = (_clean_optional(raw_value) or "off").lower()
    if normalized in OFFLINE_MODES:
        return normalized
    if normalized in {"sempre", "forcar", "forçar", "always"}:
        return "on"
    if normalized in TRUTHY_VALUES:
        return "auto"
    if normalized in FALSY_VALUES:
        return "off"
    raise SettingsError(f"Valor inválido em JARVIS_OFFLINE: {raw_value!r}. Use off, auto ou on.")


def _parse_offline_stt_model(raw_value: str | None) -> str:
    model = (_clean_optional(raw_value) or DEFAULT_OFFLINE_STT_MODEL).lower()
    if model not in OFFLINE_STT_MODELS:
        raise SettingsError(
            f"Valor inválido em JARVIS_OFFLINE_STT_MODEL: {raw_value!r}. Use {', '.join(OFFLINE_STT_MODELS)}."
        )
    return model


def _parse_quiet_hours(raw_value: str | None) -> tuple[int, int] | None:
    """None turns the quiet hours off ("off", "false", "0")."""
    env_name = "JARVIS_QUIET_HOURS"
    cleaned = _clean_optional(raw_value)
    if cleaned is None:
        cleaned = DEFAULT_QUIET_HOURS
    if cleaned.lower() in FALSY_VALUES or cleaned.lower() in {"nenhum", "desligado"}:
        return None
    window = parse_clock_range(cleaned)
    if window is None:
        raise SettingsError(f"Valor inválido em {env_name}: {raw_value!r}. Use algo como 23:00-07:00 ou off.")
    return window


def _parse_csv(raw_value: str | None) -> tuple[str, ...]:
    if raw_value is None:
        return ()

    values = []
    seen = set()
    for part in raw_value.split(","):
        normalized = part.strip().lower()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        values.append(normalized)
    return tuple(values)


MAX_WATCH_DOMAINS = 20
_WATCH_DOMAIN = re.compile(r"^(?:(?!-)[a-z0-9-]{1,63}(?<!-)\.)+(?!-)[a-z0-9-]{2,63}(?<!-)$")


def _parse_watch_domains(raw_value: str | None) -> tuple[str, ...]:
    """JARVIS_OSINT_WATCH_DOMAINS: domínios separados por vírgula, espaço ou ponto e vírgula."""
    domains: list[str] = []
    for part in re.split(r"[,;\s]+", raw_value or ""):
        candidate = part.strip().lower()
        if "://" in candidate:
            candidate = candidate.split("://", 1)[1]
        candidate = candidate.split("/")[0].split("?")[0].rstrip(".")
        if not candidate:
            if part.strip():
                raise SettingsError(f"Domínio inválido em JARVIS_OSINT_WATCH_DOMAINS: {part!r}. Use só o nome, como exemplo.com.br.")
            continue
        try:
            ascii_name = candidate.encode("idna").decode("ascii")
        except UnicodeError:
            ascii_name = ""
        if len(ascii_name) > 253 or not _WATCH_DOMAIN.match(ascii_name) or ascii_name.rsplit(".", 1)[-1].isdigit():  # IP não é nome
            raise SettingsError(f"Domínio inválido em JARVIS_OSINT_WATCH_DOMAINS: {part!r}. Use só o nome, como exemplo.com.br.")
        if ascii_name not in domains:
            domains.append(ascii_name)
    if len(domains) > MAX_WATCH_DOMAINS:
        raise SettingsError(f"JARVIS_OSINT_WATCH_DOMAINS aceita até {MAX_WATCH_DOMAINS} domínios (vieram {len(domains)}).")
    return tuple(domains)


def _parse_network_watch(env_map: Mapping[str, str]) -> bool:
    """JARVIS_NETWORK_WATCH: só liga com a consulta da rede (e o Olho de Deus) ligados."""
    enabled = _parse_bool(env_map.get("JARVIS_NETWORK_WATCH"), "JARVIS_NETWORK_WATCH", default=False)
    if not enabled:
        return False
    if not _parse_bool(env_map.get("JARVIS_OSINT_NETWORK"), "JARVIS_OSINT_NETWORK", default=False):
        raise SettingsError("JARVIS_NETWORK_WATCH=true precisa de JARVIS_OSINT_NETWORK=true (a consulta \"Minha rede\" do Olho de Deus).")
    if not _parse_bool(env_map.get("JARVIS_ENABLE_OSINT"), "JARVIS_ENABLE_OSINT", default=True):
        raise SettingsError("JARVIS_NETWORK_WATCH=true precisa do Olho de Deus ligado (JARVIS_ENABLE_OSINT não pode ser false).")
    return True


def _parse_push_via(raw_value: str | None) -> tuple[str, ...]:
    """JARVIS_PUSH_VIA: ntfy, telegram ou os dois separados por vírgula (vazio = ntfy)."""
    channels = _parse_csv(raw_value)
    unknown = [channel for channel in channels if channel not in PUSH_CHANNELS]
    if unknown:
        raise SettingsError(f"Canal desconhecido em JARVIS_PUSH_VIA: {', '.join(unknown)}. Use ntfy, telegram ou os dois.")
    return channels or ("ntfy",)


def _parse_ntfy_server(raw_value: str | None) -> str:
    server = (_clean_optional(raw_value) or DEFAULT_NTFY_SERVER).rstrip("/")
    if not re.match(r"^https?://[^/\s]+(/[^\s]*)?$", server, re.IGNORECASE):
        raise SettingsError(f"Valor inválido em JARVIS_PUSH_NTFY_SERVER: {raw_value!r}. Use algo como https://ntfy.sh.")
    return server


def _parse_ntfy_topic(raw_value: str | None) -> str | None:
    topic = _clean_optional(raw_value)
    if topic is not None and not NTFY_TOPIC.match(topic):
        raise SettingsError("JARVIS_PUSH_NTFY_TOPIC só aceita letras, números, - e _ (até 64). Deixe vazio para o Jarvis gerar um.")
    return topic


def _parse_clock(raw_value: str | None, env_name: str, default: str) -> int:
    """"17:00", "17h" ou "17h30" em minutos depois da meia-noite."""
    cleaned = _clean_optional(raw_value) or default
    match = re.match(r"^\s*(\d{1,2})(?:[:h](\d{2}))?h?\s*$", cleaned, re.IGNORECASE)
    if not match or int(match.group(1)) > 23 or int(match.group(2) or 0) > 59:
        raise SettingsError(f"Valor inválido em {env_name}: {raw_value!r}. Use algo como 17:00.")
    return int(match.group(1)) * 60 + int(match.group(2) or 0)


def _is_google_live_model(model_name: str | None) -> bool:
    if not model_name:
        return True
    return GOOGLE_LIVE_MODEL_PATTERN.search(model_name) is not None


def get_cli_command(argv: list[str]) -> str | None:
    for arg in argv:
        if not arg.startswith("-"):
            return arg
    return None


def should_validate_runtime_command(argv: list[str]) -> bool:
    if any(arg in HELP_FLAGS for arg in argv):
        return False

    return get_cli_command(argv) in RUNTIME_COMMANDS


@dataclass(frozen=True, slots=True)
class Settings:
    backend: str = "gemini-realtime"
    google_api_key: str | None = None
    google_model: str = DEFAULT_GOOGLE_MODEL
    google_fallback_models: tuple[str, ...] = DEFAULT_GOOGLE_FALLBACK_MODELS
    model_rotation: str = "fallback"
    end_of_speech_ms: int = 0
    google_voice: str = DEFAULT_VOICE
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    openai_realtime_model: str = "gpt-realtime"
    openai_voice: str = "marin"
    openai_llm_model: str = "gpt-4.1"
    openai_stt_model: str = "gpt-4o-mini-transcribe"
    openai_tts_model: str = "gpt-4o-mini-tts"
    openai_tts_voice: str = "ash"
    email_tool_enabled: bool = False
    pc_control_enabled: bool = False
    app_install_enabled: bool = False
    camera_enabled: bool = False
    camera_device: str | None = None
    hud_url: str = DEFAULT_HUD_URL
    gestures_enabled: bool = False
    computer_use_enabled: bool = False
    computer_use_model: str = DEFAULT_COMPUTER_USE_MODEL
    memory_enabled: bool = True
    memory_embeddings: bool = True
    memory_embedding_model: str = DEFAULT_MEMORY_EMBEDDING_MODEL
    memory_min_similarity: float = DEFAULT_MEMORY_MIN_SIMILARITY
    memory_top_k: int = DEFAULT_MEMORY_TOP_K
    routines_enabled: bool = True
    context_triggers_enabled: bool = True
    context_cooldown_minutes: float = DEFAULT_CONTEXT_COOLDOWN_MINUTES
    calendar_enabled: bool = False
    calendar_reminder_minutes: int = DEFAULT_CALENDAR_REMINDER_MINUTES
    home_city: str | None = None
    transcription_hints: bool = False
    wake_word_enabled: bool = False
    wake_threshold: float = DEFAULT_WAKE_THRESHOLD
    wake_words: tuple[str, ...] = ("jarvis",)
    wake_thresholds: tuple[tuple[str, float], ...] = (("jarvis", DEFAULT_WAKE_THRESHOLD),)
    wake_silence_seconds: int = DEFAULT_WAKE_SILENCE_SECONDS
    wake_mic: str | None = None
    proactive_enabled: bool = False
    quiet_hours: tuple[int, int] | None = (23 * 60, 7 * 60)
    downloads_dir: str | None = None
    presence_enabled: bool = False
    presence_away_minutes: float = DEFAULT_PRESENCE_AWAY_MINUTES
    presence_lock: bool = False
    # VID-51: o código de confirmação só vale na voz cadastrada (voiceprint.py).
    voiceprint_enabled: bool = False
    voiceprint_threshold: float = DEFAULT_VOICE_ID_THRESHOLD
    lan_enabled: bool = False
    mcp_enabled: bool = False
    mcp_timeout: float = DEFAULT_MCP_TIMEOUT
    diary_enabled: bool = True
    # ODD-42: consultas em fontes públicas (IP, domínio, link, CNPJ...) e, à parte, a rede do próprio PC.
    osint_enabled: bool = True
    osint_network_enabled: bool = False
    # Chave grátis do URLhaus (abuse.ch, cabeçalho Auth-Key); sem ela a checagem de link no URLhaus não aparece.
    urlhaus_key: str | None = field(default=None, repr=False)
    # Domínios cujo certificado HTTPS o motor de avisos confere uma vez por dia (precisa de JARVIS_PROACTIVE).
    osint_watch_domains: tuple[str, ...] = ()
    # ODD-42: avisa de aparelho novo no Wi-Fi (lê a tabela ARP). Exige JARVIS_OSINT_NETWORK e JARVIS_PROACTIVE.
    network_watch_enabled: bool = False
    # Dia a dia: tarefas e notas (TAR-43), cotações (COT-44), teste de rede (RED-45), briefing (BRF-46) e foco (FOC-47).
    day_enabled: bool = True
    # Assunto das manchetes do briefing; vazio tira as manchetes.
    briefing_news: str | None = "principais notícias do Brasil hoje"
    # Painel de saúde (SAU-40): histórico local em saude.db.
    health_enabled: bool = True
    # Avisos no celular (push.py): ntfy e/ou Telegram quando o usuário não está no PC.
    push_enabled: bool = False
    push_via: tuple[str, ...] = ("ntfy",)
    push_ntfy_server: str = DEFAULT_NTFY_SERVER
    push_ntfy_topic: str | None = None
    push_ntfy_token: str | None = field(default=None, repr=False)
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = None
    push_details: bool = False
    push_idle_minutes: float = DEFAULT_PUSH_IDLE_MINUTES
    push_always: bool = False
    # Tarefas em segundo plano (background_jobs.py): pesquisa, site fora do ar e download.
    background_jobs_enabled: bool = False
    # Resumo da semana (weekly.py); com weekly_auto ele sai sozinho na sexta, na hora weekly_time (minutos).
    weekly_enabled: bool = False
    weekly_auto: bool = False
    weekly_time: int = 17 * 60
    # Backup automático diário da pasta de dados (docs/dados.md), guardando os últimos ``backup_keep``.
    backup_daily: bool = False
    backup_keep: int = DEFAULT_BACKUP_KEEP
    allowed_emails: tuple[str, ...] = ()
    gmail_user: str | None = None
    gmail_app_password: str | None = None
    livekit_url: str | None = None
    livekit_api_key: str | None = None
    livekit_api_secret: str | None = None
    # Ferramentas sob demanda (FER-33): auto, true ou false.
    tool_routing: str = "auto"
    # LOC-52: comandos rápidos sem o LLM no pipeline compatível e o modo sem internet do servidor.
    local_intents_enabled: bool = False
    offline_mode: str = "off"
    offline_stt_model: str = DEFAULT_OFFLINE_STT_MODEL

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env_map = os.environ if env is None else env

        backend = _clean_optional(env_map.get("JARVIS_BACKEND")) or "gemini-realtime"
        if backend not in SUPPORTED_BACKENDS:
            supported = ", ".join(SUPPORTED_BACKENDS)
            raise SettingsError(
                f"JARVIS_BACKEND inválido: {backend!r}. Valores suportados: {supported}."
            )

        google_model = _clean_optional(env_map.get("GOOGLE_MODEL")) or DEFAULT_GOOGLE_MODEL
        wake_threshold = _parse_number(
            env_map.get("JARVIS_WAKE_THRESHOLD"), "JARVIS_WAKE_THRESHOLD", DEFAULT_WAKE_THRESHOLD, 0.05, 0.99
        )
        wake_words = _parse_wake_words(env_map.get("JARVIS_WAKE_WORDS"))
        return cls(
            backend=backend,
            google_api_key=_clean_optional(env_map.get("GOOGLE_API_KEY")),
            google_model=google_model,
            google_fallback_models=_parse_fallback_models(env_map.get("GOOGLE_FALLBACK_MODELS"), google_model),
            model_rotation=_parse_rotation(env_map.get("JARVIS_MODEL_ROTATION")),
            end_of_speech_ms=_parse_end_of_speech(env_map.get("JARVIS_END_OF_SPEECH_MS")),
            google_voice=_parse_voice(env_map),
            openai_api_key=_clean_optional(env_map.get("OPENAI_API_KEY")),
            openai_base_url=_clean_optional(env_map.get("OPENAI_BASE_URL")),
            openai_realtime_model=(
                _clean_optional(env_map.get("OPENAI_REALTIME_MODEL")) or "gpt-realtime"
            ),
            openai_voice=_clean_optional(env_map.get("OPENAI_VOICE")) or "marin",
            openai_llm_model=_clean_optional(env_map.get("OPENAI_LLM_MODEL")) or "gpt-4.1",
            openai_stt_model=(
                _clean_optional(env_map.get("OPENAI_STT_MODEL")) or "gpt-4o-mini-transcribe"
            ),
            openai_tts_model=(
                _clean_optional(env_map.get("OPENAI_TTS_MODEL")) or "gpt-4o-mini-tts"
            ),
            openai_tts_voice=_clean_optional(env_map.get("OPENAI_TTS_VOICE")) or "ash",
            email_tool_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_EMAIL_TOOL"),
                "JARVIS_ENABLE_EMAIL_TOOL",
                default=False,
            ),
            allowed_emails=_parse_csv(env_map.get("JARVIS_ALLOWED_EMAILS")),
            pc_control_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_PC_CONTROL"),
                "JARVIS_ENABLE_PC_CONTROL",
                default=False,
            ),
            app_install_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_APP_INSTALL"),
                "JARVIS_ENABLE_APP_INSTALL",
                default=False,
            ),
            camera_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_CAMERA"),
                "JARVIS_ENABLE_CAMERA",
                default=False,
            ),
            camera_device=_clean_optional(env_map.get("JARVIS_CAMERA")),
            hud_url=(_clean_optional(env_map.get("JARVIS_HUD_URL")) or DEFAULT_HUD_URL).rstrip("/"),
            gestures_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_GESTURES"),
                "JARVIS_ENABLE_GESTURES",
                default=False,
            ),
            computer_use_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_COMPUTER_USE"),
                "JARVIS_ENABLE_COMPUTER_USE",
                default=False,
            ),
            computer_use_model=(
                _clean_optional(env_map.get("JARVIS_COMPUTER_USE_MODEL")) or DEFAULT_COMPUTER_USE_MODEL
            ),
            memory_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_MEMORY"),
                "JARVIS_ENABLE_MEMORY",
                default=True,
            ),
            memory_embeddings=_parse_bool(
                env_map.get("JARVIS_MEMORY_EMBEDDINGS"), "JARVIS_MEMORY_EMBEDDINGS", default=True
            ),
            memory_embedding_model=(
                _clean_optional(env_map.get("JARVIS_MEMORY_EMBEDDING_MODEL")) or DEFAULT_MEMORY_EMBEDDING_MODEL
            ),
            memory_min_similarity=_parse_number(
                env_map.get("JARVIS_MEMORY_MIN_SIMILARITY"),
                "JARVIS_MEMORY_MIN_SIMILARITY",
                DEFAULT_MEMORY_MIN_SIMILARITY,
                0.1,
                0.99,
            ),
            memory_top_k=int(
                _parse_number(env_map.get("JARVIS_MEMORY_TOP_K"), "JARVIS_MEMORY_TOP_K", DEFAULT_MEMORY_TOP_K, 1, 30)
            ),
            routines_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_ROUTINES"),
                "JARVIS_ENABLE_ROUTINES",
                default=True,
            ),
            context_triggers_enabled=_parse_bool(
                env_map.get("JARVIS_CONTEXT_TRIGGERS"), "JARVIS_CONTEXT_TRIGGERS", default=True
            ),
            context_cooldown_minutes=_parse_number(
                env_map.get("JARVIS_CONTEXT_COOLDOWN_MINUTES"),
                "JARVIS_CONTEXT_COOLDOWN_MINUTES",
                DEFAULT_CONTEXT_COOLDOWN_MINUTES,
                1,
                24 * 60,
            ),
            calendar_enabled=_parse_bool(
                env_map.get("JARVIS_ENABLE_CALENDAR"),
                "JARVIS_ENABLE_CALENDAR",
                default=False,
            ),
            calendar_reminder_minutes=int(
                _parse_number(
                    env_map.get("JARVIS_CALENDAR_REMINDER_MINUTES"),
                    "JARVIS_CALENDAR_REMINDER_MINUTES",
                    DEFAULT_CALENDAR_REMINDER_MINUTES,
                    0,
                    240,
                )
            ),
            home_city=_clean_optional(env_map.get("JARVIS_HOME_CITY")),
            transcription_hints=_parse_bool(
                env_map.get("JARVIS_TRANSCRIPTION_HINTS"),
                "JARVIS_TRANSCRIPTION_HINTS",
                default=False,
            ),
            wake_word_enabled=_parse_bool(env_map.get("JARVIS_WAKE_WORD"), "JARVIS_WAKE_WORD", default=False),
            wake_threshold=wake_threshold,
            wake_words=wake_words,
            wake_thresholds=_parse_wake_thresholds(env_map, wake_words, wake_threshold),
            wake_silence_seconds=_parse_wake_silence(env_map.get("JARVIS_WAKE_SILENCE_SECONDS")),
            wake_mic=_clean_optional(env_map.get("JARVIS_WAKE_MIC")),
            proactive_enabled=_parse_bool(env_map.get("JARVIS_PROACTIVE"), "JARVIS_PROACTIVE", default=False),
            quiet_hours=_parse_quiet_hours(env_map.get("JARVIS_QUIET_HOURS")),
            downloads_dir=_clean_optional(env_map.get("JARVIS_DOWNLOADS_DIR")),
            presence_enabled=_parse_bool(env_map.get("JARVIS_PRESENCE"), "JARVIS_PRESENCE", default=False),
            presence_away_minutes=_parse_number(
                env_map.get("JARVIS_PRESENCE_AWAY_MINUTES"),
                "JARVIS_PRESENCE_AWAY_MINUTES",
                DEFAULT_PRESENCE_AWAY_MINUTES,
                1,
                240,
            ),
            presence_lock=_parse_bool(env_map.get("JARVIS_PRESENCE_LOCK"), "JARVIS_PRESENCE_LOCK", default=False),
            voiceprint_enabled=_parse_bool(env_map.get("JARVIS_VOICE_ID"), "JARVIS_VOICE_ID", default=False),
            voiceprint_threshold=_parse_number(
                env_map.get("JARVIS_VOICE_ID_THRESHOLD"), "JARVIS_VOICE_ID_THRESHOLD", DEFAULT_VOICE_ID_THRESHOLD, 0.05, 0.99
            ),
            lan_enabled=_parse_bool(env_map.get("JARVIS_LAN"), "JARVIS_LAN", default=False),
            mcp_enabled=_parse_bool(env_map.get("JARVIS_ENABLE_MCP"), "JARVIS_ENABLE_MCP", default=False),
            mcp_timeout=_parse_number(
                env_map.get("JARVIS_MCP_TIMEOUT"), "JARVIS_MCP_TIMEOUT", DEFAULT_MCP_TIMEOUT, 2, 60
            ),
            diary_enabled=_parse_bool(env_map.get("JARVIS_DIARY"), "JARVIS_DIARY", default=True),
            osint_enabled=_parse_bool(env_map.get("JARVIS_ENABLE_OSINT"), "JARVIS_ENABLE_OSINT", default=True),
            osint_network_enabled=_parse_bool(env_map.get("JARVIS_OSINT_NETWORK"), "JARVIS_OSINT_NETWORK", default=False),
            urlhaus_key=_clean_optional(env_map.get("JARVIS_URLHAUS_KEY")),
            osint_watch_domains=_parse_watch_domains(env_map.get("JARVIS_OSINT_WATCH_DOMAINS")),
            network_watch_enabled=_parse_network_watch(env_map),
            day_enabled=_parse_bool(env_map.get("JARVIS_ENABLE_DAY"), "JARVIS_ENABLE_DAY", default=True),
            briefing_news=_briefing_news(env_map.get("JARVIS_BRIEFING_NEWS")),
            health_enabled=_parse_bool(env_map.get("JARVIS_HEALTH"), "JARVIS_HEALTH", default=True),
            push_enabled=_parse_bool(env_map.get("JARVIS_PUSH"), "JARVIS_PUSH", default=False),
            push_via=_parse_push_via(env_map.get("JARVIS_PUSH_VIA")),
            push_ntfy_server=_parse_ntfy_server(env_map.get("JARVIS_PUSH_NTFY_SERVER")),
            push_ntfy_topic=_parse_ntfy_topic(env_map.get("JARVIS_PUSH_NTFY_TOPIC")),
            push_ntfy_token=_clean_optional(env_map.get("JARVIS_PUSH_NTFY_TOKEN")),
            telegram_bot_token=_clean_optional(env_map.get("JARVIS_TELEGRAM_BOT_TOKEN")),
            telegram_chat_id=_clean_optional(env_map.get("JARVIS_TELEGRAM_CHAT_ID")),
            push_details=_parse_bool(env_map.get("JARVIS_PUSH_DETAILS"), "JARVIS_PUSH_DETAILS", default=False),
            push_idle_minutes=_parse_number(
                env_map.get("JARVIS_PUSH_IDLE_MINUTES"), "JARVIS_PUSH_IDLE_MINUTES", DEFAULT_PUSH_IDLE_MINUTES, 1, 240
            ),
            push_always=_parse_bool(env_map.get("JARVIS_PUSH_ALWAYS"), "JARVIS_PUSH_ALWAYS", default=False),
            background_jobs_enabled=_parse_bool(env_map.get("JARVIS_BACKGROUND_JOBS"), "JARVIS_BACKGROUND_JOBS", default=False),
            weekly_enabled=_parse_bool(env_map.get("JARVIS_WEEKLY"), "JARVIS_WEEKLY", default=False),
            weekly_auto=_parse_bool(env_map.get("JARVIS_WEEKLY_AUTO"), "JARVIS_WEEKLY_AUTO", default=False),
            weekly_time=_parse_clock(env_map.get("JARVIS_WEEKLY_TIME"), "JARVIS_WEEKLY_TIME", DEFAULT_WEEKLY_TIME),
            backup_daily=_parse_bool(env_map.get("JARVIS_BACKUP_DAILY"), "JARVIS_BACKUP_DAILY", default=False),
            backup_keep=int(_parse_number(env_map.get("JARVIS_BACKUP_KEEP"), "JARVIS_BACKUP_KEEP", DEFAULT_BACKUP_KEEP, 1, 90)),
            gmail_user=_clean_optional(env_map.get("GMAIL_USER")),
            gmail_app_password=_clean_optional(env_map.get("GMAIL_APP_PASSWORD")),
            livekit_url=_clean_optional(env_map.get("LIVEKIT_URL")),
            livekit_api_key=_clean_optional(env_map.get("LIVEKIT_API_KEY")),
            livekit_api_secret=_clean_optional(env_map.get("LIVEKIT_API_SECRET")),
            tool_routing=_parse_tool_routing(env_map.get("JARVIS_TOOL_ROUTING")),
            local_intents_enabled=_parse_bool(
                env_map.get("JARVIS_LOCAL_INTENTS"), "JARVIS_LOCAL_INTENTS", default=False
            ),
            offline_mode=_parse_offline(env_map.get("JARVIS_OFFLINE")),
            offline_stt_model=_parse_offline_stt_model(env_map.get("JARVIS_OFFLINE_STT_MODEL")),
        )

    def wake_threshold_for(self, word: str) -> float:
        return dict(self.wake_thresholds).get(word, self.wake_threshold)

    @property
    def google_models(self) -> tuple[str, ...]:
        """The Live models Jarvis may use, in order of preference."""
        return (self.google_model, *self.google_fallback_models)

    @property
    def effective_allowed_emails(self) -> tuple[str, ...]:
        if self.allowed_emails:
            return self.allowed_emails
        if self.gmail_user:
            return (self.gmail_user.lower(),)
        return ()

    def backend_validation_errors(self) -> list[str]:
        errors: list[str] = []

        if self.backend == "gemini-realtime" and not self.google_api_key:
            errors.append(
                "GOOGLE_API_KEY é obrigatório quando JARVIS_BACKEND=gemini-realtime."
            )
        if self.backend == "gemini-realtime" and not _is_google_live_model(self.google_model):
            errors.append(
                "GOOGLE_MODEL precisa ser um modelo compatível com Gemini Live API. "
                f"Use '{DEFAULT_GOOGLE_MODEL}' ou outro modelo com 'live' ou "
                "'-native-audio' no nome."
            )
        if self.backend == "gemini-realtime":
            for model in self.google_fallback_models:
                if not _is_google_live_model(model):
                    errors.append(
                        f"GOOGLE_FALLBACK_MODELS tem {model!r}, que não é um modelo do Gemini Live API "
                        "(precisa ter 'live' ou '-native-audio' no nome)."
                    )

        if self.backend == "gemini-realtime":
            from jarvis.voice.voices import GEMINI_VOICES, canonical_voice

            if canonical_voice(self.google_voice) is None:
                errors.append(
                    f"JARVIS_VOICE inválida: {self.google_voice!r}. Vozes do Gemini Live: "
                    f"{', '.join(GEMINI_VOICES)}."
                )

        if self.computer_use_enabled and not self.google_api_key:
            errors.append(
                "GOOGLE_API_KEY é obrigatório quando JARVIS_ENABLE_COMPUTER_USE=true "
                "(o Gemini enxerga a tela para achar onde clicar)."
            )

        if self.backend in {"openai-realtime", "openai-compatible-pipeline"}:
            if not self.openai_api_key:
                errors.append(
                    "OPENAI_API_KEY é obrigatório quando "
                    f"JARVIS_BACKEND={self.backend}."
                )

        return errors

    def email_validation_errors(self) -> list[str]:
        if not self.email_tool_enabled:
            return []

        errors: list[str] = []
        if not self.gmail_user:
            errors.append(
                "GMAIL_USER é obrigatório quando JARVIS_ENABLE_EMAIL_TOOL=true."
            )
        if not self.gmail_app_password:
            errors.append(
                "GMAIL_APP_PASSWORD é obrigatório quando JARVIS_ENABLE_EMAIL_TOOL=true."
            )
        if not self.effective_allowed_emails:
            errors.append(
                "Defina GMAIL_USER ou JARVIS_ALLOWED_EMAILS para liberar "
                "pelo menos um destinatário autorizado."
            )

        return errors

    def livekit_validation_errors(self) -> list[str]:
        errors: list[str] = []
        if not self.livekit_url:
            errors.append("LIVEKIT_URL não está configurada.")
        if not self.livekit_api_key:
            errors.append("LIVEKIT_API_KEY não está configurada.")
        if not self.livekit_api_secret:
            errors.append("LIVEKIT_API_SECRET não está configurada.")
        return errors

    def validation_errors_for_command(self, command: str | None) -> list[str]:
        errors = [*self.backend_validation_errors(), *self.email_validation_errors()]

        if command in LIVEKIT_COMMANDS:
            errors.extend(self.livekit_validation_errors())

        return errors

    def validate_for_command(self, command: str | None) -> None:
        errors = self.validation_errors_for_command(command)
        if errors:
            raise SettingsError(self.format_errors(errors))

    def format_errors(self, errors: list[str]) -> str:
        details = "\n".join(f"- {error}" for error in errors)
        return (
            f"Configuração inválida para o backend '{self.backend}'.\n"
            f"{details}"
        )


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    return Settings.from_env(env=env)
