"""Stream de eventos da TTN (SSE) -- oraculo complementar, ao vivo.

O Storage e o oraculo principal (e o que o TCC exige), mas ele so registra
uplinks. Tres coisas que so o stream de eventos entrega, e que importam muito
para os cenarios:

* `ns.down.data.schedule.attempt` / `.fail` -- literalmente "o ACK foi
  agendado / falhou". E a prova, do lado da rede, de que o NACK que o firmware
  viu era real e nao um artefato do rxDelay=1.
* `gs.gateway.disconnect` / `gs.gateway.connect` -- marca o instante em que a
  TTN percebeu a queda e a volta do Pi. E dai que sai a latencia de
  infraestrutura, que precisa ser DESCONTADA das metricas do algoritmo:
  `systemctl start` retornar nao significa rede no ar.
* eventos durante o apagao TOTAL, quando o Storage nao registra nada.

Roda numa thread, grava NDJSON, e reconecta sozinho com backoff.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Union

import requests

BASE = "https://{region}.cloud.thethings.network/api/v3"

INTERESTING = (
    "ns.up.data.receive",
    "as.up.data.forward",
    "ns.down.data.schedule.attempt",
    "ns.down.data.schedule.fail",
    "gs.gateway.connect",
    "gs.gateway.disconnect",
    "gs.up.receive",
    "js.join.accept",
    "ns.mac.rejoin_param_setup",
)


@dataclass
class EventTap:
    region: str
    app_id: str
    api_key: str
    outdir: Union[str, Path]
    device_id: Optional[str] = None
    on_event: Optional[Callable[[dict], None]] = None

    _stop: threading.Event = field(default_factory=threading.Event, repr=False)
    _thread: Optional[threading.Thread] = field(default=None, repr=False)
    counts: dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None
    connected: bool = False

    def __post_init__(self) -> None:
        self.outdir = Path(self.outdir)
        self.outdir.mkdir(parents=True, exist_ok=True)
        self.path = self.outdir / "ttn_events.ndjson"

    # -- ciclo de vida ---------------------------------------------------

    def start(self) -> "EventTap":
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ttn-events", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> "EventTap":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # -- interno ---------------------------------------------------------

    def _identifiers(self) -> list[dict]:
        if self.device_id:
            return [
                {
                    "device_ids": {
                        "application_ids": {"application_id": self.app_id},
                        "device_id": self.device_id,
                    }
                }
            ]
        return [{"application_ids": {"application_id": self.app_id}}]

    def _loop(self) -> None:
        url = BASE.format(region=self.region) + "/events"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }
        body = {"identifiers": self._identifiers(), "tail": 0}
        backoff = 1.0

        with self.path.open("a", encoding="utf-8") as fh:
            while not self._stop.is_set():
                try:
                    with requests.post(
                        url, headers=headers, json=body, stream=True, timeout=(10, None)
                    ) as resp:
                        if resp.status_code >= 400:
                            self.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                            self.connected = False
                            time.sleep(min(backoff, 30))
                            backoff *= 2
                            continue
                        self.connected = True
                        self.error = None
                        backoff = 1.0
                        for raw in resp.iter_lines(decode_unicode=True):
                            if self._stop.is_set():
                                break
                            if not raw:
                                continue
                            line = raw.strip()
                            if line.startswith("data:"):
                                line = line[5:].strip()
                            if not line.startswith("{"):
                                continue
                            try:
                                obj = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            ev = obj.get("result", obj)
                            name = ev.get("name", "?")
                            self.counts[name] = self.counts.get(name, 0) + 1
                            rec = {
                                "captured_utc": datetime.now(timezone.utc).isoformat(
                                    timespec="milliseconds"
                                ),
                                "name": name,
                                "time": ev.get("time"),
                                "identifiers": ev.get("identifiers"),
                                "data": ev.get("data"),
                            }
                            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                            fh.flush()
                            if self.on_event is not None:
                                try:
                                    self.on_event(rec)
                                except Exception:  # pragma: no cover
                                    pass
                except requests.RequestException as exc:
                    self.connected = False
                    self.error = str(exc)[:200]
                    time.sleep(min(backoff, 30))
                    backoff *= 2

    # -- consulta --------------------------------------------------------

    def summary(self) -> dict:
        return {
            "connected": self.connected,
            "error": self.error,
            "counts": dict(sorted(self.counts.items(), key=lambda kv: -kv[1])),
            "downlink_attempts": self.counts.get("ns.down.data.schedule.attempt", 0),
            "downlink_failures": self.counts.get("ns.down.data.schedule.fail", 0),
            "gateway_disconnects": self.counts.get("gs.gateway.disconnect", 0),
            "gateway_connects": self.counts.get("gs.gateway.connect", 0),
        }


def read_events(path: Union[str, Path]) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if raw:
                try:
                    out.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
    return out


def from_config(cfg, outdir, on_event=None) -> EventTap:
    return EventTap(
        region=cfg.get("ttn", "region", "au1"),
        app_id=cfg.require("ttn", "app_id"),
        api_key=cfg.require("ttn", "api_key"),
        device_id=cfg.get("ttn", "device_id") or None,
        outdir=outdir,
        on_event=on_event,
    )
