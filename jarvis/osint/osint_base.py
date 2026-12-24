"""Olho de Deus (ODD-42): constantes, limpeza e validação das entradas, o tipo de consulta e o acesso à rede com a trava contra SSRF."""

from __future__ import annotations

import datetime as dt
import ipaddress
import re
import socket
import ssl
import time
import unicodedata
from collections.abc import Callable
from http import client as http_client
from typing import Any
from urllib.parse import quote, urlsplit

PROTOCOL = "ODD-42"

TOOL_NAME = "osint_lookup"

USER_AGENT = "Mozilla/5.0 (compatible; JarvisHUD/2.0)"

API_TIMEOUT_S = 10.0

SITE_TIMEOUT_S = 8.0

MAX_REDIRECTS = 8

MAX_TEXT = 160

MAX_SUBDOMAINS = 40

MAX_DEVICES = 60

# Portas em que o Jarvis aceita conferir um site: sem isso a consulta viraria um scanner de portas.
WEB_PORTS = {80, 443, 8080, 8443}

KINDS = ("ip", "domain", "url", "cnpj", "cep", "ddd", "email", "username", "network")

KIND_LABELS = {
    "ip": "IP",
    "domain": "Domínio",
    "url": "Link",
    "cnpj": "CNPJ",
    "cep": "CEP",
    "ddd": "DDD",
    "email": "Email em vazamentos",
    "username": "Usuário em sites",
    "network": "Minha rede",
}

# Como o modelo (e a pessoa) costuma chamar cada consulta.
KIND_ALIASES = {
    "ip": "ip",
    "endereco ip": "ip",
    "meu ip": "ip",
    "domain": "domain",
    "dominio": "domain",
    "site": "domain",
    "dns": "domain",
    "whois": "domain",
    "url": "url",
    "link": "url",
    "link suspeito": "url",
    "cnpj": "cnpj",
    "empresa": "cnpj",
    "cep": "cep",
    "endereco": "cep",
    "ddd": "ddd",
    "email": "email",
    "e-mail": "email",
    "vazamento": "email",
    "vazamentos": "email",
    "username": "username",
    "usuario": "username",
    "user": "username",
    "perfil": "username",
    "network": "network",
    "rede": "network",
    "minha rede": "network",
    "wifi": "network",
    "wi-fi": "network",
}

# Pedidos que o modelo pode tentar encaixar como "tipo de consulta" e que este protocolo recusa.
PERSONAL_KINDS = {"cpf", "rg", "telefone", "celular", "pessoa", "nome", "placa", "endereco de pessoa", "dados pessoais", "titulo de eleitor", "cnh"}

NETWORK_DISABLED = "A consulta da rede local vem desligada. Para ligar, ponha JARVIS_OSINT_NETWORK=true no .env."

REFUSED_PERSONAL = (
    "Isso eu não consulto: o Olho de Deus só usa fontes públicas e não busca dados pessoais de terceiros "
    "(CPF, telefone, endereço de pessoa) nem bases vazadas."
)


class OsintError(ValueError):
    """Entrada inválida ou consulta que não deu certo; a mensagem vai para o usuário."""


Http = Any  # requests ou um substituto com .get(url, **kwargs)

Resolver = Callable[..., list[tuple[Any, ...]]]


# ───────────────────────── texto e formatos ─────────────────────────


def strip_accents(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn")


def clean_text(value: Any, limit: int = MAX_TEXT) -> str:
    """Texto vindo de fora: sem caracteres de controle, numa linha e cortado."""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value or "")).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _row(label: str, value: Any, limit: int = MAX_TEXT) -> list[str] | None:
    text = clean_text(value, limit)
    return [label, text] if text else None


def _section(title: str, rows: list[list[str] | None]) -> dict[str, Any] | None:
    kept = [row for row in rows if row]
    return {"title": title, "rows": kept} if kept else None


def _result(kind: str, target: str, title: str, summary: str, **extra: Any) -> dict[str, Any]:
    sections = [section for section in extra.pop("sections", []) if section]
    lists = [item for item in extra.pop("lists", []) if item and item.get("items")]
    return {
        "kind": kind,
        "label": KIND_LABELS[kind],
        "target": target,
        "title": clean_text(title, 80),
        "summary": clean_text(summary, 220),
        "verdict": extra.pop("verdict", None),
        "sections": sections,
        "lists": lists,
        "point": extra.pop("point", None),
        "notes": [clean_text(note, 220) for note in extra.pop("notes", []) if note],
        "sources": extra.pop("sources", []),
        "ts": time.time(),
    }


def _verdict(level: str, label: str) -> dict[str, str]:
    return {"level": level, "label": label}


def _date(value: Any) -> str:
    """"2007-10-09T18:20:50Z" → "09/10/2007" (devolve o texto original se não for uma data)."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%d/%m/%Y")
    except ValueError:
        return clean_text(text, 40)


def _age_days(value: Any, now: dt.datetime | None = None) -> int | None:
    try:
        moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return ((now or dt.datetime.now(dt.timezone.utc)) - moment).days


def _span(days: int) -> str:
    if days < 0:
        return "data no futuro"
    if days < 60:
        return f"{days} {'dia' if days == 1 else 'dias'}"
    if days < 730:
        return f"{days // 30} meses"
    return f"{days // 365} anos"


# ───────────────────────── validação da entrada ─────────────────────────

_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"

DOMAIN_PATTERN = re.compile(rf"^(?:{_LABEL}\.)+(?!-)[a-z0-9-]{{2,63}}(?<!-)$")

EMAIL_PATTERN = re.compile(r"^[a-z0-9._%+-]{1,64}@((?:[a-z0-9-]+\.)+[a-z]{2,})$")

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,37}[A-Za-z0-9])?$")

CPF_LIKE = re.compile(r"^\d{3}\.?\d{3}\.?\d{3}-?\d{2}$")

PHONE_LIKE = re.compile(r"^\+?(?:55)?\s*\(?\d{2}\)?\s*9?\d{4}[-\s]?\d{4}$")


def is_public_address(address: str) -> bool:
    """IP alcançável pela internet: nada de rede local, loopback, link-local, multicast ou reservado."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def clean_ip(text: str) -> str:
    candidate = text.strip().strip("[]")
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        raise OsintError(f"“{clean_text(text, 60)}” não é um endereço IP.") from None
    if not is_public_address(str(ip)):
        raise OsintError(f"{ip} é um endereço de rede local ou reservado: não existe para a internet, então não há o que localizar.")
    return str(ip)


def clean_domain(text: str) -> str:
    candidate = text.strip().lower()
    if "://" in candidate:
        candidate = urlsplit(candidate).hostname or ""
    candidate = candidate.split("/")[0].split("?")[0].rstrip(".")
    if "@" in candidate:
        candidate = candidate.rsplit("@", 1)[1]
    candidate = candidate.split(":")[0].removeprefix("www.")
    try:
        candidate = candidate.encode("idna").decode("ascii")
    except UnicodeError:
        raise OsintError(f"“{clean_text(text, 60)}” não é um nome de domínio válido.") from None
    if len(candidate) > 253 or not DOMAIN_PATTERN.match(candidate):
        raise OsintError(f"“{clean_text(text, 60)}” não é um nome de domínio válido.")
    return candidate


def clean_url(text: str) -> str:
    candidate = text.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise OsintError("Isso não parece um link.")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", candidate, re.IGNORECASE):
        candidate = f"https://{candidate}"
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise OsintError("Só confiro links http ou https.")
    host = parsed.hostname or ""
    try:
        parsed.port  # noqa: B018 - "site:abc" tem uma porta que não é número
    except ValueError:
        raise OsintError("Isso não parece um link.") from None
    if "." not in host and ":" not in host:
        raise OsintError("Isso não parece um link.")
    if len(candidate) > 2000:
        raise OsintError("Link longo demais para conferir.")
    return candidate


def _only_digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def cnpj_is_valid(digits: str) -> bool:
    if len(digits) != 14 or len(set(digits)) == 1:
        return False

    def check(base: str) -> int:
        weights = list(range(len(base) - 7, 1, -1)) + list(range(9, 1, -1))
        rest = sum(int(digit) * weight for digit, weight in zip(base, weights)) % 11
        return 0 if rest < 2 else 11 - rest

    return check(digits[:12]) == int(digits[12]) and check(digits[:13]) == int(digits[13])


def clean_cnpj(text: str) -> str:
    digits = _only_digits(text)
    if not cnpj_is_valid(digits):
        raise OsintError("Esse CNPJ não é válido (os dígitos verificadores não batem). São 14 números.")
    return digits


def format_cnpj(digits: str) -> str:
    return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"


def clean_cep(text: str) -> str:
    digits = _only_digits(text)
    if len(digits) != 8:
        raise OsintError("CEP tem 8 números.")
    return digits


def clean_ddd(text: str) -> str:
    digits = _only_digits(text)
    if len(digits) == 3 and digits.startswith("0"):
        digits = digits[1:]  # "048", como se discava
    if len(digits) != 2 or int(digits) < 11:
        raise OsintError("DDD tem 2 números, de 11 a 99.")
    return digits


def clean_email(text: str) -> str:
    candidate = text.strip().lower()
    if not EMAIL_PATTERN.match(candidate):
        raise OsintError(f"“{clean_text(text, 60)}” não é um endereço de email válido.")
    return candidate


def clean_username(text: str) -> str:
    candidate = text.strip().lstrip("@")
    if not USERNAME_PATTERN.match(candidate):
        raise OsintError("Nome de usuário: de 1 a 39 letras, números, ponto, hífen ou sublinhado, sem espaços.")
    return candidate


def normalize_kind(raw: str | None) -> str | None:
    key = " ".join(strip_accents(raw or "").lower().replace("_", " ").split())
    if key in KINDS:
        return key
    return KIND_ALIASES.get(key)


def looks_personal(text: str) -> bool:
    """CPF ou telefone: o que o Olho de Deus de verdade consulta e este se recusa a consultar."""
    candidate = text.strip()
    if CPF_LIKE.match(candidate) and len(_only_digits(candidate)) == 11:
        return True
    return bool(PHONE_LIKE.match(candidate)) and len(_only_digits(candidate)) >= 10


def detect_kind(text: str) -> str | None:
    """Que consulta combina com o que foi digitado (None: não deu para saber)."""
    candidate = text.strip()
    if not candidate:
        return None
    digits = _only_digits(candidate)
    try:
        ipaddress.ip_address(candidate.strip("[]"))
        return "ip"
    except ValueError:
        pass
    if "@" in candidate and EMAIL_PATTERN.match(candidate.lower()):
        return "email"
    only_number_marks = bool(re.fullmatch(r"[\d.\-/\s()]+", candidate))
    if only_number_marks:
        if len(digits) == 14:
            return "cnpj"
        if len(digits) == 8:
            return "cep"
        if len(digits) == 2:
            return "ddd"
        return None
    lowered = candidate.lower()
    if "://" in lowered or ("/" in lowered and "." in lowered.split("/")[0]):
        return "url"
    if "." in lowered and " " not in lowered:
        try:
            clean_domain(lowered)
            return "domain"
        except OsintError:
            return None
    if USERNAME_PATTERN.match(candidate.lstrip("@")):
        return "username"
    return None


# ───────────────────────── rede: só IP público, e o IP conferido ─────────────────────────


def resolve_public(host: str, resolver: Resolver = socket.getaddrinfo) -> list[str]:
    """IPs de `host`, todos públicos. Um nome que aponta para a rede local é recusado inteiro."""
    try:
        infos = resolver(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise OsintError(f"Não achei o endereço de {clean_text(host, 80)} no DNS.") from None
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise OsintError(f"Não achei o endereço de {clean_text(host, 80)} no DNS.")
    if not all(is_public_address(address) for address in addresses):
        raise OsintError(f"{clean_text(host, 80)} aponta para a rede local ou para um endereço reservado. Não conecto ali.")
    # IPv4 primeiro: é o que quase toda rede de casa alcança.
    return sorted(addresses, key=lambda address: ":" in address)


Connector = Callable[[tuple[str, int], float], socket.socket]


def _connect(address: tuple[str, int], timeout: float) -> socket.socket:
    return socket.create_connection(address, timeout=timeout)


def open_pinned(
    host: str,
    port: int,
    *,
    tls: bool,
    timeout: float = SITE_TIMEOUT_S,
    resolver: Resolver = socket.getaddrinfo,
    connector: Connector = _connect,
) -> Any:
    """Socket para `host` no IP que acabou de ser conferido como público (TLS verificado pelo nome)."""
    if port not in WEB_PORTS:
        raise OsintError(f"Só confiro sites nas portas {', '.join(str(p) for p in sorted(WEB_PORTS))}.")
    last: Exception | None = None
    for address in resolve_public(host, resolver)[:3]:
        try:
            sock = connector((address, port), timeout)
        except OSError as exc:
            last = exc
            continue
        if not tls:
            return sock
        try:
            return ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        except ssl.SSLError:
            sock.close()
            raise
        except OSError as exc:
            sock.close()
            last = exc
    raise OsintError(f"{clean_text(host, 80)} não respondeu.") from last


def head_request(url: str, *, opener: Callable[..., Any] = open_pinned, timeout: float = SITE_TIMEOUT_S) -> dict[str, Any]:
    """Status e cabeçalhos de `url`, sem seguir redirecionamento e sem ler o corpo."""
    parsed = urlsplit(url)
    tls = parsed.scheme.lower() == "https"
    host = parsed.hostname or ""
    port = parsed.port or (443 if tls else 80)
    sock = opener(host, port, tls=tls, timeout=timeout)
    connection = http_client.HTTPConnection(host, port, timeout=timeout)
    connection.sock = sock
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    try:
        connection.request(
            "GET",
            path,
            headers={"Host": parsed.netloc.rsplit("@", 1)[-1], "User-Agent": USER_AGENT, "Accept": "*/*", "Connection": "close"},
        )
        response = connection.getresponse()
        headers = {key.lower(): clean_text(value, 300) for key, value in response.getheaders()}
        return {"status": response.status, "headers": headers}
    finally:
        connection.close()


def fetch_certificate(host: str, *, opener: Callable[..., Any] = open_pinned) -> dict[str, Any]:
    """Certificado HTTPS de `host`: para quem foi emitido, por quem e até quando."""
    try:
        sock = opener(host, 443, tls=True, timeout=SITE_TIMEOUT_S)
    except ssl.SSLCertVerificationError as exc:
        return {"valid": False, "problem": clean_text(getattr(exc, "verify_message", "") or str(exc), 120)}
    except ssl.SSLError as exc:
        return {"valid": False, "problem": clean_text(str(exc), 120)}
    try:
        cert = sock.getpeercert() or {}
    finally:
        sock.close()

    def name(field: str) -> str:
        pairs = {key: value for group in cert.get(field, ()) for key, value in group}
        return clean_text(pairs.get("organizationName") or pairs.get("commonName") or "", 80)

    expires = None
    try:
        expires = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), dt.timezone.utc)
    except (KeyError, ValueError):
        pass
    names = [clean_text(value, 80) for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"]
    return {
        "valid": True,
        "subject": name("subject"),
        "issuer": name("issuer"),
        "expires": expires.isoformat() if expires else None,
        "days_left": (expires - dt.datetime.now(dt.timezone.utc)).days if expires else None,
        "names": names[:12],
        "names_total": len(names),
    }


def _get_json(http: Http, url: str, *, timeout: float = API_TIMEOUT_S, ok: tuple[int, ...] = (200,), **kwargs: Any) -> tuple[int, Any]:
    """GET num serviço público fixo. Devolve (status, json ou None)."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **kwargs.pop("headers", {})}
    response = http.get(url, timeout=timeout, headers=headers, **kwargs)
    if response.status_code not in ok:
        return response.status_code, None
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


# ───────────────────────── IP ─────────────────────────


def _geo(http: Http, ip: str = "") -> dict[str, Any]:
    status, data = _get_json(http, f"https://ipwho.is/{quote(ip)}", params={"lang": "pt-BR"})
    if not isinstance(data, dict):
        raise OsintError(f"O serviço de localização de IP respondeu {status}.")
    if not data.get("success", True):
        raise OsintError(f"O serviço de localização recusou: {clean_text(data.get('message'), 80) or 'IP inválido'}.")
    return data


def _point(name: Any, latitude: Any, longitude: Any) -> dict[str, Any] | None:
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"name": clean_text(name, 60) or "Destino", "lat": round(lat, 4), "lon": round(lon, 4)}


def _place(data: dict[str, Any]) -> str:
    parts = [clean_text(data.get(key), 50) for key in ("city", "region", "country")]
    return ", ".join(dict.fromkeys(part for part in parts if part))
