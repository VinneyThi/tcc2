"""C4 - recuperacao com backlog ALTO.

Alvo: A4a x2 -> A4bi, isto e, a saida de `flagConfV` com `auxAtraso > 5`
(main.cpp:517-528) -- o caminho que imprime `VOLTA MEMO VENTO`, seta
`forceSendBigEnd = 1`, calcula `keepALiveTrigger = auxAtraso / 2` e entra no
modo "centopeia" via `carregaBUFF` + `LoadBuffBigEnd`.

E o complemento exato do C3: mesma cadeia de `flagConfV`, mas com backlog acima
do limiar em vez de abaixo. Para chegar la, o cenario primeiro provoca uma falha
longa o suficiente para (a) armar `flagConfV = 3` e (b) deixar `auxAtraso`
passar de 5, e so entao restaura.
"""

from __future__ import annotations

import time

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, prefer_ack_only, summarize

NAME = "c4_recover"
DESCRIPTION = "Recuperacao com backlog alto: flagConfV com auxAtraso > 5 (ramo A4bi)"
ESTIMATE_MIN = 16
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = ["A4bi"]

ATRASO_TARGET = 8
MAX_WAIT_S = 600.0


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    mode = prefer_ack_only(ctx)
    ctx.gateway_down(mode)
    t_down = time.monotonic()

    # esperar as duas condicoes ao mesmo tempo: flagConfV armado e backlog alto
    ctx.wait("confv_3", timeout=300, note="flagConfV armado em 3")

    atraso = None
    deadline = time.monotonic() + MAX_WAIT_S
    while time.monotonic() < deadline:
        atraso = ctx.current_atraso(timeout=120)
        if atraso is not None and atraso > ATRASO_TARGET:
            break
    ctx.log(f"auxAtraso reportado antes do restore: {atraso}")
    ctx.timeline.mark("pre_restore", atraso=atraso)

    infra = ctx.gateway_up(mode)
    ctx.timeline.mark("restored", outage_s=round(time.monotonic() - t_down, 1))

    # A4bi entra no modo centopeia: LoadBuffBigEnd e o marcador visivel disso
    ctx.wait("bigend", timeout=300, note="entrada no modo centopeia (LoadBuffBigEnd)")
    ctx.wait_count("gps_point", 8, 8 * ctx.gps_period * 2, label="pontos pos-restore")

    summarize(
        ctx,
        mode=mode,
        atraso_before_restore=atraso,
        outage_s=round(time.monotonic() - t_down, 1),
        infra_latency_s=infra,
    )
    return finish(ctx, infra_latency_s=infra)
