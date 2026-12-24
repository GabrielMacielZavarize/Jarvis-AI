"""Olho de Deus (ODD-42): consultas de CNPJ, CEP, DDD, email (vazamentos), usuário em sites e a rede local."""

from __future__ import annotations

import ipaddress
import platform
import re
import socket
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote

import requests

from jarvis.osint import netwatch
from jarvis.osint.osint_base import (
    API_TIMEOUT_S,
    MAX_DEVICES,
    SITE_TIMEOUT_S,
    USER_AGENT,
    Http,
    OsintError,
    _date,
    _geo,
    _get_json,
    _place,
    _point,
    _result,
    _row,
    _section,
    _verdict,
    clean_cep,
    clean_cnpj,
    clean_ddd,
    clean_email,
    clean_text,
    clean_username,
    format_cnpj,
)

# ───────────────────────── CNPJ, CEP e DDD (BrasilAPI) ─────────────────────────

BRASIL_API = "https://brasilapi.com.br/api"

# O nome de um MEI costuma terminar com o CPF do dono. O dado é público, mas não é o que foi pedido.
CPF_IN_NAME = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")


def _mask_cpf(text: Any) -> str:
    return CPF_IN_NAME.sub("•••", clean_text(text, 120))


def _money(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return ""
    return "R$ " + f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def lookup_cnpj(target: str, http: Http = requests) -> dict[str, Any]:
    """Cadastro público de uma empresa na Receita Federal."""
    cnpj = clean_cnpj(target)
    status, data = _get_json(http, f"{BRASIL_API}/cnpj/v1/{cnpj}")
    if status == 404:
        raise OsintError(f"O CNPJ {format_cnpj(cnpj)} não está na base da Receita.")
    if not isinstance(data, dict):
        raise OsintError(f"A consulta de CNPJ respondeu {status}. Tente de novo em instantes.")
    name = _mask_cpf(data.get("razao_social"))
    situation = clean_text(data.get("descricao_situacao_cadastral"), 40)
    active = situation.upper() == "ATIVA"
    address = ", ".join(
        part
        for part in (
            " ".join(clean_text(data.get(key), 60) for key in ("descricao_tipo_de_logradouro", "logradouro") if data.get(key)),
            clean_text(data.get("numero"), 12),
            clean_text(data.get("bairro"), 40),
        )
        if part
    )
    partners = [
        f"{_mask_cpf(partner.get('nome_socio'))} ({clean_text(partner.get('qualificacao_socio'), 40)})"
        for partner in data.get("qsa") or []
        if isinstance(partner, dict) and partner.get("nome_socio")
    ]
    city = " / ".join(clean_text(data.get(key), 40) for key in ("municipio", "uf") if data.get(key))
    return _result(
        "cnpj",
        format_cnpj(cnpj),
        name or format_cnpj(cnpj),
        " · ".join(part for part in (situation.capitalize(), city, clean_text(data.get("cnae_fiscal_descricao"), 70)) if part),
        verdict=None if not situation else _verdict("ok" if active else "warn", f"Situação: {situation.lower()}"),
        sections=[
            _section(
                "Empresa",
                [
                    _row("Razão social", name),
                    _row("Nome fantasia", _mask_cpf(data.get("nome_fantasia"))),
                    _row("CNPJ", format_cnpj(cnpj)),
                    _row("Aberta em", _date(data.get("data_inicio_atividade"))),
                    _row("Natureza jurídica", data.get("natureza_juridica")),
                    _row("Porte", data.get("porte")),
                    _row("Capital social", _money(data.get("capital_social"))),
                    _row("Atividade principal", data.get("cnae_fiscal_descricao")),
                ],
            ),
            _section("Endereço", [_row("Logradouro", address), _row("Cidade", city), _row("CEP", data.get("cep"))]),
        ],
        lists=[{"title": "Quadro societário (público na Receita)", "items": partners[:20], "total": len(partners)}],
        notes=["Dados do cadastro público de empresas da Receita Federal."],
        sources=["brasilapi.com.br"],
    )


def lookup_cep(target: str, http: Http = requests) -> dict[str, Any]:
    cep = clean_cep(target)
    status, data = _get_json(http, f"{BRASIL_API}/cep/v2/{cep}")
    if status == 404:
        raise OsintError(f"O CEP {cep[:5]}-{cep[5:]} não existe.")
    if not isinstance(data, dict):
        raise OsintError(f"A consulta de CEP respondeu {status}. Tente de novo em instantes.")
    coordinates = ((data.get("location") or {}).get("coordinates") or {}) if isinstance(data.get("location"), dict) else {}
    city = " / ".join(clean_text(data.get(key), 40) for key in ("city", "state") if data.get(key))
    street = clean_text(data.get("street"), 80)
    return _result(
        "cep",
        f"{cep[:5]}-{cep[5:]}",
        f"{cep[:5]}-{cep[5:]}",
        ", ".join(part for part in (street, clean_text(data.get("neighborhood"), 40), city) if part),
        sections=[_section("Endereço", [_row("Rua", street), _row("Bairro", data.get("neighborhood")), _row("Cidade", city)])],
        point=_point(data.get("city"), coordinates.get("latitude"), coordinates.get("longitude")),
        sources=["brasilapi.com.br"],
    )


def lookup_ddd(target: str, http: Http = requests) -> dict[str, Any]:
    ddd = clean_ddd(target)
    status, data = _get_json(http, f"{BRASIL_API}/ddd/v1/{ddd}")
    if status == 404:
        raise OsintError(f"O DDD {ddd} não existe.")
    if not isinstance(data, dict):
        raise OsintError(f"A consulta de DDD respondeu {status}. Tente de novo em instantes.")
    cities = sorted(clean_text(city, 40).title() for city in data.get("cities") or [] if city)
    state = clean_text(data.get("state"), 4)
    return _result(
        "ddd",
        ddd,
        f"DDD {ddd}",
        f"{state} · {len(cities)} cidades" if cities else state,
        sections=[_section("Região", [_row("Estado", state), _row("Cidades", str(len(cities)) if cities else "")])],
        lists=[{"title": "Cidades", "items": cities[:60], "total": len(cities)}],
        sources=["brasilapi.com.br"],
    )


# ───────────────────────── email em vazamentos ─────────────────────────


def lookup_email(target: str, http: Http = requests) -> dict[str, Any]:
    """Em quais vazamentos conhecidos um email aparece (só os nomes dos vazamentos, nenhum dado)."""
    email = clean_email(target)
    response = http.get(
        f"https://api.xposedornot.com/v1/check-email/{quote(email)}",
        timeout=API_TIMEOUT_S,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    if response.status_code == 429:
        raise OsintError("O serviço de vazamentos pediu para esperar um pouco. Tente de novo em um minuto.")
    if response.status_code not in (200, 404):
        raise OsintError(f"O serviço de vazamentos respondeu {response.status_code}.")
    try:
        data = response.json() if response.status_code == 200 else {}
    except ValueError:
        data = {}
    raw = data.get("breaches") if isinstance(data, dict) else None
    names = raw[0] if isinstance(raw, list) and raw and isinstance(raw[0], list) else (raw or [])
    breaches = sorted({clean_text(name, 50) for name in names if name})
    if breaches:
        verdict = _verdict("danger", f"Apareceu em {len(breaches)} {'vazamento' if len(breaches) == 1 else 'vazamentos'}")
        notes = [
            "Troque a senha desses serviços (e de qualquer outro onde você repetiu a mesma) e ligue a verificação em duas etapas.",
            "A lista mostra em quais vazamentos o endereço apareceu, não o que vazou de cada um.",
        ]
    else:
        verdict = _verdict("ok", "Não apareceu em vazamentos conhecidos")
        notes = ["Vale só para os vazamentos que já vieram a público."]
    return _result(
        "email",
        email,
        email,
        verdict["label"],
        verdict=verdict,
        lists=[{"title": "Vazamentos", "items": breaches[:60], "total": len(breaches)}],
        notes=notes,
        sources=["xposedornot.com"],
    )


PWNED_PREFIX = re.compile(r"^[0-9A-F]{5}$")


def pwned_range(prefix: str, http: Http = requests) -> list[list[Any]]:
    """Sufixos de SHA-1 vazados que começam com `prefix` (k-anonimato): [[sufixo, vezes], ...].

    Quem compara com a senha é o navegador; aqui nunca chega mais que os 5 primeiros caracteres.
    """
    prefix = prefix.strip().upper()
    if not PWNED_PREFIX.match(prefix):
        raise OsintError("Prefixo inválido: são os 5 primeiros caracteres do SHA-1.")
    response = http.get(
        f"https://api.pwnedpasswords.com/range/{prefix}",
        timeout=API_TIMEOUT_S,
        headers={"User-Agent": USER_AGENT, "Add-Padding": "true"},
    )
    if response.status_code != 200:
        raise OsintError(f"O serviço de senhas vazadas respondeu {response.status_code}.")
    pairs: list[list[Any]] = []
    for line in response.text.splitlines():
        suffix, _, count = line.strip().partition(":")
        if len(suffix) == 35 and count.isdigit() and int(count) > 0:
            pairs.append([suffix.upper(), int(count)])
    return pairs


# ───────────────────────── usuário em sites públicos ─────────────────────────

# (nome, endereço da consulta, endereço do perfil, como saber que existe)
SITES: tuple[tuple[str, str, str, str], ...] = (
    ("GitHub", "https://api.github.com/users/{u}", "https://github.com/{u}", "status"),
    ("GitLab", "https://gitlab.com/api/v4/users?username={u}", "https://gitlab.com/{u}", "list"),
    ("Codeberg", "https://codeberg.org/api/v1/users/{u}", "https://codeberg.org/{u}", "status"),
    ("Hugging Face", "https://huggingface.co/api/users/{u}/overview", "https://huggingface.co/{u}", "status"),
    ("Docker Hub", "https://hub.docker.com/v2/users/{u}/", "https://hub.docker.com/u/{u}", "status"),
    ("npm", "https://registry.npmjs.org/-/v1/search?text=maintainer:{u}&size=1", "https://www.npmjs.com/~{u}", "npmsearch"),
    ("DEV", "https://dev.to/api/users/by_username?url={u}", "https://dev.to/{u}", "status"),
    ("Hacker News", "https://hacker-news.firebaseio.com/v0/user/{u}.json", "https://news.ycombinator.com/user?id={u}", "notnull"),
    ("Codewars", "https://www.codewars.com/api/v1/users/{u}", "https://www.codewars.com/users/{u}", "status"),
    ("Keybase", "https://keybase.io/_/api/1.0/user/lookup.json?usernames={u}", "https://keybase.io/{u}", "keybase"),
    ("Reddit", "https://www.reddit.com/user/{u}/about.json", "https://www.reddit.com/user/{u}", "status"),
    ("Bluesky", "https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle?handle={u}.bsky.social", "https://bsky.app/profile/{u}.bsky.social", "status"),
    ("Mastodon", "https://mastodon.social/api/v1/accounts/lookup?acct={u}", "https://mastodon.social/@{u}", "status"),
    ("Lichess", "https://lichess.org/api/user/{u}", "https://lichess.org/@/{u}", "status"),
    ("Chess.com", "https://api.chess.com/pub/player/{u}", "https://www.chess.com/member/{u}", "status"),
    ("Duolingo", "https://www.duolingo.com/2017-06-30/users?username={u}", "https://www.duolingo.com/profile/{u}", "users"),
    ("Scratch", "https://api.scratch.mit.edu/users/{u}", "https://scratch.mit.edu/users/{u}", "status"),
)  # fmt: skip


def _site_exists(rule: str, response: Any) -> bool | None:
    """True: existe; False: não existe; None: o site não deixou saber (bloqueio, limite, erro)."""
    status = response.status_code
    if status in (404, 410) or (rule == "status" and status == 400):
        return False
    if status != 200:
        return None
    # Um site que põe uma verificação de navegador na frente (o PyPI fazia isso e por isso saiu da lista) responde
    # 200 com uma página “Client Challenge” para qualquer nome: isso não é perfil.
    if "client challenge" in str(getattr(response, "text", "") or "")[:3000].lower():
        return None
    if rule == "status":
        return True
    try:
        data = response.json()
    except ValueError:
        return None
    if rule == "npmsearch":
        # O npm não tem página pública de usuário na API: vale quem mantém ao menos um pacote publicado.
        return bool(data.get("objects")) if isinstance(data, dict) else None
    if rule == "list":
        return bool(data) if isinstance(data, list) else None
    if rule == "notnull":
        return data is not None
    if rule == "users":
        return bool(data.get("users")) if isinstance(data, dict) else None
    if rule == "keybase":
        them = data.get("them") if isinstance(data, dict) else None
        return bool(them and them[0]) if isinstance(them, list) else None
    return None


def check_site(site: tuple[str, str, str, str], username: str, http: Http = requests) -> tuple[str, str, bool | None]:
    """Consulta um site da lista SITES: (nome, endereço do perfil, existe?). None: o site não deixou saber."""
    name, api, profile, rule = site
    slug = quote(username, safe="")
    try:
        response = http.get(
            api.format(u=slug.lower() if name == "Chess.com" else slug),
            timeout=SITE_TIMEOUT_S,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            allow_redirects=False,
        )
        return name, profile.format(u=slug), _site_exists(rule, response)
    except requests.RequestException:
        return name, profile.format(u=slug), None


def lookup_username(target: str, http: Http = requests) -> dict[str, Any]:
    """Em quais sites públicos existe um perfil com esse nome de usuário (só a existência do perfil)."""
    username = clean_username(target)

    def check(site: tuple[str, str, str, str]) -> tuple[str, str, bool | None]:
        return check_site(site, username, http)

    with ThreadPoolExecutor(max_workers=8) as pool:
        checked = list(pool.map(check, SITES))
    found = [(name, url) for name, url, exists in checked if exists]
    unknown = [name for name, _, exists in checked if exists is None]
    absent = [name for name, _, exists in checked if exists is False]
    return _result(
        "username",
        username,
        f"@{username}",
        f"Perfil encontrado em {len(found)} de {len(SITES)} sites" if found else f"Nenhum perfil nos {len(SITES) - len(unknown)} sites que responderam",
        sections=[_section("Resumo", [_row("Encontrado", str(len(found))), _row("Não existe", str(len(absent))), _row("Sem resposta", str(len(unknown)))])],
        lists=[
            {"title": "Perfis encontrados", "items": [f"{name} · {url}" for name, url in found], "links": [url for _, url in found], "total": len(found)},
            {"title": "Não deu para saber", "items": unknown, "total": len(unknown)},
        ],
        notes=[
            "Um perfil com o mesmo nome não é necessariamente da mesma pessoa.",
            "Redes que bloqueiam consulta automática (Instagram, X, TikTok, Facebook) ficam de fora.",
        ],
        sources=[name for name, *_ in SITES],
    )


# ───────────────────────── minha rede ─────────────────────────

MAC_PATTERN = re.compile(r"(?:[0-9a-f]{1,2}[:-]){5}[0-9a-f]{1,2}", re.IGNORECASE)

IP_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _arp_command() -> list[str]:
    system = platform.system()
    if system == "Linux":
        return ["ip", "neigh", "show"]
    return ["arp", "-a"]


def parse_neighbors(output: str) -> list[dict[str, str]]:
    """Aparelhos que este PC já viu na rede (tabela ARP), sem perguntar nada a ninguém."""
    devices: dict[str, dict[str, str]] = {}
    for line in output.splitlines():
        ip_match, mac_match = IP_PATTERN.search(line), MAC_PATTERN.search(line)
        if not ip_match or not mac_match:
            continue
        ip = ip_match.group(0)
        mac = ":".join(part.zfill(2) for part in re.split(r"[:-]", mac_match.group(0).lower()))
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            continue
        # Difusão e multicast não são aparelhos.
        if mac in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00") or mac.startswith(("01:00:5e", "33:33")) or address.is_multicast:
            continue
        if not address.is_private or ip.endswith(".255"):
            continue
        devices[ip] = {"ip": ip, "mac": mac}
    return sorted(devices.values(), key=lambda device: tuple(int(part) for part in device["ip"].split(".")))[:MAX_DEVICES]


def listening_ports(psutil_module: Any = None) -> list[dict[str, Any]]:
    """Portas em que este PC aceita conexão, e se elas estão abertas para a rede ou só para ele."""
    if psutil_module is None:
        import psutil as psutil_module
    ports: dict[tuple[int, bool], dict[str, Any]] = {}
    try:
        connections = psutil_module.net_connections(kind="inet")
    except (psutil_module.AccessDenied, PermissionError, OSError):
        return []
    for connection in connections:
        if getattr(connection, "status", "") != "LISTEN" or not connection.laddr:
            continue
        address, port = connection.laddr[0], connection.laddr[1]
        try:
            exposed = not ipaddress.ip_address(address.split("%")[0]).is_loopback
        except ValueError:
            exposed = True
        name = ""
        if connection.pid:
            try:
                name = psutil_module.Process(connection.pid).name()
            except Exception:  # noqa: BLE001 - o processo pode ter saído ou ser do sistema
                name = ""
        entry = ports.setdefault((port, exposed), {"port": port, "exposed": exposed, "process": clean_text(name, 40)})
        entry["process"] = entry["process"] or clean_text(name, 40)
    return sorted(ports.values(), key=lambda item: (not item["exposed"], item["port"]))


def local_addresses() -> list[str]:
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # endereço de documentação: nada é enviado
            found.append(probe.getsockname()[0])
    except OSError:
        pass
    return found


def lookup_network(
    target: str = "",
    http: Http = requests,
    *,
    run: Callable[..., Any] = subprocess.run,
    ports: Callable[[], list[dict[str, Any]]] = listening_ports,
    addresses: Callable[[], list[str]] = local_addresses,
) -> dict[str, Any]:
    """Como este PC aparece para a internet e o que está ligado na mesma rede."""
    try:
        geo = _geo(http)
    except (OsintError, requests.RequestException, ValueError):
        geo = {}
    try:
        done = run(_arp_command(), capture_output=True, text=True, timeout=8, check=False)
        devices = parse_neighbors(done.stdout or "")
    except (OSError, subprocess.SubprocessError):
        devices = []
    listening = ports()
    exposed = [item for item in listening if item["exposed"]]
    local = [item for item in listening if not item["exposed"]]
    connection = geo.get("connection") or {}
    public_ip = clean_text(geo.get("ip"), 60)

    try:
        saved = netwatch.names()
    except Exception:  # noqa: BLE001 - o registro é um extra: a consulta não depende dele
        saved = {}

    def device_line(device: dict[str, Any]) -> str:
        """IP · MAC, mais o nome dado no HUD e o selo de endereço privado (MAC aleatório de celular)."""
        line = f"{device['ip']} · {device['mac']}"
        name = (saved.get(device["mac"]) or {}).get("name")
        if name:
            line += f" · {clean_text(name, 40)}"
        if netwatch.is_private_mac(device["mac"]):
            line += " · endereço privado"
        return line

    def port_line(item: dict[str, Any]) -> str:
        return f"{item['port']}" + (f" · {item['process']}" if item["process"] else "")

    return _result(
        "network",
        "este PC",
        "Minha rede",
        " · ".join(
            part
            for part in (
                f"IP público {public_ip}" if public_ip else "",
                f"{len(devices)} aparelhos na rede" if devices else "",
                f"{len(exposed)} portas abertas para a rede" if exposed else "nenhuma porta aberta para a rede",
            )
            if part
        ),
        verdict=_verdict("warn", f"{len(exposed)} portas aceitam conexão de outros aparelhos") if len(exposed) > 8 else None,
        sections=[
            _section(
                "Internet",
                [_row("IP público", public_ip), _row("Provedor", connection.get("isp")), _row("Lugar aproximado", _place(geo)), _row("IP na rede local", ", ".join(addresses()))],
            ),
        ],
        lists=[
            {"title": "Aparelhos que este PC viu na rede", "items": [device_line(device) for device in devices], "total": len(devices)},
            {"title": "Portas abertas para a rede", "items": [port_line(item) for item in exposed[:40]], "total": len(exposed)},
            {"title": "Portas só deste PC", "items": [port_line(item) for item in local[:40]], "total": len(local)},
        ],
        point=_point(geo.get("city") or geo.get("country"), geo.get("latitude"), geo.get("longitude")) if geo else None,
        notes=[
            "A lista de aparelhos vem da memória da rede deste PC (tabela ARP): mostra quem ele viu há pouco, sem varrer nada.",
            "\"Endereço privado\" é um MAC aleatório: celulares e notebooks modernos usam um por rede, e alguns trocam de tempos em tempos.",
            "Porta aberta para a rede não é defeito: o HUD no celular, jogos e compartilhamento usam isso. Vale conferir as que você não reconhece.",
        ],
        sources=["ipwho.is", "tabela ARP local", "psutil"],
    )
