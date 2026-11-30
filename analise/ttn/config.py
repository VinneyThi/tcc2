"""Configuracao do acesso a TTN.

A chave da API fica em analise/config.toml (fora do git) ou na variavel de
ambiente TTN_API_KEY. So o config.example.toml e versionado.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

ANALISE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ANALISE_DIR / "config.toml"

_DEFAULTS: dict[str, Any] = {
    "ttn": {
        "region": "au1",
        "app_id": "",
        "device_id": "",
        "api_key": "",
        "storage_window": "12h",
        "page_limit": 1000,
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
        # A variavel de ambiente vence o arquivo: TTN_API_KEY, TTN_APP_ID...
        env = os.environ.get(f"{section.upper()}_{key.upper()}")
        if env:
            return env
        return self.data.get(section, {}).get(key, default)

    def require(self, section: str, key: str) -> Any:
        v = self.get(section, key)
        if v in (None, ""):
            raise ConfigError(
                f"config.toml: falta [{section}].{key} "
                f"(ou a variavel {section.upper()}_{key.upper()})"
            )
        return v


def load(path: Optional[Path] = None) -> Config:
    p = Path(path) if path else CONFIG_PATH
    data = dict(_DEFAULTS)
    if p.exists():
        with p.open("rb") as fh:
            data = _merge(data, tomllib.load(fh))
    return Config(data=data, path=p if p.exists() else None)
