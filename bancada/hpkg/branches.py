"""Transcricao literal das arvores de decisao do firmware.

Achado que sustenta este modulo: TODA decisao de tcc2() e funcao pura de
valores que o proprio firmware imprime ANTES do primeiro `if` -- as 6 flags e
o auxAtraso saem no bloco `********Flags********` (main.cpp:398-414), e o
tamanho do buff sai logo em seguida nos DOIS ramos (`Tamanho Buffer` em
main.cpp:421 no ramo ACK, `Tamanho buff` em main.cpp:564 no ramo NACK).

Logo a cobertura de ramos e 100% observavel sem instrumentar o firmware: aqui
recalculamos o ramo a partir do cabecalho e conferimos contra os prints
distintivos que o firmware emitiu. Divergencia entre os dois = bug do parser
(ou premissa errada), e invalida o run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Constantes do firmware (main.cpp:25-27, :53)
ATIVE_INVERSE = 1
EVITA_ENVIO_VAZIO = 3
SIZE_BUFFER = 5
TX_INTERVAL = 10

# ---------------------------------------------------------------------------
# ramos de tcc2()
# ---------------------------------------------------------------------------

# Prints distintivos por ramo. None = ramo mudo (so identificavel pelo calculo).
#
# `line` e a linha da GUARDA do ramo em src/main.cpp, so para rastreabilidade --
# nenhuma decisao depende dela. Re-ancorada em 2026-09-07 contra o HEAD atual:
# os valores anteriores tinham derivado ~264 linhas do fonte (apontavam para o
# meio de CatCoordGPS) e N6/N7 estavam imprecisos por conta propria. Ao mexer no
# main.cpp, re-ancorar aqui tambem, senao as tabelas de cobertura do report.md
# apontam para o lugar errado.
TCC2_BRANCHES: dict[str, dict] = {
    # --- ACK (main.cpp:685) ---
    "A1a": {"line": 1014, "marks": {"SETCONF_KEEPALIVE"}, "next": "do_sendRenv"},
    "A1b": {"line": 1023, "marks": {"ENVIO_RAPIDO_INUTIL_KA"}, "next": "do_sendRenv"},
    "A1c": {"line": 1029, "marks": set(), "next": "do_send"},
    # A2 tambem imprime **setPTRconfirmado** (main.cpp:739), depois do remove
    "A2": {
        "line": 1038,
        "marks": {"DEPOIS_REMOVE", "VOLTA_NORMAL", "SETPTRCONFIRMADO"},
        "next": "do_send",
    },
    "A3a": {"line": 1070, "marks": {"SETCONF", "TAM_BUFF_RECARGA"}, "next": "do_sendRenv"},
    "A3b": {"line": 1084, "marks": set(), "next": "do_send"},
    # A4a faz `return` antes do rodape: e o UNICO EV_TXCOMPLETE sem *****Delay***
    "A4a": {
        "line": 1093,
        "marks": {"FLAGCONFV_MARK", "ANTE_VENTO"},
        "next": "do_send",
        "no_footer": True,
    },
    "A4bi": {
        "line": 1110,
        "marks": {"FLAGCONFV_MARK", "VOLTA_MEMO_VENTO", "ATRASSO_5", "SETPTRCONFIRMADO"},
        "next": "do_sendRenv",
    },
    "A4bii": {"line": 1123, "marks": {"FLAGCONFV_MARK", "VOLTA_MEMO_VENTO"}, "next": "do_send"},
    "A5": {
        "line": 1130,
        "marks": {"SETPTRCONFIRMADO", "ATRASSO_5", "TAM_BUFF_RECARGA"},
        "next": "do_sendRenv",
    },
    "A6": {"line": 1144, "marks": set(), "next": "do_send"},
    # --- NACK (main.cpp:834) ---
    "N1": {"line": 1159, "marks": {"KEEPALIVE_NACK_MARK"}, "next": "do_send"},
    "N2": {"line": 1172, "marks": set(), "next": "do_sendRenv"},
    "N3": {"line": 1177, "marks": {"TAM_BUFF_CARGA_BACKUP"}, "next": "do_send"},
    "N4": {"line": 1184, "marks": set(), "next": "do_send"},
    "N5": {"line": 1192, "marks": {"SETCONF"}, "next": "do_sendRenv"},
    "N6": {"line": 1204, "marks": {"ENVIO_RAPIDO_INUTIL"}, "next": "do_sendRenv"},
    "N7": {
        "line": 1213,
        "marks": {"TAM_DO_BUFF", "ENVIO_NORMAL_DEFAULT"},
        "next": "do_send",
    },
}

ALL_TCC2_BRANCHES = list(TCC2_BRANCHES)

# Ramos mudos: nao tem print exclusivo, so o calculo os identifica.
MUTE_BRANCHES = {b for b, d in TCC2_BRANCHES.items() if not d["marks"]}

# Ramos que o plano declara inalcancaveis apenas com controle de gateway.
UNREACHABLE_NOTE = {
    "EV_LINK_DEAD": "codigo morto: LMIC_setLinkCheckMode(0) deixa adrAckReq em "
    "LINK_CHECK_OFF e lmic.c:1655 nunca dispara",
    "MODO_LEGACY": "morto em tempo de compilacao: AtiveInverse e #define 1",
    "EV_RXCOMPLETE": "Classe B / ping slot, nao usado",
    "EV_LOST_TSYNC": "beacon, nao usado",
    "EV_RESET": "nao usado",
    "CASO_EXTREMO": "exige >=3 carregaBUFF sem removeFila; oportunistico",
    "PRINTSET": "todas as chamadas estao comentadas no fonte",
}


@dataclass
class Tcc2Header:
    """O cabecalho que tcc2() imprime antes de decidir (main.cpp:398-422/780)."""

    ack: bool
    flag_reenvio: int
    flag_falhabuff: int
    flag_confv: int
    flag_thread: int
    flag_enviorapido: int
    flag_keepalivesend: int
    aux_atraso: int
    head_big: int
    buff: int  # "Tamanho Buffer" (ACK) ou "Tamanho buff" (NACK)

    @property
    def b_aux_sum_flags(self) -> bool:
        """bAuxSumFlags de main.cpp:393. NB: flagKeepALiveSend NAO entra."""
        return bool(
            self.flag_reenvio
            or self.flag_falhabuff
            or self.flag_confv
            or self.flag_thread
            or self.flag_enviorapido
        )

    def complete(self) -> bool:
        return None not in (
            self.flag_reenvio,
            self.flag_falhabuff,
            self.flag_confv,
            self.flag_thread,
            self.flag_enviorapido,
            self.flag_keepalivesend,
            self.aux_atraso,
            self.buff,
        )


def _recarrega_cond(h: Tcc2Header) -> bool:
    """Condicao compartilhada por A1a (main.cpp:428) e N5 (main.cpp:598)."""
    return (
        h.aux_atraso >= SIZE_BUFFER and bool(h.flag_enviorapido) and h.buff == 0
    ) or (h.aux_atraso > 15 and not h.b_aux_sum_flags)


def _envio_rapido_inutil_cond(h: Tcc2Header) -> bool:
    """Condicao compartilhada por A1b (main.cpp:437) e N6 (main.cpp:607)."""
    return h.aux_atraso > 0 and bool(h.flag_enviorapido) and h.buff > 0


def decide_tcc2(h: Tcc2Header) -> str:
    """Recalcula o ramo de tcc2() a partir do cabecalho impresso.

    Transcricao 1:1 do encadeamento if/else de main.cpp:416-630.
    """
    if h.ack:
        if h.flag_keepalivesend:  # :632
            if _recarrega_cond(h):
                return "A1a"
            if _envio_rapido_inutil_cond(h):
                return "A1b"
            return "A1c"

        if h.flag_reenvio and not h.flag_confv:  # :661
            return "A2"

        if not h.flag_reenvio and h.flag_falhabuff and not h.flag_confv:  # :689
            # flagFalhaBuff-- acontece ANTES do if de :693, mas o cabecalho
            # imprimiu o valor de antes do decremento.
            if h.aux_atraso >= 5 and (h.flag_falhabuff - 1) == 0:
                return "A3a"
            return "A3b"

        if h.flag_confv:  # :710
            if h.flag_confv > 1:
                return "A4a"  # return antecipado, sem rodape
            return "A4bi" if h.aux_atraso > 5 else "A4bii"

        if h.aux_atraso >= 5:  # :753
            return "A5"

        return "A6"

    # ramo NACK (:776)
    if h.flag_keepalivesend:  # :782
        return "N1"
    if h.flag_reenvio:  # :795
        return "N2"
    if h.flag_falhabuff and h.buff < 5:  # :800
        return "N3"
    if h.flag_confv:  # :807
        return "N4"
    if _recarrega_cond(h):  # :815
        return "N5"
    if _envio_rapido_inutil_cond(h):  # :824
        return "N6"
    return "N7"


def crosscheck_tcc2(branch: str, observed_marks: set[str]) -> Optional[str]:
    """Confere o ramo calculado contra os prints realmente observados.

    Retorna None se coerente, ou uma descricao da divergencia.

    Regra: se o ramo calculado tem prints exclusivos, eles TEM que aparecer; e
    nenhum print exclusivo de outro ramo pode aparecer. Ramos mudos so podem ser
    aceitos quando nenhuma marca exclusiva foi vista.
    """
    spec = TCC2_BRANCHES.get(branch)
    if spec is None:
        return f"ramo desconhecido: {branch}"

    expected = spec["marks"]
    missing = expected - observed_marks
    if missing:
        return f"{branch}: faltaram os marcadores {sorted(missing)}"

    # marcas exclusivas de OUTROS ramos que apareceram indevidamente
    exclusive_elsewhere: set[str] = set()
    for other, ospec in TCC2_BRANCHES.items():
        if other == branch:
            continue
        exclusive_elsewhere |= ospec["marks"]
    # descontar as que o proprio ramo tambem emite (SETCONF, ATRASSO_5,
    # SETPTRCONFIRMADO e TAM_BUFF_RECARGA sao compartilhados por mais de um ramo)
    intruders = (observed_marks & exclusive_elsewhere) - expected
    if intruders:
        return f"{branch}: marcadores de outro ramo presentes {sorted(intruders)}"

    return None


# ---------------------------------------------------------------------------
# ramos de do_send() (main.cpp:576-626)
# ---------------------------------------------------------------------------

DO_SEND_BRANCHES = {
    "S_A": {"line": 893, "marks": {"ENVIO_PADRAO"}, "confirmed": 0, "byte11": 0},
    "S_B": {"line": 911, "marks": {"SOLICITA_CONF_A"}, "confirmed": 1, "byte11": 1},
    "S_C": {"line": 927, "marks": set(), "confirmed": 1, "byte11": 1},  # flagFalhaBuff
    "S_D": {"line": 935, "marks": set(), "confirmed": 1, "byte11": 1},  # flagConfV
}


def decide_do_send(cont_envio: int, flag_falhabuff: int, flag_confv: int) -> str:
    """Transcricao de main.cpp:576-626."""
    if cont_envio <= 4 and not flag_falhabuff and not flag_confv:
        return "S_A"
    if cont_envio > 4:
        return "S_B"
    if flag_falhabuff:
        return "S_C"
    if flag_confv:
        return "S_D"
    # inalcancavel: o encadeamento acima cobre todos os casos
    return "S_NONE"


def classify_do_send_observed(marks: set[str], shadow_falhabuff: Optional[int]) -> str:
    """Classifica o ramo de do_send a partir do que saiu no serial.

    S_A e S_B se autoidentificam pelo print. S_C e S_D sao mudos e so se
    distinguem por flagFalhaBuff, que veio do cabecalho do EV_TXCOMPLETE
    anterior (sombra). Sem sombra confiavel, devolve "S_CD" (ambiguo).
    """
    if "ENVIO_PADRAO" in marks:
        return "S_A"
    if "SOLICITA_CONF_A" in marks or "SOLICITA_CONF_B" in marks:
        return "S_B"
    if shadow_falhabuff is None:
        return "S_CD"
    return "S_C" if shadow_falhabuff else "S_D"


# ---------------------------------------------------------------------------
# ramos de do_sendRenv() (main.cpp:498-520)
# ---------------------------------------------------------------------------

DO_SENDRENV_BRANCHES = {
    # confirmado, byte11=0; arma flagFalhaBuff=2 e zera flagReenvio
    "R1": {"line": 812, "confirmed": 1, "byte11": 0},
    # keep-alive: confirmado, byte11=1; arma flagKeepALiveSend=1
    "R2": {"line": 824, "confirmed": 1, "byte11": 1},
    # padrao: nao-confirmado
    "R3": {"line": 831, "confirmed": 0, "byte11": 0},
}


def decide_do_sendrenv(
    buff: int,
    flag_confv: int,
    flag_enviorapido: int,
    keepalive_count: int,
    keepalive_trigger: int,
) -> str:
    """Transcricao de main.cpp:455-479.

    keepalive_count ja deve vir incrementado quando flag_enviorapido (:465-466).
    """
    if buff == 1 and not flag_confv and not flag_enviorapido:
        return "R1"
    if keepalive_count > 0 and keepalive_trigger > 0 and keepalive_count >= keepalive_trigger:
        return "R2"
    return "R3"


def classify_do_sendrenv_retro(next_header: Optional[Tcc2Header]) -> Optional[str]:
    """Identifica o ramo de do_sendRenv retroativamente, pelo cabecalho seguinte.

    R1 arma flagFalhaBuff = 2 e zera flagReenvio (main.cpp:251-252).
    R2 arma flagKeepALiveSend = 1 (main.cpp:265).
    R3 nao mexe em nenhuma flag.
    """
    if next_header is None:
        return None
    if next_header.flag_keepalivesend:
        return "R2"
    if next_header.flag_falhabuff == 2 and not next_header.flag_reenvio:
        return "R1"
    return "R3"
