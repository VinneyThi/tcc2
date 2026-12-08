"""Verdade de terra: quais pontos o dispositivo REALMENTE gerou.

Duas fontes independentes para o mesmo conjunto:

1. `data.csv` no cartao SD (main.cpp:230-248) -- uma linha por ponto, com id e
   timestamp local. Chega ate aqui de dois jeitos: pela linha que o firmware
   ecoa no serial (main.cpp:246) ou pelo arquivo copiado do cartao depois do run.
2. As linhas `Valor id decode <id>` de CatCoordGPS (main.cpp:695-696).

Divergencia entre as duas indica falha do SD -- risco real neste hardware:
SD_SCK foi movido de GPIO14 (que e lmic_pins.rst) para GPIO4 e isso EXIGE
religar o fio fisicamente (comentario em main.cpp:29-36). Sem o SD, sobra so
uma testemunha.

Regra de ouro do plano: `auxAtraso` NAO entra aqui. Ele e auto-reportado pelo
sujeito do teste e cai de forma otimista (setPTRconfirmado avanca o ponteiro de
confirmados no instante do ACK, antes de os pontos serem retransmitidos --
main.cpp:265-280). Serve de comportamento observado, nunca de oraculo.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Union

from .txn import GpsPoint


@dataclass
class GroundTruth:
    ids_serial: set[int] = field(default_factory=set)
    ids_csv_serial: set[int] = field(default_factory=set)
    ids_csv_file: set[int] = field(default_factory=set)
    order: list[int] = field(default_factory=list)  # ordem de geracao
    timestamps: dict[int, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def ids(self) -> set[int]:
        """Uniao das fontes. A uniao, nao a intersecao: um ponto registrado por
        qualquer testemunha foi gerado de fato."""
        return self.ids_serial | self.ids_csv_serial | self.ids_csv_file

    def position_of(self, pid: int) -> Optional[int]:
        """Posicao do id na ordem de geracao (0 = mais antigo do run)."""
        try:
            return self.order.index(pid)
        except ValueError:
            return None

    def to_dict(self) -> dict:
        return {
            "n_ids": len(self.ids),
            "n_serial": len(self.ids_serial),
            "n_csv_serial": len(self.ids_csv_serial),
            "n_csv_file": len(self.ids_csv_file),
            "first_id": self.order[0] if self.order else None,
            "last_id": self.order[-1] if self.order else None,
            "warnings": self.warnings,
        }


def from_gps_points(points: Iterable[GpsPoint]) -> GroundTruth:
    gt = GroundTruth()
    for p in points:
        if p.id is None:
            continue
        gt.ids_serial.add(p.id)
        if p.id not in gt.order:
            gt.order.append(p.id)
        if p.csv:
            try:
                cid = int(p.csv.get("id"))
                gt.ids_csv_serial.add(cid)
                when = p.csv.get("when")
                if when:
                    gt.timestamps[cid] = when
            except (TypeError, ValueError):
                pass

    only_serial = gt.ids_serial - gt.ids_csv_serial
    only_csv = gt.ids_csv_serial - gt.ids_serial
    if gt.ids_csv_serial and only_serial:
        gt.warnings.append(
            f"{len(only_serial)} ids com 'Valor id decode' mas sem linha de CSV -- "
            f"o SD pode estar falhando (ver conflito SPI SD x LoRa, main.cpp:29-36)"
        )
    if only_csv:
        gt.warnings.append(
            f"{len(only_csv)} ids no CSV sem 'Valor id decode' correspondente"
        )
    return gt


def merge_csv_file(gt: GroundTruth, path: Union[str, Path]) -> GroundTruth:
    """Acrescenta o data.csv copiado do cartao SD depois do run."""
    p = Path(path)
    if not p.exists():
        gt.warnings.append(f"data.csv nao encontrado em {p}")
        return gt
    with p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.reader(fh, delimiter=";"):
            if not row:
                continue
            head = row[0].strip()
            if not head.isdigit():
                continue  # cabecalho ou lixo
            cid = int(head)
            gt.ids_csv_file.add(cid)
            if len(row) >= 7 and row[6].strip():
                gt.timestamps.setdefault(cid, row[6].strip())
            if cid not in gt.order:
                gt.order.append(cid)

    missing = gt.ids_csv_file - gt.ids_serial
    if missing:
        gt.warnings.append(
            f"{len(missing)} ids no data.csv do cartao que nao aparecem no serial "
            f"(capturas de runs anteriores no mesmo arquivo?)"
        )
    return gt
