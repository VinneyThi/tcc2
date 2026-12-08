"""C3 - glitch de um ciclo so, com backlog baixo.

Alvo: a cadeia N4 -> A4a -> A4a -> A4bii, ou seja, a contagem regressiva de
`flagConfV` de 3 ate 1 acontecendo INTEIRA com ACK e com `auxAtraso <= 5`.

Por que e o cenario mais fragil da matriz: `flagConfV` so e armado em situacoes
que normalmente ja acumularam backlog, e `A4bii` exige justamente o contrario --
`auxAtraso <= 5` no momento em que `flagConfV` chega a 1 (main.cpp:530). A
janela e estreita, por isso o glitch e curto e disparado cedo, e o cenario
repete `ATTEMPTS` vezes: conte com ~50% de sucesso por tentativa.

Usa ACK-ONLY quando disponivel: um bloqueio de downlink de poucos segundos e
muito mais preciso que parar e subir o servico inteiro, e mantem o uplink
registrado na TTN durante a falha.
"""

from __future__ import annotations

import time

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, prefer_ack_only, summarize

NAME = "c3_glitch"
DESCRIPTION = "Glitch de 1 ciclo com backlog baixo (ramos N4, A4a e A4bii)"
ESTIMATE_MIN = 15
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = ["N4", "A4a", "A4bii"]

ATTEMPTS = 3
GLITCH_S = 12.0


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    mode = prefer_ack_only(ctx)
    results = []

    for attempt in range(ATTEMPTS):
        ctx.log(f"tentativa {attempt + 1}/{ATTEMPTS}")
        # esperar uma janela de backlog baixo: A4bii exige auxAtraso <= 5
        atraso = None
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            atraso = ctx.current_atraso(timeout=90)
            if atraso is not None and atraso <= 3:
                break
        if atraso is None or atraso > 3:
            ctx.log(f"  backlog alto demais (auxAtraso={atraso}); pulando a tentativa")
            results.append({"attempt": attempt, "skipped": True, "atraso": atraso})
            continue

        ctx.wait("txstart", timeout=60, note="glitch alinhado a uma TX")
        ctx.gateway_down(mode)
        time.sleep(GLITCH_S)
        ctx.gateway_up(mode, wait_evidence=False)
        ctx.timeline.mark("glitch_done", attempt=attempt, atraso=atraso)

        # a contagem de flagConfV 3->2->1 precisa de tres ACKs seguidos
        acks = ctx.wait_count("ack", 4, 300, label="ACKs pos-glitch")
        results.append(
            {"attempt": attempt, "skipped": False, "atraso": atraso, "acks": acks}
        )

    if ctx.gw is not None:
        ctx.gw.restore()
    ctx.wait_count("gps_point", 4, 4 * ctx.gps_period * 2, label="pontos finais")

    summarize(ctx, mode=mode, attempts=results)
    return finish(ctx)
