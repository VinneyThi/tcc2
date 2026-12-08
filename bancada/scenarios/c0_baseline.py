"""C0 - baseline com o gateway no ar.

Duas funcoes, e a segunda e a mais importante:

1. valida a cadeia inteira (serial -> parser -> storage -> alinhamento) antes de
   gastar horas nos cenarios caros;
2. **conta quantos gateways ouvem o dispositivo.** A TTN e uma rede publica: se
   qualquer outro gateway no alcance receber os uplinks, parar o Raspberry NAO
   cria apagao nenhum e T1/T2 simplesmente nao acontecem. Este e o maior risco
   de validade da campanha, e por isso o criterio "exatamente 1 gateway" e
   critico neste cenario. Se falhar, a campanha inteira deve parar aqui.
"""

from __future__ import annotations

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, summarize

NAME = "c0_baseline"
DESCRIPTION = "20 min com o gateway no ar; valida a cadeia e conta gateways ouvindo"
ESTIMATE_MIN = 22
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = []

POINTS = 120  # ~20 min a 10 s/ponto


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    ctx.wait("ack", timeout=300, note="primeiro ACK - confirma o caminho de downlink")
    got = ctx.wait_count(
        "gps_point", POINTS, POINTS * ctx.gps_period * 1.6, label="pontos"
    )
    summarize(ctx, points=got)
    return finish(ctx)
