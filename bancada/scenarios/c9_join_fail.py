"""C9 - boot com a rede fora.

Alvo: `EV_JOIN_FAILED` (main.cpp:756-758) e o comportamento do dispositivo antes
de qualquer sessao existir.

Detalhe que este cenario expoe: o `setup()` chama `do_send(&sendjob)`
(main.cpp:856) ANTES de haver fix de GPS, com `mydata` todo zerado. Como a
guarda anti-duplicado so age quando `idteste != 0` (main.cpp:295), ela e pulada
e o primeiro frame de dados e 14 bytes zerados -- lat -90, lon -180, id 0. Vale
verificar se ele aparece no storage assim que a rede volta.

Este e o unico cenario em que o gateway e derrubado ANTES de abrir a porta
serial, ja que a abertura reseta a placa e dispara o join.
"""

from __future__ import annotations

from hpkg.runner import RunContext, finish

from ._common import summarize

NAME = "c9_join_fail"
DESCRIPTION = "Boot com a rede fora: EV_JOIN_FAILED e recuperacao do join"
ESTIMATE_MIN = 10
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = []

# Marcado como True para o run.py derrubar o gateway antes de abrir a porta.
NEEDS_GATEWAY_DOWN_BEFORE_SERIAL = True


def run(ctx: RunContext) -> dict:
    # o gateway ja foi derrubado pelo run.py antes da abertura da porta
    assert ctx.tap is not None
    # assinatura aberta ANTES da fase de queda: e a unica forma de saber se
    # houve EV_JOINED em algum momento com o gateway fora, e nao apenas agora
    watch = ctx.tap.subscribe()

    ctx.wait("boot", timeout=60, note="reset da abertura da porta")
    failed = ctx.wait_count("join_failed", 2, 420, label="EV_JOIN_FAILED")

    joined_while_down = False
    while True:
        try:
            line = watch.get_nowait()
        except Exception:
            break
        if "EV_JOINED" in line.s:
            joined_while_down = True
    ctx.tap.unsubscribe(watch)

    if joined_while_down:
        ctx.log(
            "AVISO: houve EV_JOINED com o gateway derrubado -- outro gateway da "
            "rede publica esta ouvindo o dispositivo. A campanha e invalida."
        )

    infra = ctx.gateway_up("total", wait_evidence=False)
    joined = ctx.wait("joined", timeout=600, note="join apos a rede voltar")
    ctx.wait_count("gps_point", 6, 6 * ctx.gps_period * 2, label="pontos pos-join")

    summarize(
        ctx,
        join_failed_count=failed,
        joined_while_gateway_down=joined_while_down,
        joined_after_restore=joined is not None,
        infra_latency_s=infra,
    )
    return finish(ctx)
