"""Figuras-resumo dos sete percursos de campo (C01 a C07 = Percursos 1 a 7).

Gera, em analise/figuras/ (ou na pasta passada como argumento):

- campo_comparacao.png: entrega, atraso, recuperacao/apagao e airtime de cada
  percurso, a partir de catalogo/catalogo.json (versionado);
- campo_backlog.png: pontos nao confirmados na visao do dispositivo nos
  percursos 3 a 7, refazendo a analise da coleta de 30/10. Precisa dos dados
  brutos em catalogo/coletas/, que ficam fora do git.

    python analise/figuras.py [pasta_de_saida]
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ANALISE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ANALISE_DIR))
import campo  # noqa: E402

CAT = ANALISE_DIR / "catalogo"
FIG = Path(sys.argv[1]) if len(sys.argv) > 1 else ANALISE_DIR / "figuras"
FIG.mkdir(parents=True, exist_ok=True)

ind = json.load(open(CAT / "catalogo.json", encoding="utf-8"))
ts = sorted(ind["testes"], key=lambda t: t["id"])
rot = [f"P{int(t['id'][1:])}" for t in ts]
m = [t["metricas"] for t in ts]

plt.rcParams.update({"font.size": 10})
fig, ax = plt.subplots(2, 2, figsize=(9, 5.8))
paineis = [
    (ax[0, 0], [x["entrega_apagao"] * 100 for x in m], "Entrega dos pontos\ngerados sem cobertura (%)", None),
    (ax[0, 1], [x["atraso_apagao_med_s"] / 60 for x in m], "Atraso mediano dos pontos\ngerados sem cobertura (min)", None),
    (ax[1, 0], [x["dreno_por_apagao"] for x in m], "Tempo de recuperação ÷\ntempo sem cobertura", 1.0),
    (ax[1, 1], [x["airtime_s"] for x in m], "Airtime do percurso (s)", 30.0),
]
for a, ys, rotulo, ref in paineis:
    a.bar(rot, ys, color="#1f77b4")
    media = sum(ys) / len(ys)
    casas = 2 if media < 10 and ref == 1.0 else 1
    a.axhline(media, color="#d62728", lw=1.2, label=f"média ({media:.{casas}f})".replace(".", ","))
    a.set_ylabel(rotulo)
    a.grid(axis="y", alpha=0.3)
    a.set_axisbelow(True)
    if ref is not None:
        a.axhline(ref, color="k", ls="--", lw=1)
    a.legend(loc="lower right", fontsize=8, framealpha=0.9)
ax[0, 0].set_ylim(0, 100)
ax[1, 1].text(-0.4, 30.8, "cota diária da TTN", fontsize=8)
fig.tight_layout()
fig.savefig(FIG / "campo_comparacao.png", dpi=200)
print("ok", FIG / "campo_comparacao.png")

# Backlog informado pelo dispositivo nos percursos de 30/10 (P3 a P7).
coleta = "2026-10-30_rota-utfpr"
src = CAT / "coletas" / coleta
if not src.exists():
    sys.exit(f"sem os dados brutos de {coleta} em {src.parent}: so a figura de comparacao foi gerada")
nomes = {t["sessao"]: f"Percurso {int(t['id'][1:])}" for t in ts if t["coleta"] == coleta}
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp) / coleta
    shutil.copytree(src, tmp, ignore=shutil.ignore_patterns("fig", "*.md", "*.kml", "*.gpx"))
    campo.executar(tmp, nomes, tmp / "data_sd.csv", tmp / "eventos.csv", 20)
    shutil.copy2(tmp / "fig" / "campo_backlog.png", FIG / "campo_backlog.png")
print("ok", FIG / "campo_backlog.png")
