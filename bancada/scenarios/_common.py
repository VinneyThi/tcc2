"""Utilidades compartilhadas pelos cenarios."""

from __future__ import annotations

import time

from hpkg.runner import RunContext

JOIN_TIMEOUT = 420.0  # OTAA em AU915 sub-banda 1 pode demorar varias tentativas


def boot_and_join(ctx: RunContext, *, require_join: bool = True) -> bool:
    """Espera o boot e o join OTAA. Retorna False se nao joinou."""
    ctx.wait("boot", timeout=60, note="reset provocado pela abertura da porta")
    line = ctx.wait("joined", timeout=JOIN_TIMEOUT, note="join OTAA")
    if line is None:
        if require_join:
            ctx.log(
                "ERRO: nao houve EV_JOINED. Verifique se o gateway esta no ar e se "
                "o Rx1 Delay do end-device na TTN e 5 s (o firmware forca "
                "LMIC.rxDelay=5 na mao; com outro valor todo ACK se perde)."
            )
        return False
    ctx.log("join OTAA concluido")
    return True


def prefer_ack_only(ctx: RunContext) -> str:
    """Escolhe o modo de falha: ACK-ONLY quando disponivel, senao TOTAL.

    ACK-ONLY e preferivel na matriz de cobertura porque o uplink continua sendo
    registrado na TTN -- ou seja, ha verdade dos DOIS lados durante a falha. No
    modo TOTAL a unica testemunha e o serial, que e o proprio sujeito do teste.
    """
    if ctx.gw is None:
        return "total"
    mode = ctx.gw.resolved_ack_only_mode()
    if mode == "iptables":
        return "ackonly"
    ctx.log(
        f"ACK-ONLY indisponivel (forwarder={ctx.gw.forwarder}, modo={mode}); "
        f"usando falha TOTAL. Durante a falha a TTN nao registra nada."
    )
    return "total"


def watch_for_stall(ctx: RunContext, seconds: float, budget_s: float) -> int:
    """Monitora silencio no serial durante `budget_s`. Retorna quantos travamentos viu."""
    deadline = time.monotonic() + budget_s
    stalls = 0
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if ctx.watchdog(min(seconds, remaining)):
            stalls += 1
    return stalls


def summarize(ctx: RunContext, **kw) -> dict:
    out = {"scenario": ctx.scenario, **kw}
    ctx.extra.update(out)
    return out
