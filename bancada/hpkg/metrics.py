"""Metricas e criterios de aprovacao.

Regra que governa este modulo: `auxAtraso` entra como comportamento observado,
NUNCA como criterio de aprovacao. Ele e auto-reportado pelo sujeito do teste e
volta a ~0 mesmo que nada chegue, porque setPTRconfirmado() avanca o ponteiro de
confirmados em 5 no instante do ACK, antes de os 5 pontos terem sido
retransmitidos (main.cpp:265-280, chamado junto de carregaBUFF em :695-704 e
:753-765). O oraculo e a intersecao entre ids gerados e ids recebidos na TTN.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from .align import STATUS_DELIVERED, STATUS_GHOST, STATUS_LOST, AlignResult
from .branches import ALL_TCC2_BRANCHES, UNREACHABLE_NOTE
from .oracle import GroundTruth
from .txn import ParseResult


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    critical: bool = True

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Metrics:
    values: dict[str, Any] = field(default_factory=dict)
    checks: list[Check] = field(default_factory=list)
    series: dict[str, list] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks if c.critical)

    def add(self, name: str, passed: bool, detail: str, critical: bool = True) -> None:
        self.checks.append(Check(name, passed, detail, critical))

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "values": self.values,
            "checks": [c.to_dict() for c in self.checks],
        }


def _pct(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def compute(
    parse: ParseResult,
    alignment: AlignResult,
    gt: GroundTruth,
    *,
    scenario: str = "",
    heap_floor: int = 40000,
    stall_timeout_s: float = 120.0,
    outage_recall_threshold: float = 0.60,
    outage_window: Optional[tuple[float, float]] = None,
    infra_latency_s: Optional[float] = None,
    gateway_actions: Optional[list[dict]] = None,
    target_branches: Optional[list[str]] = None,
) -> Metrics:
    m = Metrics()
    v = m.values

    # -- saude do parser -------------------------------------------------
    v["lines_unlexed"] = len(parse.unlexed)
    v["crosscheck_failures"] = len(parse.crosscheck_failures)
    m.add(
        "parser: 0 linhas nao lexadas",
        len(parse.unlexed) == 0,
        f"{len(parse.unlexed)} trechos nao reconhecidos "
        f"(uma linha perdida no host e indetectavel e envenena a maquina de estados)",
    )
    m.add(
        "parser: 0 divergencias de ramo",
        len(parse.crosscheck_failures) == 0,
        f"{len(parse.crosscheck_failures)} transacoes em que o ramo calculado nao "
        f"bate com os prints observados",
    )

    # -- transacoes ------------------------------------------------------
    txns = parse.transactions
    real = parse.real_transactions
    v["txn_total"] = len(txns)
    v["txn_real"] = len(real)
    v["txn_synthetic"] = len(txns) - len(real)
    v["synthetic_fraction"] = _pct(len(txns) - len(real), len(txns))

    tx_starts = sum(t.tx_starts for t in txns)
    v["ev_txstart_total"] = tx_starts
    # None, nao 0: sem nenhum EV_TXSTART na captura a razao nao existe, e
    # exibir 0.0 se leria como "nenhuma retransmissao", que e o oposto.
    v["radio_amplification"] = (
        round(tx_starts / len(real), 3) if (real and tx_starts) else None
    )
    v["txn_no_footer"] = sum(1 for t in txns if not t.footer_present)
    # FIX_CANIBALIZACAO: quantas vezes o dreno cedeu a vez a um ponto novo.
    # 0 com backlog alto significa que a correcao nao esta no binario.
    v["fresh_interleaves"] = parse.counters.get("INTERCALA_FRESCO", 0)
    # FIX_CONFIRMACAO_HONESTA: avancos do ponteiro de confirmados.
    # conf_nack > 0 prova que o ramo N5 parou de confirmar em cima de falha.
    v["conf_ack_events"] = parse.counters.get("CONF_ACK", 0)
    v["conf_nack_skipped"] = parse.counters.get("CONF_NACK", 0)
    # Ponteiros separados: quantos avancos de entrega, quantas rebobinagens do
    # cursor, e a evolucao do gap "gerado mas nao confirmado entregue".
    v["conf_events"] = parse.counters.get("CONF", 0)
    v["conf_rewinds"] = parse.counters.get("CONF_REBOBINA", 0)
    # FIX_JANELA_CONFIRMACAO: quantas vezes a janela foi (re)armada. Zero
    # durante um dreno longo significa que a confirmacao em janela -- a
    # essencia do algoritmo -- nao esta operando.
    v["janela_rearms"] = parse.counters.get("JANELA_CONF", 0)
    _confs = [
        (t.ts_host, t.fields.get("gap"))
        for t in getattr(parse, "conf_tokens", [])
    ]
    if _confs:
        m.series["gap_nao_entregue"] = _confs
        gaps = [g for _, g in _confs if g is not None]
        if gaps:
            v["gap_max"] = max(gaps)
            v["gap_final"] = gaps[-1]

    # -- cobertura de ramos ----------------------------------------------
    seen_branches = {t.branch for t in txns if t.branch}
    v["branches_seen"] = sorted(seen_branches)
    v["branches_missing"] = sorted(set(ALL_TCC2_BRANCHES) - seen_branches)
    v["branch_coverage"] = _pct(len(seen_branches), len(ALL_TCC2_BRANCHES))
    v["branch_histogram"] = {
        b: sum(1 for t in txns if t.branch == b) for b in sorted(seen_branches)
    }
    v["unreachable_notes"] = UNREACHABLE_NOTE

    # Um cenario de cobertura so cumpriu seu papel se o ramo que ele existe para
    # exercitar realmente apareceu. Sem isto, um cenario que roda limpo mas nao
    # provoca nada e reportado como APROVADO -- foi o que aconteceu com o
    # c3_glitch, que passou com a mesma cobertura do baseline.
    if target_branches:
        v["target_branches"] = list(target_branches)
        hit = [b for b in target_branches if b in seen_branches]
        v["target_branches_hit"] = hit
        missed = [b for b in target_branches if b not in seen_branches]
        m.add(
            f"ramo-alvo exercitado ({'/'.join(target_branches)})",
            bool(hit),
            f"atingidos: {hit or 'NENHUM'}"
            + (f"; nao atingidos: {missed}" if missed else ""),
        )

    # -- entrega ---------------------------------------------------------
    delivered = alignment.delivered
    lost = alignment.lost
    ghosts = alignment.ghosts

    # Sem uplink nenhum na janela nao da para distinguir "o algoritmo perdeu
    # tudo" de "nao ha dado da TTN". Tratar as duas coisas igual produziria um
    # perfil de perda de 100% que parece achado e nao e.
    n_ttn = len(delivered) + len(ghosts)
    v["ttn_uplinks_total"] = n_ttn
    has_ttn = n_ttn > 0
    v["ttn_data_available"] = has_ttn
    if not has_ttn:
        v["ttn_note"] = (
            "nenhum uplink da TTN nesta janela: as metricas de entrega, DR e "
            "airtime nao sao interpretaveis. Causas usuais: Storage Integration "
            "desabilitada (ela nao faz backfill), chave sem 'Read application "
            "traffic', ou o run inteiro decorreu com o gateway fora."
        )
    v["uplinks_delivered"] = len(delivered)
    v["uplinks_lost"] = len(lost)
    v["uplinks_ghost"] = len(ghosts)
    v["fcnt_gaps"] = alignment.fcnt_gaps
    v["fcnt_gap_count"] = sum(b - a + 1 for a, b in alignment.fcnt_gaps)
    v["fcnt_resets"] = alignment.fcnt_resets
    v["duplicates_real"] = alignment.duplicates_real
    v["duplicates_expected_count"] = len(alignment.duplicates_expected)

    ids_generated = gt.ids
    ids_on_ttn = {p.id for p in delivered if p.id is not None}
    v["ids_generated"] = len(ids_generated)
    v["ids_on_ttn"] = len(ids_on_ttn & ids_generated)
    v["recall"] = _pct(len(ids_on_ttn & ids_generated), len(ids_generated))
    v["ids_missing"] = sorted(ids_generated - ids_on_ttn)

    # -- perfil de perda posicional --------------------------------------
    # Hipotese a testar: o modo "centopeia" (LoadBuffBigEnd puxa 2 do topo +
    # 3 da base, main.cpp:159-210) avanca pelas duas pontas e abandona o miolo.
    # Um bojo central neste histograma e a evidencia disso.
    if gt.order and has_ttn:
        n = len(gt.order)
        buckets = [0] * 10
        totals = [0] * 10
        for pos, pid in enumerate(gt.order):
            b = min(9, pos * 10 // n)
            totals[b] += 1
            if pid not in ids_on_ttn:
                buckets[b] += 1
        v["loss_by_decile"] = [
            {"decile": i, "generated": totals[i], "lost": buckets[i],
             "loss_rate": _pct(buckets[i], totals[i])}
            for i in range(10)
        ]
        mid = sum(buckets[3:7])
        edges = sum(buckets[:3]) + sum(buckets[7:])
        v["centopeia_middle_bias"] = round(mid / edges, 3) if edges else None

    # -- latencia de entrega ---------------------------------------------
    lat_new, lat_retx = [], []
    for p in delivered:
        if p.ts_host is None or not p.received_at:
            continue
        # latencia relativa: instante da decisao de envio -> recepcao na TTN
        ts = _iso(p.received_at)
        if ts is None:
            continue
        (lat_new if p.payload_len == 14 else lat_retx).append(p)
    v["delivered_new"] = len(lat_new)
    v["delivered_retx"] = len(lat_retx)
    v["retx_efficiency"] = (
        _pct(len({p.id for p in lat_retx}), len(lat_retx)) if lat_retx else None
    )

    # -- escada de DR -----------------------------------------------------
    # A escada de retentativa do LMIC BAIXA o DR (lmic.c:1613, DRADJUST).
    # LMIC_setAdrMode(0) NAO impede a recuperacao: ele so limpa o bit ADR do
    # uplink (lmic.c:1380). O handler de LinkADRReq chama setDrTxpow(DRCHG_NWKCMD,
    # ...) incondicionalmente (lmic.c:589-592), entao a REDE pode subir o DR de
    # volta a qualquer momento. Por isso medimos degradacoes e recuperacoes
    # separadamente, em vez de afirmar que o SF fica preso.
    sfs = [(p.received_at, p.sf) for p in delivered if p.sf is not None]
    m.series["sf"] = sfs
    if sfs:
        seq = [s for _, s in sfs]
        v["sf_first"] = seq[0]
        v["sf_last"] = seq[-1]
        v["sf_min"] = min(seq)
        v["sf_max"] = max(seq)
        v["sf_histogram"] = dict(sorted(collections.Counter(seq).items()))
        v["sf_degradations"] = sum(1 for a, b in zip(seq, seq[1:]) if b > a)
        v["sf_recoveries"] = sum(1 for a, b in zip(seq, seq[1:]) if b < a)
        v["sf_configured"] = 9  # LMIC_setDrTxpow(DR_SF9, 14) em main.cpp:851
        v["sf_matches_config"] = 9 in v["sf_histogram"]
    v["airtime_total_s"] = round(
        sum(p.airtime_s for p in delivered if p.airtime_s), 3
    )
    # FUP da TTN comunitaria: 30 s de uplink por dispositivo por dia.
    v["airtime_fup_fraction"] = round(v["airtime_total_s"] / 30.0, 3)

    # -- gateways ---------------------------------------------------------
    gws = sorted({g for p in delivered for g in p.gateways})
    v["gateways"] = gws
    if has_ttn:
        m.add(
            "exatamente 1 gateway ouvindo o dispositivo",
            len(gws) == 1,
            f"gateways vistos: {gws}. Com mais de um, parar o Pi nao cria apagao "
            f"nenhum e T1/T2 nao acontecem - a campanha e invalida.",
            critical=(scenario in ("c0_baseline", "")),
        )
    else:
        m.add(
            "dados da TTN disponiveis",
            False,
            v.get("ttn_note", "sem uplinks na janela"),
            critical=(scenario not in ("capture", "replay_sim", "")),
        )

    # -- memoria ----------------------------------------------------------
    heaps = [(p.ts_host, p.heap_free) for p in parse.gps_points if p.heap_free]
    m.series["heap"] = heaps
    if heaps:
        v["heap_min"] = min(h for _, h in heaps)
        v["heap_first"] = heaps[0][1]
        v["heap_last"] = heaps[-1][1]
        m.add(
            f"heap nunca abaixo de {heap_floor} B",
            v["heap_min"] >= heap_floor,
            f"minimo observado: {v['heap_min']} B",
        )
    # liberarConfirmados() so libera algo depois do 1o ciclo BigEnd
    # (posLimite parte de posStartBigEndConf, fila1.cpp:353-373)
    first_bigend = next(
        (t.ts_host for t in txns if "LOADBUFF_BIGEND1" in t.marks), None
    )
    v["first_bigend_ts"] = first_bigend

    # -- reset / travamento ------------------------------------------------
    v["sessions"] = len(parse.sessions)
    v["boots"] = sum(1 for s in parse.sessions if s.boot_line)
    m.add(
        "nenhum reset da placa durante o run",
        len(parse.sessions) <= 1,
        f"{len(parse.sessions)} sessoes detectadas (cada boot reinicia o id em 0 "
        f"e apaga o backup, que so existe em RAM)",
    )

    ticks = [t.ticks for t in txns if t.ticks is not None]
    backwards = sum(1 for a, b in zip(ticks, ticks[1:]) if b < a)
    v["ticks_backwards"] = backwards

    stalls = _find_stalls(txns, stall_timeout_s)
    v["stalls"] = stalls
    m.add(
        f"sem travamento (> {stall_timeout_s:.0f}s sem TX)",
        not stalls,
        f"{len(stalls)} janelas de silencio: {stalls[:5]}",
    )

    # -- especificos de cenario -------------------------------------------
    if outage_window is not None:
        t_start, t_end = outage_window
        outage_ids = [
            p.id for p in parse.gps_points if p.id is not None and t_start <= p.ts_host <= t_end
        ]
        got = len([i for i in outage_ids if i in ids_on_ttn])
        v["outage_ids_generated"] = len(outage_ids)
        v["outage_ids_recovered"] = got
        v["outage_recall"] = _pct(got, len(outage_ids))
        m.add(
            f"recall do apagao >= {outage_recall_threshold:.2f}",
            has_ttn and v["outage_recall"] >= outage_recall_threshold,
            f"{got}/{len(outage_ids)} pontos do apagao chegaram na TTN "
            f"(limiar declarado ANTES do run)"
            + ("" if has_ttn else " - SEM DADOS DA TTN, criterio nao avaliavel"),
        )
        # canibalizacao: pontos NOVOS gerados apos o restore que se perderam
        post = [
            p.id for p in parse.gps_points if p.id is not None and p.ts_host > t_end
        ]
        post_lost = [i for i in post if i not in ids_on_ttn]
        v["post_restore_generated"] = len(post)
        v["post_restore_lost"] = len(post_lost)
        m.add(
            "recuperacao nao canibaliza o fluxo em tempo real",
            not post_lost,
            f"{len(post_lost)} pontos gerados APOS o restore se perderam - a "
            f"drenagem do backlog esta comendo o tempo real",
            critical=False,
        )

    if infra_latency_s is not None:
        v["infra_latency_s"] = infra_latency_s
    if gateway_actions:
        v["gateway_actions"] = gateway_actions
        v["gateway_drops"] = sum(
            1 for a in gateway_actions if a.get("what") in ("total_stop", "ack_only_block")
        )

    # -- comportamento observado (nao e criterio) --------------------------
    atrasos = [
        (t.ts_host, t.header.aux_atraso) for t in txns if t.header is not None
    ]
    m.series["aux_atraso"] = atrasos
    if atrasos:
        v["aux_atraso_max"] = max(a for _, a in atrasos)
        v["aux_atraso_final"] = atrasos[-1][1]
        v["aux_atraso_note"] = (
            "observado, nao e criterio de aprovacao: setPTRconfirmado avanca os "
            "confirmados no instante do ACK, antes da retransmissao acontecer "
            "(main.cpp:265-280)"
        )
    return m


def _iso(s: str) -> Optional[datetime]:
    from .ttn_storage import _parse_ts

    return _parse_ts(s)


def _find_stalls(txns, timeout_s: float) -> list[dict]:
    """Janelas em que nao houve nenhuma transacao por mais de `timeout_s`."""
    out = []
    prev = None
    for t in txns:
        if prev is not None and t.ts_host - prev > timeout_s:
            out.append({"from": round(prev, 1), "to": round(t.ts_host, 1),
                        "gap_s": round(t.ts_host - prev, 1)})
        prev = t.ts_host
    return out
