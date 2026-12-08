"""Geracao de relatorio: markdown + CSV.

Sem dependencia de plotagem: pandas/matplotlib nao estao instalados e o
pipeline nao pode travar numa dependencia de grafico. Os CSVs saem prontos
para plotar depois, no que o autor preferir.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .align import AlignResult
from .branches import TCC2_BRANCHES, UNREACHABLE_NOTE
from .config import redact_dict
from .metrics import Metrics
from .oracle import GroundTruth
from .txn import ParseResult


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.4g}"
    if isinstance(v, (list, tuple)):
        if not v:
            return "-"
        if len(v) > 8:
            return f"{len(v)} itens (ver JSON)"
        return ", ".join(str(x) for x in v)
    if isinstance(v, dict):
        return f"{len(v)} chaves (ver JSON)"
    return str(v)


def write_all(
    outdir: Path,
    *,
    scenario: str,
    manifest: dict,
    parse: ParseResult,
    alignment: AlignResult,
    gt: GroundTruth,
    metrics: Metrics,
    extra: Optional[dict] = None,
) -> Path:
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    _write_json(outdir / "manifest.json", redact_dict(manifest))
    _write_json(
        outdir / "metrics.json",
        {"scenario": scenario, "metrics": metrics.to_dict(), "ground_truth": gt.to_dict()},
    )
    _write_ndjson(outdir / "txns.ndjson", (t.to_dict() for t in parse.transactions))
    _write_ndjson(outdir / "gps_points.ndjson", (p.to_dict() for p in parse.gps_points))
    _write_pairings_csv(outdir / "pairings.csv", alignment)
    _write_series_csv(outdir / "series.csv", metrics)
    _write_branches_csv(outdir / "branches.csv", metrics)
    if parse.unlexed:
        (outdir / "unlexed.txt").write_text(
            "\n".join(f"L{t.line_no}: {t.text!r}" for t in parse.unlexed),
            encoding="utf-8",
        )

    path = outdir / "report.md"
    path.write_text(
        _markdown(scenario, manifest, parse, alignment, gt, metrics, extra or {}),
        encoding="utf-8",
    )
    return path


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _write_ndjson(path: Path, rows) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _write_pairings_csv(path: Path, alignment: AlignResult) -> None:
    cols = [
        "status", "id", "kind", "branch", "payload_len", "byte11",
        "f_cnt", "received_at", "sf", "airtime_s", "tx_starts",
        "ts_host", "gateways", "warnings",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(cols)
        for p in alignment.pairings:
            d = p.to_dict()
            w.writerow(
                [
                    d.get(c) if c not in ("gateways", "warnings")
                    else "|".join(str(x) for x in (d.get(c) or []))
                    for c in cols
                ]
            )


def _write_series_csv(path: Path, metrics: Metrics) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["serie", "x", "y"])
        for name, points in metrics.series.items():
            for x, y in points:
                w.writerow([name, x, y])


def _write_branches_csv(path: Path, metrics: Metrics) -> None:
    hist = metrics.values.get("branch_histogram", {}) or {}
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["ramo", "linha_main_cpp", "ocorrencias", "proximo_job", "marcadores"])
        for b, spec in TCC2_BRANCHES.items():
            w.writerow(
                [
                    b,
                    spec["line"],
                    hist.get(b, 0),
                    spec["next"],
                    "|".join(sorted(spec["marks"])) or "(mudo)",
                ]
            )


def _markdown(
    scenario: str,
    manifest: dict,
    parse: ParseResult,
    alignment: AlignResult,
    gt: GroundTruth,
    metrics: Metrics,
    extra: dict,
) -> str:
    v = metrics.values
    fw = manifest.get("firmware", {})
    L: list[str] = []
    a = L.append

    a(f"# Relatorio - cenario `{scenario}`")
    a("")
    a(f"Gerado em {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    a("")

    verdict = "APROVADO" if metrics.passed else "REPROVADO"
    a(f"## Veredito: **{verdict}**")
    a("")
    a("| Criterio | Resultado | Detalhe |")
    a("|---|---|---|")
    for c in metrics.checks:
        mark = "OK" if c.passed else ("FALHOU" if c.critical else "aviso")
        a(f"| {c.name} | {mark} | {c.detail} |")
    a("")

    a("## Binario sob teste")
    a("")
    a("| Campo | Valor |")
    a("|---|---|")
    a(f"| git HEAD | `{fw.get('git_head', '-')}` |")
    a(f"| branch | `{fw.get('git_branch', '-')}` |")
    a(f"| worktree sujo | {fw.get('git_dirty')} |")
    a(f"| sha256(firmware.bin) | `{fw.get('firmware_sha256', '-')}` |")
    a(f"| compilado em | {fw.get('firmware_mtime', '-')} |")
    if fw.get("git_dirty"):
        a("")
        a(
            "> **Atencao:** o worktree tem mudancas nao commitadas. "
            "\"O binario testado e o registrado\" nao e verificavel neste run."
        )
    a("")

    a("## Entrega")
    a("")
    if not v.get("ttn_data_available", True):
        a(f"> **Sem dados da TTN nesta janela.** {v.get('ttn_note', '')}")
        a(">")
        a(
            "> As metricas de entrega, escada de DR e airtime abaixo **nao sao "
            "interpretaveis** neste run. O que continua valido e toda a analise do "
            "lado serial: transacoes, ramos de `tcc2()`, memoria e estabilidade."
        )
        a("")
    a("| Metrica | Valor |")
    a("|---|---|")
    for k in (
        "ids_generated", "ids_on_ttn", "recall",
        "uplinks_delivered", "uplinks_lost", "uplinks_ghost",
        "delivered_new", "delivered_retx", "retx_efficiency",
        "fcnt_gap_count", "fcnt_resets", "duplicates_expected_count",
    ):
        if k in v:
            a(f"| {k} | {_fmt(v[k])} |")
    a("")
    if alignment.duplicates_real:
        a(f"**Duplicatas reais** (mesmo id, mesmo tamanho): {len(alignment.duplicates_real)}")
        a("")
    a(
        "Duplicata *esperada* = mesmo id em 14 B e 13 B: o ponto saiu em tempo real "
        "e depois foi retransmitido do backlog. E o algoritmo funcionando, nao um defeito."
    )
    a("")

    if "loss_by_decile" in v:
        a("### Perfil de perda por posicao no run")
        a("")
        a(
            "Hipotese sob teste: o modo \"centopeia\" (`LoadBuffBigEnd` puxa 2 pontos "
            "do topo e 3 da base, main.cpp:159-210) avanca pelas duas pontas e "
            "**abandona o miolo**. Um bojo central abaixo e a evidencia."
        )
        a("")
        a("| decil | gerados | perdidos | taxa |")
        a("|---|---|---|---|")
        for d in v["loss_by_decile"]:
            a(f"| {d['decile']} | {d['generated']} | {d['lost']} | {d['loss_rate']:.2%} |")
        bias = v.get("centopeia_middle_bias")
        if bias is not None:
            a("")
            a(
                f"Razao perda-miolo/perda-bordas = **{bias}** "
                f"(> 1 favorece a hipotese do abandono do miolo)."
            )
        a("")

    a("## Radio e rede")
    a("")
    a("| Metrica | Valor |")
    a("|---|---|")
    for k in (
        "ev_txstart_total", "radio_amplification",
        "sf_configured", "sf_first", "sf_last", "sf_min", "sf_max",
        "sf_histogram", "sf_degradations", "sf_recoveries", "sf_matches_config",
        "airtime_total_s", "airtime_fup_fraction", "gateways",
    ):
        if k in v:
            a(f"| {k} | {_fmt(v[k])} |")
    if v.get("sf_histogram"):
        a("")
        a("| SF | uplinks |")
        a("|---|---|")
        for sf, n in v["sf_histogram"].items():
            a(f"| SF{sf} | {n} |")
    a("")
    a(
        "`radio_amplification` = EV_TXSTART / transacoes reais. Um confirmado sem ACK "
        "gera ate 8 transmissoes fisicas (TXCONF_ATTEMPTS, lmic.h:126) que **reusam o "
        "mesmo FCnt** (lmic.c:1385-1387) e por isso viram no maximo 1 uplink na TTN."
    )
    a("")
    a(
        "**Como ler a escada de DR.** A escada de retentativa do LMIC *baixa* o DR "
        "(`lmic.c:1613`, `DRADJUST`: SF9->SF10->SF11->SF12). `LMIC_setAdrMode(0)`, "
        "chamado a cada `EV_TXCOMPLETE`, **nao** impede a recuperacao: ele so limpa o "
        "bit ADR do uplink (`lmic.c:1380`). O handler de `LinkADRReq` chama "
        "`setDrTxpow(DRCHG_NWKCMD, ...)` **incondicionalmente** (`lmic.c:589-592`), "
        "entao a rede pode subir o DR de volta quando quiser. `sf_degradations` conta "
        "as quedas causadas pela escada de retentativa; `sf_recoveries`, as subidas "
        "comandadas pela TTN."
    )
    a("")
    if v.get("sf_matches_config") is False:
        a(
            f"> **O SF observado nunca foi o configurado.** O firmware chama "
            f"`LMIC_setDrTxpow(DR_SF9, 14)` (main.cpp:851), mas os uplinks sairam em "
            f"{v.get('sf_histogram')}. Isso e a rede comandando o data rate por "
            f"`LinkADRReq` -- ou seja, o DR efetivo do experimento **nao** e o que o "
            f"codigo pede, e sim o que a TTN decide a partir da margem de link."
        )
        a("")
    if v.get("airtime_fup_fraction", 0) > 0.5:
        a(
            f"> **FUP:** {v['airtime_total_s']} s de airtime = "
            f"{v['airtime_fup_fraction']:.0%} da cota diaria de 30 s da TTN comunitaria."
        )
        a("")

    a("## Maquina de estados")
    a("")
    a("| Metrica | Valor |")
    a("|---|---|")
    for k in (
        "txn_total", "txn_real", "txn_synthetic", "synthetic_fraction",
        "txn_no_footer", "branch_coverage", "sessions", "ticks_backwards",
    ):
        if k in v:
            a(f"| {k} | {_fmt(v[k])} |")
    a("")
    a(
        f"**{v.get('synthetic_fraction', 0):.1%} das transacoes foram sinteticas** - "
        "EV_TXCOMPLETE disparado pela guarda anti-duplicado (main.cpp:295-304) sem "
        "nenhuma TX de radio. Cada uma roda `tcc2()` inteiro com `LMIC.txrxFlags` "
        "estagnado da transacao real anterior, ou seja, as flags e o `auxAtraso` "
        "evoluem sem que nada tenha sido transmitido."
    )
    a("")
    a(
        f"`txn_no_footer` = {v.get('txn_no_footer', 0)}: sao os ramos `A4a` "
        "(`ANTE VENTO`, main.cpp:500-506), o unico que faz `return` antes de imprimir "
        "`*****Delay***`."
    )
    a("")

    if any(k in v for k in ("fresh_interleaves", "conf_ack_events", "conf_nack_skipped")):
        a("### Correcoes ativas no binario")
        a("")
        a("| Metrica | Valor |")
        a("|---|---|")
        for k in ("fresh_interleaves", "conf_ack_events", "conf_nack_skipped"):
            if k in v:
                a(f"| {k} | {_fmt(v[k])} |")
        a("")
        a(
            "`fresh_interleaves` = vezes que o dreno cedeu a vez a um ponto novo "
            "(FIX_CANIBALIZACAO). `conf_nack_skipped` = vezes que o ramo N5 deixou "
            "de marcar pontos como confirmados em cima de uma transmissao que "
            "falhou (FIX_CONFIRMACAO_HONESTA). Zero nos dois, com backlog alto, "
            "significa que o binario e a variante `ttgo-t-beam-original`."
        )
        a("")

    a("### Cobertura de ramos de tcc2()")
    a("")
    a("| ramo | linha | ocorrencias | proximo job | marcadores |")
    a("|---|---|---|---|---|")
    hist = v.get("branch_histogram", {})
    for b, spec in TCC2_BRANCHES.items():
        n = hist.get(b, 0)
        marks = "|".join(sorted(spec["marks"])) or "_(mudo)_"
        a(f"| `{b}` | {spec['line']} | {n} | {spec['next']} | {marks} |")
    a("")
    if v.get("branches_missing"):
        a(f"Ramos nao exercitados: {', '.join('`'+b+'`' for b in v['branches_missing'])}")
        a("")

    a("### Inalcancavel apenas com controle de gateway")
    a("")
    a("| item | motivo |")
    a("|---|---|")
    for k, why in UNREACHABLE_NOTE.items():
        a(f"| `{k}` | {why} |")
    a("")

    a("## Memoria e estabilidade")
    a("")
    a("| Metrica | Valor |")
    a("|---|---|")
    for k in ("heap_first", "heap_min", "heap_last", "first_bigend_ts", "stalls"):
        if k in v:
            a(f"| {k} | {_fmt(v[k])} |")
    a("")
    a(
        "`liberarConfirmados()` nao libera **nenhum** node ate o primeiro ciclo BigEnd: "
        "`posLimite` parte de `posStartBigEndConf`, que so e escrito em "
        "`setPTRconfirmadoMod()`, que so roda com `flagEnvioRapido` "
        "(fila1.cpp:227,353-373). A inflexao da curva de heap contra "
        "`first_bigend_ts` e a evidencia disso."
    )
    a("")

    a("## Comportamento observado (nao e criterio)")
    a("")
    a("| Metrica | Valor |")
    a("|---|---|")
    for k in ("aux_atraso_max", "aux_atraso_final", "infra_latency_s", "gateway_drops"):
        if k in v:
            a(f"| {k} | {_fmt(v[k])} |")
    a("")
    if "aux_atraso_note" in v:
        a(f"> {v['aux_atraso_note']}")
        a("")

    if gt.warnings:
        a("## Avisos da verdade de terra")
        a("")
        for w in gt.warnings:
            a(f"- {w}")
        a("")

    if alignment.notes:
        a("## Notas do alinhamento")
        a("")
        for n in alignment.notes:
            a(f"- {n}")
        a("")

    if parse.diagnostics:
        a("## Diagnosticos do parser")
        a("")
        for d in parse.diagnostics[:40]:
            a(f"- {d}")
        a("")

    if extra:
        a("## Cenario")
        a("")
        a("```json")
        a(json.dumps(extra, ensure_ascii=False, indent=2, default=str))
        a("```")
        a("")

    a("## Limitacao metodologica a declarar no TCC")
    a("")
    a(
        "Derrubar o packet forwarder e uma falha **binaria e instantanea nos dois "
        "sentidos**. Perda de sinal real e degradacao gradual de RSSI/SNR com perda "
        "parcial. Este experimento testa a **logica de backlog**, nao a robustez de "
        "margem de link."
    )
    a("")
    return "\n".join(L)


def write_campaign_summary(runs_dir: Path, out: Path) -> Path:
    """Consolida os metrics.json de varios runs num quadro unico."""
    rows = []
    for d in sorted(Path(runs_dir).iterdir()):
        mp = d / "metrics.json"
        if not mp.exists():
            continue
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        m = data.get("metrics", {})
        v = m.get("values", {})
        rows.append(
            {
                "run": d.name,
                "scenario": data.get("scenario"),
                "passed": m.get("passed"),
                "recall": v.get("recall"),
                "outage_recall": v.get("outage_recall"),
                "branch_coverage": v.get("branch_coverage"),
                "branches_seen": v.get("branches_seen", []),
                "synthetic_fraction": v.get("synthetic_fraction"),
                "sf_max": v.get("sf_max"),
                "airtime_total_s": v.get("airtime_total_s"),
                "heap_min": v.get("heap_min"),
                "gateways": v.get("gateways", []),
            }
        )

    all_seen: set[str] = set()
    for r in rows:
        all_seen |= set(r["branches_seen"])

    L = ["# Resumo da campanha", ""]
    L.append("| run | cenario | veredito | recall | recall apagao | cobertura | SF max | airtime (s) |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in rows:
        L.append(
            f"| `{r['run']}` | {r['scenario']} | "
            f"{'APROVADO' if r['passed'] else 'REPROVADO'} | "
            f"{_fmt(r['recall'])} | {_fmt(r['outage_recall'])} | "
            f"{_fmt(r['branch_coverage'])} | {_fmt(r['sf_max'])} | "
            f"{_fmt(r['airtime_total_s'])} |"
        )
    L.append("")
    L.append(f"## Cobertura agregada de ramos: {len(all_seen)}/{len(TCC2_BRANCHES)}")
    L.append("")
    L.append("| ramo | linha | exercitado |")
    L.append("|---|---|---|")
    for b, spec in TCC2_BRANCHES.items():
        L.append(f"| `{b}` | {spec['line']} | {'sim' if b in all_seen else 'NAO'} |")
    L.append("")

    out = Path(out)
    out.write_text("\n".join(L), encoding="utf-8")
    _write_json(out.with_suffix(".json"), rows)
    return out
