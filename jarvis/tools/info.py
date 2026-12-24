"""Ferramentas do Jarvis: clima, pesquisa na web, notícias, hora em outro lugar e o diagnóstico do PC."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import platform
import time
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psutil
import requests
from ddgs import DDGS
from livekit.agents import RunContext, function_tool

from jarvis.core.hud import net_activity, show_card, tool_status
from jarvis.day.weather import WEATHER_CODES
from jarvis.tools.common import MONTHS_PT, WEEKDAYS_PT, CityNotFoundError, _truncate

logger = logging.getLogger("jarvis-tools")

def _format_weather(location_name: str, current: dict[str, Any]) -> str:
    required_fields = (
        "temperature_2m",
        "relative_humidity_2m",
        "weather_code",
        "wind_speed_10m",
    )
    missing = [field for field in required_fields if field not in current]
    if missing:
        missing_list = ", ".join(missing)
        raise KeyError(f"Dados do clima incompletos: {missing_list}")

    description = WEATHER_CODES.get(current["weather_code"], "Condição desconhecida")
    return (
        f"{location_name}: {description}, "
        f"{current['temperature_2m']}°C, "
        f"Umidade {current['relative_humidity_2m']}%, "
        f"Vento {current['wind_speed_10m']} km/h"
    )


def _format_datetime_pt(moment: dt.datetime) -> str:
    weekday = WEEKDAYS_PT[moment.weekday()]
    month = MONTHS_PT[moment.month - 1]
    return f"{weekday}, {moment.day} de {month} de {moment.year}, {moment:%H:%M}"


def _format_utc_offset(moment: dt.datetime) -> str:
    offset = moment.utcoffset() or dt.timedelta()
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _geocode(city: str, http: Any = requests) -> dict[str, Any]:
    response = http.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": city, "count": 1, "language": "pt"},
        timeout=15,
    )
    response.raise_for_status()
    results = response.json().get("results")
    if not results:
        raise CityNotFoundError(city)

    location = results[0]
    if location.get("latitude") is None or location.get("longitude") is None:
        raise KeyError("Latitude/longitude ausentes na resposta da geocodificação.")
    return location


def _parse_daily_forecast(daily: Any) -> list[dict[str, Any]]:
    if not isinstance(daily, dict):
        return []

    dates = daily.get("time") or []
    codes = daily.get("weather_code") or []
    maxes = daily.get("temperature_2m_max") or []
    mins = daily.get("temperature_2m_min") or []
    rain = daily.get("precipitation_probability_max") or []

    forecast = []
    for index, date in enumerate(dates):
        if index >= min(len(codes), len(maxes), len(mins)):
            break
        forecast.append(
            {
                "date": date,
                "code": codes[index],
                "label": WEATHER_CODES.get(codes[index], "Condição desconhecida"),
                "max": maxes[index],
                "min": mins[index],
                "rain": rain[index] if index < len(rain) else None,
            }
        )
    return forecast


# Horas de previsão no gráfico do painel Meteorologia.
HOURLY_POINTS = 24


def _parse_hourly_forecast(hourly: Any) -> list[dict[str, Any]]:
    """Next hours for the temperature chart of the weather panel; [] when the API sent none."""
    if not isinstance(hourly, dict):
        return []
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    rain = hourly.get("precipitation_probability") or []
    points = []
    for index, moment in enumerate(times[:HOURLY_POINTS]):
        if index >= len(temps) or temps[index] is None:
            break
        points.append({"time": moment, "temp": temps[index], "rain": rain[index] if index < len(rain) else None})
    return points


def _fetch_weather(city: str, http: Any = requests) -> tuple[str, dict[str, Any]]:
    location = _geocode(city, http)
    city_name = location.get("name", city)
    country = location.get("country")
    location_name = f"{city_name}, {country}" if country else city_name

    weather_response = http.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "current": (
                "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,"
                "apparent_temperature,is_day"
            ),
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max"
            ),
            "hourly": "temperature_2m,precipitation_probability",
            "forecast_hours": HOURLY_POINTS,
            "forecast_days": 7,
            "timezone": "auto",
        },
        timeout=15,
    )
    weather_response.raise_for_status()
    weather_data = weather_response.json()

    current = weather_data.get("current")
    if not isinstance(current, dict):
        raise KeyError("Resposta do clima sem bloco 'current'.")

    summary = _format_weather(location_name, current)
    forecast = _parse_daily_forecast(weather_data.get("daily"))
    if forecast:
        today = forecast[0]
        summary += f", Máx {today['max']}°C / Mín {today['min']}°C"

    card = {
        "location": city_name,
        "country": country,
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "timezone": weather_data.get("timezone") or location.get("timezone"),
        "current": {
            "temperature": current["temperature_2m"],
            "feels_like": current.get("apparent_temperature"),
            "humidity": current["relative_humidity_2m"],
            "wind": current["wind_speed_10m"],
            "code": current["weather_code"],
            "label": WEATHER_CODES.get(current["weather_code"], "Condição desconhecida"),
            "is_day": current.get("is_day", 1),
        },
        "daily": forecast,
        "hourly": _parse_hourly_forecast(weather_data.get("hourly")),
    }
    return summary, card


@function_tool()
async def get_weather(
    context: RunContext,
    city: str,
) -> str:
    """Get the current weather and the 7-day forecast for a given city.

    Args:
        city: The name of the city to get weather for.
    """
    await tool_status("get_weather", "running", city)
    await net_activity(["geocoding-api.open-meteo.com", "api.open-meteo.com"])
    try:
        result, card = await asyncio.to_thread(_fetch_weather, city)
        await show_card("weather", card)
        await tool_status("get_weather", "done", city)
        logger.info("Consulta de clima concluída para '%s'.", city)
        return result
    except CityNotFoundError:
        await tool_status("get_weather", "error", city)
        return f"Cidade '{city}' não encontrada."
    except requests.HTTPError:
        logger.warning("Falha HTTP ao consultar clima para '%s'.", city)
        await tool_status("get_weather", "error", city)
        return "O serviço de clima retornou um erro ao processar a consulta."
    except (KeyError, TypeError, ValueError):
        logger.warning("Resposta inválida ao consultar clima para '%s'.", city)
        await tool_status("get_weather", "error", city)
        return "O serviço de clima retornou dados incompletos ou inválidos."
    except requests.RequestException:
        logger.warning("Falha de rede ao consultar clima para '%s'.", city)
        await tool_status("get_weather", "error", city)
        return "Não foi possível consultar o clima por causa de uma falha de rede."
    except Exception:
        logger.exception("Erro inesperado ao consultar clima para '%s'.", city)
        await tool_status("get_weather", "error", city)
        return f"Ocorreu um erro ao buscar o clima para {city}."


@function_tool()
async def search_web(
    context: RunContext,
    query: str,
) -> str:
    """Search the web using DuckDuckGo.

    Args:
        query: The search query to look up on the web.
    """
    await tool_status("search_web", "running", query)
    await net_activity(["duckduckgo.com"])
    try:
        results = await asyncio.to_thread(DDGS().text, query, max_results=5)
        if not results:
            await tool_status("search_web", "done", query)
            return f"Nenhum resultado encontrado para '{query}'."

        lines = []
        card_results = []
        for index, item in enumerate(results[:5], start=1):
            title = _truncate(str(item.get("title", "Sem título")))
            href = str(item.get("href", "Sem URL"))
            body = _truncate(str(item.get("body", "Sem resumo")), limit=220)
            lines.append(
                f"{index}. {title}\nURL: {href}\nResumo: {body}"
            )
            card_results.append({"title": title, "url": href, "snippet": body})

        await show_card("search", {"query": query, "results": card_results})
        await net_activity([_hostname(item["url"]) for item in card_results], "source")
        await tool_status("search_web", "done", query)
        logger.info("Pesquisa web concluída para '%s'.", query)
        return "\n\n".join(lines)
    except Exception:
        logger.warning("Erro ao pesquisar na web por '%s'.", query)
        await tool_status("search_web", "error", query)
        return f"Ocorreu um erro ao pesquisar na web por '{query}'."


@function_tool()
async def search_news(
    context: RunContext,
    topic: str,
) -> str:
    """Get the latest news headlines about a topic (in Brazilian Portuguese when possible).

    Args:
        topic: The subject to look for news about, e.g. "tecnologia" or "Fórmula 1".
    """
    await tool_status("search_news", "running", topic)
    await net_activity(["duckduckgo.com"])
    try:
        results = await asyncio.to_thread(
            DDGS().news,
            topic,
            region="br-pt",
            max_results=6,
        )
        if not results:
            await tool_status("search_news", "done", topic)
            return f"Nenhuma notícia encontrada sobre '{topic}'."

        lines = []
        items = []
        for index, item in enumerate(results[:6], start=1):
            title = _truncate(str(item.get("title", "Sem título")))
            source = str(item.get("source") or "Fonte desconhecida")
            snippet = _truncate(str(item.get("body", "")), limit=200)
            lines.append(f"{index}. {title} ({source})")
            items.append(
                {
                    "title": title,
                    "url": str(item.get("url", "")),
                    "source": source,
                    "date": item.get("date"),
                    "snippet": snippet,
                    "image": item.get("image"),
                }
            )

        await show_card("news", {"topic": topic, "items": items})
        await net_activity([_hostname(item["url"]) for item in items], "source")
        await tool_status("search_news", "done", topic)
        logger.info("Busca de notícias concluída para '%s'.", topic)
        return "\n".join(lines)
    except Exception:
        logger.warning("Erro ao buscar notícias sobre '%s'.", topic)
        await tool_status("search_news", "error", topic)
        return f"Ocorreu um erro ao buscar notícias sobre '{topic}'."


def _resolve_time(city: str | None) -> tuple[str, dict[str, Any]]:
    if city:
        location = _geocode(city)
        timezone_name = location.get("timezone")
        if not timezone_name:
            raise KeyError("Fuso horário ausente na resposta da geocodificação.")
        moment = dt.datetime.now(ZoneInfo(timezone_name))
        country = location.get("country")
        name = location.get("name", city)
        label = f"{name}, {country}" if country else name
        latitude = location.get("latitude")
        longitude = location.get("longitude")
    else:
        moment = dt.datetime.now().astimezone()
        timezone_name = moment.tzname() or "local"
        label = "Horário local"
        latitude = longitude = None

    summary = f"{label}: {_format_datetime_pt(moment)} ({_format_utc_offset(moment)})"
    card = {
        "location": label,
        "timezone": timezone_name,
        "iso": moment.isoformat(),
        "utc_offset": _format_utc_offset(moment),
        "latitude": latitude,
        "longitude": longitude,
    }
    return summary, card


@function_tool()
async def get_current_time(
    context: RunContext,
    city: str | None = None,
) -> str:
    """Get the current date and time, locally or in a specific city.

    Args:
        city: Optional city name. When omitted, the local time of this computer is used.
    """
    await tool_status("get_current_time", "running", city)
    if city:
        await net_activity(["geocoding-api.open-meteo.com"])
    try:
        summary, card = await asyncio.to_thread(_resolve_time, city)
        await show_card("time", card)
        await tool_status("get_current_time", "done", city)
        return summary
    except CityNotFoundError:
        await tool_status("get_current_time", "error", city)
        return f"Cidade '{city}' não encontrada."
    except (requests.RequestException, KeyError, ZoneInfoNotFoundError):
        logger.warning("Falha ao consultar o horário de '%s'.", city)
        await tool_status("get_current_time", "error", city)
        return "Não foi possível descobrir o horário dessa localidade agora."


def _bytes_to_gb(value: float) -> float:
    return round(value / (1024**3), 1)


def _top_processes(processes: list[psutil.Process], cores: int, limit: int = 5) -> list[dict[str, Any]]:
    usage = []
    for proc in processes:
        try:
            name = proc.info.get("name") or "?"
            if name.lower() in {"system idle process", "idle"}:
                continue
            cpu = proc.cpu_percent(None) / max(cores, 1)
            memory = proc.info["memory_info"].rss / (1024**2) if proc.info.get("memory_info") else 0.0
        except (psutil.Error, KeyError):
            continue
        usage.append({"name": name, "cpu": round(cpu, 1), "mem_mb": round(memory)})
    usage.sort(key=lambda item: (item["cpu"], item["mem_mb"]), reverse=True)
    return usage[:limit]


def _collect_diagnostics() -> dict[str, Any]:
    processes = list(psutil.process_iter(["name", "memory_info"]))
    for proc in processes:
        try:
            proc.cpu_percent(None)  # primeira leitura; a segunda vem depois do intervalo abaixo
        except psutil.Error:
            continue
    per_core = psutil.cpu_percent(interval=0.5, percpu=True)
    cpu_percent = round(sum(per_core) / len(per_core), 1) if per_core else 0.0
    frequency = psutil.cpu_freq()
    memory = psutil.virtual_memory()
    disk_root = (os.environ.get("SystemDrive", "C:") + "\\") if os.name == "nt" else "/"
    disk = psutil.disk_usage(disk_root)
    battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    net = psutil.net_io_counters()

    return {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu": {
            "percent": cpu_percent,
            "cores": psutil.cpu_count(logical=True),
            "per_core": [round(value, 1) for value in per_core],
            "freq_mhz": round(frequency.current) if frequency else None,
        },
        "memory": {
            "percent": memory.percent,
            "used_gb": _bytes_to_gb(memory.used),
            "total_gb": _bytes_to_gb(memory.total),
        },
        "disk": {
            "mount": disk_root,
            "percent": disk.percent,
            "used_gb": _bytes_to_gb(disk.used),
            "total_gb": _bytes_to_gb(disk.total),
        },
        "battery": (
            {"percent": round(battery.percent), "plugged": bool(battery.power_plugged)}
            if battery
            else None
        ),
        "uptime_s": int(time.time() - psutil.boot_time()),
        "processes": len(psutil.pids()),
        "top": _top_processes(processes, psutil.cpu_count(logical=True) or 1),
        "net": {
            "sent_mb": round(net.bytes_sent / (1024**2), 1),
            "recv_mb": round(net.bytes_recv / (1024**2), 1),
        }
        if net
        else None,
    }


def _format_diagnostics(data: dict[str, Any]) -> str:
    uptime_hours = data["uptime_s"] // 3600
    parts = [
        f"CPU {data['cpu']['percent']}% em {data['cpu']['cores']} núcleos",
        (
            f"Memória {data['memory']['percent']}% "
            f"({data['memory']['used_gb']} de {data['memory']['total_gb']} GB)"
        ),
        (
            f"Disco {data['disk']['percent']}% "
            f"({data['disk']['used_gb']} de {data['disk']['total_gb']} GB)"
        ),
        f"Ligado há {uptime_hours} h",
        f"{data['processes']} processos",
    ]
    if data.get("battery"):
        plugged = "na tomada" if data["battery"]["plugged"] else "na bateria"
        parts.append(f"Bateria {data['battery']['percent']}% ({plugged})")
    return f"Diagnóstico de {data['os']}: " + ", ".join(parts) + "."


@function_tool()
async def run_diagnostics(
    context: RunContext,
) -> str:
    """Run a diagnostic scan of this computer: CPU, memory, disk, battery and uptime."""
    await tool_status("run_diagnostics", "running")
    try:
        data = await asyncio.to_thread(_collect_diagnostics)
        await show_card("diagnostics", data)
        await tool_status("run_diagnostics", "done")
        return _format_diagnostics(data)
    except Exception:
        logger.exception("Erro ao executar diagnóstico do sistema.")
        await tool_status("run_diagnostics", "error")
        return "Não foi possível concluir o diagnóstico do sistema."


def _hostname(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")
