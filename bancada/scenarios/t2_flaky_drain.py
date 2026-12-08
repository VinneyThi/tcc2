"""T2 - identico ao T1, mas com pequenas quedas ALEATORIAS durante o dreno.

O cronograma de quedas e sorteado a partir da semente do config e gravado
INTEIRO no manifesto ANTES do run comecar. Isso e o que torna o cenario
reproduzivel: a mesma semente reproduz a mesma sequencia de quedas, e a
sequencia fica registrada mesmo que o run seja interrompido no meio.

As quedas rodam numa thread propria enquanto a thread principal acompanha o
dreno, porque as duas coisas sao independentes: o cronograma e por tempo de
parede, e a convergencia e por marcador no serial.
"""

from __future__ import annotations

import random
import threading
import time

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, summarize

NAME = "t2_flaky_drain"
DESCRIPTION = "T1 + quedas curtas aleatorias do gateway durante o dreno do backlog"
ESTIMATE_MIN = 50
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = []

# Perfil das quedas curtas durante o dreno.
DROP_COUNT = (8, 14)  # quantas quedas no total
DROP_DURATION_S = (20, 60)  # quanto tempo cada queda dura
DROP_GAP_S = (60, 180)  # intervalo entre o fim de uma e o inicio da proxima
FIRST_DELAY_S = (30, 90)  # espera antes da primeira queda, apos o restore


def build_schedule(seed: int) -> list[dict]:
    """Cronograma completo de quedas, deterministico a partir da semente."""
    rng = random.Random(seed)
    n = rng.randint(*DROP_COUNT)
    t = rng.uniform(*FIRST_DELAY_S)
    out = []
    for i in range(n):
        dur = rng.uniform(*DROP_DURATION_S)
        out.append(
            {"i": i, "at_s": round(t, 1), "duration_s": round(dur, 1)}
        )
        t += dur + rng.uniform(*DROP_GAP_S)
    return out


def _flap(ctx: RunContext, schedule: list[dict], stop: threading.Event, t_ref: float) -> None:
    """Executa o cronograma. Sempre religa, mesmo se o cenario for abortado."""
    for step in schedule:
        target = t_ref + step["at_s"]
        while not stop.is_set() and time.monotonic() < target:
            time.sleep(0.5)
        if stop.is_set():
            break
        ctx.log(f"queda aleatoria #{step['i']} ({step['duration_s']:.0f}s)")
        try:
            ctx.gateway_down("total")
            step["executed"] = True
            end = time.monotonic() + step["duration_s"]
            while not stop.is_set() and time.monotonic() < end:
                time.sleep(0.5)
        finally:
            # wait_evidence=False: a thread principal e quem espera evidencia.
            # Bloquear aqui atrasaria as quedas seguintes do cronograma.
            ctx.gateway_up("total", wait_evidence=False)
    ctx.timeline.mark("flap_schedule_done")


def run(ctx: RunContext) -> dict:
    target = ctx.backlog_target
    period = ctx.gps_period
    schedule = build_schedule(ctx.seed)
    ctx.extra["drop_schedule"] = schedule
    ctx.extra["seed"] = ctx.seed
    ctx.log(
        f"cronograma de {len(schedule)} quedas (semente {ctx.seed}): "
        + ", ".join(f"t+{s['at_s']:.0f}s/{s['duration_s']:.0f}s" for s in schedule)
    )

    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    ctx.wait("txstart", timeout=180, note="primeira TX depois do join")
    ctx.gateway_down("total")
    t_outage_start = time.monotonic()
    ctx.timeline.mark("outage_start")

    budget = target * period * 1.5 + 120
    ctx.log(f"acumulando {target} pontos (~{target * period / 60:.0f} min)")
    got = ctx.wait_count("gps_point", target, budget, label="pontos acumulados")

    infra = ctx.gateway_up("total")
    t_outage_end = time.monotonic()
    ctx.timeline.mark("outage_end", points_accumulated=got)

    # dreno COM quedas aleatorias em paralelo
    stop = threading.Event()
    th = threading.Thread(
        target=_flap, args=(ctx, schedule, stop, time.monotonic()), name="flap", daemon=True
    )
    th.start()

    drain_budget = 2400.0
    ctx.log(f"dreno com quedas aleatorias (budget {drain_budget/60:.0f} min)")
    converged = ctx.wait_atraso_below(5, drain_budget)
    t_drained = time.monotonic()

    stop.set()
    th.join(timeout=90)
    if ctx.gw is not None:
        ctx.gw.restore()

    executed = sum(1 for s in schedule if s.get("executed"))
    ctx.log(
        f"dreno {'convergiu' if converged else 'NAO convergiu'} em "
        f"{t_drained - t_outage_end:.0f}s, com {executed}/{len(schedule)} quedas aplicadas"
    )
    ctx.wait_count("gps_point", 6, 6 * period * 2, label="pontos pos-dreno")

    summarize(
        ctx,
        backlog_target=target,
        points_accumulated=got,
        outage_duration_s=round(t_outage_end - t_outage_start, 1),
        drain_duration_s=round(t_drained - t_outage_end, 1),
        infra_latency_s=infra,
        drain_converged=converged,
        drops_scheduled=len(schedule),
        drops_executed=executed,
    )
    return finish(
        ctx,
        outage_window=(ctx.rel(t_outage_start), ctx.rel(t_outage_end)),
        infra_latency_s=infra,
    )
