"""Cliente da Storage Integration da TTN -- o oraculo do lado da rede.

Equivalente ao curl de referencia:

    curl -G "https://au1.cloud.thethings.network/api/v3/as/applications/<app>/\\
             packages/storage/uplink_message" \\
         -H "Authorization: Bearer <key>" -H "Accept: text/event-stream" \\
         -d "last=12h"

Tres armadilhas que este cliente trata e o curl acima nao:

1. **`limit` trunca em silencio.** O default/maximo e 1000. Uma sessao de 2-3 h
   passa disso facilmente e a resposta simplesmente acaba, sem erro. Aqui a
   busca pagina com `after=<received_at>` ate a pagina vir incompleta.
2. **Retencao.** A integracao nao faz backfill: se nao estiver habilitada
   ANTES do run, nao ha dado nenhum. O `doctor` checa isso.
3. **`field_mask`.** Dependendo dos campos pedidos, `confirmed`, `rx_metadata`
   e `settings.data_rate` podem nao voltar -- e sao justamente os tres que as
   metricas precisam. Aqui a busca vai primeiro sem mascara e, se os campos
   nao vierem, repete com a mascara explicita.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional

import requests

from .protocol import Payload, PayloadError, decode_b64

BASE = "https://{region}.cloud.thethings.network/api/v3"

# Campos que as metricas exigem. Usada so se a resposta sem mascara vier pobre.
FIELD_MASK = ",".join(
    [
        "up.uplink_message.f_port",
        "up.uplink_message.f_cnt",
        "up.uplink_message.frm_payload",
        "up.uplink_message.confirmed",
        "up.uplink_message.consumed_airtime",
        "up.uplink_message.settings",
        "up.uplink_message.rx_metadata",
        "up.uplink_message.received_at",
    ]
)


class TTNError(RuntimeError):
    pass


@dataclass
class Uplink:
    """Um uplink como a TTN o registrou."""

    received_at: str
    f_cnt: Optional[int]
    f_port: Optional[int]
    dev_addr: Optional[str]
    device_id: Optional[str]
    confirmed: bool
    frm_payload_b64: Optional[str]
    payload: Optional[Payload]
    payload_error: Optional[str]
    frequency: Optional[int]
    spreading_factor: Optional[int]
    bandwidth: Optional[int]
    airtime_s: Optional[float]
    gateways: list[str] = field(default_factory=list)
    rssi: Optional[float] = None
    snr: Optional[float] = None
    raw: dict = field(default_factory=dict)

    @property
    def data_rate_label(self) -> str:
        if self.spreading_factor is None:
            return "?"
        return f"SF{self.spreading_factor}"

    @property
    def ts(self) -> Optional[datetime]:
        return _parse_ts(self.received_at)

    @property
    def anchor(self) -> Optional[tuple]:
        """Tupla de ancoragem, comparavel com Payload.anchor do lado serial."""
        if self.payload is None:
            return None
        return self.payload.anchor

    def to_dict(self) -> dict:
        d = {
            "received_at": self.received_at,
            "f_cnt": self.f_cnt,
            "f_port": self.f_port,
            "dev_addr": self.dev_addr,
            "device_id": self.device_id,
            "confirmed": self.confirmed,
            "frm_payload": self.frm_payload_b64,
            "frequency": self.frequency,
            "sf": self.spreading_factor,
            "bandwidth": self.bandwidth,
            "airtime_s": self.airtime_s,
            "gateways": self.gateways,
            "rssi": self.rssi,
            "snr": self.snr,
            "payload_error": self.payload_error,
        }
        if self.payload is not None:
            d["payload"] = self.payload.to_dict()
        return d


def _parse_ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    txt = s.replace("Z", "+00:00")
    # a TTN emite mais de 6 casas de fracao de segundo; datetime so aceita 6
    if "." in txt:
        head, _, tail = txt.partition(".")
        digits = ""
        rest = ""
        for i, ch in enumerate(tail):
            if ch.isdigit():
                digits += ch
            else:
                rest = tail[i:]
                break
        txt = f"{head}.{digits[:6]}{rest}"
    try:
        return datetime.fromisoformat(txt)
    except ValueError:
        return None


def _airtime(s: Any) -> Optional[float]:
    """"0.185344s" -> 0.185344"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    txt = str(s).strip().rstrip("s")
    try:
        return float(txt)
    except ValueError:
        return None


def parse_uplink(result: dict) -> Uplink:
    ids = result.get("end_device_ids", {}) or {}
    um = result.get("uplink_message", {}) or {}
    settings = um.get("settings", {}) or {}
    lora = ((settings.get("data_rate") or {}).get("lora")) or {}
    rxs = um.get("rx_metadata", []) or []

    b64 = um.get("frm_payload")
    payload: Optional[Payload] = None
    perr: Optional[str] = None
    if b64:
        try:
            payload = decode_b64(b64)
        except (PayloadError, ValueError) as exc:
            perr = str(exc)

    freq = settings.get("frequency")
    try:
        freq_i = int(freq) if freq is not None else None
    except (TypeError, ValueError):
        freq_i = None

    rssi = next((r.get("rssi") for r in rxs if r.get("rssi") is not None), None)
    snr = next((r.get("snr") for r in rxs if r.get("snr") is not None), None)

    # A TTN serializa em JSON proto3, que OMITE campos de valor zero. Logo
    # "f_cnt ausente" significa f_cnt == 0, nao "campo nao veio" -- e f_cnt 0 e
    # exatamente o primeiro uplink de toda sessao OTAA nova, que e o caso que
    # mais importa aqui (particionamento por sessao e deteccao de reboot).
    # So vale o default quando o uplink tem payload, ou seja, quando e um uplink
    # de dados de verdade e nao um registro truncado por field_mask.
    f_cnt = um.get("f_cnt")
    if f_cnt is None and b64 is not None:
        f_cnt = 0

    return Uplink(
        received_at=result.get("received_at") or um.get("received_at") or "",
        f_cnt=f_cnt,
        f_port=um.get("f_port"),
        dev_addr=(ids.get("dev_addr") or "").upper() or None,
        device_id=ids.get("device_id"),
        confirmed=bool(um.get("confirmed", False)),
        frm_payload_b64=b64,
        payload=payload,
        payload_error=perr,
        frequency=freq_i,
        spreading_factor=lora.get("spreading_factor"),
        bandwidth=lora.get("bandwidth"),
        airtime_s=_airtime(um.get("consumed_airtime")),
        gateways=[
            (r.get("gateway_ids", {}) or {}).get("gateway_id")
            for r in rxs
            if (r.get("gateway_ids", {}) or {}).get("gateway_id")
        ],
        rssi=rssi,
        snr=snr,
        raw=result,
    )


@dataclass
class StorageClient:
    region: str
    app_id: str
    api_key: str
    device_id: Optional[str] = None
    page_limit: int = 1000
    timeout: float = 60.0

    @property
    def url(self) -> str:
        base = BASE.format(region=self.region)
        if self.device_id:
            return (
                f"{base}/as/applications/{self.app_id}/devices/{self.device_id}"
                f"/packages/storage/uplink_message"
            )
        return f"{base}/as/applications/{self.app_id}/packages/storage/uplink_message"

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "text/event-stream",
        }

    def _request(self, params: dict) -> Iterator[dict]:
        resp = requests.get(
            self.url,
            headers=self._headers(),
            params=params,
            stream=True,
            timeout=self.timeout,
        )
        if resp.status_code == 404:
            raise TTNError(
                "404 da Storage Integration. A integracao esta habilitada na "
                "aplicacao? Ela nao faz backfill: precisa estar ligada ANTES do run."
            )
        if resp.status_code in (401, 403):
            raise TTNError(
                f"{resp.status_code}: chave da API invalida ou sem os direitos "
                f"'Read application traffic' / 'Read event stream'."
            )
        if resp.status_code >= 400:
            raise TTNError(f"HTTP {resp.status_code}: {resp.text[:300]}")

        for raw in resp.iter_lines(decode_unicode=True):
            if not raw:
                continue
            line = raw.strip()
            # a API pode emitir SSE de verdade ("data: {...}") ou NDJSON puro
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "error" in obj and "result" not in obj:
                raise TTNError(f"erro da API: {obj['error']}")
            result = obj.get("result")
            if result:
                yield result

    def fetch(
        self,
        last: Optional[str] = "12h",
        after: Optional[str] = None,
        before: Optional[str] = None,
        field_mask: Optional[str] = None,
        max_pages: int = 50,
    ) -> list[Uplink]:
        """Baixa uplinks paginando com `after` ate esgotar.

        `last` e `after` sao mutuamente exclusivos na API; se `after` for dado,
        `last` e ignorado.
        """
        out: list[Uplink] = []
        seen: set[tuple] = set()
        cursor = after
        pages = 0

        while pages < max_pages:
            params: dict[str, Any] = {"order": "received_at", "limit": self.page_limit}
            if cursor:
                params["after"] = cursor
            elif last:
                params["last"] = last
            if before:
                params["before"] = before
            if field_mask:
                params["field_mask"] = field_mask

            page = [parse_uplink(r) for r in self._request(params)]
            pages += 1
            if not page:
                break

            fresh = 0
            for up in page:
                key = (up.received_at, up.f_cnt, up.frm_payload_b64)
                if key in seen:
                    continue
                seen.add(key)
                out.append(up)
                fresh += 1

            # pagina incompleta => acabou
            if len(page) < self.page_limit:
                break
            newest = max((u.received_at for u in page if u.received_at), default=None)
            if not newest or newest == cursor or fresh == 0:
                break
            cursor = newest

        out.sort(key=lambda u: (u.received_at or "", u.f_cnt or 0))
        return out

    def fetch_window(self, start: datetime, pad_s: int = 120) -> list[Uplink]:
        """Uplinks a partir de `start` (com folga), para casar com um run."""
        after = (start - timedelta(seconds=pad_s)).astimezone(timezone.utc)
        return self.fetch(last=None, after=after.isoformat().replace("+00:00", "Z"))

    # -- diagnostico ------------------------------------------------------

    def probe(self, last: str = "1h") -> dict:
        """Checa conectividade e se os campos criticos voltam. Usado pelo doctor."""
        info: dict[str, Any] = {"url": self.url, "field_mask_needed": False}
        ups = self.fetch(last=last)
        info["count"] = len(ups)
        if not ups:
            info["note"] = (
                "nenhum uplink na janela. Ou o dispositivo esta parado, ou a "
                "Storage Integration nao esta habilitada (ela nao faz backfill)."
            )
            return info

        sample = ups[-1]
        missing = [
            name
            for name, val in (
                ("frm_payload", sample.frm_payload_b64),
                ("settings.data_rate", sample.spreading_factor),
                ("rx_metadata", sample.gateways or None),
                ("f_cnt", sample.f_cnt),
            )
            if val in (None, [], "")
        ]
        if missing:
            info["field_mask_needed"] = True
            ups2 = self.fetch(last=last, field_mask=FIELD_MASK)
            if ups2:
                sample = ups2[-1]
                missing = [
                    n
                    for n, v in (
                        ("frm_payload", sample.frm_payload_b64),
                        ("settings.data_rate", sample.spreading_factor),
                        ("rx_metadata", sample.gateways or None),
                        ("f_cnt", sample.f_cnt),
                    )
                    if v in (None, [], "")
                ]
        info["missing_fields"] = missing
        info["gateways"] = sorted({g for u in ups for g in u.gateways})
        info["dev_addrs"] = sorted({u.dev_addr for u in ups if u.dev_addr})
        info["oldest"] = ups[0].received_at
        info["newest"] = ups[-1].received_at
        return info


def from_config(cfg) -> StorageClient:
    return StorageClient(
        region=cfg.get("ttn", "region", "au1"),
        app_id=cfg.require("ttn", "app_id"),
        api_key=cfg.require("ttn", "api_key"),
        device_id=cfg.get("ttn", "device_id") or None,
        page_limit=int(cfg.section("ttn").get("page_limit", 1000)),
    )
