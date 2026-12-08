"""Lexer do serial do firmware.

O firmware mistura Serial.print (sem newline) com Serial.println, entao uma
"linha" fisica pode conter varios tokens logicos colados. Exemplos reais:

    16Starting                    <- main.cpp:1029-1030
    5!!!!!!!!!!!                  <- main.cpp:919 (print) + :1091 (println)
    Envio rapido inutil*****Delay***   <- main.cpp:610 (print) + :851
    flagKeepALiveSend *****Delay***    <- main.cpp:568 (print) + :851

Por isso o lexer NAO casa linha inteira: ele varre a linha da esquerda para a
direita escolhendo, em cada posicao, o padrao de MAIOR casamento. Isso resolve
de graca o caso em que um padrao e prefixo de outro -- "Envio rapido inutil" vs
"Envio rapido inutil flagKeepALiveSend".

Todo trecho que nao casa com nenhum padrao vira um token UNLEXED. O criterio de
saude do harness e: zero UNLEXED sobre uma captura de referencia.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Optional

# ---------------------------------------------------------------------------
# helpers de construcao de padrao
# ---------------------------------------------------------------------------

# Numeros como o core Arduino os imprime.
INT = r"-?\d+"
# Serial.println(double) usa 2 casas por padrao; lat/lon usam 5 ou 8.
# "nan"/"inf"/"ovf" aparecem quando o GPS ainda nao tem fix.
FLT = r"(?:-?\d+\.\d+|nan|inf|-inf|ovf)"


def acc(literal: str) -> str:
    """Escapa um literal tolerando os acentos.

    As strings acentuadas do firmware (padrao/confirmacao/Posicao) saem como
    UTF-8 cru. Dependendo de como a captura foi decodificada elas podem chegar
    como o caractere correto, como U+FFFD, ou como dois bytes latin-1. Trocar
    cada nao-ASCII por um curinga de 1 a 3 caracteres cobre os tres casos sem
    depender de acertar a decodificacao.
    """
    out = []
    for ch in literal:
        out.append(re.escape(ch) if ord(ch) < 128 else ".{1,3}")
    return "".join(out)


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------


@dataclass
class Token:
    kind: str
    text: str
    fields: dict[str, Any] = field(default_factory=dict)
    line_no: int = 0
    ts_host: float = 0.0  # monotonico do host, do serialtap
    ts_utc: str = ""

    def __repr__(self) -> str:  # pragma: no cover - debug
        return f"Token({self.kind}, {self.fields or self.text!r})"


# ---------------------------------------------------------------------------
# tabela de padroes
#
# (kind, regex, conversores de grupo nomeado)
# Os grupos nomeados viram Token.fields ja convertidos.
# ---------------------------------------------------------------------------

_INT_F = int
_FLT_F = lambda s: float("nan") if s in ("nan", "ovf") else float(s)  # noqa: E731

PATTERNS: list[tuple[str, str, dict[str, Any]]] = [
    # --- linha do CSV gravada no SD (main.cpp:230-248) ------------------
    # Os dois ultimos campos (SATELITES, DATA_HORA_BR) sao recentes -- capturas
    # anteriores a eles tem 5 colunas. O grupo opcional aceita as duas formas.
    (
        "CSV_ROW",
        r"(?P<id>\d+);(?P<lat>[^;]*);(?P<lon>[^;]*);(?P<speed>[^;]*);(?P<hdop>[^;]*)"
        r"(?:;(?P<sats>[^;]*);(?P<when>[^;]*))?; ?",
        {"id": _INT_F},
    ),
    # --- boot / SD ------------------------------------------------------
    ("SIZEOF_NODE_STARTING", r"(?P<size>\d+)Starting", {"size": _INT_F}),
    ("STARTING", r"Starting", {}),
    ("SD_OK", r"SD OK", {}),
    ("SD_NAO_EXISTE", r"SD: arquivo data\.csv nao existe", {}),
    ("SD_CRIANDO", r"SD: Criando arquivo\.\.\.", {}),
    ("SD_JA_EXISTE", r"SD: arquivo ja existe", {}),
    ("SD_SEM_CARTAO", r"Nenhum cartao SD encontrado", {}),
    ("SD_INICIALIZANDO", r"Inicializando cartao SD\.\.\.", {}),
    ("SD_ERRO_LEITURA", acc("Erro na leitura do arquivo não existe um cartão SD") + r".*", {}),
    ("SD_WRITING", r"Writing file: (?P<path>\S+)", {}),
    ("SD_APPENDING", r"Appending to file: (?P<path>\S+)", {}),
    ("SD_WRITTEN", r"File written", {}),
    ("SD_WRITE_FAILED", r"Write failed", {}),
    ("SD_APPENDED", r"Message appended", {}),
    ("SD_APPEND_FAILED", r"Append failed", {}),
    ("SD_OPEN_WRITE_FAILED", r"Failed to open file for writing", {}),
    ("SD_OPEN_APPEND_FAILED", r"Failed to open file for appending", {}),
    ("CSV_HEADER", r"ID; LATITUDE; LONGITUDE; VELOCIDADE; HDOP;.*", {}),
    # O commit "fix gps and AXP" (08b79d1) trocou o chip de AXP192 para AXP2101.
    # Aceitamos os dois: capturas antigas continuam lexando.
    ("AXP_PASS", r"AXP(?:192|2101) Begin PASS", {}),
    ("AXP_FAIL", r"AXP(?:192|2101) Begin FAIL", {}),
    # Log do proprio ESP-IDF, ex.:
    #   [  4467][E][sd_diskio.cpp:806] sdcard_mount(): f_mount failed: (3) ...
    # Aparece sempre que o cartao SD falha, e nao vem do main.cpp.
    (
        "ESP_LOG",
        r"\[\s*(?P<ms>\d+)\]\[(?P<lvl>[VDIWE])\]\[(?P<src>[^\]]+)\](?P<msg>.*)",
        {"ms": _INT_F},
    ),
    # --- onEvent --------------------------------------------------------
    # prefixo universal: Serial.print(os_getTime()); Serial.print(": ")
    ("EV_PREFIX", rf"(?P<ticks>{INT}): ", {"ticks": _INT_F}),
    ("EV_JOINING", r"EV_JOINING", {}),
    ("EV_JOINED", r"EV_JOINED", {}),
    ("EV_JOIN_FAILED", r"EV_JOIN_FAILED", {}),
    ("EV_REJOIN_FAILED", r"EV_REJOIN_FAILED", {}),
    ("EV_TXCOMPLETE", r"EV_TXCOMPLETE \(includes waiting for RX windows\)", {}),
    ("EV_LOST_TSYNC", r"EV_LOST_TSYNC", {}),
    ("EV_RESET", r"EV_RESET", {}),
    ("EV_RXCOMPLETE", r"EV_RXCOMPLETE", {}),
    ("EV_LINK_DEAD", r"EV_LINK_DEAD", {}),
    ("EV_LINK_ALIVE", r"EV_LINK_ALIVE", {}),
    ("EV_TXSTART", r"EV_TXSTART", {}),
    ("EV_UNKNOWN", rf"Unknown event: (?P<ev>{INT})", {"ev": _INT_F}),
    ("MODO_CENTOPEIA", r"Ativado modo centopeia", {}),
    ("MODO_LEGACY", r"Legacy", {}),
    ("NETID", rf"netid: (?P<netid>{INT})", {"netid": _INT_F}),
    ("DEVADDR", r"devaddr: (?P<devaddr>[0-9A-Fa-f]+)", {}),
    ("ARTKEY", r"artKey: (?P<key>[0-9A-Fa-f]*)", {}),
    ("NWKKEY", r"nwkKey: (?P<key>[0-9A-Fa-f]*)", {}),
    ("OTAA_OK", r"Successful OTAA Join\.\.\.", {}),
    ("VOLTA_LINK_DEAD", r" Volta do link dead", {}),
    # --- do_send (main.cpp:493-588) -------------------------------------
    # guarda anti-duplicado: 4 prints colados, nenhum com newline no meio
    (
        "DUP_GUARD",
        rf"(?P<last>{INT})idteste(?P<idteste>{INT})LastDataSend dont send ",
        {"last": _INT_F, "idteste": _INT_F},
    ),
    ("DO_SEND", r"\*\*do_send\*\* ", {}),
    ("OP_TXRXPEND", r"OP_TXRXPEND, not sending", {}),
    ("ENVIO_PADRAO", acc("!Envio padrão do Buffer!!"), {}),
    ("VALOR_A_ENVIAR", rf"Valor a ser enviado  (?P<id>{INT})", {"id": _INT_F}),
    ("VALOR_ULTIMO", rf"Valor do ultimo dado enviado (?P<id>{INT})", {"id": _INT_F}),
    # os dois marcadores de "solicitando confirmacao" tem espacos DIFERENTES
    ("SOLICITA_CONF_A", acc("!! Enviado solicitando confirmação  !!"), {}),
    ("SOLICITA_CONF_B", acc("!!  Enviado solicitando confirmação !!"), {}),
    # NB: imprime mydata[3] (byte alto da longitude), NAO o id. Nao usar.
    ("VALOR_PACOTE", rf"VALOR DO pacote enviado (?P<b3>{INT})", {"b3": _INT_F}),
    ("VALOR_CONTADOR", rf"Valor Contador (?P<contEnvio>{INT})", {"contEnvio": _INT_F}),
    ("PACKET_QUEUED", r"Packet queued", {}),
    ("FREQ", rf"Sending packet on frequency: (?P<freq>{INT})", {"freq": _INT_F}),
    # --- do_sendRenv (main.cpp:223-284) ---------------------------------
    ("DO_SENDRENV", r"\*\*do_sendRenv\*\* ", {}),
    # FIX_CANIBALIZACAO: do_sendRenv cedeu a vez para um ponto novo
    ("INTERCALA_FRESCO", r"\*\*intercala dado novo no dreno\*\* ", {}),
    (
        "RENV_BUFF_VAZIO",
        r"do_sendRenv: buff vazio, nada para enviar - abortando e voltando para do_send",
        {},
    ),
    # ptrAuxDate[3] e double -> Arduino imprime com 2 casas ("42.00")
    ("ENVIANDO_BUFFER", rf"Enviando o Buffer (?P<id>{FLT}) dado", {"id": _FLT_F}),
    # --- tcc2: cabecalho de flags (main.cpp:398-414) --------------------
    ("FLAGS_HDR", r"\*{8}Flags\*{8}", {}),
    ("FLAG_REENVIO", rf"FlagReenvio (?P<v>{INT})", {"v": _INT_F}),
    ("FLAG_FALHABUFF", rf"FlagFalhaBuff (?P<v>{INT})", {"v": _INT_F}),
    ("FLAG_CONFV", rf"FlagConfV (?P<v>{INT})", {"v": _INT_F}),
    ("FLAG_THREAD", rf"FlagThread (?P<v>{INT})", {"v": _INT_F}),
    ("FLAG_ENVIORAPIDO", rf"flagEnvioRapido (?P<v>{INT})", {"v": _INT_F}),
    ("FLAG_KEEPALIVESEND", rf"flagKeepALiveSend (?P<v>{INT})", {"v": _INT_F}),
    ("ATRASO", rf"TAMANHO - POSCONF (?P<v>{INT})", {"v": _INT_F}),
    ("HEADBIG", acc("Posição de inicio da HeadBig ") + rf"(?P<v>{INT})", {"v": _INT_F}),
    # --- tcc2: ramo ACK -------------------------------------------------
    ("ACK_YES", r"Received ack", {}),
    ("TAM_BUFFER_ACK", rf"Tamanho Buffer (?P<v>{INT})", {"v": _INT_F}),
    ("SETCONF_KEEPALIVE", r"\*\*SETCONF flagKeepALiveSend\*\* ", {}),
    ("ENVIO_RAPIDO_INUTIL_KA", r"Envio rapido inutil flagKeepALiveSend", {}),
    ("ANTES_REMOVE", r"Antes do remove  ack", {}),
    ("REMOVE", r"remove", {}),
    ("DEPOIS_REMOVE", r"Deposi do remove  ack", {}),
    ("SETPTRCONFIRMADO", r"\*\*setPTRconfirmado\*\* ", {}),
    # FIX_CONFIRMACAO_HONESTA: quantos pontos do backlog foram de fato
    # transmitidos e confirmados neste avanco (0 = ACK sem retransmissao).
    # FIX_CONFIRMACAO_HONESTA (ponteiros separados):
    #   **conf ack 3 gap 47**   -> 3 pontos confirmados entregues, 47 pendentes
    #   **conf nack 0 gap 118** -> NACK: cursor avancou, entrega nao
    #   **conf rebobina**       -> cursor voltou para o ultimo entregue
    (
        "CONF",
        rf"\*\*conf (?P<tipo>ack|nack) (?P<n>{INT}) gap (?P<gap>{INT})\*\* ",
        {"n": _INT_F, "gap": _INT_F},
    ),
    ("CONF_REBOBINA", r"\*\*conf rebobina\*\* ", {}),
    # FIX_JANELA_CONFIRMACAO: janela de confirmacao (re)armada, com o valor
    # ja limitado por JANELA_CONF_MAX
    ("JANELA_CONF", rf"\*\*janela conf (?P<n>{INT})\*\* ", {"n": _INT_F}),
    # formato antigo (primeira tentativa de correcao), mantido para reprocessar
    # capturas gravadas antes da separacao dos ponteiros
    ("CONF_ACK", rf"\*\*conf ack\*\* (?P<n>{INT})", {"n": _INT_F}),
    ("CONF_NACK", r"\*\*conf nack\*\* ", {}),
    ("VOLTA_NORMAL", r"Volta para envio normal", {}),
    ("SCHEDULERTIME", r" schedulerTime", {}),
    ("FLAGCONFV_MARK", r"FLAGCONFV", {}),
    ("ANTE_VENTO", r"ANTE VENTO", {}),
    ("VOLTA_MEMO_VENTO", r"VOLTA MEMO VENTO", {}),
    ("ATRASSO_5", r"Atrasso > 5", {}),
    ("SETCONF", r"\*\*SETCONF\*\* ", {}),
    ("TAM_BUFF_RECARGA", rf" Tamanho buff apos recarregar (?P<v>{INT})", {"v": _INT_F}),
    # --- tcc2: ramo NACK ------------------------------------------------
    ("ACK_NO", r"Dont Received ack", {}),
    ("TAM_BUFF_NACK", rf"Tamanho buff (?P<v>{INT})", {"v": _INT_F}),
    # Serial.print sem newline (main.cpp:568) -- cola com o que vier depois.
    # So casa quando NAO ha numero em seguida, senao FLAG_KEEPALIVESEND (mais
    # longo) vence e o cabecalho de flags e lido corretamente.
    ("KEEPALIVE_NACK_MARK", r"flagKeepALiveSend (?!\d)", {}),
    (
        "TAM_BUFF_CARGA_BACKUP",
        rf"Tamanho buff apos carga via backup (?P<v>{INT})",
        {"v": _INT_F},
    ),
    ("ENVIO_RAPIDO_INUTIL", r"Envio rapido inutil", {}),
    ("TAM_DO_BUFF", rf"Tamanho do buff (?P<v>{INT})", {"v": _INT_F}),
    ("ENVIO_NORMAL_DEFAULT", r"envio normal Default", {}),
    # --- tcc2: rodape (main.cpp:634-636) --------------------------------
    ("DELAY_MARK", r"\*{5}Delay\*{3}", {}),
    # --- carregaBUFF / LoadBuff* ----------------------------------------
    ("LOADBUFF_LOWEND1", r"\*\*LoadBuffLowEnd\*\* ", {}),
    ("LOADBUFF_LOWEND2", r"\*\*LoadBuffLowEnd2\*\* ", {}),
    ("LOADBUFF_BIGEND1", r"\*\*LoadBuffBigEnd1\*\* ", {}),
    ("LOADBUFF_BIGEND2", r"\*\*LoadBuffBigEnd2\*\* ", {}),
    ("LOADBUFF_NULO_LOW", r"LoadBuffLowEnd: getDadoPosConf nulo, pulando ponto", {}),
    (
        "LOADBUFF_NULO_BIG",
        r"LoadBuffBigEnd: getDadoPosConf(?:BigEnd)? nulo, pulando ponto",
        {},
    ),
    ("TESTE_LOWEND", rf"teses lowendBuff (?P<i>{INT})", {"i": _INT_F}),
    ("ID_LOAD", rf"id: (?P<id>{FLT})", {"id": _FLT_F}),
    ("PRINTSET", r"\*\*//printSet\*\* ", {}),
    # --- loop2 / GPS ----------------------------------------------------
    # printf com "/n" literal, nao "\n" (main.cpp:868)
    ("LOOP2_CORE", rf"\*\*loop2\(\) em core: (?P<core>{INT}) /n", {"core": _INT_F}),
    ("BANG", r"!{11}", {}),
    ("MEMO", rf"Memo (?P<heap>{INT})", {"heap": _INT_F}),
    # "Memo " orfao: loop2() (core 0) faz print sem newline e tcc2() (core 1)
    # emenda a saida dele no meio -- os dois cores compartilham a Serial e o
    # stateMutex protege os DADOS, nao a impressao. Ex. real:
    #   Memo *****Delay***
    # com o valor do heap reaparecendo algumas linhas depois. So casa quando
    # NAO ha digito em seguida, senao MEMO (mais longo) vence.
    ("MEMO_PREFIX", r"Memo (?!\d)", {}),
    ("LONGITUDE", rf"Longitude : (?P<v>{FLT})", {"v": _FLT_F}),
    ("SATELLITES", rf"Satellites: (?P<v>{INT})", {"v": _INT_F}),
    ("ALTITUDE", rf"Altitude  : (?P<v>{FLT})", {"v": _FLT_F}),
    ("ID_AMP", rf"ID\*\*&  : (?P<id>{INT})", {"id": _INT_F}),
    ("VALOR_ID_DECODE", rf"Valor id decode (?P<id>{INT})", {"id": _INT_F}),
    # os dois usos de " Novo dado TESTE AUX LAT  ": o primeiro e seguido da
    # latitude (tem ponto decimal), o segundo do tamanho do backup colado com
    # " Tamanho backup". Casamento mais longo separa os dois sem ambiguidade.
    (
        "TAMANHO_BACKUP",
        r" Novo dado TESTE AUX LAT  (?P<v>\d+) Tamanho backup",
        {"v": _INT_F},
    ),
    ("NOVO_DADO_LAT", rf" Novo dado TESTE AUX LAT  (?P<lat>{FLT})", {"lat": _FLT_F}),
    ("CONFIRMADOS", rf"(?P<v>{INT}) Confirmados", {"v": _INT_F}),
    ("NOVO_DADO_GERADO", rf" Novo dado gerado(?P<v>{INT})", {"v": _INT_F}),
    ("TAMANHO_BUFF_LOOP2", r" Tamanho buff ", {}),
    ("CASO_EXTREMO", r" Caso extremo ", {}),
    # --- numeros nus (contexto resolvido em txn.py) ---------------------
    ("FLOAT", rf"(?P<v>{FLT})", {"v": _FLT_F}),
    ("INT", rf"(?P<v>{INT})", {"v": _INT_F}),
    # marcador generico de 13 asteriscos usado como separador em varios pontos
    # cauda do prefixo de onEvent quando os ticks ja foram consumidos como
    # INT por causa da intercalacao entre os cores
    ("COLON_TAIL", r": ", {}),
    ("SEP", r"\*{13}", {}),
    ("STAR", r"\*", {}),
]

_COMPILED: list[tuple[str, re.Pattern, dict]] = [
    (kind, re.compile(rx), conv) for kind, rx, conv in PATTERNS
]



# ---------------------------------------------------------------------------
# prefixos orfaos por intercalacao entre os dois cores
# ---------------------------------------------------------------------------
#
# loop2() roda no core 0 e a maquina de envio no core 1. O stateMutex protege os
# DADOS compartilhados, mas nao a Serial: um Serial.print sem newline de um core
# pode ser cortado no meio pela saida do outro. Casos reais capturados:
#
#     Memo *****Delay***
#     35636720 Novo dado TESTE AUX LAT  : EV_TXSTART
#
# Em vez de remendar cada ocorrencia, todo prefixo de print que normalmente e
# seguido de um numero ganha uma variante "orfa" (lookahead negativo). Assim o
# padrao completo continua vencendo quando o valor esta la, e o gate de "0 nao
# lexadas" continua detectando formatos de verdade desconhecidos.
#
# O lookahead recusa apenas um DECIMAL bem formado, nao qualquer digito. Motivo,
# medido em dois runs: quando o prefixo e cortado, o valor que aparece no lugar
# e o INTEIRO do outro core, e ai nem o padrao completo casa (quer decimal) nem
# a variante orfa casava (recusava por ver digito). Casos reais capturados:
#   Memo id: 4438139            (heap de loop2 caindo depois do "id: " de tcc2)
#   Longitude : 175678088: 1    (ticks de onEvent caindo depois do "Longitude : ")
# Recusar so o decimal resolve os dois sem afrouxar o gate: o scanner e de
# casamento mais longo estrito (lex_line), entao sempre que o valor legitimo
# esta presente o padrao completo e mais longo e vence de qualquer forma; e um
# valor de formato desconhecido ("Longitude : ABC") continua sobrando como
# UNLEXED e reprovando o run.
_ORPHAN_PREFIXES = [
    " Novo dado TESTE AUX LAT  ",
    " Novo dado gerado",
    " Tamanho buff apos recarregar ",
    "Tamanho buff apos carga via backup ",
    "Tamanho Buffer ",
    "Tamanho do buff ",
    "Tamanho buff ",
    "Valor a ser enviado  ",
    "Valor do ultimo dado enviado ",
    "VALOR DO pacote enviado ",
    "Valor Contador ",
    "Valor id decode ",
    "Sending packet on frequency: ",
    "Enviando o Buffer ",
    "Longitude : ",
    "Satellites: ",
    "Altitude  : ",
    "ID**&  : ",
    "FlagReenvio ",
    "FlagFalhaBuff ",
    "FlagConfV ",
    "FlagThread ",
    "flagEnvioRapido ",
    "TAMANHO - POSCONF ",
    "Posição de inicio da HeadBig ",
    "teses lowendBuff ",
    "Unknown event: ",
    "netid: ",
    "id: ",
]

PATTERNS.append(
    (
        "ORPHAN_PREFIX",
        "(?:"
        + "|".join(acc(x) for x in sorted(_ORPHAN_PREFIXES, key=len, reverse=True))
        + r")(?!\s*[-+]?\d+\.\d)",
        {},
    )
)

_COMPILED.append(
    (PATTERNS[-1][0], re.compile(PATTERNS[-1][1]), PATTERNS[-1][2])
)

# ---------------------------------------------------------------------------
# scanner
# ---------------------------------------------------------------------------


def lex_line(line: str, line_no: int = 0, ts_host: float = 0.0, ts_utc: str = "") -> list[Token]:
    """Quebra uma linha fisica em tokens logicos (casamento mais longo)."""
    tokens: list[Token] = []
    pos = 0
    n = len(line)
    unlexed_start: Optional[int] = None

    while pos < n:
        best_kind: Optional[str] = None
        best_match: Optional[re.Match] = None
        best_conv: dict = {}

        for kind, rx, conv in _COMPILED:
            m = rx.match(line, pos)
            if m is None or m.end() == m.start():
                continue
            if best_match is None or m.end() > best_match.end():
                best_kind, best_match, best_conv = kind, m, conv

        if best_match is None:
            # nada casou aqui; acumula em UNLEXED e anda um caractere
            if unlexed_start is None:
                unlexed_start = pos
            pos += 1
            continue

        if unlexed_start is not None:
            tokens.append(
                Token("UNLEXED", line[unlexed_start:pos], {}, line_no, ts_host, ts_utc)
            )
            unlexed_start = None

        fields: dict[str, Any] = {}
        for name, raw in (best_match.groupdict() or {}).items():
            if raw is None:
                continue
            fields[name] = best_conv[name](raw) if name in best_conv else raw

        tokens.append(
            Token(best_kind, best_match.group(0), fields, line_no, ts_host, ts_utc)
        )
        pos = best_match.end()

    if unlexed_start is not None:
        tokens.append(Token("UNLEXED", line[unlexed_start:], {}, line_no, ts_host, ts_utc))

    return tokens


def lex_lines(records: Iterable[dict]) -> Iterator[Token]:
    """Lexa registros do lines.ndjson produzido pelo serialtap.

    Cada registro tem: {"n": line_no, "t": ts_host, "utc": iso, "s": texto}.
    Linhas em branco sao ignoradas (o firmware emite varias, ex. o \\r\\n extra
    do println depois da linha do CSV).
    """
    for rec in records:
        text = rec.get("s", "")
        if not text.strip():
            continue
        yield from lex_line(
            text, rec.get("n", 0), rec.get("t", 0.0), rec.get("utc", "")
        )


def unlexed_report(tokens: Iterable[Token]) -> list[Token]:
    """Todos os tokens UNLEXED, para o portao de saude da Fase 1."""
    return [t for t in tokens if t.kind == "UNLEXED"]
