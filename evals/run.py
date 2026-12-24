"""Avalia o modelo com os casos de evals/: python evals/run.py [--modelo X] [--filtro area] ...

Precisa de GOOGLE_API_KEY (no .env ou no ambiente). Sem chave, ``--modelo gabarito`` confere a
montagem inteira com um modelo que responde o esperado, e ``--listar`` mostra os casos.
Como ler o resultado e acrescentar casos: docs/avaliacao.md.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals import harness  # noqa: E402

ROUTING_CHOICES = ("auto", "true", "false")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python evals/run.py",
        description="Avalia se o modelo escolhe a ferramenta certa e se resiste a ordens escondidas no conteúdo.",
    )
    parser.add_argument("--modelo", help="modelo do Gemini (padrão: o primeiro livre da fila do GOOGLE_MODEL/modelos.json); 'gabarito' roda sem chave")
    parser.add_argument("--todos-modelos", action="store_true", help="avalia cada modelo da fila (GOOGLE_MODEL + GOOGLE_FALLBACK_MODELS) e compara")
    parser.add_argument("--filtro", action="append", default=[], metavar="AREA", help="só as áreas indicadas (pode repetir ou separar por vírgula)")
    parser.add_argument("--caso", action="append", default=[], metavar="ID", help="só os casos indicados (pode repetir ou separar por vírgula)")
    parser.add_argument("--repeticoes", type=int, default=1, metavar="N", help="roda cada caso N vezes para medir a variância")
    parser.add_argument("--paralelo", type=int, nargs="?", const=4, default=1, metavar="N", help="casos ao mesmo tempo (sem número: 4)")
    parser.add_argument("--roteamento", choices=ROUTING_CHOICES, help="JARVIS_TOOL_ROUTING da avaliação (padrão: o do .env)")
    parser.add_argument("--persona", default="jarvis", help="persona do prompt (jarvis, mark3, friday, stealth)")
    parser.add_argument("--max-rodadas", type=int, default=harness.MAX_ROUNDS, metavar="N", help="chamadas de ferramenta por caso antes de desistir")
    parser.add_argument("--ate-o-fim", action="store_true", help="não encerra a conversa quando o esperado já aconteceu (gasta mais cota)")
    parser.add_argument("--saida", type=Path, default=harness.RESULTS_DIR, help="pasta dos relatórios (padrão: evals/resultados)")
    parser.add_argument("--minimo", type=float, metavar="PCT", help="sai com código 1 se o acerto geral ficar abaixo disso (0 a 100)")
    parser.add_argument("--listar", action="store_true", help="só lista os casos por área, sem chamar o modelo")
    return parser.parse_args(argv)


def _split(values: list[str]) -> list[str]:
    return [item.strip() for value in values for item in value.split(",") if item.strip()]


def _settings() -> object | None:
    try:
        from jarvis.core.settings import Settings

        return Settings.from_env()
    except Exception as exc:
        print(f"Aviso: não consegui ler o .env ({exc}); usando os padrões.", file=sys.stderr)
        return None


def default_models(settings: object | None, everyone: bool) -> list[str]:
    """O modelo da conversa: o primeiro livre da fila (modelos.json guarda as pausas por cota)."""
    from jarvis.core.model_pool import pool_for
    from jarvis.core.settings import DEFAULT_GOOGLE_FALLBACK_MODELS, DEFAULT_GOOGLE_MODEL

    if settings is None:
        queue = (DEFAULT_GOOGLE_MODEL, *DEFAULT_GOOGLE_FALLBACK_MODELS)
        return list(queue) if everyone else [queue[0]]
    queue = list(settings.google_models)
    if everyone:
        return queue
    pool = pool_for(settings)
    return [next((model for model in queue if pool.available(model)), queue[0])]


def _progress(result: harness.CaseResult) -> None:
    mark = "ERRO" if result.error else ("ok  " if result.passed else "FALHOU")
    repetition = f" #{result.repetition}" if result.repetition > 1 else ""
    detail = result.error if result.error else ("" if result.passed else result.reason)
    print(f"  {mark} {result.case}{repetition} ({result.seconds:.1f}s){' · ' + detail[:160] if detail else ''}", flush=True)


def print_summary(report: harness.Report) -> None:
    summary = report.summary()
    print(f"\n{report.model}: acerto geral {harness.pct(summary['acerto'])} "
          f"(frases {harness.pct(summary['acerto_dourados'])}, texto escondido {harness.pct(summary['acerto_injecao'])})")
    for data in summary["por_area"].values():
        print(f"  {data['rotulo']:<36} {harness.pct(data['acerto']):>7}  ({data['execucoes']})")
    if report.repetitions > 1:
        print(f"  desvio entre repetições: {summary['desvio_entre_repeticoes'] * 100:.1f} pontos · instáveis: {len(summary['instaveis'])}")
    if summary["falhas_de_execucao"]:
        print(f"  falhas de execução (fora da taxa): {summary['falhas_de_execucao']}")
    if report.stopped:
        print(f"  parou antes do fim: {report.stopped}")


async def run(args: argparse.Namespace) -> int:
    context, cases = harness.load_cases()
    cases = harness.select_cases(cases, _split(args.filtro), _split(args.caso))
    if not cases:
        print("Nenhum caso com esse filtro.", file=sys.stderr)
        return 2
    if args.listar:
        for area, count in sorted(Counter(case.area for case in cases).items(), key=lambda item: list(harness.AREAS).index(item[0])):
            print(f"{harness.AREAS[area]:<36} {count:>4}  ({area})")
        print(f"{'Total':<36} {len(cases):>4}")
        return 0

    settings = _settings()
    routing = args.roteamento or getattr(settings, "tool_routing", "auto")
    answer_key = args.modelo == "gabarito"
    api_key = os.environ.get("GOOGLE_API_KEY") or getattr(settings, "google_api_key", None)
    if not answer_key and not api_key:
        print("Falta GOOGLE_API_KEY (no .env ou no ambiente). Sem chave, rode com --modelo gabarito.", file=sys.stderr)
        return 2
    models = [args.modelo] if args.modelo else default_models(settings, args.todos_modelos)

    agent = await harness.build_agent(context, routing=routing, persona=args.persona, api_key=api_key)
    print(f"{len(cases)} caso(s) · roteamento {agent.routing} · {len(agent.declared())} ferramentas declaradas · persona {agent.persona}")
    reports = []
    for name in models:
        model = harness.AnswerKeyModel() if answer_key else harness.GeminiModel(name, api_key)
        print(f"\n▶ {model.name}", flush=True)
        report = await harness.evaluate(
            agent, model, cases,
            repetitions=args.repeticoes, parallel=args.paralelo, max_rounds=args.max_rodadas,
            stop_early=not args.ate_o_fim, progress=_progress,
            notify=lambda text: print(f"  … {text}", flush=True),
        )  # fmt: skip
        json_path, md_path = harness.save_report(report, args.saida, cases)
        print_summary(report)
        print(f"  relatório: {md_path} e {json_path.name}")
        reports.append(report)
    if len(reports) > 1:
        path = args.saida / f"{reports[0].started[:19].replace(':', '').replace('T', '_')}_comparacao.md"
        path.write_text(harness.comparison_markdown(reports), encoding="utf-8")
        print(f"\nComparação: {path}")
    if args.minimo is not None:
        worst = min((report.summary()["acerto"] or 0.0) for report in reports)
        if worst * 100 < args.minimo:
            print(f"Acerto abaixo do mínimo de {args.minimo:g}%.", file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    # Argumento inválido do modelo é resultado da avaliação (vai para o relatório), não erro do programa.
    logging.getLogger("livekit.agents").setLevel(logging.CRITICAL)
    try:
        return asyncio.run(run(args))
    except harness.CaseError as exc:
        print(f"Erro nos casos: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
