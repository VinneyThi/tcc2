#!/usr/bin/env python
"""Autoteste sem hardware: exercita os caminhos de codigo dos cenarios.

Existe por causa de um bug real: `Timeline.mark("gateway_down", **act.to_dict())`
colidia no argumento `what` e quebrava TODO cenario que mexe no gateway -- mas so
na hora em que o gateway era derrubado, ja com a bateria rodando ha uma hora.

Rode isto antes de qualquer campanha:  python bancada/selftest.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
sys.path.insert(0, str(HARNESS))

from hpkg import config as cfg_mod          # noqa: E402
from hpkg.gateway import GatewayController  # noqa: E402
from hpkg.runner import RunContext, Timeline  # noqa: E402

FAILS: list[str] = []


def check(name: str, fn) -> None:
    try:
        fn()
        print(f"[  OK ] {name}")
    except Exception as exc:  # noqa: BLE001
        print(f"[FALHA] {name}: {type(exc).__name__}: {exc}")
        FAILS.append(name)


def test_timeline_collision() -> None:
    tl = Timeline()
    ev = tl.mark("gateway_down", mode="total", what="total_stop", rc=0)
    assert ev["what"] == "gateway_down", ev
    assert ev["detail_what"] == "total_stop", ev


def _ctx() -> RunContext:
    cfg = cfg_mod.load()
    ctx = RunContext(scenario="selftest", cfg=cfg, outdir=HARNESS / "runs" / "_selftest")
    ctx.outdir.mkdir(parents=True, exist_ok=True)
    ctx.gw = GatewayController(host="x", user="x", password="x", dry_run=True)
    return ctx


def test_gateway_paths() -> None:
    """Os dois metodos que o bug quebrava, no caminho real (gateway em dry-run)."""
    ctx = _ctx()
    ctx.gateway_down("total")
    ctx.gateway_up("total", wait_evidence=False)
    ctx.gateway_down("ackonly")
    ctx.gateway_up("ackonly", wait_evidence=False)
    assert len([e for e in ctx.timeline.events if e["what"] == "gateway_down"]) == 2
    assert len([e for e in ctx.timeline.events if e["what"] == "gateway_up"]) == 2


def test_scenario_markers() -> None:
    """Todo marcador usado por wait()/wait_count() existe em M."""
    import ast

    from hpkg.runner import M

    bad = []
    for f in sorted((HARNESS / "scenarios").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("wait", "wait_count")
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                if node.args[0].value not in M:
                    bad.append(f"{f.name}: {node.args[0].value!r}")
    assert not bad, f"marcadores desconhecidos: {bad}"


def test_scenario_attrs() -> None:
    """Todo ctx.<attr> usado pelos cenarios existe em RunContext."""
    import ast

    attrs = set(dir(RunContext)) | set(RunContext.__dataclass_fields__)
    bad = []
    for f in sorted((HARNESS / "scenarios").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "ctx"
                and node.attr not in attrs
            ):
                bad.append(f"{f.name}: ctx.{node.attr}")
    assert not bad, f"atributos inexistentes: {bad}"


def test_scenarios_importable() -> None:
    import inspect

    import scenarios

    for name, fn in scenarios.REGISTRY.items():
        sig = inspect.signature(fn)
        assert len(sig.parameters) == 1, f"{name} deveria receber so ctx"


def test_t2_schedule_deterministic() -> None:
    from scenarios.t2_flaky_drain import build_schedule

    assert build_schedule(42) == build_schedule(42)
    assert build_schedule(42) != build_schedule(43)


def test_branch_tree() -> None:
    """A arvore de decisao cobre todas as combinacoes alcancaveis."""
    from hpkg.branches import ALL_TCC2_BRANCHES, Tcc2Header, decide_tcc2

    seen = set()
    for ack in (True, False):
        for fr in (0, 1):
            for fb in (0, 1, 2):
                for cv in (0, 1, 3):
                    for ft in (0, 1):
                        for fe in (0, 1):
                            for fk in (0, 1):
                                for at in (-1, 0, 3, 5, 8, 16):
                                    for bf in (0, 3, 6):
                                        seen.add(decide_tcc2(Tcc2Header(
                                            ack, fr, fb, cv, ft, fe, fk, at, 0, bf)))
    missing = set(ALL_TCC2_BRANCHES) - seen
    assert not missing, f"ramos inalcancaveis na arvore: {missing}"


def test_branch_anchors() -> None:
    """Toda linha registrada em branches.py aponta para a guarda do ramo.

    Existe por causa de um bug real: os numeros tinham derivado ~264 linhas do
    fonte e apontavam para o meio de CatCoordGPS -- report.py os imprime nas
    tabelas de cobertura e no branches.csv, entao todas as referencias de linha
    dos relatorios estavam erradas, em silencio. Uma edicao no main.cpp derruba
    as ancoras de novo, e nada avisava.
    """
    from hpkg.branches import (
        DO_SEND_BRANCHES,
        DO_SENDRENV_BRANCHES,
        TCC2_BRANCHES,
    )

    src_path = HARNESS.parent / "src" / "main.cpp"
    if not src_path.exists():  # replay num checkout sem o firmware
        return
    src = src_path.read_text(encoding="utf-8", errors="replace").splitlines()

    bad = []
    for grupo, tabela in (
        ("tcc2", TCC2_BRANCHES),
        ("do_send", DO_SEND_BRANCHES),
        ("do_sendRenv", DO_SENDRENV_BRANCHES),
    ):
        for ramo, spec in tabela.items():
            ln = spec["line"]
            if not 1 <= ln <= len(src):
                bad.append(f"{grupo}/{ramo}: linha {ln} fora do arquivo")
                continue
            texto = src[ln - 1].strip()
            if not texto.startswith(("if", "else")):
                bad.append(f"{grupo}/{ramo}: :{ln} nao e guarda -> {texto[:48]!r}")
    assert not bad, "ancoras derivaram do fonte:\n  " + "\n  ".join(bad)


def test_payload_roundtrip() -> None:
    from hpkg.protocol import KIND_NEW, KIND_RETX, decode, encode

    for kind, ln in ((KIND_NEW, 14), (KIND_RETX, 13)):
        raw = encode(kind=kind, lat=-24.7, lon=-53.7, altitude=512, id=4321,
                     hdop_raw=20, confirmed_flag=1, pos_start_bigend=7, satellites=9)
        assert len(raw) == ln
        p = decode(raw)
        assert p.id == 4321 and p.confirmed_flag == 1 and p.pos_start_bigend == 7
        assert abs(p.lat - (-24.7)) < 1e-4 and abs(p.lon - (-53.7)) < 1e-4
        assert not p.is_v2


def test_payload_v2_roundtrip() -> None:
    """METRICAS_V2: o tamanho ainda diz o tipo e os 5 bytes extras voltam iguais."""
    from hpkg.protocol import KIND_NEW, KIND_RETX, V2_CONF_SEM_ACK, V2_SD_FALHOU, decode, encode

    for kind, ln in ((KIND_NEW, 19), (KIND_RETX, 18)):
        raw = encode(kind=kind, lat=-24.7, lon=-53.7, altitude=512, id=77, hdop_raw=20,
                     confirmed_flag=0, pos_start_bigend=7, satellites=9,
                     v2=(V2_SD_FALHOU | V2_CONF_SEM_ACK, 300, -118, -7.25))
        assert len(raw) == ln
        p = decode(raw)
        assert p.kind == kind and p.id == 77 and p.is_v2
        assert p.v2_flags == V2_SD_FALHOU | V2_CONF_SEM_ACK and p.backlog == 300
        assert p.dl_rssi == -118 and p.dl_snr == -7.25
        assert (p.satellites == 9) == (kind == KIND_NEW)
    # sem downlink ainda: RSSI 0 vira None, nao 0 dBm
    p = decode(encode(kind=KIND_NEW, lat=0, lon=0, altitude=0, id=1, hdop_raw=0,
                      confirmed_flag=0, pos_start_bigend=0, v2=(0, 0, None, 0)))
    assert p.dl_rssi is None and p.dl_snr is None


def main() -> int:
    check("Timeline.mark nao colide em 'what'", test_timeline_collision)
    check("gateway_down/up (caminho real, dry-run)", test_gateway_paths)
    check("marcadores dos cenarios existem em M", test_scenario_markers)
    check("atributos de ctx usados existem", test_scenario_attrs)
    check("cenarios importaveis com assinatura correta", test_scenarios_importable)
    check("cronograma do T2 e deterministico", test_t2_schedule_deterministic)
    check("arvore de tcc2 alcanca todos os ramos", test_branch_tree)
    check("ancoras de linha dos ramos batem com o fonte", test_branch_anchors)
    check("codec do payload faz round-trip", test_payload_roundtrip)
    check("codec do payload V2 (19/18 B) faz round-trip", test_payload_v2_roundtrip)
    print()
    if FAILS:
        print(f"{len(FAILS)} FALHA(S): {FAILS}")
        return 1
    print("autoteste OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
