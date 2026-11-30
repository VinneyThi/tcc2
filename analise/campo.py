#!/usr/bin/env python
"""Analise de teste de campo (rota real), so com o Storage da TTN.

    python analise/campo.py <dir> --baixar 24h          # baixa e analisa
    python analise/campo.py <dir> --sessao 260D7FC2="Teste 1" \\
                                  --sessao 260D78C8="Teste 2"

A perda de sinal e a da propria rota. A verdade de terra sai do payload:

- o `id` cresce 1 a cada ponto de GPS e reinicia a cada boot, entao
  `max(id) + 1` e o total gerado na sessao e cada id ausente e um ponto perdido;
- cada boot e um join OTAA novo, entao **sessao = DevAddr**;
- o instante de geracao de um id sai de uma reta de 10 s por id ancorada no
  pacote de 14 B que saiu mais cedo, o que da o atraso de entrega sem depender
  do relogio do dispositivo, que nao e sincronizado com o servidor. Com
  `--sd`, o data.csv do cartao da o horario real (GPS) de cada id que gravou.

Sem `--sessao`, toda sessao com pelo menos `--min-uplinks` vira um teste, na
ordem em que aparece.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ANALISE_DIR = Path(__file__).resolve().parent
if str(ANALISE_DIR) not in sys.path:
    sys.path.insert(0, str(ANALISE_DIR))

from ttn import config as cfg_mod  # noqa: E402
from ttn.protocol import V2_CONF_SEM_ACK, V2_GPS_SEM_FIX, V2_SD_FALHOU, V2_SD_REMONTADO  # noqa: E402
from ttn.storage import FIELD_MASK, _parse_ts, from_config  # noqa: E402

BRT = timezone(timedelta(hours=-3))
# lacuna minima entre uplinks para contar como trecho sem cobertura
GAP_S = 60.0
# periodo nominal de geracao (GPS a cada ~10 s), so para extrapolar nas pontas
PERIODO_S = 10.0
# raio da Terra para converter lat/lon em metros no mapa
R_TERRA = 6371000.0


# ---------------------------------------------------------------------------
# entrada
# ---------------------------------------------------------------------------


def baixar(out: Path, last: str) -> None:
    cli = from_config(cfg_mod.load())
    ups = cli.fetch(last=last, max_pages=200)
    if ups and (ups[-1].spreading_factor is None or not ups[-1].gateways):
        ups = cli.fetch(last=last, field_mask=FIELD_MASK, max_pages=200)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "ttn_raw.ndjson", "w", encoding="utf-8") as f:
        for u in ups:
            f.write(json.dumps(u.raw, ensure_ascii=False) + "\n")
    with open(out / "ttn_uplinks.ndjson", "w", encoding="utf-8") as f:
        for u in ups:
            f.write(json.dumps(u.to_dict(), ensure_ascii=False) + "\n")
    print(f"{len(ups)} uplinks baixados")


def carregar(run_dir: Path) -> list[dict]:
    rows = []
    for line in open(run_dir / "ttn_uplinks.ndjson", encoding="utf-8"):
        r = json.loads(line)
        if "payload" not in r:
            continue
        r["ts"] = _parse_ts(r["received_at"])
        rows.append(r)
    rows.sort(key=lambda r: r["ts"])
    return rows


def pos_valida(p: dict) -> bool:
    # sem fix o firmware manda 0,0 (ou -90,-180 no primeiro ponto do boot)
    return abs(p["lat"]) > 1 and abs(p["lon"]) > 1 and p["lat"] > -89


def carregar_sd(path: Path, sessoes: dict[str, list[dict]]) -> dict[str, dict[int, datetime]]:
    """data.csv do cartao SD -> {dev_addr: {id: instante de geracao}}.

    Cada boot escreve um cabecalho novo, entao o arquivo e uma sequencia de
    blocos, um por sessao. O bloco e casado com a sessao cujos uplinks trazem
    as mesmas posicoes para os mesmos ids (o horario do SD vem do GPS, em
    hora de Brasilia).
    """
    blocos: list[dict[int, tuple[float, float, datetime]]] = []
    for line in open(path, encoding="utf-8"):
        campos = [c.strip() for c in line.split(";")]
        if campos[0] == "ID":
            blocos.append({})
            continue
        if len(campos) < 7 or not campos[0].isdigit() or not blocos:
            continue
        try:
            ts = datetime.strptime(campos[6], "%d/%m/%Y %H:%M:%S").replace(tzinfo=BRT)
        except ValueError:
            continue  # SEM_FIX
        blocos[-1][int(campos[0])] = (float(campos[1]), float(campos[2]), ts)

    out: dict[str, dict[int, datetime]] = {}
    for b in blocos:
        melhor, votos = None, 0
        for d, us in sessoes.items():
            n = sum(1 for u in us if u["payload"]["id"] in b
                    and abs(u["payload"]["lat"] - b[u["payload"]["id"]][0]) < 1e-4
                    and abs(u["payload"]["lon"] - b[u["payload"]["id"]][1]) < 1e-4)
            if n > votos:
                melhor, votos = d, n
        if melhor and votos >= 3:
            out[melhor] = {i: v[2] for i, v in b.items()}
    return out


# ---------------------------------------------------------------------------
# metricas
# ---------------------------------------------------------------------------


def _telemetria_v2(ups: list[dict], rel) -> dict | None:
    """Bytes de telemetria do payload; None nos payloads sem eles."""
    v2 = [u for u in ups if u["payload"].get("backlog") is not None]
    if not v2:
        return None
    flags = [u["payload"]["v2_flags"] for u in v2]
    sd_falha = next((u for u in v2 if u["payload"]["v2_flags"] & V2_SD_FALHOU), None)
    dl = sorted(u["payload"]["dl_rssi"] for u in v2 if u["payload"]["dl_rssi"] is not None)
    dls = sorted(u["payload"]["dl_snr"] for u in v2 if u["payload"]["dl_snr"] is not None)
    return {
        "uplinks_v2": len(v2),
        "backlog_max": max(u["payload"]["backlog"] for u in v2),
        "backlog_serie": [(round(rel(u["ts"]), 1), u["payload"]["backlog"]) for u in v2],
        "sd_falha_primeira": sd_falha["ts"] if sd_falha else None,
        "sd_remontado": any(f & V2_SD_REMONTADO for f in flags),
        "gps_sem_fix_uplinks": sum(1 for f in flags if f & V2_GPS_SEM_FIX),
        "conf_sem_ack_uplinks": sum(1 for f in flags if f & V2_CONF_SEM_ACK),
        "dl_rssi_med": _mediana(dl),
        "dl_snr_med": _mediana(dls),
    }


def _pulados_no_ar(ups: list[dict], pulados: list[int]) -> list[int]:
    """Pulados que tem um FCnt perdido entre as retransmissoes vizinhas.

    No modo centopeia o fluxo de baixo retransmite os ids em ordem crescente.
    Se entre a retransmissao do id anterior e a do seguinte falta um FCnt, o
    ponto saiu e se perdeu no ar: era uma retransmissao nao confirmada, e o ACK
    do confirmado seguinte marcou o lote inteiro como entregue. Em 27/10, 9 dos
    11 pulados eram assim.
    """
    fcnts = {u["f_cnt"] for u in ups}
    retx = [u for u in ups if u["payload"]["kind"] == "do_sendRenv"]
    no_ar = []
    for pid in pulados:
        antes = [u for u in retx if u["payload"]["id"] < pid]
        depois = [u for u in retx if pid < u["payload"]["id"] < pid + 10]
        if not antes or not depois:
            continue
        a = max(antes, key=lambda u: u["payload"]["id"])["f_cnt"]
        d = min(depois, key=lambda u: u["payload"]["id"])["f_cnt"]
        if any(f not in fcnts for f in range(a + 1, d)):
            no_ar.append(pid)
    return no_ar


def _metricas_eventos(evs: list[dict], ups: list[dict]) -> dict:
    """eventos.csv do SD: o lado do dispositivo de cada transmissao.

    O cruzamento com o Storage separa as duas causas de um confirmado sem ACK:
    a TTN nao registrou o uplink (perdeu-se na SUBIDA) ou registrou e o ACK nao
    voltou (perdeu-se na DESCIDA). Sem isso as duas parecem iguais.
    """
    conf = [e for e in evs if e["confirmado"]]
    sem_ack = [e for e in conf if not e["ack"]]
    ttn_conf = {(u["payload"]["id"], u["payload"]["len"]) for u in ups if u["confirmed"]}
    subida = sum(1 for e in sem_ack if (e["id"], e["tamanho"]) not in ttn_conf)
    tent = [e["tentativas"] for e in conf]
    # Com o SD falhando no meio da sessao o eventos.csv cobre so parte dela, e
    # a razao TTN/dispositivo deixa de ser perda (em 27/10 deu -1750%).
    completo = len(evs) >= len(ups)
    return {
        "tx_dispositivo": len(evs),
        "tx_ttn": len(ups),
        "sd_completo": completo,
        "perda_subida": 1 - len(ups) / len(evs) if evs and completo else None,
        "confirmados": len(conf),
        "confirmados_com_ack": len(conf) - len(sem_ack),
        "taxa_ack": (len(conf) - len(sem_ack)) / len(conf) if conf else None,
        "sem_ack_subida": subida,
        "sem_ack_descida": len(sem_ack) - subida,
        "tentativas_media_conf": sum(tent) / len(tent) if tent else None,
        "dr": dict(sorted(Counter(e["dr"] for e in evs).items())),
    }


def carregar_eventos(path: Path, sessoes: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """eventos.csv do SD -> {dev_addr: [evento]}.

    Um cabecalho por boot, como o data.csv. O bloco e casado com a sessao cujo
    intervalo de uplinks contem o horario GPS dos eventos -- os ids reiniciam a
    cada boot, entao so o id nao separa sessoes.
    """
    blocos: list[list[dict]] = []
    for line in open(path, encoding="utf-8"):
        c = [x.strip() for x in line.split(";")]
        if c[0] == "MILLIS":
            blocos.append([])
            continue
        if not blocos or not c[0].isdigit() or len(c) < 11:
            continue
        try:
            ts = datetime.strptime(c[1], "%d/%m/%Y %H:%M:%S").replace(tzinfo=BRT)
        except ValueError:
            ts = None  # SEM_FIX
        rssi = int(c[9])
        blocos[-1].append({
            "millis": int(c[0]), "ts": ts, "id": int(c[2]), "tamanho": int(c[3]),
            "confirmado": int(c[4]), "ack": int(c[5]), "dr": int(c[6]), "tentativas": int(c[7]),
            "backlog": int(c[8]), "dl_rssi": -rssi if rssi else None, "dl_snr": float(c[10]),
        })
    out: dict[str, list[dict]] = {}
    for b in blocos:
        melhor, votos = None, 0
        for d, us in sessoes.items():
            ini, fim = us[0]["ts"] - timedelta(minutes=1), us[-1]["ts"] + timedelta(minutes=1)
            n = sum(1 for e in b if e["ts"] and ini <= e["ts"] <= fim)
            if n > votos:
                melhor, votos = d, n
        if melhor and votos >= 3:
            out[melhor] = b
    return out


def analisar(nome: str, ups: list[dict], sd: dict[int, datetime] | None = None,
             eventos: list[dict] | None = None) -> dict:
    t0 = ups[0]["ts"]
    rel = lambda ts: (ts - t0).total_seconds()  # noqa: E731

    # Instante de geracao. O GPS gera um ponto a cada PERIODO_S exatos (o
    # data.csv do SD de 26/10 mostra passos de 10 s cravados) e um 14 B nunca
    # sai antes de ser gerado, entao cada 14 B e um limite SUPERIOR da reta
    # id -> instante; o menor deles e o que saiu na hora. Interpolar entre os
    # 14 B, como antes, subestimava o atraso em ~27 s: o primeiro 14 B depois
    # do apagao e confirmado e chega atrasado pela escada de retentativa.
    # Com o SD do teste, vale o horario real dele.
    c = min(rel(u["ts"]) - PERIODO_S * u["payload"]["id"] for u in ups if u["payload"]["kind"] == "do_send")
    sd = sd or {}
    gerado = lambda i: rel(sd[i]) if i in sd else c + PERIODO_S * i  # noqa: E731

    max_id = max(u["payload"]["id"] for u in ups)
    gerados = list(range(max_id + 1))
    copias = Counter(u["payload"]["id"] for u in ups)
    primeira: dict[int, dict] = {}
    for u in ups:
        primeira.setdefault(u["payload"]["id"], u)

    # trecho sem cobertura = maior lacuna entre uplinks consecutivos
    lacunas = []
    for a, b in zip(ups, ups[1:]):
        d = (b["ts"] - a["ts"]).total_seconds()
        if d >= GAP_S:
            lacunas.append((d, a, b))
    lacunas.sort(key=lambda x: -x[0])
    apagao = None
    ids_apagao: list[int] = []
    if lacunas:
        d, a, b = lacunas[0]
        g_ini, g_fim = rel(a["ts"]), rel(b["ts"])
        ids_apagao = [i for i in gerados if g_ini < gerado(i) < g_fim]
        apagao = {
            "inicio": a["ts"],
            "fim": b["ts"],
            "duracao_s": d,
            "ids": (ids_apagao[0], ids_apagao[-1]) if ids_apagao else None,
        }

    pontos = []
    for i in gerados:
        u = primeira.get(i)
        g = gerado(i)
        pontos.append(
            {
                "id": i,
                "gerado_s": round(g, 1),
                "copias": copias.get(i, 0),
                "recebido": u is not None,
                "via": None if u is None else ("direto" if u["payload"]["kind"] == "do_send" else "recuperado"),
                "atraso_s": None if u is None else round(rel(u["ts"]) - g, 1),
                "no_apagao": i in ids_apagao,
                "lat": None if u is None else u["payload"]["lat"],
                "lon": None if u is None else u["payload"]["lon"],
                "pos_valida": u is not None and pos_valida(u["payload"]),
            }
        )

    recebidos = [p for p in pontos if p["recebido"]]
    perdidos = [p["id"] for p in pontos if not p["recebido"]]
    # a ultima retransmissao confirmada marca ate onde a fila principal ja foi
    # trabalhada; perdido acima dela ainda estava na fila quando a placa foi
    # desligada (truncamento do teste), abaixo dela foi pulado
    conf_retx = [u["payload"]["id"] for u in ups if u["payload"]["kind"] == "do_sendRenv" and u["payload"]["confirmed_flag"] == 1]
    ponteiro = conf_retx[-1] if conf_retx else -1
    pendentes = [i for i in perdidos if i > ponteiro]
    pulados = [i for i in perdidos if i <= ponteiro]
    pulados_no_ar = _pulados_no_ar(ups, pulados)
    ap = [p for p in pontos if p["no_apagao"]]
    ap_ok = [p for p in ap if p["recebido"]]
    fora = [p for p in pontos if not p["no_apagao"]]
    fora_ok = [p for p in fora if p["recebido"]]
    atrasos_ap = sorted(p["atraso_s"] for p in ap_ok)
    atrasos_fora = sorted(p["atraso_s"] for p in fora_ok)

    dreno_s = None
    if apagao and ap_ok:
        ultimo = max(primeira[p["id"]]["ts"] for p in ap_ok)
        dreno_s = (ultimo - apagao["fim"]).total_seconds()

    rssi = [u["rssi"] for u in ups if u["rssi"] is not None]
    snr = [u["snr"] for u in ups if u["snr"] is not None]
    return {
        "telemetria": _telemetria_v2(ups, rel),
        "eventos": _metricas_eventos(eventos, ups) if eventos else None,
        "nome": nome,
        "dev_addr": ups[0]["dev_addr"],
        "inicio": ups[0]["ts"],
        "fim": ups[-1]["ts"],
        "uplinks": len(ups),
        "uplinks_14": sum(u["payload"]["kind"] == "do_send" for u in ups),
        "uplinks_13": sum(u["payload"]["kind"] == "do_sendRenv" for u in ups),
        "confirmados": sum(bool(u["confirmed"]) for u in ups),
        "fcnt_perdidos": (ups[-1]["f_cnt"] - ups[0]["f_cnt"] + 1) - len({u["f_cnt"] for u in ups}),
        "gerados": len(gerados),
        "recebidos": len(recebidos),
        "recall": len(recebidos) / len(gerados),
        "perdidos": perdidos,
        "ponteiro_fila": ponteiro,
        "pendentes": pendentes,
        "pulados": pulados,
        "pulados_no_ar": pulados_no_ar,
        "recall_ate_ponteiro": sum(p["recebido"] for p in pontos if p["id"] <= ponteiro) / (ponteiro + 1)
        if ponteiro >= 0 else None,
        "direto": sum(p["via"] == "direto" for p in pontos),
        "recuperado": sum(p["via"] == "recuperado" for p in pontos),
        "duplicatas": len(ups) - len(recebidos),
        "apagao": apagao,
        "apagao_gerados": len(ap),
        "apagao_recebidos": len(ap_ok),
        "recall_apagao": (len(ap_ok) / len(ap)) if ap else None,
        "recall_fora": (len(fora_ok) / len(fora)) if fora else None,
        "dreno_s": dreno_s,
        "atraso_apagao_med": _mediana(atrasos_ap),
        "atraso_apagao_max": max(atrasos_ap) if atrasos_ap else None,
        "atraso_fora_med": _mediana(atrasos_fora),
        "airtime_s": sum(u["airtime_s"] or 0 for u in ups),
        "sf": dict(sorted(Counter(u["sf"] for u in ups).items())),
        "gateways": sorted({g for u in ups for g in u["gateways"]}),
        "rssi": (min(rssi), sum(rssi) / len(rssi), max(rssi)),
        "snr": (min(snr), sum(snr) / len(snr), max(snr)),
        "pontos": pontos,
        "ups": ups,
        "t0": t0,
    }


def _mediana(xs: list[float]):
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


# ---------------------------------------------------------------------------
# figuras
# ---------------------------------------------------------------------------


def figuras(testes: list[dict], fig_dir: Path) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig_dir.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({"font.size": 10, "axes.grid": True, "grid.alpha": 0.3})
    # cores[k] abaixo precisa de uma cor por percurso: em 30/10 uma coleta teve 5
    cores = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#17becf", "#e377c2"]
    cores = cores + [f"C{i}" for i in range(len(testes))]  # reserva: ciclo do matplotlib
    out = []

    # 1. CDF do numero de recebimentos por pacote
    fig, ax = plt.subplots(figsize=(6.4, 4))
    for k, t in enumerate(testes):
        c = sorted(p["copias"] for p in t["pontos"])
        xs = list(range(0, max(c) + 2))
        ys = [sum(v <= x for v in c) / len(c) for x in xs]
        ax.step(xs, ys, where="post", color=cores[k], label=t["nome"])
    ax.set_xlabel("Número de vezes que o pacote foi recebido no servidor de rede")
    ax.set_ylabel("Probabilidade acumulada")
    ax.set_ylim(0, 1.02)
    ax.legend()
    out.append(_salvar(fig, fig_dir / "campo_cdf_recebimentos.png"))

    # 2. atraso entre geracao e primeiro recebimento
    fig, axs = plt.subplots(len(testes), 1, figsize=(6.4, 2.6 * len(testes)), sharex=True)
    axs = axs if len(testes) > 1 else [axs]
    for ax, t in zip(axs, testes):
        for no_ap, cor, rot in ((False, "#1f77b4", "gerado com cobertura"), (True, "#d62728", "gerado sem cobertura")):
            ps = [p for p in t["pontos"] if p["recebido"] and p["no_apagao"] == no_ap]
            ax.scatter([p["id"] for p in ps], [p["atraso_s"] / 60 for p in ps], s=12, color=cor, label=rot)
        # perdidos numa faixa propria abaixo do zero, para nao se confundirem
        # com os entregues sem atraso
        perd = [p["id"] for p in t["pontos"] if not p["recebido"]]
        if perd:
            ax.scatter(perd, [-1] * len(perd), marker="x", color="k", s=18, label="não recebido")
        ax.axhline(-0.5, color="0.6", lw=0.6)
        ax.set_title(t["nome"], fontsize=10)
        ax.set_ylabel("Atraso (min)")
    axs[-1].set_xlabel("Identificador do pacote")
    axs[0].legend(fontsize=8, loc="upper right")
    out.append(_salvar(fig, fig_dir / "campo_atraso.png"))

    # 3. linha do tempo: id x instante de recepcao, mostrando o dreno
    fig, axs = plt.subplots(len(testes), 1, figsize=(6.4, 2.8 * len(testes)))
    axs = axs if len(testes) > 1 else [axs]
    for ax, t in zip(axs, testes):
        for kind, mk, cor, rot in (("do_send", "o", "#1f77b4", "dado novo"), ("do_sendRenv", "^", "#ff7f0e", "retransmissão")):
            us = [u for u in t["ups"] if u["payload"]["kind"] == kind]
            ax.scatter([(u["ts"] - t["t0"]).total_seconds() / 60 for u in us],
                       [u["payload"]["id"] for u in us], s=10, marker=mk, color=cor, label=rot)
        if t["apagao"]:
            a = t["apagao"]
            ax.axvspan((a["inicio"] - t["t0"]).total_seconds() / 60, (a["fim"] - t["t0"]).total_seconds() / 60,
                       color="0.85", label="sem cobertura")
        ax.set_title(t["nome"], fontsize=10)
        ax.set_ylabel("Identificador")
    axs[-1].set_xlabel("Tempo desde o início da sessão (min)")
    axs[0].legend(fontsize=8, loc="lower right")
    out.append(_salvar(fig, fig_dir / "campo_linha_tempo.png"))

    # 3b. backlog informado pelo proprio dispositivo (telemetria do payload)
    com_tel = [t for t in testes if t["telemetria"]]
    if com_tel:
        fig, ax = plt.subplots(figsize=(6.4, 3.4))
        for k, t in enumerate(com_tel):
            serie = t["telemetria"]["backlog_serie"]
            ax.step([s / 60 for s, _ in serie], [b for _, b in serie], where="post", color=cores[k % len(cores)],
                    label=t["nome"])
        ax.set_xlabel("Tempo desde o início da sessão (min)")
        ax.set_ylabel("Pontos não confirmados na fila")
        ax.legend(fontsize=8)
        out.append(_salvar(fig, fig_dir / "campo_backlog.png"))

    # 4. mapa da rota (metros em relacao a base), por forma de entrega
    validos = [p for t in testes for p in t["pontos"] if p["pos_valida"]]
    if validos:
        import math

        lat0 = _mediana(sorted(p["lat"] for p in validos))
        lon0 = _mediana(sorted(p["lon"] for p in validos))
        kx = math.radians(1) * R_TERRA * math.cos(math.radians(lat0))
        ky = math.radians(1) * R_TERRA
        xs_all = [(p["lon"] - lon0) * kx for p in validos]
        ys_all = [(p["lat"] - lat0) * ky for p in validos]
        pad = 40
        fig, axs = plt.subplots(1, len(testes), figsize=(3.4 * len(testes), 3.4))
        axs = axs if len(testes) > 1 else [axs]
        for ax, t in zip(axs, testes):
            ax.set_xlim(min(xs_all) - pad, max(xs_all) + pad)
            ax.set_ylim(min(ys_all) - pad, max(ys_all) + pad)
            for via, cor, rot in (("direto", "#1f77b4", "entregue na hora"), ("recuperado", "#d62728", "recuperado pelo algoritmo")):
                ps = [p for p in t["pontos"] if p["pos_valida"] and p["via"] == via]
                ax.scatter([(p["lon"] - lon0) * kx for p in ps], [(p["lat"] - lat0) * ky for p in ps],
                           s=12, color=cor, label=rot)
            ax.scatter([0], [0], marker="*", s=120, color="k", label="base")
            ax.set_title(t["nome"], fontsize=10)
            ax.set_xlabel("Leste (m)")
            ax.set_aspect("equal", adjustable="box")
        axs[0].set_ylabel("Norte (m)")
        axs[0].legend(fontsize=7, loc="lower left")
        out.append(_salvar(fig, fig_dir / "campo_rota.png"))

    # 5. RSSI e SNR ao longo da sessao
    fig, axs = plt.subplots(2, 1, figsize=(6.4, 4.6), sharex=True)
    for k, t in enumerate(testes):
        xs = [(u["ts"] - t["t0"]).total_seconds() / 60 for u in t["ups"]]
        axs[0].plot(xs, [u["rssi"] for u in t["ups"]], ".", ms=4, color=cores[k], label=t["nome"])
        sx = [(x, u["snr"]) for x, u in zip(xs, t["ups"]) if u["snr"] is not None]
        axs[1].plot([a for a, _ in sx], [b for _, b in sx], ".", ms=4, color=cores[k])
    axs[0].set_ylabel("RSSI (dBm)")
    axs[1].set_ylabel("SNR (dB)")
    axs[1].set_xlabel("Tempo desde o início da sessão (min)")
    axs[0].legend(fontsize=8)
    out.append(_salvar(fig, fig_dir / "campo_sinal.png"))
    return out


def _salvar(fig, path: Path) -> Path:
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    import matplotlib.pyplot as plt

    plt.close(fig)
    return path


# ---------------------------------------------------------------------------
# saida
# ---------------------------------------------------------------------------


def _h(ts: datetime) -> str:
    return ts.astimezone(BRT).strftime("%H:%M:%S")


def _p(x) -> str:
    return "-" if x is None else f"{100 * x:.1f}%"


def _s(x) -> str:
    return "-" if x is None else f"{x:.0f} s"


def relatorio(testes: list[dict], fora: list[dict], run_dir: Path, figs: list[Path]) -> Path:
    L = ["# Teste de campo — rota real", ""]
    dia = testes[0]["inicio"].astimezone(BRT).strftime("%d/%m/%Y")
    L += [
        f"Fonte: Storage Integration da TTN, {dia}, horário de Brasília. "
        "A verdade de terra é o `id` do payload, que cresce a cada ponto de GPS e "
        "reinicia a cada boot; o SD, quando existe, dá o horário de geração. Cada sessão é um DevAddr "
        "(join OTAA novo).",
        "",
        "## Resumo",
        "",
        "| métrica | " + " | ".join(t["nome"] for t in testes) + " |",
        "|---|" + "---|" * len(testes),
    ]
    linhas = [
        ("DevAddr", lambda t: f"`{t['dev_addr']}`"),
        ("início → último uplink", lambda t: f"{_h(t['inicio'])} → {_h(t['fim'])}"),
        ("trecho sem cobertura", lambda t: "-" if not t["apagao"] else
            f"{_h(t['apagao']['inicio'])} → {_h(t['apagao']['fim'])} ({t['apagao']['duracao_s']:.0f} s)"),
        ("pontos gerados", lambda t: str(t["gerados"])),
        ("pontos recebidos (únicos)", lambda t: str(t["recebidos"])),
        ("**taxa de entrega**", lambda t: f"**{_p(t['recall'])}**"),
        ("fila confirmada até o id", lambda t: str(t["ponteiro_fila"])),
        ("entrega até esse id", lambda t: _p(t["recall_ate_ponteiro"])),
        ("perdidos: pulados / pendentes no fim", lambda t: f"{len(t['pulados'])} / {len(t['pendentes'])}"),
        ("pulados que se perderam no ar (FCnt faltando)", lambda t: str(len(t.get("pulados_no_ar", [])))),
        ("gerados sem cobertura", lambda t: str(t["apagao_gerados"])),
        ("**entrega dos gerados sem cobertura**", lambda t: f"**{_p(t['recall_apagao'])}**"),
        ("entrega dos gerados com cobertura", lambda t: _p(t["recall_fora"])),
        ("entregues na hora / recuperados", lambda t: f"{t['direto']} / {t['recuperado']}"),
        ("tempo de dreno do backlog", lambda t: _s(t["dreno_s"])),
        ("atraso mediano (sem cobertura)", lambda t: _s(t["atraso_apagao_med"])),
        ("atraso máximo (sem cobertura)", lambda t: _s(t["atraso_apagao_max"])),
        ("atraso mediano (com cobertura)", lambda t: _s(t["atraso_fora_med"])),
        ("uplinks (novos + retransmissões)", lambda t: f"{t['uplinks']} ({t['uplinks_14']} + {t['uplinks_13']})"),
        ("cópias redundantes", lambda t: str(t["duplicatas"])),
        ("uplinks confirmados", lambda t: str(t["confirmados"])),
        ("FCnt não registrados", lambda t: str(t["fcnt_perdidos"])),
        ("airtime", lambda t: f"{t['airtime_s']:.1f} s"),
        ("SF (uplinks)", lambda t: ", ".join(f"SF{k}: {v}" for k, v in t["sf"].items())),
        ("RSSI min / méd / máx", lambda t: "{:.0f} / {:.1f} / {:.0f} dBm".format(*t["rssi"])),
        ("SNR min / méd / máx", lambda t: "{:.1f} / {:.1f} / {:.1f} dB".format(*t["snr"])),
        ("gateways", lambda t: ", ".join(t["gateways"])),
    ]
    for rot, f in linhas:
        L.append(f"| {rot} | " + " | ".join(f(t) for t in testes) + " |")
    L.append("")

    L += ["## Pontos não recebidos", ""]
    for t in testes:
        L.append(f"- **{t['nome']}** — pulados ({len(t['pulados'])}): {_faixas(t['pulados']) or 'nenhum'}; "
                 f"pendentes no fim ({len(t['pendentes'])}): {_faixas(t['pendentes']) or 'nenhum'}")
    L += [
        "",
        "*Pendentes* são ids acima da última retransmissão confirmada: ainda estavam na fila quando a placa foi "
        "desligada. *Pulados* ficaram abaixo dela e não chegaram em nenhuma forma, então são perda de fato. "
        "Quando falta um FCnt entre as retransmissões vizinhas de um pulado, ele saiu e se perdeu no ar: era "
        "uma retransmissão não confirmada, e o ACK do confirmado seguinte marcou o lote inteiro como entregue.",
        "",
    ]

    if any(t["telemetria"] or t["eventos"] for t in testes):
        L += ["## Telemetria do dispositivo", "",
              "| métrica | " + " | ".join(t["nome"] for t in testes) + " |", "|---|" + "---|" * len(testes)]
        tel = lambda t, k, f=str: "-" if not t["telemetria"] or t["telemetria"][k] is None else f(t["telemetria"][k])  # noqa: E731
        ev = lambda t, k, f=str: "-" if not t["eventos"] or t["eventos"][k] is None else f(t["eventos"][k])  # noqa: E731
        linhas_v2 = [
            ("backlog máximo informado", lambda t: tel(t, "backlog_max")),
            ("RSSI mediano do downlink (ACK)", lambda t: tel(t, "dl_rssi_med", lambda v: f"{v:.0f} dBm")),
            ("SNR mediano do downlink (ACK)", lambda t: tel(t, "dl_snr_med", lambda v: f"{v:.1f} dB")),
            ("uplinks com GPS sem fix", lambda t: tel(t, "gps_sem_fix_uplinks")),
            ("primeira falha do SD", lambda t: tel(t, "sd_falha_primeira", _h)),
            ("SD remontado", lambda t: tel(t, "sd_remontado", lambda v: "sim" if v else "não")),
            ("transmissões (dispositivo / TTN)", lambda t: "-" if not t["eventos"] else
                f"{t['eventos']['tx_dispositivo']} / {t['eventos']['tx_ttn']}"
                + ("" if t["eventos"].get("sd_completo", True) else " (o SD cobriu só parte da sessão)")),
            ("perda na subida (estimada)", lambda t: ev(t, "perda_subida", _p)),
            ("confirmados com ACK", lambda t: "-" if not t["eventos"] else
                f"{t['eventos']['confirmados_com_ack']} de {t['eventos']['confirmados']} ({_p(t['eventos']['taxa_ack'])})"),
            ("sem ACK: perdido na subida / na descida", lambda t: "-" if not t["eventos"] else
                f"{t['eventos']['sem_ack_subida']} / {t['eventos']['sem_ack_descida']}"),
            ("tentativas médias por confirmado", lambda t: ev(t, "tentativas_media_conf", lambda v: f"{v:.2f}")),
            ("DR das transmissões", lambda t: ev(t, "dr", lambda d: ", ".join(f"DR{k}: {v}" for k, v in d.items()))),
        ]
        for rot, f in linhas_v2:
            L.append(f"| {rot} | " + " | ".join(f(t) for t in testes) + " |")
        L += ["", "*Sem ACK na subida*: a TTN não registrou o uplink confirmado. *Na descida*: registrou, e o ACK "
              "não chegou ao dispositivo.", ""]

    if fora:
        L += ["## Sessões fora dos testes", ""]
        for s in fora:
            L.append(f"- `{s['dev_addr']}`: {len(s['ups'])} uplinks, {_h(s['ups'][0]['ts'])} → {_h(s['ups'][-1]['ts'])}")
        L.append("")

    L += ["## Figuras", ""]
    for f in figs:
        L.append(f"![{f.stem}](fig/{f.name})")
    L.append("")

    L += [
        "## Método",
        "",
        f"- **Trecho sem cobertura**: a maior lacuna entre uplinks consecutivos da sessão (≥ {GAP_S:.0f} s).",
        "- **Instante de geração** de cada id: o horário do GPS gravado no cartão SD, quando existe; senão, uma reta "
        "de 10 s por id (o período de geração medido no SD) ancorada no dado novo (14 B) que saiu mais cedo, já que "
        "nenhum 14 B sai antes de ser gerado.",
        "- **Gerados sem cobertura**: ids cujo instante de geração cai dentro do trecho sem cobertura.",
        "- **Atraso** = primeira recepção na TTN − instante de geração. Como as duas pontas vêm do relógio da TTN, "
        "não há erro de relógio entre dispositivo e servidor.",
        "- Pontos gerados nos últimos instantes antes do desligamento podem constar como não recebidos só porque "
        "o teste acabou antes do dreno.",
        "",
    ]
    path = run_dir / "relatorio.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def _faixas(ids: list[int]) -> str:
    if not ids:
        return ""
    out, ini, ant = [], ids[0], ids[0]
    for i in ids[1:] + [None]:
        if i is not None and i == ant + 1:
            ant = i
            continue
        out.append(str(ini) if ini == ant else f"{ini}–{ant}")
        if i is not None:
            ini = ant = i
    return ", ".join(out)


def csvs(testes: list[dict], run_dir: Path) -> None:
    with open(run_dir / "campo_pontos.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["teste", "id", "gerado_s", "copias", "recebido", "via", "atraso_s", "no_apagao", "lat", "lon"])
        for t in testes:
            for p in t["pontos"]:
                w.writerow([t["nome"], p["id"], p["gerado_s"], p["copias"], int(p["recebido"]), p["via"] or "",
                            "" if p["atraso_s"] is None else p["atraso_s"], int(p["no_apagao"]),
                            "" if not p["pos_valida"] else f"{p['lat']:.6f}",
                            "" if not p["pos_valida"] else f"{p['lon']:.6f}"])
    with open(run_dir / "campo_uplinks.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["teste", "hora", "f_cnt", "tamanho", "id", "confirmado", "pos_start_bigend", "sf", "rssi", "snr",
                    "airtime_s"])
        for t in testes:
            for u in t["ups"]:
                p = u["payload"]
                w.writerow([t["nome"], _h(u["ts"]), u["f_cnt"], p["len"], p["id"], p["confirmed_flag"],
                            p["pos_start_bigend"], u["sf"], u["rssi"], u["snr"], u["airtime_s"]])
    resumo = []
    for t in testes:
        d = {k: v for k, v in t.items() if k not in ("pontos", "ups", "t0")}
        resumo.append(d)
    (run_dir / "campo_metricas.json").write_text(
        json.dumps(resumo, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def sessoes_do_run(run_dir: Path) -> dict[str, list[dict]]:
    """{dev_addr: uplinks em ordem}. Cada boot e um join novo, entao sessao = DevAddr."""
    sessoes: dict[str, list[dict]] = {}
    for r in carregar(run_dir):
        sessoes.setdefault(r["dev_addr"], []).append(r)
    return sessoes


def executar(run_dir: Path, nomes: dict[str, str] | None = None, sd_path: Path | None = None,
             eventos_path: Path | None = None, min_uplinks: int = 20) -> list[dict]:
    """Analisa uma coleta ja baixada e grava relatorio, CSVs, metricas e figuras nele.

    Sem `nomes` ({dev_addr: nome}), toda sessao com pelo menos `min_uplinks`
    vira um teste, na ordem em que aparece.
    """
    sessoes = sessoes_do_run(run_dir)
    if not nomes:
        grandes = [d for d, us in sessoes.items() if len(us) >= min_uplinks]
        nomes = {d: f"Teste {i + 1}" for i, d in enumerate(grandes)}
    nomes = {k.upper(): v for k, v in nomes.items()}

    sd = carregar_sd(sd_path, sessoes) if sd_path else {}
    for d, tempos in sd.items():
        print(f"SD: {len(tempos)} ids com horario real na sessao {d}")
    evs = carregar_eventos(eventos_path, sessoes) if eventos_path else {}
    for d, e in evs.items():
        print(f"SD: {len(e)} eventos de transmissao na sessao {d}")
    testes = [analisar(nome, sessoes[d], sd.get(d), evs.get(d)) for d, nome in nomes.items() if d in sessoes]
    fora = [{"dev_addr": d, "ups": us} for d, us in sessoes.items() if d not in nomes]
    figs = figuras(testes, run_dir / "fig")
    csvs(testes, run_dir)
    print(f"relatorio: {relatorio(testes, fora, run_dir, figs)}")
    return testes


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--baixar", metavar="JANELA", help="baixa o Storage antes (ex.: 24h)")
    ap.add_argument("--sessao", action="append", default=[], metavar="DEVADDR=NOME")
    ap.add_argument("--min-uplinks", type=int, default=20)
    ap.add_argument("--sd", type=Path, help="data.csv do cartao SD (horario real de geracao)")
    ap.add_argument("--eventos", type=Path, help="eventos.csv do cartao SD (telemetria de transmissao)")
    args = ap.parse_args()

    if args.baixar:
        baixar(args.dir, args.baixar)
    nomes = dict(s.split("=", 1) for s in args.sessao) if args.sessao else None
    executar(args.dir, nomes, args.sd, args.eventos, args.min_uplinks)


if __name__ == "__main__":
    main()
