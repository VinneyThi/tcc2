"""Contexto de execucao de um cenario.

Junta as pecas (serial, gateway, TTN) e cuida do que e igual em todo cenario:
diretorio do run, manifesto, sincronizacao por marcador no serial, e a analise
final (parse -> alinhamento -> metricas -> relatorio).

Duas regras operacionais embutidas aqui:

* **Nunca sincronizar por sleep fixo.** O intervalo entre TXs varia
  (`schedulerTime` em tcc2(), main.cpp:627), entao contar segundos e chute.
  Todo gatilho e uma string esperada no serial.
* **`systemctl start` retornar nao significa rede no ar.** A TTN leva de
  segundos a ~1 min para reestabelecer a sessao do gateway. O restore so e dado
  por concluido quando aparece evidencia positiva no serial (`Received ack`), e
  esse intervalo e registrado como latencia de INFRAESTRUTURA, separada da
  latencia de recuperacao do algoritmo.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import align as align_mod
from . import config as cfg_mod
from . import metrics as metrics_mod
from . import oracle as oracle_mod
from . import report as report_mod
from .gateway import GatewayController
from .lexer import lex_lines
from .serialtap import SerialTap, list_serial_ports, read_ndjson
from .ttn_events import EventTap
from .ttn_storage import StorageClient
from .txn import parse as parse_tokens

# ---------------------------------------------------------------------------
# marcadores do serial usados como gatilho
# ---------------------------------------------------------------------------

M = {
    "boot": r"Starting",
    "joined": r"EV_JOINED",
    "join_failed": r"EV_JOIN_FAILED",
    "txstart": r"EV_TXSTART",
    "txcomplete": r"EV_TXCOMPLETE \(includes",
    # ANCORADO no inicio da linha: "Received ack" e substring de "Dont Received
    # ack" (main.cpp:418 vs :779, ambos println), entao sem o ^ o gatilho de ACK
    # dispararia em cima de um NACK -- e gateway_up() usa exatamente esse gatilho
    # como evidencia de que a rede voltou.
    "ack": r"^Received ack",
    "nack": r"^Dont Received ack",
    "gps_point": r"Valor id decode",
    "do_send": r"\*\*do_send\*\*",
    "do_sendrenv": r"\*\*do_sendRenv\*\*",
    "solicita_conf": r"Enviado solicitando confirma",
    "envio_padrao": r"Envio padr.{1,3}o do Buffer",
    "enviorapido_on": r"^flagEnvioRapido 1\b",
    "keepalive_on": r"^flagKeepALiveSend 1\b",
    "confv_3": r"^FlagConfV 3\b",
    "falhabuff_2": r"^FlagFalhaBuff 2\b",
    "atraso": r"TAMANHO - POSCONF (-?\d+)",
    "memo": r"^Memo (\d+)",
    "caso_extremo": r"Caso extremo",
    "setconf": r"\*\*SETCONF",
    "bigend": r"\*\*LoadBuffBigEnd1\*\*",
}

RX_ATRASO = re.compile(M["atraso"])


class ScenarioError(RuntimeError):
    pass


@dataclass
class Timeline:
    """Eventos marcados pelo cenario, com timestamp do host."""

    events: list[dict] = field(default_factory=list)

    def mark(self, what: str, /, **kw: Any) -> dict:
        # "what" e posicional-only: varios dicts que chegam aqui (Action.to_dict,
        # por exemplo) tem uma chave "what" propria, e sem a barra isso virava
        # "got multiple values for argument". Se ainda assim vier um "what" nos
        # kwargs, ele e renomeado em vez de sobrescrever o do evento.
        if "what" in kw:
            kw["detail_what"] = kw.pop("what")
        ev = {
            "what": what,
            "t": round(time.monotonic(), 3),
            "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            **kw,
        }
        self.events.append(ev)
        return ev

    def first(self, what: str) -> Optional[dict]:
        return next((e for e in self.events if e["what"] == what), None)

    def last(self, what: str) -> Optional[dict]:
        return next((e for e in reversed(self.events) if e["what"] == what), None)


@dataclass
class RunContext:
    scenario: str
    cfg: cfg_mod.Config
    outdir: Path
    tap: Optional[SerialTap] = None
    gw: Optional[GatewayController] = None
    events: Optional[EventTap] = None
    storage: Optional[StorageClient] = None
    timeline: Timeline = field(default_factory=Timeline)
    started_utc: Optional[datetime] = None
    t0: float = 0.0
    extra: dict = field(default_factory=dict)
    log_lines: list[str] = field(default_factory=list)

    # -- log -------------------------------------------------------------

    def log(self, msg: str) -> None:
        stamp = f"[{time.monotonic() - self.t0:7.1f}s]"
        line = f"{stamp} {msg}"
        print(line, flush=True)
        self.log_lines.append(line)

    def rel(self, t: Optional[float] = None) -> float:
        """Instante no MESMO referencial dos timestamps das linhas do serial.

        SerialTap carimba cada linha com `monotonic() - tap.t0`, e tap.t0 e
        depois de ctx.t0 (conexao SSH, stream de eventos). Misturar os dois
        referenciais deslocaria a janela do apagao em alguns segundos, o que
        contamina exatamente a fronteira que as metricas medem.
        """
        base = self.tap.t0 if self.tap is not None else self.t0
        return round((t if t is not None else time.monotonic()) - base, 3)

    # -- parametros ------------------------------------------------------

    @property
    def backlog_target(self) -> int:
        return int(self.cfg.section("run").get("backlog_target", 120))

    @property
    def gps_period(self) -> int:
        return int(self.cfg.section("run").get("gps_period_s", 10))

    @property
    def seed(self) -> int:
        return int(self.cfg.section("run").get("seed", 20260828))

    # -- espera por marcador ---------------------------------------------

    def wait(self, marker: str, timeout: float, note: str = "") -> Optional[str]:
        rx = M.get(marker, marker)
        assert self.tap is not None
        line = self.tap.wait_for(rx, timeout)
        if line is None:
            self.log(f"TIMEOUT esperando '{marker}' ({timeout:.0f}s) {note}")
            self.timeline.mark("timeout", marker=marker, note=note)
            return None
        self.log(f"gatilho '{marker}' -> {line.s[:90]}")
        self.timeline.mark("trigger", marker=marker, line=line.s[:200], note=note)
        return line.s

    def wait_count(self, marker: str, count: int, timeout: float, label: str = "") -> int:
        rx = M.get(marker, marker)
        assert self.tap is not None
        last_report = [0]

        def progress(seen: int, line) -> None:
            if seen - last_report[0] >= max(1, count // 10):
                last_report[0] = seen
                self.log(f"  {label or marker}: {seen}/{count}")

        got = self.tap.count_until(rx, count, timeout, on_progress=progress)
        self.timeline.mark("count", marker=marker, wanted=count, got=got)
        if got < count:
            self.log(f"AVISO: so {got}/{count} de '{marker}' em {timeout:.0f}s")
        return got

    def current_atraso(self, timeout: float = 60.0) -> Optional[int]:
        """Le o proximo `TAMANHO - POSCONF <n>` que passar no serial."""
        line = self.wait("atraso", timeout)
        if line is None:
            return None
        m = RX_ATRASO.search(line)
        return int(m.group(1)) if m else None

    def wait_atraso_below(self, limit: int, timeout: float) -> bool:
        """Espera o auxAtraso reportado cair abaixo de `limit`.

        NB: comportamento observado, nao prova de entrega -- ver metrics.py.
        """
        assert self.tap is not None
        q = self.tap.subscribe()
        deadline = time.monotonic() + timeout
        last = None
        try:
            while time.monotonic() < deadline:
                line = self.tap.wait_for(RX_ATRASO, min(30.0, deadline - time.monotonic()), q)
                if line is None:
                    continue
                m = RX_ATRASO.search(line.s)
                if not m:
                    continue
                val = int(m.group(1))
                if val != last:
                    self.log(f"  auxAtraso = {val}")
                    last = val
                if val <= limit:
                    self.timeline.mark("atraso_converged", value=val)
                    return True
            return False
        finally:
            self.tap.unsubscribe(q)

    # -- controle do gateway ---------------------------------------------

    def gateway_down(self, mode: str = "total") -> None:
        assert self.gw is not None
        if mode == "total":
            act = self.gw.total_stop()
        else:
            act = self.gw.ack_only_block()
        self.log(f"gateway DOWN ({mode}) rc={act.rc} em {act.duration_s}s")
        self.timeline.mark("gateway_down", mode=mode, action=act.to_dict())

    def gateway_up(self, mode: str = "total", wait_evidence: bool = True) -> Optional[float]:
        """Religa o gateway e mede a latencia ATE a rede voltar de verdade.

        Retorna os segundos entre o comando e o primeiro `Received ack` no
        serial -- latencia de infraestrutura, a ser descontada das metricas do
        algoritmo. None se nao houve evidencia dentro do timeout.
        """
        assert self.gw is not None
        if mode == "total":
            act = self.gw.total_start()
        else:
            act = self.gw.ack_only_unblock()
        self.log(f"gateway UP ({mode}) rc={act.rc} em {act.duration_s}s")
        self.timeline.mark("gateway_up", mode=mode, action=act.to_dict())

        if not wait_evidence:
            return None
        t0 = time.monotonic()
        unit_s = self.gw.wait_service_active(timeout=90)
        self.log(f"  unit ativa apos {unit_s}s (isso ainda NAO e rede no ar)")
        line = self.wait("ack", timeout=300, note="evidencia positiva de rede no ar")
        if line is None:
            self.timeline.mark("infra_latency", value=None)
            return None
        latency = round(time.monotonic() - t0, 2)
        self.log(f"  rede confirmada no ar apos {latency}s (latencia de infraestrutura)")
        self.timeline.mark("infra_latency", value=latency, unit_active_s=unit_s)
        return latency

    def watchdog(self, seconds: float) -> bool:
        """True se a placa ficou `seconds` em silencio total (travamento)."""
        assert self.tap is not None
        stalled = self.tap.silence_for(seconds)
        if stalled:
            self.log(f"ALERTA: {seconds:.0f}s de silencio total no serial")
            self.timeline.mark("stall_detected", seconds=seconds)
        return stalled


# ---------------------------------------------------------------------------
# preparacao / finalizacao
# ---------------------------------------------------------------------------


def resolve_port(cfg: cfg_mod.Config) -> str:
    want = cfg.get("serial", "port", "auto")
    ports = list_serial_ports()
    if want and want != "auto":
        return want
    if len(ports) == 1:
        return ports[0][0]
    if not ports:
        raise ScenarioError("nenhuma porta serial encontrada")
    raise ScenarioError(
        "mais de uma porta serial disponivel; defina [serial].port no config.toml:\n"
        + "\n".join(f"  {d} - {desc}" for d, desc in ports)
    )


def prepare(scenario: str, cfg: cfg_mod.Config, *, need_gateway: bool = True,
            dry_run: bool = False, pre_stop_gateway: bool = False) -> RunContext:
    from .gateway import from_config as gw_from_config
    from .ttn_events import from_config as ev_from_config
    from .ttn_storage import from_config as st_from_config

    outdir = cfg_mod.new_run_dir(scenario)
    ctx = RunContext(scenario=scenario, cfg=cfg, outdir=outdir)
    ctx.t0 = time.monotonic()
    ctx.started_utc = datetime.now(timezone.utc)
    ctx.log(f"run dir: {outdir}")

    fw = cfg_mod.firmware_fingerprint()
    if fw.get("git_dirty"):
        ctx.log(
            "AVISO: worktree com mudancas nao commitadas - o binario sob teste "
            "nao esta fixado e o run nao e reproduzivel"
        )
    ctx.log(f"firmware sha256: {fw.get('firmware_sha256')}")

    if need_gateway:
        ctx.gw = gw_from_config(cfg, dry_run=dry_run)
        ctx.gw.connect()
        fwd = ctx.gw.detect_forwarder()
        ctx.log(f"gateway {ctx.gw.host} unit={ctx.gw.unit} forwarder={fwd} "
                f"ack_only={ctx.gw.resolved_ack_only_mode()}")
        if pre_stop_gateway:
            # C9 precisa da rede fora ANTES do boot, e abrir a porta serial ja
            # reseta a placa e dispara o join.
            ctx.log("derrubando o gateway ANTES de abrir a porta (boot sem rede)")
            ctx.gw.total_stop()
        elif not ctx.gw.is_active():
            ctx.log("AVISO: a unit do gateway nao esta ativa; ligando antes de comecar")
            ctx.gw.total_start()
            time.sleep(5)

    try:
        ctx.storage = st_from_config(cfg)
        ctx.events = ev_from_config(cfg, outdir).start()
        ctx.log("stream de eventos da TTN iniciado")
    except Exception as exc:  # a falta da TTN nao pode impedir a captura serial
        ctx.log(f"AVISO: TTN indisponivel ({exc})")

    port = resolve_port(cfg)
    ctx.log(f"abrindo {port} (a abertura reseta a placa; esse reset e o t0 do run)")
    ctx.tap = SerialTap(
        port=port,
        outdir=outdir,
        baud=int(cfg.section("serial").get("baud", 115200)),
        reset_on_open=bool(cfg.section("serial").get("reset_on_open", True)),
    ).start()

    ctx.extra["port"] = port
    ctx.extra["firmware"] = fw
    return ctx


def finish(ctx: RunContext, *, outage_window=None, infra_latency_s=None,
           sd_csv: Optional[Path] = None) -> dict:
    """Encerra a captura, baixa o storage, analisa e escreve o relatorio."""
    if ctx.tap is not None:
        ctx.tap.stop()
        ctx.log(f"serial encerrado: {ctx.tap.line_count} linhas, {ctx.tap.bytes_read} bytes")
    if ctx.events is not None:
        ctx.events.stop()
        ctx.log(f"eventos TTN: {json.dumps(ctx.events.summary().get('counts', {}))[:200]}")

    uplinks: list = []
    if ctx.storage is not None and ctx.started_utc is not None:
        try:
            ctx.log("baixando o storage da TTN...")
            uplinks = ctx.storage.fetch_window(ctx.started_utc)
            ctx.log(f"  {len(uplinks)} uplinks na janela do run")
            (ctx.outdir / "ttn_storage.ndjson").write_text(
                "\n".join(json.dumps(u.to_dict(), ensure_ascii=False) for u in uplinks),
                encoding="utf-8",
            )
        except Exception as exc:
            ctx.log(f"AVISO: falha ao baixar o storage ({exc})")

    # Sem isto o replay perde a janela do apagao e nao consegue recomputar
    # outage_recall, que e justamente o criterio principal de T1/T2.
    if outage_window is not None:
        ctx.extra["outage_window"] = list(outage_window)
    if infra_latency_s is not None:
        ctx.extra["infra_latency_s"] = infra_latency_s

    return analyze(
        ctx.outdir,
        scenario=ctx.scenario,
        cfg=ctx.cfg,
        uplinks=uplinks,
        outage_window=outage_window,
        infra_latency_s=infra_latency_s,
        gateway_actions=[a.to_dict() for a in ctx.gw.actions] if ctx.gw else None,
        timeline=ctx.timeline.events,
        sd_csv=sd_csv,
        extra=ctx.extra,
        log_lines=ctx.log_lines,
    )


def analyze(
    outdir: Path,
    *,
    scenario: str,
    cfg: cfg_mod.Config,
    uplinks: Optional[list] = None,
    outage_window=None,
    infra_latency_s=None,
    gateway_actions=None,
    timeline=None,
    sd_csv: Optional[Path] = None,
    extra: Optional[dict] = None,
    log_lines: Optional[list[str]] = None,
) -> dict:
    """Analise offline: serve tanto para o fim de um run quanto para `replay`."""
    outdir = Path(outdir)
    lines_path = outdir / "lines.ndjson"
    if not lines_path.exists():
        raise ScenarioError(f"{lines_path} nao existe")

    tokens = list(lex_lines(read_ndjson(lines_path)))
    parsed = parse_tokens(tokens)

    gt = oracle_mod.from_gps_points(parsed.gps_points)
    if sd_csv is not None:
        oracle_mod.merge_csv_file(gt, sd_csv)

    if uplinks is None:
        uplinks = _load_uplinks(outdir)

    # Reprocessamento (replay) nao recebe timeline nem janela de apagao; sem
    # recupera-los do manifesto do run original, o replay REDUZIRIA o relatorio
    # -- perderia outage_recall, o cronograma de quedas do T2 e a linha do tempo.
    prev = {}
    man_path = outdir / "manifest.json"
    if man_path.exists():
        try:
            prev = json.loads(man_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            prev = {}
    prev_extra = prev.get("scenario_extra") or {}
    if extra is None and prev_extra:
        extra = prev_extra
    if timeline is None and prev.get("timeline"):
        timeline = prev["timeline"]
    if outage_window is None and prev_extra.get("outage_window"):
        outage_window = tuple(prev_extra["outage_window"])
    if infra_latency_s is None and prev_extra.get("infra_latency_s") is not None:
        infra_latency_s = prev_extra["infra_latency_s"]

    dev_addrs = [d for sess in parsed.sessions for d in (sess.devaddrs or [])]
    alignment = align_mod.align(parsed.transactions, uplinks, dev_addr=dev_addrs)

    run_cfg = cfg.section("run")
    m = metrics_mod.compute(
        parsed,
        alignment,
        gt,
        scenario=scenario,
        heap_floor=int(run_cfg.get("heap_floor", 40000)),
        stall_timeout_s=float(run_cfg.get("stall_timeout_s", 120)),
        outage_recall_threshold=float(run_cfg.get("outage_recall_threshold", 0.60)),
        outage_window=outage_window,
        infra_latency_s=infra_latency_s,
        gateway_actions=gateway_actions,
        target_branches=_targets_for(scenario),
    )

    manifest = cfg_mod.build_manifest(scenario, cfg, extra={"scenario_extra": extra or {}})
    # started_utc identifica a janela do run; regerar no replay faria o
    # relatorio apontar para o horario do reprocessamento e arrastar uplinks de
    # outros runs para dentro da janela.
    if prev.get("started_utc"):
        manifest["started_utc"] = prev["started_utc"]
    # O fingerprint do firmware e a PROVENIENCIA do run: qual binario, de qual
    # commit, produziu aquele raw.log. build_manifest() o recalcula a partir da
    # worktree ATUAL, entao um replay estampava no run antigo o binario e o HEAD
    # do momento do reprocessamento -- inclusive commits que nao existiam quando
    # o run foi capturado. Isso anula exatamente a garantia que o README promete
    # ("o binario testado e o registrado, verificavel depois") e falseia o lado A
    # de qualquer A/B. O do run original manda; replay nunca reescreve.
    if prev.get("firmware"):
        manifest["firmware"] = prev["firmware"]
    if timeline is not None:
        manifest["timeline"] = timeline
    if log_lines:
        (outdir / "run.log").write_text("\n".join(log_lines), encoding="utf-8")

    report_mod.write_all(
        outdir,
        scenario=scenario,
        manifest=manifest,
        parse=parsed,
        alignment=alignment,
        gt=gt,
        metrics=m,
        extra={"timeline": timeline or [], **(extra or {})},
    )
    return {"outdir": outdir, "metrics": m, "parse": parsed, "align": alignment, "gt": gt}


def _targets_for(scenario: str) -> list[str]:
    """Ramos que o cenario existe para exercitar (vazio = sem alvo declarado)."""
    try:
        from scenarios import TARGETS

        return TARGETS.get(scenario, [])
    except Exception:
        return []


def _load_uplinks(outdir: Path) -> list:
    """Recarrega o ttn_storage.ndjson de um run anterior (para replay)."""
    from .ttn_storage import Uplink
    from .protocol import PayloadError, decode

    path = Path(outdir) / "ttn_storage.ndjson"
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        d = json.loads(raw)
        payload = None
        perr = d.get("payload_error")
        pd = d.get("payload")
        if pd and pd.get("hex"):
            try:
                payload = decode(bytes.fromhex(pd["hex"]))
            except (PayloadError, ValueError) as exc:
                perr = str(exc)
        out.append(
            Uplink(
                received_at=d.get("received_at", ""),
                f_cnt=d.get("f_cnt"),
                f_port=d.get("f_port"),
                dev_addr=d.get("dev_addr"),
                device_id=d.get("device_id"),
                confirmed=bool(d.get("confirmed")),
                frm_payload_b64=d.get("frm_payload"),
                payload=payload,
                payload_error=perr,
                frequency=d.get("frequency"),
                spreading_factor=d.get("sf"),
                bandwidth=d.get("bandwidth"),
                airtime_s=d.get("airtime_s"),
                gateways=d.get("gateways", []),
                rssi=d.get("rssi"),
                snr=d.get("snr"),
                raw=d,
            )
        )
    return out
