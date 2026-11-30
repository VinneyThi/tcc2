#!/usr/bin/env python
"""Catalogo dos testes de campo: registra cada coleta, analisa e compara todas.

    python analise/catalogo.py novo --rotulo rota-utfpr --janela 6h --sd data.csv [--eventos eventos.csv]
    python analise/catalogo.py novo --rotulo rota-utfpr --importar <pasta com ttn_uplinks.ndjson>
    python analise/catalogo.py anotar C03 --notas "chuva forte" --firmware-env ttgo-t-beam
    python analise/catalogo.py reanalisar            # depois de mudar o metodo do campo.py
    python analise/catalogo.py listar
    python analise/catalogo.py comparar

Cada **coleta** e um download do Storage da TTN (um dia de testes, por
exemplo). Cada sessao dela, isto e, cada boot (DevAddr) com uplinks
suficientes, vira um **teste** com id permanente (C01, C02, ...), que nunca e
renumerado: as fichas e a comparacao se referem a ele.

O que fica no git (sem coordenadas): `catalogo.json`, `fichas/`,
`COMPARACAO.md`, `comparacao.csv`, `fig/`. Os dados brutos e o mapa ficam em
`coletas/<coleta>/`, que esta no .gitignore: o repositorio e publico e eles
trazem a rota. Faca copia de seguranca dessa pasta.

A TTN nao faz backfill e o Storage guarda pouco tempo: baixe no mesmo dia.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

ANALISE_DIR = Path(__file__).resolve().parent
if str(ANALISE_DIR) not in sys.path:
    sys.path.insert(0, str(ANALISE_DIR))

import campo  # noqa: E402
import mapa  # noqa: E402
from ttn import config as cfg_mod  # noqa: E402
from ttn import storage as ttn_storage  # noqa: E402

CAT = ANALISE_DIR / "catalogo"
COLETAS = CAT / "coletas"
FICHAS = CAT / "fichas"
INDICE = CAT / "catalogo.json"
TILES = COLETAS / "_tiles"  # cache dos tiles do mapa
BRT = timezone(timedelta(hours=-3))
FUP_S = 30.0  # cota diaria de airtime da TTN comunitaria


# ---------------------------------------------------------------------------
# indice
# ---------------------------------------------------------------------------


def ler_indice() -> dict:
    if INDICE.exists():
        return json.loads(INDICE.read_text(encoding="utf-8"))
    return {"coletas": [], "testes": []}


def gravar_indice(ind: dict) -> None:
    CAT.mkdir(parents=True, exist_ok=True)
    INDICE.write_text(json.dumps(ind, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def proximo_id(ind: dict) -> str:
    n = max((int(t["id"][1:]) for t in ind["testes"]), default=0)
    return f"C{n + 1:02d}"


# ---------------------------------------------------------------------------
# coleta
# ---------------------------------------------------------------------------


def baixar(destino: Path, janela: str | None, de: str | None, ate: str | None) -> None:
    cli = ttn_storage.from_config(cfg_mod.load())
    if de:
        ups = cli.fetch(last=None, after=_iso_utc(de), before=_iso_utc(ate) if ate else None, max_pages=200)
    else:
        ups = cli.fetch(last=janela or "24h", max_pages=200)
    if ups and (ups[-1].spreading_factor is None or not ups[-1].gateways):
        ups = cli.fetch(last=janela or "24h", field_mask=ttn_storage.FIELD_MASK, max_pages=200)
    if not ups:
        sys.exit("nenhum uplink na janela pedida")
    destino.mkdir(parents=True, exist_ok=True)
    with open(destino / "ttn_raw.ndjson", "w", encoding="utf-8") as f:
        for u in ups:
            f.write(json.dumps(u.raw, ensure_ascii=False) + "\n")
    with open(destino / "ttn_uplinks.ndjson", "w", encoding="utf-8") as f:
        for u in ups:
            f.write(json.dumps(u.to_dict(), ensure_ascii=False) + "\n")
    print(f"{len(ups)} uplinks baixados: {ups[0].received_at} -> {ups[-1].received_at}")


def _iso_utc(s: str) -> str:
    """'2026-10-26 20:15' (hora de Brasilia) ou ISO com fuso -> ISO UTC com Z."""
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BRT)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def analisar_coleta(dir_coleta: Path, nomes: dict[str, str] | None, min_uplinks: int) -> list[dict]:
    sd = dir_coleta / "data_sd.csv"
    ev = dir_coleta / "eventos.csv"
    testes = campo.executar(dir_coleta, nomes, sd if sd.exists() else None, ev if ev.exists() else None, min_uplinks)
    try:
        pontos = mapa.pontos_do_run(dir_coleta)
        if pontos:
            mapa.figura(pontos, dir_coleta / "fig" / "campo_mapa.png", TILES)
            mapa.kml(pontos, dir_coleta / "rota.kml")
            mapa.gpx(pontos, dir_coleta / "rota.gpx")
    except Exception as exc:  # sem internet o mapa falha; a analise nao pode cair junto
        print(f"AVISO: mapa nao gerado ({exc})")
    return testes


def metricas_resumo(t: dict) -> dict:
    """O que entra na comparacao. Sem coordenadas: isto vai para o git."""
    a = t["apagao"] or {}
    dur = (t["fim"] - t["inicio"]).total_seconds()
    m = {
        "inicio": t["inicio"].astimezone(BRT).strftime("%Y-%m-%d %H:%M:%S"),
        "fim": t["fim"].astimezone(BRT).strftime("%H:%M:%S"),
        "duracao_min": round(dur / 60, 1),
        "uplinks": t["uplinks"],
        "uplinks_novos": t["uplinks_14"],
        "uplinks_retx": t["uplinks_13"],
        "gerados": t["gerados"],
        "recebidos": t["recebidos"],
        "entrega": round(t["recall"], 4),
        "pulados": len(t["pulados"]),
        "pendentes": len(t["pendentes"]),
        "ids_pulados": t["pulados"],
        "ids_pulados_no_ar": t.get("pulados_no_ar", []),
        "entrega_ate_ponteiro": None if t["recall_ate_ponteiro"] is None else round(t["recall_ate_ponteiro"], 4),
        "apagao_s": round(a["duracao_s"]) if a else None,
        "apagao_gerados": t["apagao_gerados"],
        "apagao_recebidos": t["apagao_recebidos"],
        "entrega_apagao": None if t["recall_apagao"] is None else round(t["recall_apagao"], 4),
        "dreno_s": None if t["dreno_s"] is None else round(t["dreno_s"]),
        "dreno_por_apagao": round(t["dreno_s"] / a["duracao_s"], 2) if a and t["dreno_s"] else None,
        "atraso_apagao_med_s": None if t["atraso_apagao_med"] is None else round(t["atraso_apagao_med"]),
        "atraso_apagao_max_s": None if t["atraso_apagao_max"] is None else round(t["atraso_apagao_max"]),
        "atraso_fora_med_s": None if t["atraso_fora_med"] is None else round(t["atraso_fora_med"]),
        "copias_redundantes": t["duplicatas"],
        "airtime_s": round(t["airtime_s"], 1),
        "sf": {str(k): v for k, v in t["sf"].items()},
        "rssi_med": round(t["rssi"][1], 1),
        "snr_med": round(t["snr"][1], 1),
        "gateways": t["gateways"],
        "pontos_sem_fix": sum(1 for p in t["pontos"] if p["recebido"] and not p["pos_valida"]),
        "horario_sd": None,
    }
    if t["telemetria"]:
        tel = t["telemetria"]
        m["telemetria"] = {k: tel[k] for k in ("backlog_max", "dl_rssi_med", "dl_snr_med", "gps_sem_fix_uplinks",
                                                "sd_remontado")}
        m["telemetria"]["sd_falha_primeira"] = (tel["sd_falha_primeira"].astimezone(BRT).strftime("%H:%M:%S")
                                                if tel["sd_falha_primeira"] else None)
    if t["eventos"]:
        m["eventos"] = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in t["eventos"].items()}
    return m


def registrar(ind: dict, coleta: dict, testes: list[dict], meta: dict, dir_coleta: Path) -> list[str]:
    """Cria ou atualiza os testes de uma coleta, mantendo os ids ja dados."""
    sd_ids = {}
    if (dir_coleta / "data_sd.csv").exists():
        sd_ids = {d: len(v) for d, v in campo.carregar_sd(dir_coleta / "data_sd.csv",
                                                           campo.sessoes_do_run(dir_coleta)).items()}
    ids = []
    for t in testes:
        reg = next((x for x in ind["testes"] if x["coleta"] == coleta["id"] and x["sessao"] == t["dev_addr"]), None)
        if reg is None:
            padrao = {"rota": "", "condicoes": "", "notas": "", "firmware": {"env": "", "commit": "", "notas": ""}}
            reg = {"id": proximo_id(ind), "coleta": coleta["id"], "sessao": t["dev_addr"], **padrao, **meta}
            ind["testes"].append(reg)
        reg["nome_na_coleta"] = t["nome"]
        reg["data"] = t["inicio"].astimezone(BRT).strftime("%Y-%m-%d")
        reg["metricas"] = metricas_resumo(t)
        reg["metricas"]["horario_sd"] = sd_ids.get(t["dev_addr"])
        ids.append(reg["id"])
    return ids


def cmd_novo(a: argparse.Namespace) -> None:
    ind = ler_indice()
    tmp = COLETAS / "_nova"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    if a.importar:
        for nome in ("ttn_raw.ndjson", "ttn_uplinks.ndjson", "data_sd.csv", "eventos.csv"):
            if (a.importar / nome).exists():
                shutil.copy2(a.importar / nome, tmp / nome)
        fonte = f"importado de {a.importar.as_posix()}"
    else:
        baixar(tmp, a.janela, a.de, a.ate)
        fonte = "Storage da TTN, " + (f"{a.de} a {a.ate or 'agora'}" if a.de else f"ultimas {a.janela}")
    if a.sd:
        shutil.copy2(a.sd, tmp / "data_sd.csv")
    if a.eventos:
        shutil.copy2(a.eventos, tmp / "eventos.csv")

    primeiro = campo.carregar(tmp)[0]["ts"].astimezone(BRT)
    cid = f"{primeiro:%Y-%m-%d}_{_slug(a.rotulo)}"
    destino = COLETAS / cid
    if destino.exists():
        sys.exit(f"a coleta {cid} ja existe; use outro --rotulo ou 'reanalisar'")
    tmp.rename(destino)

    nomes = dict(s.split("=", 1) for s in a.sessao) if a.sessao else None
    testes = analisar_coleta(destino, nomes, a.min_uplinks)
    coleta = {"id": cid, "rotulo": a.rotulo, "fonte": fonte, "nomes": nomes, "min_uplinks": a.min_uplinks,
              "criada_em": datetime.now(BRT).strftime("%Y-%m-%d %H:%M"),
              "sd": (destino / "data_sd.csv").exists(), "eventos": (destino / "eventos.csv").exists()}
    ind["coletas"].append(coleta)
    meta = {"rota": a.rota or "", "condicoes": a.condicoes or "", "notas": a.notas or "",
            "firmware": {"env": a.firmware_env or "", "commit": a.firmware_commit or "", "notas": ""}}
    ids = registrar(ind, coleta, testes, meta, destino)
    gravar_indice(ind)
    for i in ids:
        escrever_ficha(ind, i)
    comparar(ind)
    print(f"coleta {cid}: testes {', '.join(ids)}")


def cmd_reanalisar(a: argparse.Namespace) -> None:
    ind = ler_indice()
    for c in ind["coletas"]:
        if a.coleta and c["id"] != a.coleta:
            continue
        d = COLETAS / c["id"]
        if not d.exists():
            print(f"AVISO: {c['id']} sem dados locais, mantida como esta")
            continue
        testes = analisar_coleta(d, c.get("nomes"), c.get("min_uplinks", 20))
        registrar(ind, c, testes, {}, d)
    gravar_indice(ind)
    for t in ind["testes"]:
        escrever_ficha(ind, t["id"])
    comparar(ind)


def cmd_anotar(a: argparse.Namespace) -> None:
    ind = ler_indice()
    t = next((x for x in ind["testes"] if x["id"] == a.teste.upper()), None)
    if t is None:
        sys.exit(f"teste {a.teste} nao existe")
    for campo_, val in (("rota", a.rota), ("condicoes", a.condicoes), ("notas", a.notas)):
        if val is not None:
            t[campo_] = val
    for campo_, val in (("env", a.firmware_env), ("commit", a.firmware_commit), ("notas", a.firmware_notas)):
        if val is not None:
            t["firmware"][campo_] = val
    gravar_indice(ind)
    escrever_ficha(ind, t["id"])
    comparar(ind)


def cmd_listar(a: argparse.Namespace) -> None:
    ind = ler_indice()
    for t in ind["testes"]:
        m = t["metricas"]
        print(f"{t['id']}  {m['inicio']}  {t['coleta']:<28} entrega {_p(m['entrega'])}  "
              f"apagao {_p(m['entrega_apagao'])}  atraso {_min(m['atraso_apagao_med_s'])}  fw {t['firmware']['env'] or '?'}")


def _slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "coleta"


def _p(x) -> str:
    return "-" if x is None else f"{100 * x:.1f}%".replace(".", ",")


def _min(s) -> str:
    return "-" if s is None else f"{s / 60:.1f} min".replace(".", ",")


# ---------------------------------------------------------------------------
# fichas e comparacao
# ---------------------------------------------------------------------------


def escrever_ficha(ind: dict, tid: str) -> Path:
    t = next(x for x in ind["testes"] if x["id"] == tid)
    m = t["metricas"]
    fw = t["firmware"]
    L = [
        f"# {t['id']} — {t['data']} · {t['coleta']} ({t['nome_na_coleta']})",
        "",
        f"Resumo: entrega {_p(m['entrega'])} dos {m['gerados']} pontos gerados; {_p(m['entrega_apagao'])} dos "
        f"{m['apagao_gerados']} gerados sem cobertura, com atraso mediano de {_min(m['atraso_apagao_med_s'])}. "
        f"Sem cobertura por {m['apagao_s'] or '-'} s; fila drenada em {m['dreno_s'] or '-'} s.",
        "",
        "## Contexto",
        "",
        f"- **Sessão (DevAddr):** `{t['sessao']}` · {m['inicio']} → {m['fim']} ({m['duracao_min']} min)",
        f"- **Rota:** {t.get('rota') or '(não informada)'}",
        f"- **Condições:** {t.get('condicoes') or '(não informadas)'}",
        f"- **Firmware:** env `{fw.get('env') or '?'}`"
        + (f", commit `{fw['commit']}`" if fw.get("commit") else "")
        + (f" — {fw['notas']}" if fw.get("notas") else ""),
        f"- **SF observado:** " + ", ".join(f"SF{k}: {v}" for k, v in m["sf"].items()),
        f"- **Horário real do SD:** {m['horario_sd'] or 'não'}"
        + (" pontos" if m["horario_sd"] else ""),
        f"- **Notas:** {t.get('notas') or '-'}",
        "",
        "## Métricas",
        "",
        "| métrica | valor |",
        "|---|---|",
    ]
    linhas = [
        ("pontos gerados / recebidos", f"{m['gerados']} / {m['recebidos']} ({_p(m['entrega'])})"),
        ("gerados sem cobertura / entregues", f"{m['apagao_gerados']} / {m['apagao_recebidos']} ({_p(m['entrega_apagao'])})"),
        ("período sem cobertura", f"{m['apagao_s']} s"),
        ("tempo de dreno (e dreno ÷ apagão)", f"{m['dreno_s']} s ({m['dreno_por_apagao']})"),
        ("atraso mediano / máximo sem cobertura", f"{_min(m['atraso_apagao_med_s'])} / {_min(m['atraso_apagao_max_s'])}"),
        ("atraso mediano com cobertura", f"{m['atraso_fora_med_s']} s"),
        ("perdidos pulados / pendentes no fim", f"{m['pulados']} / {m['pendentes']}"),
        ("ids pulados", ", ".join(map(str, m["ids_pulados"])) or "-"),
        ("pulados perdidos no ar (FCnt faltando)", ", ".join(map(str, m.get("ids_pulados_no_ar", []))) or "-"),
        ("uplinks (novos + retransmissões)", f"{m['uplinks']} ({m['uplinks_novos']} + {m['uplinks_retx']})"),
        ("cópias redundantes", str(m["copias_redundantes"])),
        ("airtime (cota diária: 30 s)", f"{m['airtime_s']} s"),
        ("RSSI / SNR médios (subida)", f"{m['rssi_med']} dBm / {m['snr_med']} dB"),
        ("pontos recebidos sem fix de GPS", str(m["pontos_sem_fix"])),
    ]
    tel, ev = m.get("telemetria"), m.get("eventos")
    if tel:
        linhas += [
            ("backlog máximo (dispositivo)", str(tel["backlog_max"])),
            ("RSSI / SNR do downlink (ACK)", f"{tel['dl_rssi_med']} dBm / {tel['dl_snr_med']} dB"),
            ("primeira falha do SD", tel["sd_falha_primeira"] or "-"),
        ]
    if ev:
        linhas += [
            ("perda na subida (estimada)", _p(ev["perda_subida"])),
            ("confirmados com ACK", f"{ev['confirmados_com_ack']} de {ev['confirmados']} ({_p(ev['taxa_ack'])})"),
            ("sem ACK: subida / descida", f"{ev['sem_ack_subida']} / {ev['sem_ack_descida']}"),
        ]
    L += [f"| {k} | {v} |" for k, v in linhas]
    L += [
        "",
        "## Arquivos (locais, fora do git)",
        "",
        f"- relatório completo: `analise/catalogo/coletas/{t['coleta']}/relatorio.md`",
        f"- figuras: `analise/catalogo/coletas/{t['coleta']}/fig/` (atraso, linha do tempo, mapa"
        + (", backlog" if tel else "") + ")",
        f"- rota para Google My Maps: `analise/catalogo/coletas/{t['coleta']}/rota.kml`",
        "",
    ]
    FICHAS.mkdir(parents=True, exist_ok=True)
    path = FICHAS / f"{tid}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def comparar(ind: dict | None = None) -> Path:
    ind = ind or ler_indice()
    ts = sorted(ind["testes"], key=lambda t: t["id"])
    cols = [
        ("teste", lambda t: t["id"]),
        ("data", lambda t: t["metricas"]["inicio"]),
        ("coleta", lambda t: t["coleta"]),
        ("firmware", lambda t: t["firmware"].get("env") or "?"),
        ("duracao_min", lambda t: t["metricas"]["duracao_min"]),
        ("apagao_s", lambda t: t["metricas"]["apagao_s"]),
        ("gerados", lambda t: t["metricas"]["gerados"]),
        ("entrega", lambda t: t["metricas"]["entrega"]),
        ("entrega_apagao", lambda t: t["metricas"]["entrega_apagao"]),
        ("atraso_apagao_med_s", lambda t: t["metricas"]["atraso_apagao_med_s"]),
        ("atraso_apagao_max_s", lambda t: t["metricas"]["atraso_apagao_max_s"]),
        ("dreno_s", lambda t: t["metricas"]["dreno_s"]),
        ("dreno_por_apagao", lambda t: t["metricas"]["dreno_por_apagao"]),
        ("pulados", lambda t: t["metricas"]["pulados"]),
        ("pendentes", lambda t: t["metricas"]["pendentes"]),
        ("copias_redundantes", lambda t: t["metricas"]["copias_redundantes"]),
        ("airtime_s", lambda t: t["metricas"]["airtime_s"]),
        ("rssi_med", lambda t: t["metricas"]["rssi_med"]),
        ("taxa_ack", lambda t: (t["metricas"].get("eventos") or {}).get("taxa_ack")),
        ("perda_subida", lambda t: (t["metricas"].get("eventos") or {}).get("perda_subida")),
    ]
    CAT.mkdir(parents=True, exist_ok=True)
    with open(CAT / "comparacao.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([c for c, _ in cols])
        for t in ts:
            w.writerow([fn(t) for _, fn in cols])

    figs = _figuras_comparacao(ts)
    L = [
        "# Comparação dos testes de campo",
        "",
        f"{len(ts)} testes em {len(ind['coletas'])} coletas. Gerado por `analise/catalogo.py comparar`; "
        "não edite à mão.",
        "",
        "| teste | data | firmware | sem cobertura | entrega | entrega sem cobertura | atraso mediano | "
        "dreno ÷ apagão | pulados / pendentes | airtime |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for t in ts:
        m = t["metricas"]
        L.append(f"| [{t['id']}](fichas/{t['id']}.md) | {m['inicio'][:16]} | {t['firmware'].get('env') or '?'} | "
                 f"{m['apagao_s'] or '-'} s | {_p(m['entrega'])} | {_p(m['entrega_apagao'])} | "
                 f"{_min(m['atraso_apagao_med_s'])} | {m['dreno_por_apagao'] or '-'} | "
                 f"{m['pulados']} / {m['pendentes']} | {m['airtime_s']} s |")
    L += [
        "",
        "## Como ler",
        "",
        "- **Entrega sem cobertura** é a métrica central: fração dos pontos gerados sem sinal que chegaram à TTN.",
        "- **Dreno ÷ apagão** normaliza o tempo de recuperação pela duração da falta de sinal, permitindo comparar "
        "testes com apagões de tamanhos diferentes. Abaixo de 1, a fila esvazia mais rápido do que encheu.",
        "- **Pulados** são perda real; **pendentes** ainda estavam na fila quando a placa foi desligada "
        "(o teste acabou antes do dreno).",
        f"- **Airtime** acima de {FUP_S:.0f} s num dia estoura a cota da TTN comunitária (some os testes do dia).",
        "- Compare testes com o mesmo firmware; a coluna diz qual env estava gravado.",
        "",
        "## Figuras",
        "",
    ]
    L += [f"![{p.stem}](fig/{p.name})" for p in figs]
    path = CAT / "COMPARACAO.md"
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"comparacao: {path}")
    return path


def _figuras_comparacao(ts: list[dict]) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    if not ts:
        return []
    out_dir = CAT / "fig"
    out_dir.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": 0.3})
    envs = sorted({t["firmware"].get("env") or "?" for t in ts})
    paleta = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b"]
    cor = {e: paleta[i % len(paleta)] for i, e in enumerate(envs)}
    ids = [t["id"] for t in ts]
    cs = [cor[t["firmware"].get("env") or "?"] for t in ts]
    m = [t["metricas"] for t in ts]

    fig, axs = plt.subplots(2, 2, figsize=(9, 6.4))
    ax = axs[0][0]
    ax.bar(ids, [100 * (x["entrega_apagao"] or 0) for x in m], color=cs)
    ax.set_ylabel("Entrega dos pontos sem cobertura (%)")
    ax.set_ylim(0, 105)
    ax = axs[0][1]
    ax.bar(ids, [(x["atraso_apagao_med_s"] or 0) / 60 for x in m], color=cs)
    ax.set_ylabel("Atraso mediano sem cobertura (min)")
    ax = axs[1][0]
    xs = [(x["apagao_s"] or 0) / 60 for x in m]
    ys = [(x["dreno_s"] or 0) / 60 for x in m]
    ax.scatter(xs, ys, c=cs, s=36, zorder=3)
    for i, a, b in zip(ids, xs, ys):
        ax.annotate(i, (a, b), textcoords="offset points", xytext=(4, 3), fontsize=8)
    lim = max(xs + ys + [1]) * 1.15
    ax.plot([0, lim], [0, lim], color="0.6", lw=1, ls="--", label="dreno = apagão")
    ax.set_xlim(0, lim)
    ax.set_ylim(0, lim)
    ax.set_xlabel("Tempo sem cobertura (min)")
    ax.set_ylabel("Tempo de dreno (min)")
    ax.legend(fontsize=7, loc="upper left")
    ax = axs[1][1]
    ax.bar(ids, [x["airtime_s"] for x in m], color=cs)
    ax.axhline(FUP_S, color="#d62728", lw=1, ls="--")
    ax.set_ylabel("Airtime do teste (s)")
    handles = [plt.Rectangle((0, 0), 1, 1, color=cor[e]) for e in envs]
    fig.legend(handles, [f"firmware: {e}" for e in envs], loc="lower center", ncol=min(len(envs), 4), fontsize=8,
               frameon=False)
    fig.tight_layout(rect=(0, 0.05, 1, 1))
    p = out_dir / "comparacao_testes.png"
    fig.savefig(p, dpi=160)
    plt.close(fig)
    return [p]


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("novo", help="registra uma coleta nova (baixa ou importa, analisa, compara)")
    p.add_argument("--rotulo", required=True, help="nome curto da coleta, ex.: rota-utfpr")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--janela", default="24h", help="ultimas N horas do Storage (padrao 24h)")
    g.add_argument("--de", help="inicio, hora de Brasilia: '2026-10-26 20:15'")
    g.add_argument("--importar", type=Path, help="pasta com ttn_uplinks.ndjson ja baixado")
    p.add_argument("--ate", help="fim, com --de")
    p.add_argument("--sd", type=Path, help="data.csv do cartao SD")
    p.add_argument("--eventos", type=Path, help="eventos.csv do cartao SD")
    p.add_argument("--sessao", action="append", default=[], metavar="DEVADDR=NOME")
    p.add_argument("--min-uplinks", type=int, default=20)
    p.add_argument("--rota")
    p.add_argument("--condicoes")
    p.add_argument("--notas")
    p.add_argument("--firmware-env")
    p.add_argument("--firmware-commit")
    p.set_defaults(fn=cmd_novo)

    p = sub.add_parser("anotar", help="atualiza rota, condicoes, notas ou firmware de um teste")
    p.add_argument("teste")
    for opt in ("--rota", "--condicoes", "--notas", "--firmware-env", "--firmware-commit", "--firmware-notas"):
        p.add_argument(opt)
    p.set_defaults(fn=cmd_anotar)

    p = sub.add_parser("reanalisar", help="reanalisa as coletas com o metodo atual")
    p.add_argument("--coleta")
    p.set_defaults(fn=cmd_reanalisar)

    sub.add_parser("listar").set_defaults(fn=cmd_listar)
    sub.add_parser("comparar").set_defaults(fn=lambda a: comparar())

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
