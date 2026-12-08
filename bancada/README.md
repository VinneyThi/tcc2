# Bancada de testes controlados

Testa o algoritmo de retransmissão contra **hardware real e a TTN**. A
ferramenta provoca quedas de cobertura parando, por SSH, o serviço do *packet
forwarder* no Raspberry Pi que faz o papel de *gateway*, registra a saída serial
do T-Beam e a confronta com o que chegou ao servidor de rede pela Storage
Integration da TTN.

Nada aqui altera o firmware. Cada execução grava no manifesto o commit
(`git rev-parse HEAD`) e o `sha256` do binário testado, para que o resultado
possa ser associado ao firmware que o gerou.

## Instalação

```sh
pip install -r bancada/requirements.txt
cp bancada/config.example.toml bancada/config.toml   # preencha TTN e gateway
```

`bancada/config.toml` e `bancada/runs/` estão no `.gitignore`. Qualquer campo
pode vir de variável de ambiente (`HARNESS_TTN_API_KEY`,
`HARNESS_GATEWAY_PASSWORD`, ...), que sempre vence o arquivo.

A chave da TTN precisa apenas de *Read application traffic (uplink and
downlink)* e *Read event stream*.

## Uso

```sh
python bancada/selftest.py                 # autoteste do parser e do codec
python bancada/run.py doctor               # checagem antes de uma bateria
python bancada/run.py capture --min 30     # só captura a serial
python bancada/run.py replay bancada/runs/<dir>
python bancada/run.py list                 # cenários disponíveis
python bancada/run.py t1_outage_drain      # um cenário
python bancada/run.py all                  # bateria completa, na ordem
python bancada/run.py summary              # consolida as execuções
```

O `replay` de uma captura deve terminar com **0 linhas não reconhecidas e 0
divergências de ramo**. Como a serial do firmware não tem número de sequência,
uma linha perdida no host não seria detectada de outra forma.

## Cenários

| cenário | duração | o que exercita |
|---|---|---|
| `c0_baseline` | ~22 min | valida a cadeia e confere que só um *gateway* ouve o dispositivo |
| `c1_conf_cut` | ~12 min | queda no envio confirmado periódico |
| `c3_glitch` | ~15 min | queda de um ciclo com atraso pequeno |
| `c5c6_falhabuff` | ~14 min | falha no envio do *buffer*, com e sem ACK |
| `c7_keepalive` | ~18 min | perda do ACK do teste de conexão |
| `c4_recover` | ~16 min | recuperação com atraso grande |
| `t1_outage_drain` | ~40 min | **T1**: interrupção de ~20 min (~120 pontos) e recuperação |
| `t2_flaky_drain` | ~50 min | **T2**: T1 com quedas curtas e aleatórias durante a recuperação |
| `c9_join_fail` | ~10 min | inicialização com a rede fora do ar |

A ordem importa: sem a correção `FIX_DR_REASSERT`, T1 e T2 levam o dispositivo a
SF12, e isso contaminaria os cenários seguintes. Entre grupos, a placa é
reiniciada (a porta serial é fechada e reaberta).

Para a comparação A/B, grave o env `ttgo-t-beam-original` (todas as correções
desligadas) e informe-o em `run.pio_env` no `config.toml`.

## Como a serial é interpretada

- O `id` do ponto **não é chave única**: o mesmo `id` sai como dado novo e de
  novo como retransmissão. A correlação serial × TTN é feita por alinhamento que
  preserva a ordem, particionado por `devaddr` e ancorado no `f_cnt`.
- As retentativas de um uplink confirmado reutilizam o FCnt, então várias
  tentativas viram no máximo um uplink na TTN.
- Toda decisão de `tcc2()` depende de valores que o firmware imprime antes do
  desvio. A ferramenta recalcula o ramo a partir desses valores e o confere com
  as mensagens do ramo; divergência invalida a execução.

## Modos de falha do *gateway*

| modo | efeito |
|---|---|
| **TOTAL** (`systemctl stop`) | nada sobe nem desce; usado em T1 e T2 |
| **ACK-ONLY** | o uplink chega ao servidor, mas o ACK não desce |

O ACK-ONLY usa `iptables` para descartar os pacotes UDP vindos do servidor no
*packet forwarder* Semtech (porta 1700). O *gateway* é sempre restaurado ao fim
da execução, inclusive em caso de erro.

No Raspberry Pi, libere ao usuário apenas os comandos exatos usados:

```
<usuario> ALL=(root) NOPASSWD: /bin/systemctl stop ttn-service, \
                               /bin/systemctl start ttn-service, \
                               /bin/systemctl is-active ttn-service, \
                               /sbin/iptables -I INPUT -p udp --sport 1700 -j DROP, \
                               /sbin/iptables -D INPUT -p udp --sport 1700 -j DROP
```

## Cuidados

- Se outro *gateway* da TTN ouvir o dispositivo, parar o Pi não cria a
  interrupção. O `c0_baseline` aborta a bateria nesse caso.
- A rede comunitária da TTN limita o *airtime* e os *downlinks* diários; o
  *airtime* de cada execução é contabilizado no relatório.
- A porta serial é exclusiva e abri-la reinicia a placa: não use o
  `pio device monitor` durante uma execução.

## Estrutura

```
bancada/
  run.py                linha de comando
  selftest.py           autoteste
  config.example.toml   modelo do config.toml
  hpkg/
    protocol.py         codec do payload
    serialtap.py        captura serial
    lexer.py            linha -> tokens
    txn.py              tokens -> transações
    branches.py         árvores de decisão do firmware e conferência dos ramos
    ttn_storage.py      Storage Integration da TTN
    ttn_events.py       stream de eventos da TTN
    gateway.py          controle do gateway por SSH
    align.py            alinhamento serial x TTN
    oracle.py           referência a partir do cartão SD
    metrics.py          métricas e critérios
    report.py           relatório em markdown e CSV
    runner.py           execução dos cenários
  scenarios/            um módulo por cenário
  runs/<data>_<cenario>/  saídas de cada execução (não versionado)
```

## Limitação

Parar o *packet forwarder* produz uma interrupção **instantânea e nos dois
sentidos**, enquanto a perda de sinal real é gradual. Estes testes avaliam a
lógica de recuperação; o comportamento sob propagação real é avaliado pelos
testes de campo, em [`../analise`](../analise).
