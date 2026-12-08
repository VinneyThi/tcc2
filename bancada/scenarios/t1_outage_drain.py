"""T1 - apagao longo, acumulo de ~120 pacotes, e dreno do backlog.

Roteiro:

1. boot + join OTAA;
2. na PRIMEIRA transmissao depois do join, derruba o gateway (falha TOTAL);
3. deixa acumular `backlog_target` pontos (~120 = ~20 min a 10 s/ponto);
4. religa o gateway e mede a latencia ATE a rede voltar de verdade;
5. acompanha o dreno do backlog ate o `auxAtraso` reportado cair.

O criterio de aprovacao NAO e o `auxAtraso` voltar a zero -- ele volta mesmo que
nada tenha chegado, porque `setPTRconfirmado()` avanca o ponteiro de confirmados
em 5 no instante do ACK, antes de os 5 pontos serem retransmitidos
(main.cpp:265-280). O criterio e o recall medido contra o storage da TTN, com
limiar declarado ANTES do run (config [run].outage_recall_threshold).
"""

from __future__ import annotations

import time

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, summarize

NAME = "t1_outage_drain"
DESCRIPTION = "Apagao total apos a 1a tentativa, ~120 pacotes acumulados, dreno completo"
ESTIMATE_MIN = 40
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = []


def run(ctx: RunContext) -> dict:
    target = ctx.backlog_target
    period = ctx.gps_period

    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    # 2. derrubar exatamente na primeira transmissao pos-join
    ctx.wait("txstart", timeout=180, note="primeira TX depois do join")
    ctx.gateway_down("total")
    t_outage_start = time.monotonic()
    ctx.timeline.mark("outage_start")

    # 3. acumular o backlog. loop2 gera 1 ponto a cada 10 s (main.cpp:935);
    #    150% de folga cobre o jitter e o airtime crescente em SF12.
    budget = target * period * 1.5 + 120
    ctx.log(f"acumulando {target} pontos (~{target * period / 60:.0f} min, budget {budget/60:.0f} min)")
    got = ctx.wait_count("gps_point", target, budget, label="pontos acumulados")

    # 4. religar e medir a latencia de infraestrutura
    infra = ctx.gateway_up("total")
    t_outage_end = time.monotonic()
    ctx.timeline.mark("outage_end", points_accumulated=got)

    # 5. acompanhar o dreno
    drain_budget = 1800.0
    ctx.log(f"acompanhando o dreno do backlog (budget {drain_budget/60:.0f} min)")
    converged = ctx.wait_atraso_below(5, drain_budget)
    t_drained = time.monotonic()
    ctx.log(
        f"dreno {'convergiu' if converged else 'NAO convergiu'} em "
        f"{t_drained - t_outage_end:.0f}s"
    )

    # margem final para observar o regime pos-dreno em tempo real
    ctx.wait_count("gps_point", 6, 6 * period * 2, label="pontos pos-dreno")

    summarize(
        ctx,
        backlog_target=target,
        points_accumulated=got,
        outage_duration_s=round(t_outage_end - t_outage_start, 1),
        drain_duration_s=round(t_drained - t_outage_end, 1),
        drain_duration_minus_infra_s=(
            round(t_drained - t_outage_end - infra, 1) if infra else None
        ),
        infra_latency_s=infra,
        drain_converged=converged,
    )
    return finish(
        ctx,
        outage_window=(ctx.rel(t_outage_start), ctx.rel(t_outage_end)),
        infra_latency_s=infra,
    )
