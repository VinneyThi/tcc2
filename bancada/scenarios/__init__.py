"""Registro de cenarios.

Ordem de execucao recomendada (e a que `run.py all` usa):

    c0_baseline -> c1_conf_cut -> c3_glitch -> c5c6_falhabuff -> c7_keepalive
    -> c4_recover -> t1_outage_drain -> t2_flaky_drain -> c9_join_fail

O motivo da ordem: T1/T2 degradam o DR ate SF12 e **nao existe caminho de
volta** dentro da sessao (ADR desligado em todo tcc2(), EV_LINK_DEAD e codigo
morto, e LMIC_setDrTxpow so roda no setup()). Rodar os micro-cenarios antes
evita contaminar todos eles com airtime de SF12. Entre grupos, o reset da placa
(fechar e reabrir a porta) restaura DR_SF9, zera o estado e da um DevAddr novo,
o que tambem deixa o particionamento por sessao limpo.
"""

from __future__ import annotations

from typing import Callable

from . import (
    c0_baseline,
    c1_conf_cut,
    c3_glitch,
    c4_recover,
    c5c6_falhabuff,
    c7_keepalive,
    c9_join_fail,
    t1_outage_drain,
    t2_flaky_drain,
)

MODULES = [
    c0_baseline,
    c1_conf_cut,
    c3_glitch,
    c5c6_falhabuff,
    c7_keepalive,
    c4_recover,
    t1_outage_drain,
    t2_flaky_drain,
    c9_join_fail,
]

REGISTRY: dict[str, Callable] = {m.NAME: m.run for m in MODULES}
DESCRIPTIONS: dict[str, str] = {m.NAME: m.DESCRIPTION for m in MODULES}
ESTIMATES: dict[str, int] = {m.NAME: getattr(m, "ESTIMATE_MIN", 0) for m in MODULES}
ORDER: list[str] = [m.NAME for m in MODULES]
TARGETS: dict[str, list[str]] = {
    m.NAME: list(getattr(m, "TARGET_BRANCHES", [])) for m in MODULES
}

# Cenarios que fazem parte da bateria obrigatoria pedida no plano.
MANDATORY = ["t1_outage_drain", "t2_flaky_drain"]
