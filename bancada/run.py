#!/usr/bin/env python
"""CLI do harness.

    python bancada/run.py doctor              # checagem pre-voo
    python bancada/run.py list                # cenarios disponiveis
    python bancada/run.py capture [--min N]   # so captura serial (Fase 0)
    python bancada/run.py <cenario>           # roda um cenario
    python bancada/run.py all                 # a bateria inteira, na ordem certa
    python bancada/run.py replay <dir>        # reanalisa um run gravado
    python bancada/run.py summary             # consolida todos os runs

Portao obrigatorio antes de qualquer cenario: `replay` sobre a captura da Fase 0
tem que dar **0 linhas nao lexadas e 0 divergencias de ramo**. Sem isso, tudo o
que vier depois e ficcao.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path

HARNESS_DIR = Path(__file__).resolve().parent
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from hpkg import config as cfg_mod  # noqa: E402
from hpkg import report as report_mod  # noqa: E402
from hpkg import runner  # noqa: E402
from hpkg.serialtap import SerialTap, list_serial_ports  # noqa: E402


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def cmd_doctor(args) -> int:
    cfg = cfg_mod.load()
    ok = True

    def line(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        mark = "  OK " if good else " FALHA"
        print(f"[{mark}] {label}" + (f" -- {detail}" if detail else ""))
        if not good:
            ok = False

    print("== configuracao ==")
    line(
        "config.toml presente",
        cfg.path is not None,
        "copie bancada/config.example.toml para bancada/config.toml" if not cfg.path else str(cfg.path),
    )

    print("\n== firmware sob teste ==")
    fw = cfg_mod.firmware_fingerprint()
    print(f"  git HEAD   : {fw.get('git_head')}")
    print(f"  branch     : {fw.get('git_branch')}")
    print(f"  sha256(bin): {fw.get('firmware_sha256')}")
    line(
        "worktree limpo (binario fixado)",
        not fw.get("git_dirty"),
        "ha mudancas nao commitadas: o binario sob teste nao esta fixado e o run "
        "nao e reproduzivel"
        if fw.get("git_dirty")
        else "",
    )
    line("firmware.bin existe", bool(fw.get("firmware_sha256")), fw.get("firmware_bin", ""))

    print("\n== dependencias ==")
    for mod, needed in (("serial", True), ("requests", True), ("paramiko", False)):
        try:
            m = __import__(mod)
            print(f"[  OK ] {mod} {getattr(m, '__version__', '?')}")
        except ImportError:
            if needed:
                line(f"{mod} instalado", False, f"pip install {mod}")
            else:
                print(
                    f"[ aviso] paramiko ausente -- necessario para SSH com senha "
                    f"(pip install paramiko)"
                )

    print("\n== porta serial ==")
    ports = list_serial_ports()
    for dev, desc in ports:
        print(f"  {dev} - {desc}")
    line("ao menos uma porta serial", bool(ports))
    if ports:
        try:
            port = runner.resolve_port(cfg)
            print(f"  porta escolhida: {port}")
        except runner.ScenarioError as exc:
            line("porta resolvida", False, str(exc))

    print("\n== TTN (storage) ==")
    try:
        st = runner.StorageClient(
            region=cfg.get("ttn", "region", "au1"),
            app_id=cfg.require("ttn", "app_id"),
            api_key=cfg.require("ttn", "api_key"),
            device_id=cfg.get("ttn", "device_id") or None,
        )
        info = st.probe(last=args.window)
        print(f"  url      : {info['url']}")
        print(f"  uplinks  : {info['count']} na ultima {args.window}")
        if info.get("note"):
            print(f"  nota     : {info['note']}")
        if info.get("dev_addrs"):
            print(f"  devaddrs : {info['dev_addrs']}")
        if info.get("field_mask_needed"):
            print("  [ aviso] a resposta sem field_mask veio incompleta; usando a mascara explicita")
        line("campos criticos presentes", not info.get("missing_fields"),
             f"faltando: {info.get('missing_fields')}")
        gws = info.get("gateways", [])
        print(f"  gateways : {gws}")
        line(
            "exatamente 1 gateway ouvindo",
            len(gws) <= 1,
            "com mais de um gateway na rede publica ouvindo o dispositivo, parar o "
            "Raspberry NAO cria apagao e T1/T2 nao acontecem",
        )
    except Exception as exc:
        line("storage da TTN acessivel", False, str(exc))

    print("\n== gateway (Raspberry Pi) ==")
    try:
        gw = runner.GatewayController(
            host=cfg.get("gateway", "host", ""),
            user=cfg.get("gateway", "user", ""),
            password=cfg.get("gateway", "password", ""),
            unit=cfg.section("gateway").get("unit", "ttn-service"),
            port=int(cfg.section("gateway").get("port", 22)),
            sudo=bool(cfg.section("gateway").get("sudo", True)),
            udp_forwarder_port=int(cfg.section("gateway").get("udp_forwarder_port", 1700)),
            ack_only_mode=cfg.section("gateway").get("ack_only_mode", "auto"),
        )
        gw.connect()
        info = gw.probe()
        for k, val in info.items():
            print(f"  {k:16s}: {val}")
        line("unit ativa", bool(info.get("active")), f"unit={gw.unit}")
        line("sudo sem senha", bool(info.get("sudo_ok")),
             "configure NOPASSWD restrito aos comandos exatos usados pelo harness")
        if info.get("ack_only_mode") == "none":
            print(
                "  [ aviso] modo ACK-ONLY indisponivel: os cenarios de cobertura vao "
                "usar falha TOTAL, e a TTN nao registra nada durante a falha"
            )
        gw.close()
    except Exception as exc:
        line("SSH no gateway", False, str(exc))

    print("\n== orcamento de tempo ==")
    from scenarios import ESTIMATES, ORDER

    total = sum(ESTIMATES.get(n, 0) for n in ORDER)
    for n in ORDER:
        print(f"  {n:22s} ~{ESTIMATES.get(n, 0):3d} min")
    print(f"  {'TOTAL':22s} ~{total:3d} min ({total/60:.1f} h)")

    print("\n" + ("PRONTO PARA RODAR" if ok else "CORRIJA OS ITENS ACIMA ANTES DE RODAR"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# capture (Fase 0)
# ---------------------------------------------------------------------------


def cmd_capture(args) -> int:
    """Captura crua, sem tocar no gateway. E o primeiro passo do plano.

    O lexer precisa ser validado contra o artefato REAL: espaco final, acento,
    linha colada e ordem de flush so aparecem na captura, nao no fonte C.
    """
    cfg = cfg_mod.load()
    port = runner.resolve_port(cfg)
    outdir = cfg_mod.new_run_dir("capture")
    print(f"capturando {args.min} min de {port} -> {outdir}")
    print("(a abertura da porta reseta a placa; Ctrl+C para encerrar antes)")

    tap = SerialTap(
        port=port,
        outdir=outdir,
        baud=int(cfg.section("serial").get("baud", 115200)),
        reset_on_open=bool(cfg.section("serial").get("reset_on_open", True)),
    ).start()
    deadline = time.monotonic() + args.min * 60
    try:
        while time.monotonic() < deadline:
            time.sleep(2)
            print(
                f"\r  {tap.line_count} linhas, {tap.bytes_read/1024:.0f} KiB, "
                f"{(deadline - time.monotonic())/60:.1f} min restantes   ",
                end="",
                flush=True,
            )
    except KeyboardInterrupt:
        print("\ninterrompido")
    finally:
        tap.stop()
    print(f"\ncaptura encerrada: {tap.line_count} linhas em {outdir}")

    print("\nanalisando (sem dados da TTN)...")
    out = runner.analyze(outdir, scenario="capture", cfg=cfg, uplinks=[])
    _print_gate(out)
    return 0


# ---------------------------------------------------------------------------
# cenarios
# ---------------------------------------------------------------------------


def cmd_scenario(args) -> int:
    from scenarios import DESCRIPTIONS, REGISTRY

    name = args.scenario
    if name not in REGISTRY:
        print(f"cenario desconhecido: {name}")
        print("disponiveis: " + ", ".join(REGISTRY))
        return 2

    cfg = cfg_mod.load()
    mod = sys.modules[REGISTRY[name].__module__]
    pre_stop = getattr(mod, "NEEDS_GATEWAY_DOWN_BEFORE_SERIAL", False)

    print(f"== {name} ==\n{DESCRIPTIONS[name]}\n")
    ctx = runner.prepare(name, cfg, dry_run=args.dry_run, pre_stop_gateway=pre_stop)
    try:
        out = REGISTRY[name](ctx)
    except KeyboardInterrupt:
        ctx.log("interrompido pelo usuario; encerrando e analisando o que foi capturado")
        out = runner.finish(ctx)
    except Exception:
        ctx.log("ERRO no cenario:\n" + traceback.format_exc())
        out = runner.finish(ctx)
    finally:
        if ctx.gw is not None:
            ctx.gw.close()  # garante gateway no ar

    if isinstance(out, dict) and "metrics" in out:
        _print_gate(out)
        return 0 if out["metrics"].passed else 1
    return 0


def cmd_all(args) -> int:
    from scenarios import ORDER

    # Portao barato antes de horas de bateria: um erro de codigo num cenario so
    # apareceria quando ele fosse executado, possivelmente 2h adiante.
    import selftest

    print("== autoteste (sem hardware) ==")
    if selftest.main() != 0:
        print("autoteste reprovou; corrija antes de rodar a bateria.")
        return 2
    print()

    rc = 0
    for name in ORDER:
        print("\n" + "=" * 70)
        sub = argparse.Namespace(scenario=name, dry_run=args.dry_run)
        r = cmd_scenario(sub)
        rc = rc or r
        if name == "c0_baseline" and r != 0:
            print(
                "\nC0 reprovou. Se o motivo for mais de um gateway ouvindo o "
                "dispositivo, a campanha inteira e invalida -- pare aqui."
            )
            if not args.keep_going:
                return r
        print("resetando a placa entre grupos (porta fechada e reaberta no proximo run)")
        time.sleep(5)
    cmd_summary(args)
    return rc


# ---------------------------------------------------------------------------
# replay / summary
# ---------------------------------------------------------------------------


def cmd_replay(args) -> int:
    cfg = cfg_mod.load()
    outdir = Path(args.dir)
    sd = Path(args.sd_csv) if args.sd_csv else None
    out = runner.analyze(
        outdir, scenario=args.scenario or outdir.name.split("_", 1)[-1],
        cfg=cfg, sd_csv=sd
    )
    _print_gate(out)
    return 0 if out["metrics"].passed else 1


def cmd_summary(args) -> int:
    out = report_mod.write_campaign_summary(
        cfg_mod.RUNS_DIR, cfg_mod.RUNS_DIR / "CAMPANHA.md"
    )
    print(f"resumo consolidado: {out}")
    return 0


def cmd_ttn(args) -> int:
    """Analise do storage da TTN sozinho, sem depender de captura serial.

    Util para caracterizar o comportamento do dispositivo em campo (ou checar a
    saude do link) antes de gastar horas nos cenarios.
    """
    import collections

    from hpkg.ttn_storage import from_config as st_from_config

    cfg = cfg_mod.load()
    st = st_from_config(cfg)
    print(f"baixando {args.window} de {st.url} ...")
    ups = st.fetch(last=args.window)
    ok = [u for u in ups if u.payload]
    if not ups:
        print("nenhum uplink na janela.")
        return 1

    print(f"\nuplinks            : {len(ups)}  (decodificados: {len(ok)})")
    print(f"janela             : {ups[0].received_at} -> {ups[-1].received_at}")
    print(f"gateways           : {sorted({g for u in ups for g in u.gateways})}")
    print(f"fPorts             : {dict(collections.Counter(u.f_port for u in ups))}")

    devaddrs = [u.dev_addr for u in ups if u.dev_addr]
    seen_order = list(dict.fromkeys(devaddrs))
    print(f"sessoes (DevAddr)  : {len(seen_order)} -> {seen_order}")

    print("\n-- tipo de pacote --")
    for ln, n in sorted(collections.Counter(len(u.payload.raw) for u in ok).items()):
        kind = {14: "do_send (dado novo)", 13: "do_sendRenv (retransmissao)"}.get(ln, "???")
        print(f"  {ln:2d} B: {n:5d}  {kind}")

    coh = sum(1 for u in ok if bool(u.payload.confirmed_flag) == u.confirmed)
    print("\n-- confirmacao --")
    print(f"  byte11=1 / TTN confirmed : "
          f"{sum(1 for u in ok if u.payload.confirmed_flag == 1)} / "
          f"{sum(1 for u in ok if u.confirmed)}")
    print(f"  coerencia byte11 x TTN   : {coh}/{len(ok)}"
          + ("  (codec validado)" if coh == len(ok) else "  <-- DIVERGENCIA"))

    print("\n-- data rate --")
    hist = dict(sorted(collections.Counter(
        u.spreading_factor for u in ups if u.spreading_factor).items()))
    print(f"  histograma : {hist}")
    print("  configurado no firmware: SF9 (LMIC_setDrTxpow(DR_SF9,14), main.cpp:851)")
    if 9 not in hist:
        print("  [!] o SF configurado NUNCA foi usado: a rede esta comandando o DR"
              " por LinkADRReq (lmic.c:589-592, aplicado mesmo com ADR desligado)")

    air = sum(u.airtime_s or 0 for u in ups)
    print("\n-- airtime --")
    print(f"  total na janela : {air:.1f} s")
    print(f"  cota diaria TTN : 30 s  ->  {air/30:.1f}x")
    if air > 30:
        print("  [!] acima da Fair Use Policy da TTN comunitaria")

    fc = [u.f_cnt for u in ups if u.f_cnt is not None]
    gaps = [(a, b) for a, b in zip(fc, fc[1:]) if b > a + 1]
    print("\n-- f_cnt --")
    print(f"  faixa   : {min(fc)}..{max(fc)}")
    print(f"  buracos : {len(gaps)} faixas / {sum(b-a-1 for a, b in gaps)} uplinks perdidos")
    print(f"  resets  : {sum(1 for a, b in zip(fc, fc[1:]) if b < a)} (cada um = sessao OTAA nova)")

    ids = [u.payload.id for u in ok]
    fixes = sum(1 for u in ok if u.payload.satellites)
    print("\n-- payload --")
    print(f"  ids            : {min(ids)}..{max(ids)}  distintos: {len(set(ids))}  "
          f"repetidos: {len(ids)-len(set(ids))} (esperado: 14B + 13B do mesmo id)")
    print(f"  com fix de GPS : {fixes}/{len(ok)}")
    if not fixes:
        print("  [!] NENHUM uplink com fix de GPS: lat/lon zerados e "
              "getTimestampLocalBR() devolvendo SEM_FIX")

    if args.tail:
        print(f"\n-- ultimos {args.tail} uplinks --")
        for u in ups[-args.tail:]:
            p = u.payload
            print(f"  {u.received_at[11:23]} fcnt={u.f_cnt:<6} {len(p.raw)}B "
                  f"id={p.id:<5} b11={p.confirmed_flag} SF{u.spreading_factor} "
                  f"rssi={u.rssi} snr={u.snr} lat={p.lat:.4f} lon={p.lon:.4f} "
                  f"sats={p.satellites}")
    return 0


def cmd_list(args) -> int:
    from scenarios import DESCRIPTIONS, ESTIMATES, MANDATORY, ORDER

    for n in ORDER:
        flag = " [OBRIGATORIO]" if n in MANDATORY else ""
        print(f"{n:22s} ~{ESTIMATES.get(n,0):3d} min  {DESCRIPTIONS[n]}{flag}")
    return 0


def _print_gate(out: dict) -> None:
    m = out["metrics"]
    v = m.values
    print("\n--- portao de saude do parser ---")
    print(f"  linhas nao lexadas   : {v.get('lines_unlexed')}")
    print(f"  divergencias de ramo : {v.get('crosscheck_failures')}")
    print(f"  transacoes           : {v.get('txn_total')} "
          f"({v.get('txn_synthetic')} sinteticas = {v.get('synthetic_fraction', 0):.0%})")
    print(f"  cobertura de ramos   : {v.get('branch_coverage', 0):.0%} "
          f"{v.get('branches_seen')}")
    print(f"  recall               : {v.get('recall')}")
    if "outage_recall" in v:
        print(f"  recall do apagao     : {v.get('outage_recall')}")
    print("\n--- criterios ---")
    for c in m.checks:
        mark = "OK    " if c.passed else ("FALHOU" if c.critical else "aviso ")
        print(f"  [{mark}] {c.name}: {c.detail}")
    print(f"\nveredito: {'APROVADO' if m.passed else 'REPROVADO'}")
    print(f"relatorio: {out['outdir'] / 'report.md'}")


# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="checagem pre-voo")
    p.add_argument("--window", default="1h", help="janela consultada no storage (default 1h)")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("capture", help="captura serial crua (Fase 0)")
    p.add_argument("--min", type=float, default=30, help="minutos de captura")
    p.set_defaults(func=cmd_capture)

    p = sub.add_parser("ttn", help="analisa o storage da TTN sozinho, sem captura serial")
    p.add_argument("--window", default="12h", help="janela consultada (default 12h)")
    p.add_argument("--tail", type=int, default=0, help="mostra os N ultimos uplinks")
    p.set_defaults(func=cmd_ttn)

    p = sub.add_parser("list", help="lista os cenarios")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("all", help="roda a bateria inteira na ordem recomendada")
    p.add_argument("--dry-run", action="store_true", help="nao executa comandos no Pi")
    p.add_argument("--keep-going", action="store_true", help="continua mesmo se o C0 reprovar")
    p.set_defaults(func=cmd_all)

    p = sub.add_parser("replay", help="reanalisa um run gravado")
    p.add_argument("dir")
    p.add_argument("--scenario", default=None)
    p.add_argument("--sd-csv", default=None, help="data.csv copiado do cartao SD")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("summary", help="consolida todos os runs")
    p.set_defaults(func=cmd_summary)

    from scenarios import DESCRIPTIONS

    for name, desc in DESCRIPTIONS.items():
        p = sub.add_parser(name, help=desc)
        p.add_argument("--dry-run", action="store_true")
        p.set_defaults(func=cmd_scenario, scenario=name)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
