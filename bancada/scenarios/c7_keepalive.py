"""C7 - matar o keep-alive.

Alvo: o ramo N1 (main.cpp:566-577), o unico caminho que chama
`backup->resetBigEnd()`. Quando o pacote de keep-alive (byte 11 = 1, enviado
CONFIRMADO por do_sendRenv em main.cpp:261-266) nao recebe ACK, o firmware
descarta a janela BigEnd inteira, zera `forceSendBigEnd` e `flagEnvioRapido`, e
volta para `flagConfV = 3`.

E o ramo mais destrutivo do algoritmo: um unico ACK perdido no momento errado
joga fora todo o progresso da janela de confirmacao acumulado ate ali. Por isso
vale a pena isola-lo num cenario proprio, em vez de esperar o T2 tropecar nele
por acaso.

Para o keep-alive existir e preciso primeiro entrar em `flagEnvioRapido`, o que
so acontece com backlog (`auxAtraso >= 5`). Entao o cenario acumula backlog,
restaura, espera o keep-alive ser armado, e ai derruba.
"""

from __future__ import annotations

import time

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, prefer_ack_only, summarize

NAME = "c7_keepalive"
DESCRIPTION = "Nega o ACK do keep-alive (ramo N1 -> resetBigEnd + flagConfV = 3)"
ESTIMATE_MIN = 18
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = ["N1"]

BACKLOG_POINTS = 12  # ~2 min, o suficiente para auxAtraso passar de 5


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    mode = prefer_ack_only(ctx)

    # 1. acumular backlog para o firmware entrar em flagEnvioRapido
    ctx.gateway_down(mode)
    ctx.log(f"acumulando {BACKLOG_POINTS} pontos para armar o envio rapido")
    ctx.wait_count("gps_point", BACKLOG_POINTS, BACKLOG_POINTS * ctx.gps_period * 2,
                   label="pontos de backlog")
    infra = ctx.gateway_up(mode)

    # 2. esperar o modo rapido e o keep-alive serem armados
    fast = ctx.wait("enviorapido_on", timeout=420, note="flagEnvioRapido = 1")
    if fast is None:
        ctx.log("  o modo de envio rapido nao foi armado; N1 fica inalcancavel aqui")
        summarize(ctx, mode=mode, armed=False)
        return finish(ctx, infra_latency_s=infra)

    ka = ctx.wait("keepalive_on", timeout=420, note="flagKeepALiveSend = 1")
    ctx.timeline.mark("keepalive_armed", ok=ka is not None)

    # 3. matar o ACK do proximo keep-alive.
    #    O do_sendRenv de keep-alive ja saiu quando o cabecalho mostra
    #    flagKeepALiveSend 1, entao derrubamos no proximo ciclo armado.
    killed = False
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline and not killed:
        if ctx.wait("do_sendrenv", timeout=90) is None:
            continue
        ctx.gateway_down(mode)
        nack = ctx.wait("nack", timeout=240, note="ramo N1")
        killed = nack is not None
        ctx.gateway_up(mode, wait_evidence=False)

    # N1 seta flagConfV = 3 depois do resetBigEnd
    confv = ctx.wait("confv_3", timeout=300, note="N1 -> flagConfV = 3")

    if ctx.gw is not None:
        ctx.gw.restore()
    ctx.wait_count("gps_point", 6, 6 * ctx.gps_period * 2, label="pontos finais")

    summarize(
        ctx,
        mode=mode,
        armed=True,
        keepalive_seen=ka is not None,
        keepalive_killed=killed,
        confv_rearmed=confv is not None,
        infra_latency_s=infra,
    )
    return finish(ctx, infra_latency_s=infra)
