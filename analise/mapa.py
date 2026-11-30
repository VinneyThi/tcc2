#!/usr/bin/env python
"""Mapa da rota de um teste de campo, sobre o OpenStreetMap.

    python analise/mapa.py <dir>        # depois de analise/campo.py <dir>

Le `campo_pontos.csv` (e `data_sd.csv`, se existir) e gera:

- `fig/campo_mapa.png`: um painel por teste, pontos coloridos pelo atraso de
  entrega, X nos que nao chegaram, sobre tiles do OpenStreetMap;
- `rota.kml`: para importar no Google My Maps / Google Earth;
- `rota.gpx`: para qualquer outro app de mapa.

Os tiles ficam em cache em `<dir>/tiles/` (politica de uso do OSM: poucos
tiles, User-Agent identificado, nada de baixar de novo a cada execucao).
O ponto que nao chegou na TTN so tem posicao se o cartao SD a gravou.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import requests

ANALISE_DIR = Path(__file__).resolve().parent
if str(ANALISE_DIR) not in sys.path:
    sys.path.insert(0, str(ANALISE_DIR))

from campo import carregar, carregar_sd  # noqa: E402

TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "tcc-lorawan-analise/1.0 (mapa de teste de campo LoRaWAN, uso academico)"
ATRIBUICAO = "Mapa base © colaboradores do OpenStreetMap"
ATRASO_MAX_MIN = 10.0


# ---------------------------------------------------------------------------
# pontos
# ---------------------------------------------------------------------------


def pontos_do_run(run_dir: Path) -> dict[str, list[dict]]:
    """{teste: [{id, lat, lon, atraso_min, situacao}]} com posicao valida."""
    sd_pos: dict[str, dict[int, tuple[float, float]]] = {}
    sd_path = run_dir / "data_sd.csv"
    if sd_path.exists():
        sessoes: dict[str, list[dict]] = {}
        for r in carregar(run_dir):
            sessoes.setdefault(r["dev_addr"], []).append(r)
        # reaproveita o casamento bloco -> sessao do campo.py e relê as posicoes
        casados = carregar_sd(sd_path, sessoes)
        blocos = _blocos_sd(sd_path)
        for d, tempos in casados.items():
            for b in blocos:
                if set(b) >= set(tempos) and len(b) == len(tempos):
                    sd_pos[d] = b
                    break

    metricas = json.loads((run_dir / "campo_metricas.json").read_text(encoding="utf-8"))
    teste_dev = {m["nome"]: m["dev_addr"] for m in metricas}

    out: dict[str, list[dict]] = {}
    for r in csv.DictReader(open(run_dir / "campo_pontos.csv", encoding="utf-8")):
        t, i = r["teste"], int(r["id"])
        lat = float(r["lat"]) if r["lat"] else None
        lon = float(r["lon"]) if r["lon"] else None
        if lat is None:
            pos = sd_pos.get(teste_dev.get(t), {}).get(i)
            if pos:
                lat, lon = pos
        if lat is None:
            continue
        out.setdefault(t, []).append({
            "id": i,
            "lat": lat,
            "lon": lon,
            "atraso_min": float(r["atraso_s"]) / 60 if r["atraso_s"] else None,
            "recebido": r["recebido"] == "1",
            "no_apagao": r["no_apagao"] == "1",
        })
    for ps in out.values():
        ps.sort(key=lambda p: p["id"])
    return out


def _blocos_sd(path: Path) -> list[dict[int, tuple[float, float]]]:
    blocos: list[dict[int, tuple[float, float]]] = []
    for line in open(path, encoding="utf-8"):
        c = [x.strip() for x in line.split(";")]
        if c[0] == "ID":
            blocos.append({})
        elif blocos and c[0].isdigit() and len(c) >= 7 and "/" in c[6]:
            blocos[-1][int(c[0])] = (float(c[1]), float(c[2]))
    return blocos


# ---------------------------------------------------------------------------
# tiles
# ---------------------------------------------------------------------------


def _px(lat: float, lon: float, z: int) -> tuple[float, float]:
    """lat/lon -> pixel global (Web Mercator, tiles de 256 px)."""
    n = 256 * 2**z
    x = (lon + 180) / 360 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def mosaico(bbox_px: tuple[float, float, float, float], z: int, cache: Path):
    from PIL import Image

    x0, y0, x1, y1 = bbox_px
    tx0, ty0, tx1, ty1 = int(x0 // 256), int(y0 // 256), int(x1 // 256), int(y1 // 256)
    img = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), "white")
    cache.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            f = cache / f"{z}_{tx}_{ty}.png"
            if not f.exists():
                r = s.get(TILE_URL.format(z=z, x=tx, y=ty), timeout=30)
                r.raise_for_status()
                f.write_bytes(r.content)
            img.paste(Image.open(f).convert("RGB"), ((tx - tx0) * 256, (ty - ty0) * 256))
    return img, (tx0 * 256, ty0 * 256)


# ---------------------------------------------------------------------------
# saidas
# ---------------------------------------------------------------------------


def figura(pontos: dict[str, list[dict]], out: Path, cache: Path, z: int = 17) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import Normalize

    todos = [p for ps in pontos.values() for p in ps]
    xs, ys = zip(*(_px(p["lat"], p["lon"], z) for p in todos))
    pad = 60
    bbox = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    img, (ox, oy) = mosaico(bbox, z, cache)
    # recorte em coordenadas do mosaico
    crop = (int(bbox[0] - ox), int(bbox[1] - oy), int(bbox[2] - ox), int(bbox[3] - oy))
    base = img.crop(crop)
    w, h = base.size

    cmap = plt.get_cmap("plasma")
    norm = Normalize(0, ATRASO_MAX_MIN)
    lat_ref = sum(p["lat"] for p in todos) / len(todos)
    m_por_px = 156543.03392 * math.cos(math.radians(lat_ref)) / 2**z

    n = len(pontos)
    fig, axs = plt.subplots(1, n, figsize=(5.2 * n, 5.2 * h / w + 0.9), squeeze=False)
    for ax, (nome, ps) in zip(axs[0], pontos.items()):
        ax.imshow(base, extent=(0, w, h, 0), alpha=0.85)
        loc = [(_px(p["lat"], p["lon"], z)[0] - bbox[0], _px(p["lat"], p["lon"], z)[1] - bbox[1]) for p in ps]
        ax.plot([a for a, _ in loc], [b for _, b in loc], color="#333", lw=0.8, alpha=0.5, zorder=2)
        ok = [(q, p) for q, p in zip(loc, ps) if p["atraso_min"] is not None]
        sc = ax.scatter([q[0] for q, _ in ok], [q[1] for q, _ in ok], c=[p["atraso_min"] for _, p in ok],
                        cmap=cmap, norm=norm, s=28, edgecolors="white", linewidths=0.6, zorder=3)
        perd = [q for q, p in zip(loc, ps) if not p["recebido"]]
        if perd:
            ax.scatter([q[0] for q in perd], [q[1] for q in perd], marker="X", s=70, color="#d00000",
                       edgecolors="white", linewidths=0.8, zorder=4, label="não chegou na TTN")
            ax.legend(loc="lower left", fontsize=8, framealpha=0.9)
        ax.set_title(nome, fontsize=11)
        ax.set_xlim(0, w)
        ax.set_ylim(h, 0)
        ax.set_xticks([])
        ax.set_yticks([])
        # barra de escala de 200 m
        L = 200 / m_por_px
        x0b, y0b = w - L - 20, h - 22
        ax.plot([x0b, x0b + L], [y0b, y0b], color="black", lw=3, solid_capstyle="butt")
        ax.text(x0b + L / 2, y0b - 8, "200 m", ha="center", va="bottom", fontsize=8,
                bbox=dict(facecolor="white", alpha=0.8, edgecolor="none", pad=1))
        ax.text(w - 6, 6, "N ↑", ha="right", va="top", fontsize=9, fontweight="bold",
                bbox=dict(facecolor="white", alpha=0.8, edgecolor="none", pad=1.5))
    cb = fig.colorbar(sc, ax=axs[0].tolist(), orientation="horizontal", fraction=0.05, pad=0.04, aspect=40)
    cb.set_label("Atraso entre a geração e a chegada na TTN (min)")
    fig.text(0.99, 0.005, ATRIBUICAO, ha="right", va="bottom", fontsize=7, color="#444")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return out


def _cor_kml(atraso_min: float | None) -> str:
    """aabbggrr do KML, na mesma escala plasma da figura."""
    import matplotlib.pyplot as plt

    if atraso_min is None:
        return "ff0000d0"
    r, g, b, _ = plt.get_cmap("plasma")(min(atraso_min, ATRASO_MAX_MIN) / ATRASO_MAX_MIN)
    return "ff{:02x}{:02x}{:02x}".format(int(b * 255), int(g * 255), int(r * 255))


def kml(pontos: dict[str, list[dict]], out: Path) -> Path:
    L = ['<?xml version="1.0" encoding="UTF-8"?>',
         '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
         "<name>Teste de campo LoRaWAN</name>",
         f"<description>{escape('Cor = atraso de entrega (amarelo = maior). Vermelho = não chegou na TTN.')}</description>"]
    for nome, ps in pontos.items():
        L.append(f"<Folder><name>{escape(nome)}</name>")
        coords = " ".join(f"{p['lon']:.7f},{p['lat']:.7f},0" for p in ps)
        L.append(f"<Placemark><name>{escape(nome)} — trajeto</name><Style><LineStyle><color>99333333</color>"
                 f"<width>2</width></LineStyle></Style><LineString><coordinates>{coords}</coordinates></LineString></Placemark>")
        for p in ps:
            desc = ("não chegou na TTN" if not p["recebido"]
                    else f"atraso {p['atraso_min']:.1f} min".replace(".", ","))
            if p["no_apagao"]:
                desc += " · gerado sem cobertura"
            L.append(f"<Placemark><name>id {p['id']}</name><description>{escape(desc)}</description>"
                     f"<Style><IconStyle><color>{_cor_kml(p['atraso_min'] if p['recebido'] else None)}</color>"
                     f"<scale>0.6</scale><Icon><href>http://maps.google.com/mapfiles/kml/shapes/shaded_dot.png</href>"
                     f"</Icon></IconStyle></Style><Point><coordinates>{p['lon']:.7f},{p['lat']:.7f},0</coordinates>"
                     f"</Point></Placemark>")
        L.append("</Folder>")
    L.append("</Document></kml>")
    out.write_text("\n".join(L), encoding="utf-8")
    return out


def gpx(pontos: dict[str, list[dict]], out: Path) -> Path:
    L = ['<?xml version="1.0" encoding="UTF-8"?>',
         '<gpx version="1.1" creator="tcc-lorawan-analise" xmlns="http://www.topografix.com/GPX/1/1">']
    for nome, ps in pontos.items():
        for p in ps:
            desc = "não chegou na TTN" if not p["recebido"] else f"atraso {p['atraso_min']:.1f} min"
            L.append(f'<wpt lat="{p["lat"]:.7f}" lon="{p["lon"]:.7f}"><name>{escape(nome)} id {p["id"]}</name>'
                     f"<desc>{escape(desc)}</desc></wpt>")
    for nome, ps in pontos.items():
        L.append(f"<trk><name>{escape(nome)}</name><trkseg>")
        L += [f'<trkpt lat="{p["lat"]:.7f}" lon="{p["lon"]:.7f}"/>' for p in ps]
        L.append("</trkseg></trk>")
    L.append("</gpx>")
    out.write_text("\n".join(L), encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--zoom", type=int, default=17)
    args = ap.parse_args()
    pontos = pontos_do_run(args.dir)
    for nome, ps in pontos.items():
        print(f"{nome}: {len(ps)} pontos com posicao ({sum(not p['recebido'] for p in ps)} nao chegaram)")
    print(figura(pontos, args.dir / "fig" / "campo_mapa.png", args.dir / "tiles", args.zoom))
    print(kml(pontos, args.dir / "rota.kml"))
    print(gpx(pontos, args.dir / "rota.gpx"))


if __name__ == "__main__":
    main()
