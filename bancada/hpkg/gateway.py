"""Controle do gateway no Raspberry Pi por SSH.

Dois modos de falha, deliberadamente distintos:

* **TOTAL** -- `systemctl stop <unit>`. Apagao real: nada sobe nem desce. E o
  que T1/T2 precisam. Custo: durante o apagao a TTN nao registra nada, entao a
  unica testemunha e o serial + o CSV do SD -- que sao o proprio sujeito do
  teste. Por isso o modo abaixo existe.

* **ACK-ONLY** -- o uplink continua subindo e sendo registrado na TTN, mas o
  ACK nao desce. Como o firmware so enxerga a rede por "veio ACK ou nao"
  (EV_LINK_DEAD e codigo morto aqui, e em envios nao-confirmados o firmware
  forca rxDelay=1 enquanto a TTN usa Rx1Delay=5s), isso produz exatamente o
  mesmo efeito na maquina de estados -- com a vantagem de manter a verdade dos
  dois lados. E o modo certo para a matriz de cobertura de ramos.

  - Semtech UDP: `iptables -I INPUT -p udp --sport 1700 -j DROP` derruba os
    PULL_RESP (downlink) e preserva os PUSH_DATA (uplink).
  - Basics Station: e um unico WebSocket, iptables nao separa direcao. Ai a
    alternativa e mudar o Rx1Delay do end-device na TTN (o firmware sobrescreve
    LMIC.rxDelay=5 na mao, entao perde o ACK enquanto o uplink continua
    registrado). Server-side, reversivel, nao toca no firmware.

Invariante de seguranca: o gateway NUNCA fica derrubado ao fim do processo.
`restore()` roda no __exit__ e tambem num atexit.
"""

from __future__ import annotations

import atexit
import shlex
import time
from dataclasses import dataclass, field
from typing import Optional

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

FORWARDER_SEMTECH = "semtech-udp"
FORWARDER_BASICSTATION = "basicstation"
FORWARDER_UNKNOWN = "unknown"

# Assinaturas procuradas na unit / no ExecStart para identificar o forwarder.
_SEMTECH_HINTS = ("lora_pkt_fwd", "packet_forwarder", "poly_pkt_fwd", "mp_pkt_fwd")
_BASICS_HINTS = ("basicstation", "station.conf", "/lora/station", "bin/station")


class GatewayError(RuntimeError):
    pass


@dataclass
class Action:
    """Uma acao de controle, com a latencia real medida."""

    what: str
    started: float
    duration_s: float
    rc: int
    detail: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class GatewayController:
    host: str
    user: str
    password: str
    unit: str = "ttn-service"
    port: int = 22
    sudo: bool = True
    udp_forwarder_port: int = 1700
    ack_only_mode: str = "auto"
    dry_run: bool = False

    _client: Optional["paramiko.SSHClient"] = field(default=None, repr=False)
    forwarder: str = FORWARDER_UNKNOWN
    actions: list[Action] = field(default_factory=list)
    _service_stopped: bool = False
    _iptables_active: bool = False

    # -- ciclo de vida ---------------------------------------------------

    def connect(self, timeout: float = 10.0) -> "GatewayController":
        if self.dry_run:
            return self
        if paramiko is None:
            raise GatewayError(
                "paramiko nao esta instalado. Rode: pip install paramiko\n"
                "(a autenticacao por senha exige paramiko; com chave SSH daria "
                "para usar o ssh.exe nativo do Windows)"
            )
        if not self.host or not self.user:
            raise GatewayError("config [gateway]: host e user sao obrigatorios")
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        cli.connect(
            hostname=self.host,
            port=self.port,
            username=self.user,
            password=self.password,
            timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        self._client = cli
        atexit.register(self.restore)
        return self

    def close(self) -> None:
        self.restore()
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "GatewayController":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- execucao --------------------------------------------------------

    def run(self, cmd: str, timeout: float = 20.0) -> tuple[int, str, str]:
        if self.dry_run:
            return 0, f"[dry-run] {cmd}", ""
        if self._client is None:
            raise GatewayError("nao conectado; chame connect() primeiro")
        stdin, stdout, stderr = self._client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def _sudo(self, cmd: str) -> str:
        # -n: nunca pedir senha. A entrada NOPASSWD no Pi deve ser restrita aos
        # comandos exatos usados aqui, nunca ALL.
        return f"sudo -n {cmd}" if self.sudo else cmd

    def _timed(self, what: str, cmd: str, timeout: float = 20.0) -> Action:
        t0 = time.monotonic()
        rc, out, err = self.run(cmd, timeout=timeout)
        act = Action(
            what=what,
            started=t0,
            duration_s=round(time.monotonic() - t0, 3),
            rc=rc,
            detail=(out or err).strip()[:400],
        )
        self.actions.append(act)
        return act

    # -- descoberta ------------------------------------------------------

    def detect_forwarder(self) -> str:
        """Identifica o tipo de packet forwarder pela unit systemd."""
        if self.dry_run:
            self.forwarder = FORWARDER_SEMTECH
            return self.forwarder
        rc, out, _ = self.run(f"systemctl cat {shlex.quote(self.unit)}")
        blob = out.lower()
        if rc != 0 or not blob:
            rc2, out2, _ = self.run(
                f"systemctl show {shlex.quote(self.unit)} -p ExecStart --value"
            )
            blob = (out2 or "").lower()
        if any(h in blob for h in _BASICS_HINTS):
            self.forwarder = FORWARDER_BASICSTATION
        elif any(h in blob for h in _SEMTECH_HINTS):
            self.forwarder = FORWARDER_SEMTECH
        else:
            self.forwarder = FORWARDER_UNKNOWN
        return self.forwarder

    def is_active(self) -> bool:
        rc, out, _ = self.run(f"systemctl is-active {shlex.quote(self.unit)}")
        return out.strip() == "active"

    def probe(self) -> dict:
        """Diagnostico read-only, para o `run.py doctor`."""
        info: dict = {"host": self.host, "unit": self.unit}
        rc, out, err = self.run("uname -a")
        info["uname"] = out.strip() or err.strip()
        info["forwarder"] = self.detect_forwarder()
        info["active"] = self.is_active()
        rc, out, _ = self.run(self._sudo("-l") if self.sudo else "true")
        info["sudo_ok"] = rc == 0
        rc, _, _ = self.run(self._sudo("iptables -L INPUT -n"))
        info["iptables_ok"] = rc == 0
        info["ack_only_mode"] = self.resolved_ack_only_mode()
        return info

    def resolved_ack_only_mode(self) -> str:
        if self.ack_only_mode != "auto":
            return self.ack_only_mode
        if self.forwarder == FORWARDER_UNKNOWN:
            self.detect_forwarder()
        if self.forwarder == FORWARDER_SEMTECH:
            return "iptables"
        if self.forwarder == FORWARDER_BASICSTATION:
            return "rx1delay"
        return "none"

    # -- modo TOTAL ------------------------------------------------------

    def total_stop(self) -> Action:
        act = self._timed(
            "total_stop", self._sudo(f"systemctl stop {shlex.quote(self.unit)}")
        )
        if act.rc == 0:
            self._service_stopped = True
        return act

    def total_start(self) -> Action:
        act = self._timed(
            "total_start", self._sudo(f"systemctl start {shlex.quote(self.unit)}")
        )
        if act.rc == 0:
            self._service_stopped = False
        return act

    # -- modo ACK-ONLY (Semtech UDP) -------------------------------------

    def _iptables_rule(self, verb: str) -> str:
        return (
            f"iptables {verb} INPUT -p udp --sport {self.udp_forwarder_port} -j DROP"
        )

    def ack_only_block(self) -> Action:
        mode = self.resolved_ack_only_mode()
        if mode != "iptables":
            raise GatewayError(
                f"modo ACK-ONLY indisponivel por iptables (forwarder={self.forwarder}, "
                f"modo={mode}). Para Basics Station use rx1delay via API da TTN."
            )
        act = self._timed("ack_only_block", self._sudo(self._iptables_rule("-I")))
        if act.rc == 0:
            self._iptables_active = True
        return act

    def ack_only_unblock(self) -> Action:
        act = self._timed("ack_only_unblock", self._sudo(self._iptables_rule("-D")))
        if act.rc == 0:
            self._iptables_active = False
        return act

    # -- restauracao -----------------------------------------------------

    def restore(self) -> None:
        """Devolve o gateway ao estado normal. Idempotente e a prova de excecao."""
        if self.dry_run or self._client is None:
            return
        try:
            if self._iptables_active:
                self.ack_only_unblock()
        except Exception:  # pragma: no cover
            pass
        try:
            if self._service_stopped:
                self.total_start()
        except Exception:  # pragma: no cover
            pass

    # -- espera por evidencia positiva -----------------------------------

    def wait_service_active(self, timeout: float = 90.0, poll: float = 2.0) -> float:
        """Espera a unit voltar a 'active'. Retorna os segundos gastos (inf se nao voltou).

        NB: 'active' na unit NAO significa "rede no ar" -- a TTN ainda leva de
        segundos a ~1 min para reestabelecer a sessao do gateway. Quem confirma
        de verdade e o primeiro `Received ack` no serial. Esta latencia e
        infraestrutura e deve ser DESCONTADA das metricas do algoritmo.
        """
        t0 = time.monotonic()
        deadline = t0 + timeout
        while time.monotonic() < deadline:
            try:
                if self.is_active():
                    return round(time.monotonic() - t0, 2)
            except Exception:  # pragma: no cover
                pass
            time.sleep(poll)
        return float("inf")


def from_config(cfg, dry_run: bool = False) -> GatewayController:
    g = cfg.section("gateway")
    return GatewayController(
        host=cfg.get("gateway", "host", ""),
        user=cfg.get("gateway", "user", ""),
        password=cfg.get("gateway", "password", ""),
        unit=g.get("unit", "ttn-service"),
        port=int(g.get("port", 22)),
        sudo=bool(g.get("sudo", True)),
        udp_forwarder_port=int(g.get("udp_forwarder_port", 1700)),
        ack_only_mode=g.get("ack_only_mode", "auto"),
        dry_run=dry_run,
    )
