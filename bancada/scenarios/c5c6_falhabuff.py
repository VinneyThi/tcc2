"""C5 + C6 - os dois lados de `flagFalhaBuff`.

`flagFalhaBuff` so e armado num lugar: o ramo R1 de do_sendRenv, quando o buff
tem exatamente 1 item e nem `flagConfV` nem `flagEnvioRapido` estao ligados
(main.cpp:455-458). Ele vira 2 (`EvitaEnvioVazio - 1`), e o frame sai CONFIRMADO.

A partir dai o caminho se bifurca, e este cenario exercita os dois:

* **C5 (com ACK)** -> ramo A3: `flagFalhaBuff--` (main.cpp:481). Se `auxAtraso >= 5`
  e o contador chegou a zero, vai para A3a (`**SETCONF**` + recarga do buff +
  `flagEnvioRapido = 1`); senao, A3b, que e mudo. Oportunistico: nao ha o que
  fazer no gateway, so esperar a condicao acontecer com o link no ar.
* **C6 (sem ACK)** -> ramo N3 (main.cpp:583): NAO reexamina o buff nem recarrega
  nada -- so troca o mecanismo de recuperacao para `flagConfV = 3`. Ou seja,
  **uma unica tentativa sem ACK ja abandona a recuperacao por "falha de buff"**.
  Esse e o achado que o cenario documenta.
"""

from __future__ import annotations

from hpkg.runner import RunContext, finish

from ._common import boot_and_join, prefer_ack_only, summarize

NAME = "c5c6_falhabuff"
DESCRIPTION = "flagFalhaBuff com ACK (A3a/A3b) e sem ACK (N3)"
ESTIMATE_MIN = 14
# Ramos de tcc2() que este cenario existe para exercitar.
TARGET_BRANCHES = ["N3"]


def run(ctx: RunContext) -> dict:
    if not boot_and_join(ctx):
        return summarize(ctx, aborted="sem join OTAA")

    mode = prefer_ack_only(ctx)

    # --- C5: esperar flagFalhaBuff aparecer com o link no ar ------------
    ctx.log("C5: esperando o ramo R1 de do_sendRenv armar flagFalhaBuff (link no ar)")
    armed = ctx.wait("falhabuff_2", timeout=600, note="FlagFalhaBuff 2 no cabecalho")
    c5_ok = armed is not None
    if c5_ok:
        ctx.wait_count("ack", 2, 240, label="ACKs decrementando flagFalhaBuff")
    else:
        ctx.log("  R1 nao disparou; o buff nunca ficou com exatamente 1 item sem flags")

    # --- C6: rearmar e negar o ACK --------------------------------------
    ctx.log("C6: esperando flagFalhaBuff rearmar para negar o ACK")
    armed2 = ctx.wait("falhabuff_2", timeout=600, note="rearme de FlagFalhaBuff")
    c6_ok = False
    if armed2 is not None:
        ctx.gateway_down(mode)
        nack = ctx.wait("nack", timeout=300, note="ramo N3")
        c6_ok = nack is not None
        # N3 troca para flagConfV = 3; confirmar no cabecalho seguinte
        ctx.wait("confv_3", timeout=240, note="N3 trocou para flagConfV = 3")
        ctx.gateway_up(mode)
    else:
        ctx.log("  flagFalhaBuff nao rearmou dentro do tempo")

    if ctx.gw is not None:
        ctx.gw.restore()
    ctx.wait_count("gps_point", 4, 4 * ctx.gps_period * 2, label="pontos finais")

    summarize(ctx, mode=mode, c5_armed=c5_ok, c6_nack=c6_ok)
    return finish(ctx)
