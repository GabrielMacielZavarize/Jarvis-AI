"""Olho de Deus (ODD-42): consultas de IP (com o InternetDB), domínio (DNS, RDAP, certificados) e link (sinais de golpe, redirecionamentos e URLhaus)."""

from __future__ import annotations

import ipaddress
import logging
import re
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http import client as http_client
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from jarvis.osint.osint_base import (
    API_TIMEOUT_S,
    DOMAIN_PATTERN,
    MAX_REDIRECTS,
    MAX_SUBDOMAINS,
    USER_AGENT,
    Http,
    OsintError,
    _age_days,
    _date,
    _geo,
    _get_json,
    _place,
    _point,
    _result,
    _row,
    _section,
    _span,
    _verdict,
    clean_domain,
    clean_ip,
    clean_text,
    clean_url,
    fetch_certificate,
    head_request,
    is_public_address,
)

logger = logging.getLogger("jarvis-osint")

INTERNETDB_URL = "https://internetdb.shodan.io/{ip}"

MAX_VULNS = 30

CVE_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,9}$", re.IGNORECASE)


def _text_list(value: Any, limit: int = 80) -> list[str]:
    """Lista de textos vinda de fora: só o que é texto, limpo e sem repetição."""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(text for text in (clean_text(item, limit) for item in value if isinstance(item, str)) if text))


def internetdb(http: Http, ip: str) -> dict[str, Any]:
    """O que o InternetDB (Shodan, sem chave) sabe de um IP público: portas, hosts, tags e CVEs.

    404 quer dizer "nada conhecido" e não é erro: devolve ``{"known": False}``. O resto que não for 200
    levanta ``OsintError``. Campos que faltam ou vêm com outro tipo viram listas vazias.
    """
    status, data = _get_json(http, INTERNETDB_URL.format(ip=quote(ip)))
    if status == 404:
        return {"known": False, "ports": [], "hostnames": [], "tags": [], "vulns": []}
    if not isinstance(data, dict):
        raise OsintError(f"O InternetDB respondeu {status}.")
    ports = sorted({port for port in data.get("ports") or [] if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536})
    vulns = [cve.upper() for cve in _text_list(data.get("vulns"), 30) if CVE_PATTERN.match(cve)]
    return {
        "known": True,
        "ports": ports,
        "hostnames": [name.lower() for name in _text_list(data.get("hostnames"), 100)],
        "tags": _text_list(data.get("tags"), 30),
        "vulns": sorted(vulns, reverse=True),
    }


def _exposure(http: Http, ip: str) -> tuple[dict[str, Any] | None, list[str]]:
    """InternetDB de um IP público; se o serviço falhar, a consulta de IP segue sem ele (com um aviso)."""
    if not is_public_address(ip):
        return None, []
    try:
        info = internetdb(http, ip)
    except (OsintError, requests.RequestException, ValueError) as exc:
        logger.debug("Olho de Deus: InternetDB falhou: %s", exc)
        return None, ["O InternetDB (Shodan) não respondeu agora: a parte de portas abertas e CVEs ficou de fora."]
    notes = []
    if info["known"]:
        notes.append("O InternetDB é uma foto da última varredura do Shodan, que pode ter meses. Os CVEs vêm do que os serviços anunciam e podem não valer mais.")
    return info, notes


def _exposure_section(info: dict[str, Any] | None) -> dict[str, Any] | None:
    if info is None:
        return None
    if not info["known"]:
        return _section("Exposição (InternetDB)", [_row("Situação", "Nada conhecido: o Shodan não tem varredura deste IP")])
    ports = info["ports"]
    return _section(
        "Exposição (InternetDB)",
        [
            _row("Portas abertas", f"{', '.join(str(port) for port in ports[:20])}{' …' if len(ports) > 20 else ''} ({len(ports)})" if ports else ""),
            _row("Nomes de host", ", ".join(info["hostnames"][:4]) + (f" (e mais {len(info['hostnames']) - 4})" if len(info["hostnames"]) > 4 else "")),
            _row("Tags", ", ".join(info["tags"])),
            _row("CVEs conhecidos", str(len(info["vulns"])) if info["vulns"] else "nenhum"),
        ],
    )


def lookup_ip(target: str, http: Http = requests) -> dict[str, Any]:
    """De onde é um IP: lugar aproximado, provedor e rede. Sem alvo, o IP público deste PC."""
    ip = clean_ip(target) if target.strip() else ""
    data = _geo(http, ip)
    address = clean_text(data.get("ip"), 60) or ip
    connection = data.get("connection") or {}
    timezone = data.get("timezone") or {}
    place = _place(data)
    provider = clean_text(connection.get("isp") or connection.get("org"), 80)
    exposure, exposure_notes = _exposure(http, address)
    vulns = (exposure or {}).get("vulns") or []
    return _result(
        "ip",
        address,
        address,
        " · ".join(part for part in (place, provider) if part) or "Sem localização conhecida",
        verdict=_verdict("warn", f"{len(vulns)} {'vulnerabilidade conhecida' if len(vulns) == 1 else 'vulnerabilidades conhecidas'} em serviços deste IP") if vulns else None,
        sections=[
            _section(
                "Localização aproximada",
                [
                    _row("País", data.get("country")),
                    _row("Região", data.get("region")),
                    _row("Cidade", data.get("city")),
                    _row("Fuso", " ".join(str(part) for part in (timezone.get("id"), f"(UTC{timezone.get('utc')})" if timezone.get("utc") else "") if part)),
                ],
            ),
            _section(
                "Rede",
                [
                    _row("Provedor", connection.get("isp")),
                    _row("Organização", connection.get("org")),
                    _row("ASN", f"AS{connection.get('asn')}" if connection.get("asn") else ""),
                    _row("Domínio", connection.get("domain")),
                    _row("Tipo", data.get("type")),
                ],
            ),
            _exposure_section(exposure),
        ],
        lists=[{"title": "CVEs conhecidos", "items": vulns[:MAX_VULNS], "total": len(vulns)}],
        point=_point(data.get("city") or data.get("country"), data.get("latitude"), data.get("longitude")),
        notes=["A localização de um IP é a do provedor, não a de uma pessoa: costuma acertar a cidade, nunca a casa.", *exposure_notes],
        sources=["ipwho.is", *(["internetdb.shodan.io"] if exposure is not None else [])],
    )


# ───────────────────────── domínio ─────────────────────────

DNS_TYPES = ("A", "AAAA", "MX", "NS", "TXT")

SECURITY_HEADERS = (
    ("strict-transport-security", "HSTS"),
    ("content-security-policy", "CSP"),
    ("x-frame-options", "X-Frame-Options"),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "Referrer-Policy"),
)

# Sufixos com um nível a mais antes do nome registrado ("empresa.com.br").
SECOND_LEVEL = {
    "com.br", "net.br", "org.br", "gov.br", "edu.br", "mil.br", "app.br", "dev.br", "blog.br", "eco.br", "art.br",
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "com.ar", "com.mx", "com.pt", "com.co", "co.jp", "co.in",
    "com.cn", "com.tr", "co.za", "com.es",
}  # fmt: skip


def registrable_domain(host: str) -> str:
    """ "login.loja.com.br" → "loja.com.br": o nome que alguém de fato registrou."""
    parts = host.lower().rstrip(".").split(".")
    if len(parts) <= 2:
        return ".".join(parts)
    return ".".join(parts[-3:] if ".".join(parts[-2:]) in SECOND_LEVEL else parts[-2:])


def dns_records(http: Http, name: str, record: str) -> list[str]:
    status, data = _get_json(http, "https://dns.google/resolve", params={"name": name, "type": record})
    if not isinstance(data, dict):
        raise OsintError(f"O DNS público respondeu {status}.")
    answers = data.get("Answer") or []
    return [clean_text(str(item.get("data", "")).strip('"').replace('" "', ""), 200) for item in answers if isinstance(item, dict)]


def rdap_domain(http: Http, domain: str) -> dict[str, Any] | None:
    """Registro do domínio (RDAP): quando foi criado, quando vence e por qual registrador."""
    status, data = _get_json(http, f"https://rdap.org/domain/{quote(domain)}", ok=(200,))
    if not isinstance(data, dict):
        return None
    events = {str(event.get("eventAction", "")).lower(): event.get("eventDate") for event in data.get("events") or [] if isinstance(event, dict)}
    registrar = ""
    for entity in data.get("entities") or []:
        if not isinstance(entity, dict) or "registrar" not in (entity.get("roles") or []):
            continue
        card = entity.get("vcardArray") or []
        for field in card[1] if len(card) > 1 and isinstance(card[1], list) else []:
            if isinstance(field, list) and len(field) >= 4 and field[0] == "fn":
                registrar = clean_text(field[3], 80)
        break
    servers = [clean_text(str(item.get("ldhName", "")).lower(), 80) for item in data.get("nameservers") or [] if isinstance(item, dict)]
    return {
        "created": events.get("registration"),
        "expires": events.get("expiration"),
        "changed": events.get("last changed"),
        "registrar": registrar,
        "status": [clean_text(item, 40) for item in (data.get("status") or [])[:6]],
        "nameservers": [server for server in servers if server][:6],
    }


def certificate_subdomains(http: Http, domain: str) -> list[str]:
    """Subdomínios que já apareceram em certificados públicos (transparência de certificados)."""
    status, data = _get_json(http, "https://crt.sh/", params={"q": f"%.{domain}", "output": "json"}, timeout=15.0)
    if not isinstance(data, list):
        raise OsintError(f"O crt.sh respondeu {status}.")
    found: set[str] = set()
    for entry in data:
        for name in str(entry.get("name_value", "") if isinstance(entry, dict) else "").splitlines():
            name = name.strip().lower().removeprefix("*.")
            if name != domain and name.endswith(f".{domain}") and DOMAIN_PATTERN.match(name):
                found.add(name)
    return sorted(found, key=lambda name: (name.count("."), name))


def _email_security(txt: list[str], dmarc: list[str]) -> list[list[str] | None]:
    spf = next((record for record in txt if record.lower().startswith("v=spf1")), "")
    policy = next((record for record in dmarc if record.lower().startswith("v=dmarc1")), "")
    match = re.search(r"\bp=(\w+)", policy)
    return [
        _row("SPF", "configurado" if spf else "ausente"),
        _row("DMARC", f"política {match.group(1)}" if match else ("configurado" if policy else "ausente")),
    ]


def _parallel(jobs: dict[str, Callable[[], Any]]) -> dict[str, Any]:
    """Roda as partes de uma consulta ao mesmo tempo; a que falhar vira None e as outras seguem."""

    def safe(job: Callable[[], Any]) -> Any:
        try:
            return job()
        except (OsintError, requests.RequestException, OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("Olho de Deus: parte da consulta falhou: %s", exc)
            return None

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(jobs)))) as pool:
        futures = {name: pool.submit(safe, job) for name, job in jobs.items()}
        return {name: future.result() for name, future in futures.items()}


def lookup_domain(
    target: str,
    http: Http = requests,
    *,
    certificate: Callable[[str], dict[str, Any]] = fetch_certificate,
    head: Callable[[str], dict[str, Any]] = head_request,
) -> dict[str, Any]:
    """O que um domínio mostra ao público: DNS, registro, certificado, subdomínios e cabeçalhos."""
    domain = clean_domain(target)
    parts = _parallel(
        {
            **{record: (lambda record=record: dns_records(http, domain, record)) for record in DNS_TYPES},
            "DMARC": lambda: dns_records(http, f"_dmarc.{domain}", "TXT"),
            "rdap": lambda: rdap_domain(http, registrable_domain(domain)),
            "subdomains": lambda: certificate_subdomains(http, registrable_domain(domain)),
            "cert": lambda: certificate(domain),
            "head": lambda: head(f"https://{domain}/"),
        }
    )
    addresses = [ip for ip in (parts["A"] or []) if is_public_address(ip)]
    if parts["A"] is None and parts["NS"] is None and parts["rdap"] is None:
        raise OsintError("Nenhuma das fontes públicas respondeu sobre esse domínio agora. Tente de novo em instantes.")
    if not addresses and not parts["NS"] and not parts["MX"] and not parts["rdap"]:
        raise OsintError(f"{domain} não existe no DNS nem no registro de domínios.")

    geo = None
    if addresses:
        try:
            geo = _geo(http, addresses[0])
        except (OsintError, requests.RequestException, ValueError):
            geo = None
    rdap = parts["rdap"] or {}
    cert = parts["cert"]
    head_info = parts["head"]
    subdomains = parts["subdomains"] or []
    age = _age_days(rdap.get("created"))
    hosting = clean_text(((geo or {}).get("connection") or {}).get("org"), 60)

    notes = []
    verdict = None
    if age is not None and age < 30:
        verdict = _verdict("warn", f"Domínio novo: registrado há {_span(age)}")
        notes.append("Domínios com poucos dias são comuns em golpes. Desconfie se ele pede login ou pagamento.")
    if cert and not cert.get("valid"):
        verdict = _verdict("warn", "Certificado HTTPS com problema")
    elif cert and cert.get("days_left") is not None and cert["days_left"] < 0:
        verdict = _verdict("warn", "Certificado HTTPS vencido")

    present = [label for header, label in SECURITY_HEADERS if head_info and header in head_info["headers"]]
    missing = [label for header, label in SECURITY_HEADERS if head_info and header not in head_info["headers"]]
    summary = [f"registrado há {_span(age)}" if age is not None else "", f"hospedado em {hosting}" if hosting else "", f"{len(subdomains)} subdomínios públicos" if subdomains else ""]
    return _result(
        "domain",
        domain,
        domain,
        " · ".join(part for part in summary if part) or "Domínio ativo",
        verdict=verdict,
        sections=[
            _section(
                "Registro",
                [
                    _row("Criado em", f"{_date(rdap.get('created'))} (há {_span(age)})" if age is not None else _date(rdap.get("created"))),
                    _row("Vence em", _date(rdap.get("expires"))),
                    _row("Registrador", rdap.get("registrar")),
                    _row("Situação", ", ".join(rdap.get("status") or [])),
                ],
            ),
            _section(
                "DNS",
                [
                    _row("Endereços", ", ".join((parts["A"] or [])[:4])),
                    _row("IPv6", ", ".join((parts["AAAA"] or [])[:2])),
                    _row("Servidores de nome", ", ".join((parts["NS"] or rdap.get("nameservers") or [])[:4])),
                    _row("Email (MX)", ", ".join((parts["MX"] or [])[:3])),
                    *_email_security(parts["TXT"] or [], parts["DMARC"] or []),
                ],
            ),
            _section(
                "Hospedagem",
                [_row("Onde", _place(geo)), _row("Rede", hosting), _row("ASN", f"AS{geo['connection'].get('asn')}" if geo and (geo.get("connection") or {}).get("asn") else "")]
                if geo
                else [],
            ),
            _section(
                "HTTPS",
                [
                    _row("Certificado", "válido" if cert and cert.get("valid") else (f"problema: {cert.get('problem')}" if cert else "")),
                    _row("Emitido por", (cert or {}).get("issuer")),
                    _row("Vence em", f"{_date((cert or {}).get('expires'))} ({cert['days_left']} dias)" if cert and cert.get("days_left") is not None else ""),
                    _row("Resposta do site", f"HTTP {head_info['status']}" if head_info else ""),
                    _row("Proteções presentes", ", ".join(present)),
                    _row("Proteções ausentes", ", ".join(missing)),
                ],
            ),
        ],
        lists=[{"title": "Subdomínios em certificados públicos", "items": subdomains[:MAX_SUBDOMAINS], "total": len(subdomains)}],
        point=_point((geo or {}).get("city") or (geo or {}).get("country"), (geo or {}).get("latitude"), (geo or {}).get("longitude")) if geo else None,
        notes=notes,
        sources=["dns.google", "rdap.org", "crt.sh", "ipwho.is"],
    )


# ───────────────────────── link suspeito ─────────────────────────

SHORTENERS = {
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "is.gd", "cutt.ly", "ow.ly", "rebrand.ly", "tiny.cc", "shre.ink",
    "encurtador.com.br", "abre.ai", "l1nk.dev", "linktr.ee", "rb.gy", "t.ly", "buff.ly", "lnkd.in", "youtu.be", "wa.me",
    "amzn.to", "shorturl.at", "s.id", "v.gd", "bitly.com",
}  # fmt: skip

RISKY_TLDS = {"zip", "mov", "top", "xyz", "click", "tk", "ml", "ga", "cf", "gq", "icu", "cam", "rest", "buzz", "cfd", "sbs", "quest", "country", "kim"}

# Marcas que golpes costumam imitar e os domínios que são mesmo delas.
BRANDS: dict[str, set[str]] = {
    "itau": {"itau.com.br"},
    "bradesco": {"bradesco.com.br", "bradesco"},
    "nubank": {"nubank.com.br", "nu.com.br"},
    "santander": {"santander.com.br", "santander.com"},
    "bancodobrasil": {"bb.com.br", "bancodobrasil.com.br"},
    "caixa": {"caixa.gov.br"},
    "picpay": {"picpay.com"},
    "mercadolivre": {"mercadolivre.com.br", "mercadolibre.com", "mercadolivre.com"},
    "mercadopago": {"mercadopago.com.br", "mercadopago.com"},
    "magazineluiza": {"magazineluiza.com.br", "magalu.com"},
    "americanas": {"americanas.com.br"},
    "correios": {"correios.com.br"},
    "serasa": {"serasa.com.br", "serasaexperian.com.br"},
    "paypal": {"paypal.com"},
    "netflix": {"netflix.com"},
    "amazon": {"amazon.com", "amazon.com.br", "amazonaws.com", "amzn.to", "primevideo.com"},
    "microsoft": {"microsoft.com", "live.com", "office.com", "microsoftonline.com", "windows.net"},
    "apple": {"apple.com", "icloud.com"},
    "google": {"google.com", "google.com.br", "goo.gl", "googleusercontent.com", "googleapis.com", "youtube.com"},
    "facebook": {"facebook.com", "fb.com", "fbcdn.net"},
    "instagram": {"instagram.com"},
    "whatsapp": {"whatsapp.com", "wa.me", "whatsapp.net"},
    "govbr": {"gov.br"},
}


def _signal(level: str, text: str) -> dict[str, str]:
    return {"level": level, "text": text}


def url_signals(url: str) -> list[dict[str, str]]:
    """O que o próprio endereço entrega, sem abrir nada: http, IP no lugar do nome, imitação de marca..."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    signals: list[dict[str, str]] = []
    if parsed.scheme.lower() != "https":
        signals.append(_signal("warn", "Sem HTTPS: o que você digitar ali viaja sem proteção"))
    if "@" in parsed.netloc:
        signals.append(_signal("danger", "Tem um “@” no endereço: o site de verdade é o que vem depois dele"))
    try:
        ipaddress.ip_address(host)
        signals.append(_signal("danger", "Usa um número de IP no lugar do nome do site"))
        return signals
    except ValueError:
        pass
    registered = registrable_domain(host)
    if host in SHORTENERS or registered in SHORTENERS:
        signals.append(_signal("info", "Link encurtado: o destino real só aparece seguindo o redirecionamento"))
    if "xn--" in host:
        signals.append(_signal("warn", "Domínio com letras de outro alfabeto, que podem imitar um site conhecido"))
    if host.count(".") >= 4:
        signals.append(_signal("warn", "Muitos subdomínios, um jeito comum de esconder o site verdadeiro"))
    if registered.rsplit(".", 1)[-1] in RISKY_TLDS:
        signals.append(_signal("warn", f"Terminação .{registered.rsplit('.', 1)[-1]}, muito usada em golpes"))
    flat = re.sub(r"[^a-z0-9]", "", host)
    for brand, official in BRANDS.items():
        if brand in flat and registered not in official and not any(registered.endswith(f".{name}") for name in official):
            signals.append(_signal("danger", f"Usa o nome “{brand}” mas o domínio registrado é {registered}"))
            break
    return signals


def follow_redirects(url: str, head: Callable[[str], dict[str, Any]] = head_request) -> list[dict[str, Any]]:
    """A cadeia de redirecionamentos de um link, cada salto conferido como endereço público."""
    chain: list[dict[str, Any]] = []
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        info = head(current)
        location = info["headers"].get("location", "")
        chain.append({"url": current, "status": info["status"]})
        if info["status"] not in (301, 302, 303, 307, 308) or not location:
            return chain
        nxt = requests.compat.urljoin(current, location)
        if urlsplit(nxt).scheme.lower() not in ("http", "https"):
            chain.append({"url": clean_text(nxt, 200), "status": 0})
            return chain
        current = nxt
    chain.append({"url": current, "status": 0, "truncated": True})
    return chain


URLHAUS_URL = "https://urlhaus-api.abuse.ch/v1/url/"

URLHAUS_KEY_HELP = "Crie a chave grátis em auth.abuse.ch e ponha em JARVIS_URLHAUS_KEY no .env."


def urlhaus_check(http: Http, url: str, key: str) -> dict[str, Any]:
    """Pergunta ao URLhaus (abuse.ch) se um endereço está na lista de distribuição de malware.

    A API exige uma chave no cabeçalho ``Auth-Key``. Devolve ``{"listed": False}`` quando ele diz
    ``no_results`` e, quando acha (``query_status`` ``ok``), o estado do link, a ameaça, os marcadores,
    a data, a ficha e as listas de bloqueio. Qualquer outra resposta levanta ``OsintError``. A chave
    nunca entra no resultado nem nos logs.
    """
    response = http.post(
        URLHAUS_URL,
        data={"url": url},
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Auth-Key": key},
        timeout=API_TIMEOUT_S,
        allow_redirects=False,
    )
    if response.status_code in (401, 403):
        raise OsintError(f"O URLhaus recusou a chave. {URLHAUS_KEY_HELP}")
    if response.status_code != 200:
        raise OsintError(f"O URLhaus respondeu {response.status_code}.")
    try:
        data = response.json()
    except ValueError:
        raise OsintError("O URLhaus respondeu algo que não entendi.") from None
    if not isinstance(data, dict):
        raise OsintError("O URLhaus respondeu algo que não entendi.")
    status = clean_text(data.get("query_status"), 40)
    if status == "no_results":
        return {"listed": False}
    if status != "ok":
        raise OsintError(f"O URLhaus não aceitou a consulta ({status or 'sem status'}).")
    blacklists = data.get("blacklists")
    return {
        "listed": True,
        "state": clean_text(data.get("url_status"), 20).lower(),
        "threat": clean_text(data.get("threat"), 40),
        "tags": _text_list(data.get("tags"), 30)[:8],
        "added": clean_text(data.get("date_added"), 40),
        "reference": clean_text(data.get("urlhaus_reference"), 120),
        "blacklists": {clean_text(name, 30): clean_text(value, 30) for name, value in blacklists.items() if isinstance(name, str)} if isinstance(blacklists, dict) else {},
    }


def _urlhaus_report(http: Http, urls: list[str], key: str) -> tuple[dict[str, Any] | None, str | None]:
    """(achado, aviso): o primeiro endereço listado, ou None com o aviso do que deu errado."""
    problem = None
    clean = False
    for url in urls:
        try:
            found = urlhaus_check(http, url, key)
        except OsintError as exc:
            problem = str(exc)
            continue
        except (requests.RequestException, ValueError):
            problem = "O URLhaus não respondeu agora."
            continue
        if found["listed"]:
            return {**found, "url": url}, None
        clean = True
    return (None, None) if clean and problem is None else (None, problem)


def _urlhaus_section(found: dict[str, Any] | None) -> dict[str, Any] | None:
    if not found:
        return _section("URLhaus (abuse.ch)", [_row("Situação", "Não listado como distribuidor de malware")])
    lists = [f"{name}: {value}" for name, value in found["blacklists"].items()]
    return _section(
        "URLhaus (abuse.ch)",
        [
            _row("Situação", "Listado como distribuidor de malware"),
            _row("Link", {"online": "no ar", "offline": "fora do ar"}.get(found["state"], found["state"])),
            _row("Ameaça", found["threat"]),
            _row("Marcadores", ", ".join(found["tags"])),
            _row("Adicionado em", found["added"]),
            _row("Listas de bloqueio", "; ".join(lists[:4])),
            _row("Ficha", found["reference"]),
        ],
    )


def lookup_url(
    target: str,
    http: Http = requests,
    *,
    head: Callable[[str], dict[str, Any]] = head_request,
    urlhaus_key: str | None = None,
) -> dict[str, Any]:
    """Confere um link sem abri-lo no navegador: para onde ele leva e que sinais de golpe ele tem.

    Com ``urlhaus_key`` (JARVIS_URLHAUS_KEY), também pergunta ao URLhaus se o endereço (e o destino final,
    se for outro) está na lista de malware. Sem a chave essa parte simplesmente não aparece.
    """
    url = clean_url(target)
    notes: list[str] = []
    try:
        chain = follow_redirects(url, head)
    except ssl.SSLError as exc:
        chain = [{"url": url, "status": 0}]
        notes.append(f"O certificado HTTPS do site falhou na verificação ({clean_text(str(exc), 80)}).")
    except OsintError as exc:
        chain = [{"url": url, "status": 0}]
        notes.append(str(exc))
    except (OSError, http_client.HTTPException) as exc:
        chain = [{"url": url, "status": 0}]
        notes.append(f"O site não respondeu ({clean_text(type(exc).__name__, 40)}).")

    final = chain[-1]["url"]
    final_host = (urlsplit(final).hostname or "").lower()
    signals = url_signals(url)
    if final != url:
        seen = {signal["text"] for signal in signals}
        signals.extend(signal for signal in url_signals(final) if signal["text"] not in seen)
        if registrable_domain(final_host) != registrable_domain((urlsplit(url).hostname or "").lower()):
            signals.append(_signal("info", f"Leva a outro site: {registrable_domain(final_host)}"))
    if any("certificado" in note.lower() for note in notes):
        signals.append(_signal("danger", "Certificado HTTPS inválido"))

    age = None
    try:
        ipaddress.ip_address(final_host)
    except ValueError:
        try:
            age = _age_days((rdap_domain(http, registrable_domain(final_host)) or {}).get("created"))
        except (requests.RequestException, ValueError):
            age = None
    if age is not None and age < 30:
        signals.append(_signal("danger", f"O domínio de destino foi registrado há só {_span(age)}"))
    elif age is not None and age < 180:
        signals.append(_signal("warn", f"O domínio de destino é recente: {_span(age)}"))

    urlhaus: dict[str, Any] | None = None
    urlhaus_checked = False
    if urlhaus_key:
        asked = list(dict.fromkeys([url, final]))
        urlhaus, urlhaus_problem = _urlhaus_report(http, asked, urlhaus_key)
        urlhaus_checked = urlhaus is not None or urlhaus_problem is None
        if urlhaus_problem:
            notes.append(urlhaus_problem)
        if urlhaus:
            where = "o link" if urlhaus["url"] == url else "o destino final do link"
            signals.append(_signal("danger", f"Listado no URLhaus (abuse.ch): {where} distribui malware"))

    levels = {signal["level"] for signal in signals}
    if "danger" in levels:
        verdict = _verdict("danger", "Suspeito: melhor não abrir")
    elif "warn" in levels:
        verdict = _verdict("warn", "Atenção: confira antes de abrir")
    else:
        verdict = _verdict("ok", "Nenhum sinal de golpe conhecido")
        notes.append("Isso não garante que o site é seguro: só não achei os sinais mais comuns.")
    hops = [f"{hop['status'] or '—'} {clean_text(hop['url'], 120)}" for hop in chain]
    return _result(
        "url",
        clean_text(url, 200),
        final_host or clean_text(url, 80),
        verdict["label"] + (f" · {len(chain) - 1} redirecionamento(s)" if len(chain) > 1 else ""),
        verdict=verdict,
        sections=[
            _section(
                "Destino",
                [
                    _row("Endereço final", final, 200),
                    _row("Domínio registrado", registrable_domain(final_host)),
                    _row("Idade do domínio", _span(age) if age is not None else ""),
                    _row("Resposta", f"HTTP {chain[-1]['status']}" if chain[-1]["status"] else ""),
                ],
            ),
            _urlhaus_section(urlhaus) if urlhaus_checked else None,
        ],
        lists=[
            {"title": "Sinais", "items": [signal["text"] for signal in signals], "levels": [signal["level"] for signal in signals], "total": len(signals)},
            {"title": "Caminho do link", "items": hops, "total": len(hops)} if len(hops) > 1 else None,
        ],
        notes=notes,
        sources=["rdap.org", *(["urlhaus-api.abuse.ch"] if urlhaus_checked else [])],
    )
