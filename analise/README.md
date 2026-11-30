# Análise dos testes de campo

Calcula, para cada percurso, a entrega dos pontos gerados, o atraso de entrega
e o tempo de recuperação depois de um trecho sem cobertura. A fonte é a
Storage Integration da TTN e, quando existem, os arquivos `data.csv` e
`eventos.csv` do cartão SD.

## Instalação

Python 3.11 ou mais novo.

```sh
pip install -r analise/requirements.txt
cp analise/config.example.toml analise/config.toml   # app_id e chave da API da TTN
```

A chave precisa do direito *Read application traffic*. Ela também pode vir da
variável de ambiente `TTN_API_KEY`, que vence o arquivo. A Storage Integration
precisa estar habilitada na aplicação **antes** do teste, porque não faz
backfill, e guarda os dados por pouco tempo: baixe no mesmo dia.

## Uso

```sh
# registra uma coleta nova: baixa, analisa, gera a ficha e refaz a comparação
python analise/catalogo.py novo --rotulo rota-utfpr --de "2026-10-30 17:00" --ate "2026-10-30 19:00" \
    --sd data.csv --eventos eventos.csv

python analise/catalogo.py listar        # um teste por linha
python analise/catalogo.py comparar      # refaz COMPARACAO.md, comparacao.csv e fig/
python analise/catalogo.py reanalisar    # refaz tudo a partir dos dados brutos
python analise/figuras.py                # figuras-resumo dos sete percursos

# análise avulsa de uma pasta com ttn_uplinks.ndjson, sem catálogo
python analise/campo.py <pasta> --baixar 24h --sd data.csv --eventos eventos.csv
python analise/mapa.py <pasta>           # mapa da rota, KML e GPX
```

Cada coleta (um download da TTN) vira uma pasta em `catalogo/coletas/`, fora
do git, com os dados brutos, o relatório completo, as figuras e o mapa. Cada
sessão da coleta, isto é, cada boot do dispositivo (um DevAddr novo), vira um
teste com id permanente (C01, C02, ...). O que fica no git não tem
coordenadas: `catalogo.json`, `fichas/`, `COMPARACAO.md`, `comparacao.csv` e
`fig/`.

## Método

- **Pontos gerados:** o `id` do payload cresce 1 a cada ponto de GPS e
  reinicia a cada boot, então `max(id) + 1` é o total gerado na sessão e cada
  `id` ausente é um ponto perdido.
- **Trecho sem cobertura:** a maior lacuna entre uplinks consecutivos da sessão
  (60 s ou mais).
- **Instante de geração:** o horário do GPS gravado no SD; sem SD, uma reta de
  10 s por `id` ancorada no ponto novo que chegou mais cedo.
- **Atraso:** primeira recepção na TTN menos o instante de geração. As duas
  pontas vêm de relógios sincronizados (servidor e GPS), sem depender do
  relógio do dispositivo.
- **Pulados e pendentes:** um ponto não recebido abaixo da última
  retransmissão confirmada é perda (pulado); acima dela, ainda estava na fila
  quando o teste acabou (pendente).
- **Perda na subida e na descida:** com o `eventos.csv`, cada confirmado sem
  ACK é classificado: se a TTN registrou o uplink, o ACK se perdeu na descida;
  senão, o uplink se perdeu na subida.

## Módulos

| arquivo | papel |
|---|---|
| `campo.py` | análise de uma coleta: métricas, relatório, CSVs e figuras |
| `catalogo.py` | registro das coletas, fichas por teste e comparação entre testes |
| `mapa.py` | mapa da rota sobre o OpenStreetMap, KML e GPX |
| `figuras.py` | figuras-resumo dos sete percursos |
| `ttn/protocol.py` | decodificação do payload do firmware |
| `ttn/storage.py` | cliente paginado da Storage Integration |
| `ttn/config.py` | leitura do `config.toml` e das variáveis de ambiente |
