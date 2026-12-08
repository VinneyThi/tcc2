"""Alinhamento serial x TTN.

O `id` do payload NAO e chave unica: e o ponto inteiro do algoritmo que o mesmo
id saia uma vez por do_send (14 B) e de novo por do_sendRenv (13 B). Indexar por
id colide em toda retransmissao bem-sucedida.

O que funciona e **alinhamento preservando ordem**. Dentro de uma sessao (mesmo
DevAddr), a sequencia de uplinks da TTN ordenada por f_cnt mapeia 1:1 e em ordem
para a sequencia de envios logicos reais do serial. As ancoras sao a tripla
(tamanho, byte11, id), e o alinhamento e um diff (difflib) sobre elas.

Duas assimetrias estruturais a respeitar:

* `N_ttn <= N_txcomplete <= N_txstart`. As ate 8 retentativas de um confirmado
  sem ACK reusam o mesmo FCnt (lmic.c:1385-1387), entao a TTN as descarta como
  replay: viram no MAXIMO 1 uplink. Contar EV_TXSTART entre dois EV_TXCOMPLETE
  da o txCnt real medido.
* Transacoes sinteticas (guarda anti-duplicado, main.cpp:295-304) nao tem TX de
  radio nenhuma e sao excluidas do alinhamento por construcao.

Sinal independente e barato: **buracos no f_cnt**. O f_cnt e gerado no
dispositivo e so avanca em transmissao logica nova, entao um salto na sequencia
recebida pela TTN conta uplinks perdidos sem depender do alinhamento.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from .txn import SendDecision, Transaction

STATUS_DELIVERED = "delivered"
STATUS_LOST = "lost"
STATUS_GHOST = "ghost"  # na TTN sem envio correspondente no serial


@dataclass
class Pairing:
    status: str
    serial_index: Optional[int]
    ttn_index: Optional[int]
    id: Optional[int]
    payload_len: Optional[int]
    byte11: Optional[int]
    kind: Optional[str]
    branch: Optional[str]
    f_cnt: Optional[int] = None
    received_at: Optional[str] = None
    sf: Optional[int] = None
    airtime_s: Optional[float] = None
    gateways: list[str] = field(default_factory=list)
    tx_starts: Optional[int] = None
    ts_host: Optional[float] = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class AlignResult:
    pairings: list[Pairing] = field(default_factory=list)
    fcnt_gaps: list[tuple[int, int]] = field(default_factory=list)
    fcnt_resets: int = 0
    dev_addrs: list[str] = field(default_factory=list)
    duplicates_real: list[dict] = field(default_factory=list)
    duplicates_expected: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def delivered(self) -> list[Pairing]:
        return [p for p in self.pairings if p.status == STATUS_DELIVERED]

    @property
    def lost(self) -> list[Pairing]:
        return [p for p in self.pairings if p.status == STATUS_LOST]

    @property
    def ghosts(self) -> list[Pairing]:
        return [p for p in self.pairings if p.status == STATUS_GHOST]


def sendable_transactions(txns: Iterable[Transaction]) -> list[Transaction]:
    """So as transacoes que realmente foram ao radio.

    Exclui sinteticas, blocos abortados por OP_TXRXPEND e do_sendRenv que
    desistiu com o buff vazio (main.cpp:412-418).
    """
    out = []
    for t in txns:
        if t.synthetic or t.send is None:
            continue
        s = t.send
        if s.op_txrxpend or s.aborted_empty_buff:
            continue
        out.append(t)
    return out


def _fcnt_analysis(uplinks: list) -> tuple[list[tuple[int, int]], int]:
    """Buracos e reinicios na sequencia de f_cnt."""
    gaps: list[tuple[int, int]] = []
    resets = 0
    prev: Optional[int] = None
    for up in uplinks:
        fc = up.f_cnt
        if fc is None:
            continue
        if prev is not None:
            if fc < prev:
                resets += 1  # sessao nova (join) -- f_cnt reinicia em 0
            elif fc > prev + 1:
                gaps.append((prev + 1, fc - 1))
        prev = fc
    return gaps, resets


def _duplicates(uplinks: list) -> tuple[list[dict], list[dict]]:
    """Separa duplicatas reais das esperadas pelo algoritmo.

    Mesmo id com TAMANHOS diferentes (14 e 13) e o algoritmo funcionando: o
    ponto foi enviado em tempo real e depois retransmitido do backlog.
    Mesmo id com o MESMO tamanho e duplicata de verdade.
    """
    seen: dict[tuple, list] = {}
    for i, up in enumerate(uplinks):
        if up.payload is None:
            continue
        seen.setdefault((up.payload.id, len(up.payload.raw)), []).append(i)

    real: list[dict] = []
    for (pid, ln), idxs in seen.items():
        if len(idxs) > 1:
            real.append({"id": pid, "len": ln, "count": len(idxs), "indexes": idxs})

    by_id: dict[int, set[int]] = {}
    for (pid, ln), idxs in seen.items():
        by_id.setdefault(pid, set()).add(ln)
    expected = [
        {"id": pid, "lens": sorted(lens)} for pid, lens in by_id.items() if len(lens) > 1
    ]
    return real, expected


def align(
    txns: Iterable[Transaction],
    uplinks: list,
    dev_addr: Optional[Any] = None,
) -> AlignResult:
    """Casa envios do serial com uplinks da TTN preservando a ordem."""
    res = AlignResult()

    ups = list(uplinks)
    # dev_addr pode ser um unico DevAddr ou varios: um re-join no meio do run
    # cria uma sessao nova sem reiniciar a placa, e os uplinks das duas sessoes
    # pertencem ao MESMO run.
    wanted = set()
    if dev_addr:
        if isinstance(dev_addr, str):
            wanted = {dev_addr.upper()}
        else:
            wanted = {str(d).upper() for d in dev_addr if d}
    if wanted:
        filtered = [u for u in ups if (u.dev_addr or "").upper() in wanted]
        dropped = len(ups) - len(filtered)
        if filtered:
            ups = filtered
            if dropped:
                res.notes.append(
                    f"{dropped} uplinks descartados por pertencerem a sessoes "
                    f"fora deste run (DevAddrs mantidos: {sorted(wanted)})"
                )
        else:
            res.notes.append(
                f"nenhum uplink com dev_addr em {sorted(wanted)}; usando todos os "
                f"uplinks da janela (a particao por sessao ficou fraca)"
            )
    res.dev_addrs = sorted({u.dev_addr for u in ups if u.dev_addr})
    if len(res.dev_addrs) > 1:
        res.notes.append(
            f"{len(res.dev_addrs)} DevAddrs distintos na janela: {res.dev_addrs}. "
            f"Isso indica mais de uma sessao OTAA -- filtre por sessao."
        )

    ups.sort(key=lambda u: (u.received_at or "", u.f_cnt if u.f_cnt is not None else 0))

    sends = sendable_transactions(txns)
    ser_anchors: list[tuple] = []
    for t in sends:
        a = t.send.anchor if t.send else None
        ser_anchors.append(a if a is not None else ("?",))

    ttn_anchors: list[tuple] = []
    for u in ups:
        a = u.anchor
        ttn_anchors.append(a if a is not None else ("?",))

    sm = difflib.SequenceMatcher(None, ser_anchors, ttn_anchors, autojunk=False)

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                res.pairings.append(_pair_delivered(sends[i1 + k], i1 + k, ups[j1 + k], j1 + k))
        elif tag == "delete":
            for i in range(i1, i2):
                res.pairings.append(_pair_lost(sends[i], i))
        elif tag == "insert":
            for j in range(j1, j2):
                res.pairings.append(_pair_ghost(ups[j], j))
        elif tag == "replace":
            # Trecho divergente. Em vez de declarar perda em massa por um
            # desalinhamento local, tenta casar dentro da janela em duas
            # passadas: primeiro pela ancora inteira (len, byte11, id), depois
            # so pelo id. Sobras viram perda (lado serial) ou fantasma (lado TTN).
            avail = list(range(j1, j2))
            pending = list(range(i1, i2))
            matched: dict[int, tuple[int, str]] = {}

            for key in ("anchor", "id"):
                still: list[int] = []
                for i in pending:
                    s = sends[i]
                    sa = s.send.anchor if s.send else None
                    sid = s.send.id if s.send else None
                    hit = None
                    for j in avail:
                        p = ups[j].payload
                        if p is None:
                            continue
                        if key == "anchor" and sa is not None and p.anchor == sa:
                            hit = j
                            break
                        if key == "id" and sid is not None and p.id == sid:
                            hit = j
                            break
                    if hit is None:
                        still.append(i)
                    else:
                        avail.remove(hit)
                        matched[i] = (hit, key)
                pending = still

            for i in range(i1, i2):
                if i in matched:
                    j, key = matched[i]
                    p = _pair_delivered(sends[i], i, ups[j], j)
                    p.warnings.append(
                        f"casado por {key} dentro de um trecho divergente"
                    )
                    res.pairings.append(p)
                else:
                    res.pairings.append(_pair_lost(sends[i], i))
            for j in avail:
                res.pairings.append(_pair_ghost(ups[j], j))

    _reconcile(res, sends, ups)
    res.fcnt_gaps, res.fcnt_resets = _fcnt_analysis(ups)
    res.duplicates_real, res.duplicates_expected = _duplicates(ups)
    return res


# Janela de reconciliacao, medida em POSICOES DA LISTA JA ALINHADA -- nao em
# indices brutos. Indice serial e indice TTN derivam um do outro exatamente na
# medida em que uplinks se perdem (17 perdas = 17 de deriva), entao compara-los
# diretamente rejeitaria justamente os pares que se quer reconciliar. A posicao
# na lista de pareamentos ja e drift-corrected.
RECONCILE_WINDOW = 8


def _reconcile(res: AlignResult, sends: list, ups: list) -> None:
    """Recasa fantasmas com perdas que o diff separou em blocos distintos.

    O difflib as vezes emite um `delete` e um `insert` adjacentes em vez de um
    `replace`, o que produz um par "perdido + fantasma" que na verdade e um
    unico envio entregue. Esta passada corrige isso, mas so com ancora IDENTICA
    e dentro de uma janela curta -- nunca por aproximacao.
    """
    pos = {id(p): i for i, p in enumerate(res.pairings)}
    ghosts = [p for p in res.pairings if p.status == STATUS_GHOST]
    if not ghosts:
        return
    losts = [p for p in res.pairings if p.status == STATUS_LOST]
    if not losts:
        return

    by_anchor: dict[tuple, list[Pairing]] = {}
    for p in losts:
        if p.id is None:
            continue
        by_anchor.setdefault((p.payload_len, p.byte11, p.id), []).append(p)

    merged = 0
    for g in ghosts:
        if g.id is None or g.ttn_index is None:
            continue
        cands = by_anchor.get((g.payload_len, g.byte11, g.id))
        if not cands:
            continue
        gp = pos[id(g)]
        best = min(cands, key=lambda p: abs(pos[id(p)] - gp))
        if abs(pos[id(best)] - gp) > RECONCILE_WINDOW:
            continue
        cands.remove(best)

        up = ups[g.ttn_index]
        best.status = STATUS_DELIVERED
        best.ttn_index = g.ttn_index
        best.f_cnt = up.f_cnt
        best.received_at = up.received_at
        best.sf = up.spreading_factor
        best.airtime_s = up.airtime_s
        best.gateways = list(up.gateways)
        best.warnings.append(
            "reconciliado: o diff separou este envio e seu uplink em blocos "
            "distintos, mas a ancora (tamanho, byte11, id) e identica"
        )
        res.pairings.remove(g)
        merged += 1

    if merged:
        res.notes.append(
            f"{merged} pares perdido/fantasma reconciliados por ancora identica"
        )


def _pair_delivered(t: Transaction, i: int, up, j: int) -> Pairing:
    s: SendDecision = t.send  # type: ignore[assignment]
    warns: list[str] = []
    if up.payload is not None:
        if len(up.payload.raw) != s.payload_len:
            warns.append(
                f"tamanho divergente: serial esperava {s.payload_len}B, "
                f"TTN trouxe {len(up.payload.raw)}B"
            )
        if up.payload.confirmed_flag != s.byte11:
            warns.append(
                f"byte11 divergente: serial {s.byte11}, TTN {up.payload.confirmed_flag}"
            )
        if s.id is not None and up.payload.id != s.id:
            warns.append(f"id divergente: serial {s.id}, TTN {up.payload.id}")
        from .protocol import consistency_warnings

        warns.extend(consistency_warnings(up.payload))
    # freq == 0 no serial significa que LMIC.freq ainda nao tinha sido definida
    # (acontece antes do join e em capturas de modo simulado); nao e divergencia.
    if s.freq and up.frequency is not None and s.freq != up.frequency:
        warns.append(f"frequencia divergente: serial {s.freq}, TTN {up.frequency}")

    return Pairing(
        status=STATUS_DELIVERED,
        serial_index=i,
        ttn_index=j,
        id=s.id,
        payload_len=s.payload_len,
        byte11=s.byte11,
        kind=s.kind,
        branch=s.branch,
        f_cnt=up.f_cnt,
        received_at=up.received_at,
        sf=up.spreading_factor,
        airtime_s=up.airtime_s,
        gateways=list(up.gateways),
        tx_starts=t.tx_starts,
        ts_host=s.ts_host,
        warnings=warns,
    )


def _pair_lost(t: Transaction, i: int) -> Pairing:
    s: SendDecision = t.send  # type: ignore[assignment]
    return Pairing(
        status=STATUS_LOST,
        serial_index=i,
        ttn_index=None,
        id=s.id,
        payload_len=s.payload_len,
        byte11=s.byte11,
        kind=s.kind,
        branch=s.branch,
        tx_starts=t.tx_starts,
        ts_host=s.ts_host,
    )


def _pair_ghost(up, j: int) -> Pairing:
    p = up.payload
    return Pairing(
        status=STATUS_GHOST,
        serial_index=None,
        ttn_index=j,
        id=p.id if p else None,
        payload_len=len(p.raw) if p else None,
        byte11=p.confirmed_flag if p else None,
        kind=p.kind if p else None,
        branch=None,
        f_cnt=up.f_cnt,
        received_at=up.received_at,
        sf=up.spreading_factor,
        airtime_s=up.airtime_s,
        gateways=list(up.gateways),
        warnings=["uplink na TTN sem envio correspondente no serial"],
    )
