"""Carga de configuracao e manifesto de run.

Segredos (chave da TTN, senha do Pi) vivem em bancada/config.toml, que e
gitignored. So config.example.toml e versionado.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

HARNESS_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = HARNESS_DIR.parent
RUNS_DIR = HARNESS_DIR / "runs"
CONFIG_PATH = HARNESS_DIR / "config.toml"
EXAMPLE_PATH = HARNESS_DIR / "config.example.toml"

# Padroes usados quando a chave nao esta no config.toml.
_DEFAULTS: dict[str, Any] = {
    "serial": {"port": "auto", "baud": 115200, "reset_on_open": True},
    "ttn": {
        "region": "au1",
        "app_id": "",
        "device_id": "",
        "api_key": "",
        "storage_window": "12h",
        "page_limit": 1000,
    },
    "gateway": {
        "host": "",
        "port": 22,
        "user": "",
        "password": "",
        "unit": "ttn-service",
        "sudo": True,
        "udp_forwarder_port": 1700,
        "ack_only_mode": "auto",  # auto | iptables | rx1delay | none
    },
    "run": {
        "backlog_target": 120,
        "gps_period_s": 10,
        "heap_floor": 40000,
        "outage_recall_threshold": 0.60,
        "stall_timeout_s": 120,
        "seed": 20260828,
        # Env do PlatformIO gravado na placa. Explicito de proposito: adivinhar
        # pelo firmware.bin mais recente erra quando se compila a outra variante
        # so para conferir, e o manifesto passa a mentir sobre o que foi testado.
        "pio_env": "ttgo-t-beam",
    },
}


class ConfigError(RuntimeError):
    pass


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    data: dict = field(default_factory=dict)
    path: Optional[Path] = None

    def section(self, name: str) -> dict:
        return self.data.get(name, {})

    def get(self, section: str, key: str, default: Any = None) -> Any:
        # Variavel de ambiente sempre vence: permite rodar sem escrever a senha
        # em arquivo (HARNESS_GATEWAY_PASSWORD, HARNESS_TTN_API_KEY, ...).
        env = os.environ.get(f"HARNESS_{section.upper()}_{key.upper()}")
        if env:
            return env
        return self.data.get(section, {}).get(key, default)

    def require(self, section: str, key: str) -> Any:
        v = self.get(section, key)
        if v in (None, ""):
            raise ConfigError(
                f"config.toml: falta [{section}].{key} "
                f"(ou a variavel HARNESS_{section.upper()}_{key.upper()})"
            )
        return v


def load(path: Optional[Path] = None) -> Config:
    p = Path(path) if path else CONFIG_PATH
    data = dict(_DEFAULTS)
    if p.exists():
        with p.open("rb") as fh:
            data = _merge(data, tomllib.load(fh))
    return Config(data=data, path=p if p.exists() else None)


# ---------------------------------------------------------------------------
# redacao de segredos
# ---------------------------------------------------------------------------

_SECRET_KEYS = ("api_key", "password", "token", "secret")


def redact(value: Any) -> Any:
    """Mascara um segredo preservando o suficiente para identificar qual e."""
    if not isinstance(value, str) or not value:
        return value
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def redact_dict(d: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out[k] = redact_dict(v)
        elif any(s in k.lower() for s in _SECRET_KEYS):
            out[k] = redact(v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# manifesto do run
# ---------------------------------------------------------------------------


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def firmware_fingerprint(env: Optional[str] = None) -> dict:
    """Identidade exata do binario sob teste.

    O plano exige fixar o binario antes da campanha: sem isto, "o binario
    testado e o registrado" nao e verificavel.
    """
    # Ha mais de um env (ttgo-t-beam e ttgo-t-beam-original, o A/B da correcao da
    # canibalizacao). Pega o firmware.bin mais recente e registra de qual env
    # veio -- senao o manifesto diria "ttgo-t-beam" mesmo num run da variante.
    build_dir = PROJECT_DIR / ".pio" / "build"
    if env is None:
        try:
            env = load().section("run").get("pio_env", "ttgo-t-beam")
        except Exception:
            env = "ttgo-t-beam"
    bin_path = build_dir / env / "firmware.bin"
    if not bin_path.exists() and build_dir.exists():
        candidates = sorted(
            build_dir.glob("*/firmware.bin"), key=lambda q: q.stat().st_mtime, reverse=True
        )
        if candidates:
            bin_path = candidates[0]
    info: dict[str, Any] = {
        "git_head": _git("rev-parse", "HEAD"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        # Sujeira que importa e SO a que muda o binario. Arquivos do proprio
        # harness mudando nao afetam o firmware sob teste, e marcar o run como
        # nao-reproduzivel por causa deles seria alarme falso.
        "git_dirty": bool(
            _git("status", "--porcelain", "--", "src", "platformio.ini", "lib")
        ),
        "git_dirty_worktree": bool(_git("status", "--porcelain")),
        "firmware_bin": str(bin_path),
        "pio_env": bin_path.parent.name,
        "firmware_sha256": None,
        "firmware_mtime": None,
    }
    if bin_path.exists():
        h = hashlib.sha256()
        h.update(bin_path.read_bytes())
        info["firmware_sha256"] = h.hexdigest()
        info["firmware_mtime"] = datetime.fromtimestamp(
            bin_path.stat().st_mtime, tz=timezone.utc
        ).isoformat(timespec="seconds")
    return info


def new_run_dir(scenario: str, base: Optional[Path] = None) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d = (base or RUNS_DIR) / f"{stamp}_{scenario}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def build_manifest(scenario: str, cfg: Config, extra: Optional[dict] = None) -> dict:
    import platform
    import sys

    man = {
        "scenario": scenario,
        "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "firmware": firmware_fingerprint(),
        "config": redact_dict(cfg.data),
        "python": sys.version.split()[0],
        "host": platform.node(),
    }
    try:
        import serial as _s

        man["pyserial"] = _s.__version__
    except Exception:  # pragma: no cover
        man["pyserial"] = None
    try:
        import requests as _r

        man["requests"] = _r.__version__
    except Exception:  # pragma: no cover
        man["requests"] = None
    if extra:
        man.update(extra)
    return man
