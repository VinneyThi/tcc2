"""Captura do serial, sem perder byte.

Regras que este modulo existe para garantir:

* Um unico processo e dono da porta durante todo o run. `pio device monitor`
  nao pode estar aberto -- a porta e exclusiva no Windows.
* A thread que le a porta SO le. Toda I/O de disco acontece em outra thread,
  atras de uma fila. Uma pausa de escrita nao pode estourar o buffer do driver.
* Nao existe numero de sequencia no serial do firmware, entao uma linha perdida
  e indetectavel diretamente. Dois relogios do proprio dispositivo servem de
  detector indireto: os_getTime() no topo de todo onEvent (main.cpp:701) e o
  `Memo <heap>` a cada 10 s em loop2 (main.cpp:874).
* Abrir a porta reseta a placa (auto-reset por DTR/RTS do CH9102). Em vez de
  lutar contra isso, o reset e o t0 canonico do run. Corolario: nao da para
  anexar o harness no meio de um run.
"""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional, Pattern, Union

try:  # pyserial 3.5 ja vem com o PlatformIO
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    serial = None
    list_ports = None


DEFAULT_BAUD = 115200
RX_BUFFER = 1 << 20  # 1 MiB no driver, para aguentar rajadas


@dataclass
class Line:
    n: int  # numero da linha desde o inicio da captura
    t: float  # relogio monotonico do host
    utc: str  # ISO-8601 UTC
    s: str  # texto ja decodificado, sem \r\n

    def to_dict(self) -> dict:
        return {"n": self.n, "t": self.t, "utc": self.utc, "s": self.s}


def list_serial_ports() -> list[tuple[str, str]]:
    """(device, descricao) das portas disponiveis."""
    if list_ports is None:
        return []
    return [(p.device, p.description or "") for p in list_ports.comports()]


class SerialTap:
    """Le uma porta serial e grava raw.log + lines.ndjson, com timestamps do host."""

    def __init__(
        self,
        port: str,
        outdir: Union[str, Path],
        baud: int = DEFAULT_BAUD,
        reset_on_open: bool = True,
    ):
        if serial is None:  # pragma: no cover
            raise RuntimeError("pyserial nao esta instalado (pip install pyserial)")
        self.port = port
        self.baud = baud
        self.outdir = Path(outdir)
        self.outdir.mkdir(parents=True, exist_ok=True)
        self.reset_on_open = reset_on_open

        self._ser: Optional["serial.Serial"] = None
        self._stop = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._writer: Optional[threading.Thread] = None
        self._write_q: "queue.Queue[Optional[Line]]" = queue.Queue(maxsize=100_000)
        self._subs: list["queue.Queue[Line]"] = []
        self._subs_lock = threading.Lock()

        self.t0 = 0.0
        self.line_count = 0
        self.bytes_read = 0
        self.raw_path = self.outdir / "raw.log"
        self.ndjson_path = self.outdir / "lines.ndjson"

    # -- ciclo de vida ---------------------------------------------------

    def start(self) -> "SerialTap":
        self._ser = serial.Serial()
        self._ser.port = self.port
        self._ser.baudrate = self.baud
        self._ser.timeout = 0.2
        # Abre com as duas linhas em repouso para NAO resetar por acidente; o
        # reset, quando pedido, e um pulso explicito logo abaixo.
        self._ser.dtr = False
        self._ser.rts = False
        self._ser.open()
        try:
            self._ser.set_buffer_size(rx_size=RX_BUFFER, tx_size=4096)
        except (AttributeError, OSError):
            pass  # so existe no Win32; noutros SOs o default ja e grande
        self._ser.reset_input_buffer()

        if self.reset_on_open:
            self.hard_reset()

        self.t0 = time.monotonic()
        self._stop.clear()
        self._writer = threading.Thread(target=self._write_loop, name="tap-writer", daemon=True)
        self._writer.start()
        self._reader = threading.Thread(target=self._read_loop, name="tap-reader", daemon=True)
        self._reader.start()
        return self

    def hard_reset(self) -> None:
        """Reseta o ESP32 pelo circuito de auto-reset (RTS->EN, DTR->GPIO0).

        Abrir a porta NAO reseta a placa por si so -- depende de como o driver
        trata DTR/RTS na abertura. No CH9102 deste T-Beam nao resetava: a
        captura comecava no meio de uma sessao ja joinada, sem o "Starting", e
        o cenario ficava esperando um boot que nunca vinha.

        A sequencia e a mesma que o esptool usa para um reset de EXECUCAO:
        GPIO0 mantido alto o tempo todo (senao a placa cai no bootloader) e um
        pulso baixo em EN.
        """
        assert self._ser is not None
        self._ser.dtr = False  # GPIO0 alto -> boot normal
        self._ser.rts = True   # EN baixo   -> chip em reset
        time.sleep(0.12)
        self._ser.rts = False  # EN alto    -> executa
        time.sleep(0.05)
        self._ser.reset_input_buffer()

    def stop(self) -> None:
        self._stop.set()
        if self._reader is not None:
            self._reader.join(timeout=3)
        self._write_q.put(None)
        if self._writer is not None:
            self._writer.join(timeout=5)
        if self._ser is not None and self._ser.is_open:
            self._ser.close()

    def __enter__(self) -> "SerialTap":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # -- threads ---------------------------------------------------------

    def _read_loop(self) -> None:
        """Unica responsabilidade: tirar bytes da porta o mais rapido possivel."""
        assert self._ser is not None
        buf = bytearray()
        raw = self.raw_path.open("ab")
        try:
            while not self._stop.is_set():
                try:
                    chunk = self._ser.read(4096)
                except (OSError, serial.SerialException):
                    break
                if not chunk:
                    continue
                self.bytes_read += len(chunk)
                raw.write(chunk)
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    piece = bytes(buf[:idx])
                    del buf[: idx + 1]
                    self._emit(piece)
            if buf:
                self._emit(bytes(buf))
        finally:
            raw.flush()
            raw.close()

    def _emit(self, piece: bytes) -> None:
        text = piece.rstrip(b"\r").decode("utf-8", errors="replace")
        self.line_count += 1
        line = Line(
            n=self.line_count,
            t=round(time.monotonic() - self.t0, 4),
            utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            s=text,
        )
        try:
            self._write_q.put_nowait(line)
        except queue.Full:  # pragma: no cover
            pass
        with self._subs_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(line)
            except queue.Full:  # pragma: no cover
                pass

    def _write_loop(self) -> None:
        with self.ndjson_path.open("a", encoding="utf-8") as fh:
            pending = 0
            while True:
                item = self._write_q.get()
                if item is None:
                    fh.flush()
                    return
                fh.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")
                pending += 1
                if pending >= 50:
                    fh.flush()
                    pending = 0

    # -- consumo ---------------------------------------------------------

    def subscribe(self, maxsize: int = 50_000) -> "queue.Queue[Line]":
        q: "queue.Queue[Line]" = queue.Queue(maxsize=maxsize)
        with self._subs_lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[Line]") -> None:
        with self._subs_lock:
            if q in self._subs:
                self._subs.remove(q)

    def wait_for(
        self,
        pattern: Union[str, Pattern[str]],
        timeout: float,
        q: Optional["queue.Queue[Line]"] = None,
    ) -> Optional[Line]:
        """Bloqueia ate uma linha casar `pattern`. None em timeout.

        Sincronizar por marcador no serial, nunca por sleep fixo: o intervalo
        entre TXs varia (schedulerTime em tcc2()), entao contar segundos e
        chute.
        """
        rx = re.compile(pattern) if isinstance(pattern, str) else pattern
        own = q is None
        if q is None:
            q = self.subscribe()
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    line = q.get(timeout=min(remaining, 0.5))
                except queue.Empty:
                    continue
                if rx.search(line.s):
                    return line
        finally:
            if own:
                self.unsubscribe(q)

    def count_until(
        self,
        pattern: Union[str, Pattern[str]],
        count: int,
        timeout: float,
        on_progress=None,
    ) -> int:
        """Espera `count` ocorrencias de `pattern`. Retorna quantas viu."""
        rx = re.compile(pattern) if isinstance(pattern, str) else pattern
        q = self.subscribe()
        seen = 0
        deadline = time.monotonic() + timeout
        try:
            while seen < count and time.monotonic() < deadline:
                try:
                    line = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if rx.search(line.s):
                    seen += 1
                    if on_progress is not None:
                        on_progress(seen, line)
            return seen
        finally:
            self.unsubscribe(q)

    def silence_for(self, seconds: float) -> bool:
        """True se a porta ficou `seconds` sem NENHUMA linha (detector de travamento)."""
        q = self.subscribe()
        try:
            try:
                q.get(timeout=seconds)
                return False
            except queue.Empty:
                return True
        finally:
            self.unsubscribe(q)


# ---------------------------------------------------------------------------
# replay offline
# ---------------------------------------------------------------------------


def read_ndjson(path: Union[str, Path]) -> Iterator[dict]:
    """Le um lines.ndjson gravado por um run anterior."""
    with Path(path).open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if raw:
                yield json.loads(raw)


def read_raw_log(path: Union[str, Path]) -> Iterator[dict]:
    """Le um raw.log cru (sem timestamps) e sintetiza a estrutura de registro.

    Serve para reprocessar capturas feitas por fora do harness -- por exemplo
    os logs de test/logs/ da branch master-tcc2-simulador.
    """
    with Path(path).open("rb") as fh:
        for n, raw in enumerate(fh, start=1):
            text = raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
            yield {"n": n, "t": 0.0, "utc": "", "s": text}
