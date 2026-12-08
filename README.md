# Retransmissão de dados GPS em LoRaWAN durante perda de cobertura

Firmware e ferramentas de análise de um Trabalho de Conclusão de Curso (UTFPR
Câmpus Toledo). Um rastreador GPS LoRaWAN guarda os pontos gerados enquanto está
sem cobertura e os retransmite quando o sinal volta, sem deixar de enviar os
pontos novos.

- **Hardware:** LilyGO TTGO T-Beam (ESP32 + SX1276 + GPS), PMU AXP2101, módulo
  de cartão SD.
- **Rede:** The Things Network (TTN), plano AU915, subbanda 2 (canais de 916,8 a
  918,2 MHz), ativação OTAA.
- **Pilha LoRaWAN:** MCCI LMIC 2.3.2, num fork ajustado para AU915 (cópia em
  `lib/arduino-lmic-master`, região em `project_config/lmic_project_config.h`).

## Estrutura

```
platformio.ini            envs ttgo-t-beam (padrão) e ttgo-t-beam-original
include/
  credenciais.exemplo.h   modelo das chaves OTAA (copie para credenciais.h)
src/
  main.cpp                máquina de estados de envio e confirmação, GPS, SD
  fila1.h, fila1.cpp      fila duplamente encadeada do buffer e do backup
lib/                      LMIC e TinyGPS++
analise/                  análise dos testes de campo a partir da TTN
bancada/                  testes controlados (gateway derrubado por SSH)
```

## O algoritmo

Cada ponto de GPS (um a cada 10 s) entra no *backup*, uma fila em memória, e
sai pelo uplink. O dispositivo alterna entre três estados:

1. **Envio normal:** o ponto novo vai em uplink não confirmado; periodicamente,
   um uplink confirmado verifica se o enlace continua de pé.
2. **Sem cobertura:** sem o ACK, o dispositivo continua gerando e guardando
   pontos e testa o enlace de tempos em tempos.
3. **Recuperação:** com o ACK de volta, o *buffer* recebe lotes de 5 pontos do
   *backup* (2 dos mais recentes e 3 dos mais antigos) e os retransmite. A cada
   lote, uma retransmissão confirmada valida o bloco, e o ponteiro de entregue
   avança.

Os pontos têm um `id` sequencial, então o servidor detecta lacunas e reordena
os dados.

### Correções em relação ao algoritmo original

Cada correção é uma opção de compilação e pode ser desligada para a comparação
A/B (o env `ttgo-t-beam-original` desliga todas):

| opção | o que corrige |
|---|---|
| `FIX_CONFIRMACAO_HONESTA` | o ponteiro de entregue só avança com ACK, pelos pontos realmente transmitidos, separado do cursor de leitura |
| `FIX_TXCOMPLETE_SINTETICO` | a guarda anti-duplicado não roda mais a máquina de estados sem transmissão |
| `FIX_CANIBALIZACAO` | durante a recuperação, uma retransmissão a cada 4 cede a vez para o ponto novo |
| `FIX_JANELA_CONFIRMACAO` | a retransmissão confirmada é rearmada a cada lote |
| `FIX_DR_REASSERT` | reafirma o data rate (piso SF9) depois de cada transação, desfazendo a descida para SF12 das retentativas |

## Compilar e gravar

Requer o [PlatformIO](https://platformio.org/).

```sh
cp include/credenciais.exemplo.h include/credenciais.h   # preencha as chaves OTAA
pio run -e ttgo-t-beam -t upload
pio device monitor
```

O SCK do módulo SD vai no GPIO4 (o GPIO14 é o reset do rádio). MISO, MOSI e CS
ficam em 35, 13 e 25.

### O que o dispositivo registra

- **Payload** de 19 bytes (ponto novo) ou 18 bytes (retransmissão): posição,
  altitude, `id`, flag de confirmação e 5 bytes de telemetria (estado do SD e
  do GPS, backlog, RSSI e SNR do último downlink). O layout está em
  [`analise/ttn/protocol.py`](analise/ttn/protocol.py).
- **`data.csv`** no SD: cada ponto gerado, com o horário do GPS.
- **`eventos.csv`** no SD: cada transmissão, com tamanho, confirmação, ACK,
  data rate, tentativas e backlog.

## Análise dos testes de campo

A pasta [`analise/`](analise/) baixa os uplinks da Storage Integration da TTN,
cruza com os arquivos do cartão SD e calcula a entrega, o atraso e o tempo de
recuperação de cada percurso. O resumo dos sete percursos está em
[`analise/catalogo/COMPARACAO.md`](analise/catalogo/COMPARACAO.md), e o modo de
uso, em [`analise/README.md`](analise/README.md).

Os dados brutos (uplinks e arquivos do SD) trazem a rota percorrida e não
fazem parte do repositório: o catálogo guarda só as métricas.

## Testes controlados

A pasta [`bancada/`](bancada/) automatiza os testes em bancada: derruba o
serviço do *gateway* por SSH em instantes programados, captura a saída serial
do T-Beam e a confronta com o registro do servidor de rede da TTN. Os cenários
T1 (interrupção de ~20 min) e T2 (T1 com quedas curtas durante a recuperação)
são os da comparação entre o algoritmo original e o corrigido. Instruções em
[`bancada/README.md`](bancada/README.md).
