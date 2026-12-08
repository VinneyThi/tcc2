"""C1 - corte exatamente no envio confirmado periodico.

Alvo: os ramos N2 (`flagReenvio` sem ACK -> reagenda do_sendRenv, main.cpp:578)
e N7 (default, main.cpp:613).

Gatilho: a string `!! Enviado solicitando confirmação  !!`, que so o ramo S_B de
do_send emite (contEnvio > 4, main.cpp:339). Nesse instante o firmware acabou de
setar flagReenvio=1 e flagThread=1 e mandou um frame CONFIRMADO -- derrubar o
gateway aqui garante que o proximo tcc2() caia no ramo NACK com flagReenvio=1.

Nota sobre o custo: um confirmado sem ACK dispara ate 8 retransmissoes de radio
(TXCONF_ATTEMPTS=8, RETRY_PERIOD 3 s), o que leva ~40-60 s ate o EV_TXCOMPLETE
aparecer, e queima ~4,65 s de airtime -- cerca de 15% da cota diaria da TTN
comunitaria num unico ciclo.
"""

from __future__ import annotations

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, summarize

NAME = "c1_conf_cut"
DESCRIPTION = "Derruba o gateway no envio confirmado periodico (ramos N2 e N7)"
ESTIMATE_MIN = 12
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = ["N2", "N7"]

CYCLES = 3


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    # contEnvio precisa passar de 4 para o ramo S_B disparar; leva alguns ciclos
    hit = ctx.wait("solicita_conf", timeout=600, note="ramo S_B de do_send")
    if hit is None:
        return summarize(ctx, aborted="o ramo de confirmacao periodica nao disparou")

    ctx.gateway_down("total")
    ctx.timeline.mark("cut_at_confirmed")

    # cada confirmado sem ACK leva ~40-60 s (8 retentativas x 3 s + airtime)
    nacks = ctx.wait_count("nack", CYCLES, 420, label="ciclos sem ACK")

    infra = ctx.gateway_up("total")
    ctx.wait_count("gps_point", 6, 6 * ctx.gps_period * 2, label="pontos pos-restore")

    summarize(ctx, nack_cycles=nacks, infra_latency_s=infra)
    return finish(ctx, infra_latency_s=infra)
