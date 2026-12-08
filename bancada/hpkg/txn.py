"""Reconstrucao das transacoes logicas a partir do fluxo de tokens.

Uma "transacao" e um ciclo completo da maquina de envio:

    decisao (do_send | do_sendRenv)  ->  N x EV_TXSTART  ->  EV_TXCOMPLETE

Tres armadilhas que este modulo trata explicitamente:

1. **EV_TXCOMPLETE sintetico.** A guarda anti-duplicado (main.cpp:295-304)
   chama onEvent(EV_TXCOMPLETE) direto, sem passar pelo radio, e reagenda
   do_send para +1s. Como mydata so muda a cada 10s, isso se repete ~8-9x por
   ponto de GPS. Cada repeticao roda tcc2() inteiro com LMIC.txrxFlags
   ESTAGNADO da transacao real anterior. Marcamos synthetic=True: as metricas
   tem que separar as duas populacoes.

2. **O ramo A4a nao tem rodape.** main.cpp:500-506 faz `return` antes dos
   `*****Delay***`. Fechar a transacao no rodape engoliria a proxima, entao o
   bloco tambem fecha ao ver o inicio de um bloco novo.

3. **N_ttn <= N_txcomplete <= N_txstart.** As ate 8 retentativas de um
   confirmado sem ACK (TXCONF_ATTEMPTS, lmic.h:126) reusam o mesmo FCnt
   (lmic.c:1385-1387), entao geram varios EV_TXSTART, um unico EV_TXCOMPLETE e
   no maximo um uplink na TTN. Contar EV_TXSTART entre dois EV_TXCOMPLETE da o
   txCnt real medido, sem instrumentacao.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from .branches import (
    Tcc2Header,
    classify_do_send_observed,
    classify_do_sendrenv_retro,
    crosscheck_tcc2,
    decide_tcc2,
)
from .lexer import Token

# Tokens que abrem um bloco novo -- usados para fechar o bloco anterior mesmo
# quando ele nao emitiu o rodape esperado.
BLOCK_STARTERS = {"DO_SEND", "DO_SENDRENV", "EV_TXCOMPLETE", "DUP_GUARD"}

# Marcadores de ramo que interessam ao cross-check.
BRANCH_MARKS = {
    "SETCONF_KEEPALIVE",
    "ENVIO_RAPIDO_INUTIL_KA",
    "ENVIO_RAPIDO_INUTIL",
    "ANTES_REMOVE",
    "DEPOIS_REMOVE",
    "SETPTRCONFIRMADO",
    "VOLTA_NORMAL",
    "SETCONF",
    "TAM_BUFF_RECARGA",
    "ANTE_VENTO",
    "VOLTA_MEMO_VENTO",
    "ATRASSO_5",
    "KEEPALIVE_NACK_MARK",
    "TAM_BUFF_CARGA_BACKUP",
    "TAM_DO_BUFF",
    "ENVIO_NORMAL_DEFAULT",
    "FLAGCONFV_MARK",
    "LOADBUFF_LOWEND1",
    "LOADBUFF_LOWEND2",
    "LOADBUFF_BIGEND1",
    "LOADBUFF_BIGEND2",
    "ENVIO_PADRAO",
    "SOLICITA_CONF_A",
    "SOLICITA_CONF_B",
}


@dataclass
class SendDecision:
    """Bloco de do_send() ou do_sendRenv()."""

    kind: str  # "do_send" | "do_sendRenv"
    line_no: int
    ts_host: float
    ts_utc: str
    id: Optional[int] = None
    cont_envio: Optional[int] = None
    freq: Optional[int] = None
    buff_after_remove: Optional[int] = None  # so em do_sendRenv (main.cpp:276)
    branch: Optional[str] = None
    marks: set[str] = field(default_factory=set)
    op_txrxpend: bool = False
    aborted_empty_buff: bool = False  # do_sendRenv com buff vazio (main.cpp:242)
    id_inferred: bool = False  # id veio do ultimo "Valor id decode", nao de print proprio

    @property
    def payload_len(self) -> int:
        """14 = mydata (do_send), 13 = myaux (do_sendRenv)."""
        return 14 if self.kind == "do_send" else 13

    @property
    def byte11(self) -> int:
        """Valor esperado do byte 11 do payload, derivado do ramo.

        do_send: 0 so no ramo S_A (main.cpp:329); 1 em S_B/S_C/S_D.
        do_sendRenv: 1 so no ramo de keep-alive R2 (main.cpp:263).
        """
        if self.kind == "do_send":
            return 0 if self.branch == "S_A" else 1
        return 1 if self.branch == "R2" else 0

    @property
    def anchor(self) -> Optional[tuple]:
        """Comparavel com Payload.anchor: (len, byte11, id)."""
        if self.id is None:
            return None
        return (self.payload_len, self.byte11, self.id)

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        d["marks"] = sorted(self.marks)
        d["payload_len"] = self.payload_len
        d["byte11"] = self.byte11
        return d


@dataclass
class Transaction:
    """Uma transacao logica completa."""

    seq: int
    synthetic: bool
    send: Optional[SendDecision]
    tx_starts: int
    ticks: Optional[int]
    rx_delay_at_entry: Optional[int]
    header: Optional[Tcc2Header]
    branch: Optional[str]
    marks: set[str]
    footer_present: bool
    crosscheck: Optional[str]
    removes: int
    ts_host: float
    ts_utc: str
    line_no: int

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "synthetic": self.synthetic,
            "send": self.send.to_dict() if self.send else None,
            "tx_starts": self.tx_starts,
            "ticks": self.ticks,
            "rx_delay_at_entry": self.rx_delay_at_entry,
            "header": self.header.__dict__ if self.header else None,
            "branch": self.branch,
            "marks": sorted(self.marks),
            "footer_present": self.footer_present,
            "crosscheck": self.crosscheck,
            "removes": self.removes,
            "ts_host": self.ts_host,
            "ts_utc": self.ts_utc,
            "line_no": self.line_no,
        }


@dataclass
class GpsPoint:
    """Um ciclo de loop2() (a cada 10 s)."""

    id: Optional[int] = None
    heap_free: Optional[int] = None
    backup_size: Optional[int] = None
    confirmados: Optional[int] = None
    buff_size: Optional[int] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    satellites: Optional[int] = None
    csv: Optional[dict] = None
    caso_extremo: bool = False
    sd_appended: bool = False
    ts_host: float = 0.0
    ts_utc: str = ""
    line_no: int = 0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Session:
    """Uma sessao = um boot do dispositivo (ou um join OTAA novo)."""

    boot_line: int = 0
    boot_ts: float = 0.0
    devaddr: Optional[str] = None
    # O dispositivo pode re-joinar SEM reiniciar (o backup em RAM sobrevive),
    # e cada join novo da um DevAddr novo. Guardar so o ultimo fazia o alinhador
    # descartar todos os uplinks das sessoes anteriores -- foi o que zerou o
    # outage_recall do T2.
    devaddrs: list[str] = field(default_factory=list)
    netid: Optional[int] = None
    joined: bool = False
    join_failed: int = 0
    first_txn_seq: Optional[int] = None
    last_txn_seq: Optional[int] = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ParseResult:
    transactions: list[Transaction] = field(default_factory=list)
    gps_points: list[GpsPoint] = field(default_factory=list)
    sessions: list[Session] = field(default_factory=list)
    unlexed: list[Token] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    counters: dict[str, int] = field(default_factory=dict)
    # Tokens **conf ... gap N**, para a serie temporal do gap nao entregue.
    conf_tokens: list = field(default_factory=list)

    @property
    def real_transactions(self) -> list[Transaction]:
        return [t for t in self.transactions if not t.synthetic]

    @property
    def crosscheck_failures(self) -> list[Transaction]:
        return [t for t in self.transactions if t.crosscheck]


# ---------------------------------------------------------------------------
# efeitos colaterais dos ramos (para a sombra de flagFalhaBuff usada em do_send)
# ---------------------------------------------------------------------------


def _apply_branch_effects(h: Tcc2Header, branch: str) -> dict[str, int]:
    """Flags DEPOIS do ramo executar. So o necessario para classificar do_send.

    Cobre apenas flagFalhaBuff e flagConfV: sao as duas que separam os ramos
    mudos S_C e S_D de do_send (main.cpp:350,567).
    """
    fb, cv = h.flag_falhabuff, h.flag_confv
    if branch == "A2":  # main.cpp:466-467
        fb = 0
    elif branch in ("A3a", "A3b"):  # main.cpp:481
        fb = max(0, fb - 1)
    elif branch == "A4a":  # main.cpp:503
        cv = cv - 1
    elif branch in ("A4bi", "A4bii"):  # main.cpp:511-513
        cv, fb = 0, 0
    elif branch == "A6":  # main.cpp:553
        cv = 0
    elif branch == "N1":  # main.cpp:575
        cv = 3
    elif branch in ("N3", "N4"):  # main.cpp:587,810
        cv = 3
    return {"flag_falhabuff": fb, "flag_confv": cv}


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


class _Cursor:
    def __init__(self, tokens: list[Token]):
        self.t = tokens
        self.i = 0

    def peek(self) -> Optional[Token]:
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self) -> Optional[Token]:
        tok = self.peek()
        if tok is not None:
            self.i += 1
        return tok

    def done(self) -> bool:
        return self.i >= len(self.t)


def parse(tokens: Iterable[Token]) -> ParseResult:
    """Monta transacoes, pontos de GPS e sessoes a partir dos tokens."""
    toks = list(tokens)
    cur = _Cursor(toks)
    res = ParseResult()

    counters: dict[str, int] = {}
    for t in toks:
        counters[t.kind] = counters.get(t.kind, 0) + 1
    res.counters = counters
    res.unlexed = [t for t in toks if t.kind == "UNLEXED"]
    res.conf_tokens = [t for t in toks if t.kind == "CONF"]

    session = Session()
    res.sessions.append(session)

    pending_send: Optional[SendDecision] = None
    pending_synthetic = False
    tx_starts = 0
    seq = 0
    shadow_fb: Optional[int] = None  # flagFalhaBuff apos o ultimo ramo
    cycle: Optional[GpsPoint] = None
    last_ev_ticks: Optional[int] = None
    last_renv: Optional[SendDecision] = None
    # do_send so imprime o id no ramo S_A ("Valor a ser enviado"). Nos ramos
    # S_B/S_C/S_D ele e mudo -- mas do_send sempre envia mydata, cujo id e o do
    # ultimo "Valor id decode" de loop2 (o mutex garante a consistencia:
    # CatCoordGPS roda com stateMutex tomado, main.cpp:886-888).
    current_gps_id: Optional[int] = None

    def close_cycle() -> None:
        nonlocal cycle
        if cycle is not None and cycle.id is not None:
            res.gps_points.append(cycle)
        cycle = None

    while not cur.done():
        tok = cur.next()
        assert tok is not None
        k = tok.kind

        # --- boot -------------------------------------------------------
        if k in ("SIZEOF_NODE_STARTING", "SD_OK"):
            if session.first_txn_seq is not None or session.joined:
                close_cycle()
                session = Session(boot_line=tok.line_no, boot_ts=tok.ts_host)
                res.sessions.append(session)
                shadow_fb = None
            else:
                session.boot_line = session.boot_line or tok.line_no
                session.boot_ts = session.boot_ts or tok.ts_host
            continue

        # --- prefixo de onEvent -----------------------------------------
        if k == "EV_PREFIX":
            last_ev_ticks = tok.fields.get("ticks")
            continue

        if k == "EV_TXSTART":
            tx_starts += 1
            continue

        if k == "EV_JOINED":
            session.joined = True
            continue
        if k == "EV_JOIN_FAILED":
            session.join_failed += 1
            continue
        if k == "DEVADDR":
            da = str(tok.fields.get("devaddr", "")).upper()
            session.devaddr = da
            if da and da not in session.devaddrs:
                session.devaddrs.append(da)
            continue
        if k == "NETID":
            session.netid = tok.fields.get("netid")
            continue

        # --- guarda anti-duplicado --------------------------------------
        if k == "DUP_GUARD":
            pending_synthetic = True
            pending_send = None
            current_gps_id = tok.fields.get("idteste", current_gps_id)
            continue

        # --- blocos de decisao de envio ---------------------------------
        if k in ("DO_SEND", "DO_SENDRENV"):
            pending_send = _parse_send_block(cur, tok, shadow_fb)
            if pending_send.kind == "do_send" and pending_send.id is None:
                pending_send.id = current_gps_id
                pending_send.id_inferred = True
            if pending_send.kind == "do_sendRenv":
                last_renv = pending_send
            pending_synthetic = False
            tx_starts = 0
            continue

        # --- EV_TXCOMPLETE ----------------------------------------------
        if k == "EV_TXCOMPLETE":
            txn, rx_delay = _parse_txcomplete_block(cur, tok, seq)
            txn.synthetic = pending_synthetic
            txn.send = pending_send
            txn.tx_starts = tx_starts
            txn.ticks = last_ev_ticks
            txn.rx_delay_at_entry = rx_delay

            if txn.header is not None and txn.header.complete():
                calc = decide_tcc2(txn.header)
                txn.branch = calc
                txn.crosscheck = crosscheck_tcc2(calc, txn.marks & BRANCH_MARKS)
                eff = _apply_branch_effects(txn.header, calc)
                shadow_fb = eff["flag_falhabuff"]
            else:
                res.diagnostics.append(
                    f"linha {tok.line_no}: cabecalho de tcc2 incompleto, "
                    f"ramo nao calculado"
                )

            # ramo de do_sendRenv identificado retroativamente pelo cabecalho
            if last_renv is not None and txn.header is not None:
                last_renv.branch = classify_do_sendrenv_retro(txn.header)
                last_renv = None

            if session.first_txn_seq is None:
                session.first_txn_seq = seq
            session.last_txn_seq = seq

            res.transactions.append(txn)
            seq += 1
            pending_send = None
            pending_synthetic = False
            tx_starts = 0
            continue

        # --- ciclo de loop2 ---------------------------------------------
        # MEMO_PREFIX e o mesmo evento de loop2, so que a saida do outro core
        # engoliu o valor do heap. O ciclo comeca do mesmo jeito; a amostra de
        # heap daquele ciclo e que se perde (fica None e as metricas a ignoram).
        if k in ("MEMO", "MEMO_PREFIX"):
            close_cycle()
            cycle = GpsPoint(
                heap_free=tok.fields.get("heap"),
                ts_host=tok.ts_host,
                ts_utc=tok.ts_utc,
                line_no=tok.line_no,
            )
            continue

        if k == "VALOR_ID_DECODE":
            current_gps_id = tok.fields.get("id")

        if cycle is not None:
            if k == "VALOR_ID_DECODE":
                cycle.id = tok.fields.get("id")
            elif k == "TAMANHO_BACKUP":
                cycle.backup_size = tok.fields.get("v")
            elif k == "CONFIRMADOS":
                cycle.confirmados = tok.fields.get("v")
            elif k == "TAMANHO_BUFF_LOOP2":
                nxt = cur.peek()
                if nxt is not None and nxt.kind == "INT":
                    cycle.buff_size = nxt.fields.get("v")
                    cur.next()
            elif k == "LONGITUDE":
                cycle.lon = tok.fields.get("v")
            elif k == "SATELLITES":
                cycle.satellites = tok.fields.get("v")
            elif k == "CASO_EXTREMO":
                cycle.caso_extremo = True
            elif k == "SD_APPENDED":
                cycle.sd_appended = True
            elif k == "CSV_ROW":
                cycle.csv = dict(tok.fields)
                try:
                    cycle.lat = float(tok.fields.get("lat"))
                except (TypeError, ValueError):
                    pass
            continue

    close_cycle()
    return res


def _parse_send_block(
    cur: _Cursor, opener: Token, shadow_fb: Optional[int]
) -> SendDecision:
    """Consome um bloco de do_send()/do_sendRenv() ate o fim (FREQ) ou o proximo bloco."""
    kind = "do_send" if opener.kind == "DO_SEND" else "do_sendRenv"
    sd = SendDecision(
        kind=kind,
        line_no=opener.line_no,
        ts_host=opener.ts_host,
        ts_utc=opener.ts_utc,
    )

    saw_freq = False
    while not cur.done():
        tok = cur.peek()
        assert tok is not None
        if tok.kind in BLOCK_STARTERS or tok.kind == "EV_TXSTART":
            break
        cur.next()

        if tok.kind in BRANCH_MARKS:
            sd.marks.add(tok.kind)

        if tok.kind == "VALOR_A_ENVIAR":
            sd.id = tok.fields.get("id")
        elif tok.kind == "ENVIANDO_BUFFER":
            v = tok.fields.get("id")
            sd.id = int(v) if v is not None and v == v else None  # NaN-safe
        elif tok.kind == "VALOR_CONTADOR":
            sd.cont_envio = tok.fields.get("contEnvio")
        elif tok.kind == "FREQ":
            sd.freq = tok.fields.get("freq")
            saw_freq = True
        elif tok.kind == "OP_TXRXPEND":
            sd.op_txrxpend = True
        elif tok.kind == "RENV_BUFF_VAZIO":
            sd.aborted_empty_buff = True
        elif tok.kind == "INT" and kind == "do_sendRenv" and sd.buff_after_remove is None:
            # main.cpp:276 -- println(buff->getQuantidade()) apos o removeFila
            sd.buff_after_remove = tok.fields.get("v")

        if saw_freq:
            break

    if kind == "do_send":
        sd.branch = classify_do_send_observed(sd.marks, shadow_fb)
    return sd


def _parse_txcomplete_block(
    cur: _Cursor, opener: Token, seq: int
) -> tuple[Transaction, Optional[int]]:
    """Consome um bloco de tcc2() ate o rodape duplo ou o inicio de outro bloco.

    O rodape (main.cpp:634-636) e *****Delay*** / <rxDelay> / *****Delay***.
    O ramo A4a retorna antes dele, por isso o fechamento alternativo.
    """
    marks: set[str] = set()
    vals: dict[str, Any] = {}
    ack: Optional[bool] = None
    removes = 0
    delay_marks = 0
    footer = False
    rx_delay: Optional[int] = None
    buff: Optional[int] = None

    while not cur.done():
        tok = cur.peek()
        assert tok is not None
        if tok.kind in BLOCK_STARTERS:
            break
        cur.next()
        k = tok.kind

        if k in BRANCH_MARKS:
            marks.add(k)

        if k == "ACK_YES":
            ack = True
        elif k == "ACK_NO":
            ack = False
        elif k == "FLAG_REENVIO":
            vals["flag_reenvio"] = tok.fields["v"]
        elif k == "FLAG_FALHABUFF":
            vals["flag_falhabuff"] = tok.fields["v"]
        elif k == "FLAG_CONFV":
            vals["flag_confv"] = tok.fields["v"]
        elif k == "FLAG_THREAD":
            vals["flag_thread"] = tok.fields["v"]
        elif k == "FLAG_ENVIORAPIDO":
            vals["flag_enviorapido"] = tok.fields["v"]
        elif k == "FLAG_KEEPALIVESEND":
            vals["flag_keepalivesend"] = tok.fields["v"]
        elif k == "ATRASO":
            vals["aux_atraso"] = tok.fields["v"]
        elif k == "HEADBIG":
            vals["head_big"] = tok.fields["v"]
        elif k in ("TAM_BUFFER_ACK", "TAM_BUFF_NACK"):
            buff = tok.fields["v"]
        elif k == "REMOVE":
            removes += 1
        elif k == "DELAY_MARK":
            delay_marks += 1
            if delay_marks >= 2:
                footer = True
                break
        elif k == "INT" and delay_marks == 1 and rx_delay is None:
            rx_delay = tok.fields.get("v")

    header: Optional[Tcc2Header] = None
    if ack is not None and buff is not None and "aux_atraso" in vals:
        header = Tcc2Header(
            ack=ack,
            flag_reenvio=vals.get("flag_reenvio", 0),
            flag_falhabuff=vals.get("flag_falhabuff", 0),
            flag_confv=vals.get("flag_confv", 0),
            flag_thread=vals.get("flag_thread", 0),
            flag_enviorapido=vals.get("flag_enviorapido", 0),
            flag_keepalivesend=vals.get("flag_keepalivesend", 0),
            aux_atraso=vals["aux_atraso"],
            head_big=vals.get("head_big", 0),
            buff=buff,
        )

    txn = Transaction(
        seq=seq,
        synthetic=False,
        send=None,
        tx_starts=0,
        ticks=None,
        rx_delay_at_entry=None,
        header=header,
        branch=None,
        marks=marks,
        footer_present=footer,
        crosscheck=None,
        removes=removes,
        ts_host=opener.ts_host,
        ts_utc=opener.ts_utc,
        line_no=opener.line_no,
    )
    return txn, rx_delay
