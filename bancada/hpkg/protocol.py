"""Codec do payload LoRaWAN do firmware.

Layout (big-endian), montado em CatCoordGPS() (src/main.cpp:662-681) para o
pacote de dado novo e em do_sendRenv() (src/main.cpp:435-453) para a
retransmissao:

  bytes 0-2  lat  = ((lat + 90)  / 180) * 16777215   uint24 BE
  bytes 3-5  lon  = ((lon + 180) / 360) * 16777215   uint24 BE
  bytes 6-7  altitude                                uint16 BE
  bytes 8-9  id do pacote                            uint16 BE
  byte  10   hdop * 10   (SEMPRE 0x14 na retransmissao - bug main.cpp:433,450)
  byte  11   0 = unconfirmed, 1 = confirmed/keepalive
  byte  12   posStartBigEndConf  (int truncado em uint8_t -> satura mod 256)
  byte  13   satelites           (SO EXISTE no pacote de 14 bytes)

14 bytes => do_send()      (dado novo, sizeof(mydata))
13 bytes => do_sendRenv()  (retransmissao do backlog, sizeof(myaux))
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Optional

# Escala de 24 bits usada pelo firmware. Nao e 2**24-1 por acaso: e o literal
# 16777215 que aparece em main.cpp:649-650 e :429-430.
UINT24_FULL = 16777215

LEN_NEW = 14  # do_send  -> sizeof(mydata)
LEN_RETX = 13  # do_sendRenv -> sizeof(myaux)

# METRICAS_V2 (env ttgo-t-beam-campo): +5 bytes no fim de cada payload --
# flags, backlog uint16 BE, RSSI do ultimo downlink em -dBm, SNR x4 int8.
LEN_NEW_V2 = LEN_NEW + 5
LEN_RETX_V2 = LEN_RETX + 5
V2_SD_FALHOU = 0x01
V2_SD_REMONTADO = 0x02
V2_GPS_SEM_FIX = 0x04
V2_CONF_SEM_ACK = 0x08

# hdopGpsAux e uint8_t recebendo 2.5 -> trunca para 2, depois *10 = 20.
# Vale para toda retransmissao, entao serve de checksum independente do tamanho.
RETX_HDOP_SENTINEL = 0x14

KIND_NEW = "do_send"
KIND_RETX = "do_sendRenv"


class PayloadError(ValueError):
    """Payload com tamanho inesperado ou nao decodificavel."""


@dataclass(frozen=True)
class Payload:
    """Um payload decodificado, do serial ou do storage da TTN."""

    raw: bytes
    kind: str  # KIND_NEW | KIND_RETX
    lat: float
    lon: float
    altitude: int
    id: int
    hdop_raw: int
    confirmed_flag: int  # byte 11
    pos_start_bigend: int  # byte 12 (mod 256)
    satellites: Optional[int]  # None na retransmissao
    # METRICAS_V2: None nos payloads de 14/13 bytes
    v2_flags: Optional[int] = None
    backlog: Optional[int] = None
    dl_rssi: Optional[int] = None  # dBm do ultimo downlink; None se nenhum ainda
    dl_snr: Optional[float] = None

    @property
    def is_retx(self) -> bool:
        return self.kind == KIND_RETX

    @property
    def is_v2(self) -> bool:
        return self.v2_flags is not None

    @property
    def hdop(self) -> float:
        return self.hdop_raw / 10.0

    @property
    def anchor(self) -> tuple:
        """Tupla de ancoragem usada pelo alinhador serial x TTN.

        Deliberadamente NAO inclui lat/lon: o firmware roda sem fix de GPS em
        boa parte dos cenarios e lat/lon ficam constantes, o que nao ajuda a
        desambiguar. id + tamanho + flag de confirmacao ja discriminam.
        """
        return (len(self.raw), self.confirmed_flag, self.id)

    def to_dict(self) -> dict:
        return {
            "hex": self.raw.hex(),
            "len": len(self.raw),
            "kind": self.kind,
            "lat": self.lat,
            "lon": self.lon,
            "altitude": self.altitude,
            "id": self.id,
            "hdop_raw": self.hdop_raw,
            "confirmed_flag": self.confirmed_flag,
            "pos_start_bigend": self.pos_start_bigend,
            "satellites": self.satellites,
            "v2_flags": self.v2_flags,
            "backlog": self.backlog,
            "dl_rssi": self.dl_rssi,
            "dl_snr": self.dl_snr,
        }


def _u24(b: bytes) -> int:
    return (b[0] << 16) | (b[1] << 8) | b[2]


def decode(raw: bytes) -> Payload:
    """Decodifica um payload de 13 ou 14 bytes (ou 18/19 com METRICAS_V2).

    Levanta PayloadError para qualquer outro tamanho -- o firmware so emite
    esses dois, entao um tamanho diferente indica corrupcao ou um uplink que
    nao veio deste dispositivo.
    """
    n = len(raw)
    if n not in (LEN_RETX, LEN_NEW, LEN_RETX_V2, LEN_NEW_V2):
        raise PayloadError(f"tamanho inesperado: {n} bytes (esperado 13, 14, 18 ou 19)")

    kind = KIND_NEW if n in (LEN_NEW, LEN_NEW_V2) else KIND_RETX

    lat = _u24(raw[0:3]) / UINT24_FULL * 180.0 - 90.0
    lon = _u24(raw[3:6]) / UINT24_FULL * 360.0 - 180.0

    v2 = {}
    if n in (LEN_RETX_V2, LEN_NEW_V2):
        b = LEN_NEW if kind == KIND_NEW else LEN_RETX
        snr = raw[b + 4] - 256 if raw[b + 4] > 127 else raw[b + 4]
        v2 = {
            "v2_flags": raw[b],
            "backlog": (raw[b + 1] << 8) | raw[b + 2],
            "dl_rssi": -raw[b + 3] if raw[b + 3] else None,
            "dl_snr": snr / 4.0 if raw[b + 3] else None,
        }

    return Payload(
        raw=bytes(raw),
        kind=kind,
        lat=lat,
        lon=lon,
        altitude=(raw[6] << 8) | raw[7],
        id=(raw[8] << 8) | raw[9],
        hdop_raw=raw[10],
        confirmed_flag=raw[11],
        pos_start_bigend=raw[12],
        satellites=raw[13] if kind == KIND_NEW else None,
        **v2,
    )


def decode_b64(frm_payload: str) -> Payload:
    """Decodifica o campo frm_payload (base64) devolvido pela API da TTN."""
    return decode(base64.b64decode(frm_payload))


def encode(
    *,
    kind: str,
    lat: float,
    lon: float,
    altitude: int,
    id: int,
    hdop_raw: int,
    confirmed_flag: int,
    pos_start_bigend: int,
    satellites: int = 0,
    v2: Optional[tuple] = None,
) -> bytes:
    """Reconstroi um payload. Usado so nos testes do proprio harness.

    `v2` = (flags, backlog, dl_rssi_dbm ou None, dl_snr) acrescenta os 5 bytes
    de METRICAS_V2.
    """
    lat_b = int(((lat + 90.0) / 180.0) * UINT24_FULL)
    lon_b = int(((lon + 180.0) / 360.0) * UINT24_FULL)
    out = bytearray(LEN_NEW if kind == KIND_NEW else LEN_RETX)
    out[0:3] = lat_b.to_bytes(3, "big")
    out[3:6] = lon_b.to_bytes(3, "big")
    out[6:8] = (altitude & 0xFFFF).to_bytes(2, "big")
    out[8:10] = (id & 0xFFFF).to_bytes(2, "big")
    out[10] = hdop_raw & 0xFF
    out[11] = confirmed_flag & 0xFF
    out[12] = pos_start_bigend & 0xFF
    if kind == KIND_NEW:
        out[13] = satellites & 0xFF
    if v2 is not None:
        flags, backlog, rssi, snr = v2
        out += bytes([flags & 0xFF, (backlog >> 8) & 0xFF, backlog & 0xFF,
                      (-rssi) & 0xFF if rssi else 0, int(round(snr * 4)) & 0xFF])
    return bytes(out)


def consistency_warnings(p: Payload) -> list[str]:
    """Checagens cruzadas baratas. Lista vazia = payload coerente.

    Usadas como saude do parser: uma incoerencia aqui normalmente significa
    que o alinhador casou o uplink errado, nao que o firmware errou.
    """
    warns: list[str] = []
    if p.is_retx and p.hdop_raw != RETX_HDOP_SENTINEL:
        warns.append(
            f"retransmissao com hdop_raw={p.hdop_raw:#04x}, esperado "
            f"{RETX_HDOP_SENTINEL:#04x} (main.cpp:433,450)"
        )
    if not p.is_retx and p.hdop_raw == RETX_HDOP_SENTINEL and p.satellites == 0:
        warns.append("pacote de 14B com assinatura de retransmissao - verificar")
    if p.confirmed_flag not in (0, 1):
        warns.append(f"byte11={p.confirmed_flag}, esperado 0 ou 1")
    return warns
