#include <lmic.h>
#include <hal/hal.h>
#include <SPI.h>
#include "fila1.h"
#include <TinyGPS++.h>
#include <XPowersLib.h>
#include "SD.h" // SD
#include "FS.h" // SD
#include <string>
#include <freertos/semphr.h>
#include <time.h>

// Protege buff/backup, mydata[]/lastDataSend[] e as flags globais abaixo,
// que são lidas e escritas tanto por loop2() (core 0) quanto pela máquina
// de envio/confirmação do_send/do_sendRenv/tcc2 (core 1, via LMIC).
// Um mutex (e não uma seção crítica/spinlock) é usado de propósito: as duas
// pontas são tasks normais, não ISRs, e este código faz muito Serial.println
// dentro das regiões protegidas — desabilitar interrupções durante esses
// prints atrapalharia a própria interrupção do rádio LoRa (DIO) do LMIC.
// Precisa ser RECURSIVO: com FIX_TXCOMPLETE_SINTETICO=0, a guarda
// anti-duplicado de do_send() chama onEvent(EV_TXCOMPLETE) -> tcc2() de forma
// síncrona, na mesma task/core, com o mutex ainda tomado.
static SemaphoreHandle_t stateMutex;

// ---------------------------------------------------------------------------
// Correções do algoritmo
//
// Cada correção pode ser desligada por -D <NOME>=0 para reproduzir o
// comportamento do algoritmo original (env ttgo-t-beam-original).
// ---------------------------------------------------------------------------

// FIX_CANIBALIZACAO - durante a recuperação do backlog, tcc2() reagenda
// do_sendRenv em quase todos os ramos, e os pontos gerados nesse intervalo só
// iriam ao ar depois de o backlog acabar. Com a correção, uma retransmissão a
// cada FRESH_EVERY cede a vez para o ponto mais recente. Custo: a recuperação
// fica ~1/FRESH_EVERY mais lenta.
#ifndef FIX_CANIBALIZACAO
#define FIX_CANIBALIZACAO 1
#endif
#define FRESH_EVERY 4

// FIX_CONFIRMACAO_HONESTA - no original, o ponteiro de confirmados avançava 5
// posições no instante do ACK, inclusive em ramo de NACK, marcando como
// entregues pontos que ainda nem tinham sido transmitidos. A correção separa o
// cursor de leitura do ponteiro de entregue: o primeiro avança por lote lido;
// o segundo só avança com ACK, pelo número de pontos realmente transmitidos.
// O define fica em src/fila1.h, porque a classe fila também depende dele.

// FIX_TXCOMPLETE_SINTETICO - a guarda anti-duplicado de do_send() chamava
// onEvent(EV_TXCOMPLETE) quando o id não havia mudado, e tcc2() rodava com o
// LMIC.txrxFlags da transação anterior: as flags evoluíam sem nenhuma
// transmissão. Com a correção, a guarda apenas reagenda do_send.
#ifndef FIX_TXCOMPLETE_SINTETICO
#define FIX_TXCOMPLETE_SINTETICO 1
#endif
// Intervalo de reagendamento quando o id ainda nao mudou. Menor que o periodo
// de geracao (10s) para nao adicionar latencia ao primeiro envio de um ponto novo.
#define DUP_RETRY_SECS 3

// FIX_JANELA_CONFIRMACAO - a cada keepALiveTrigger retransmissões, do_sendRenv
// manda uma retransmissão CONFIRMADA (byte 11 = 1) que valida o bloco. No
// original a janela só era armada em ramos de ACK, enquanto a recuperação roda
// nos ramos de NACK, e não tinha teto (auxAtraso / 2). Com a correção ela é
// rearmada sempre que a recuperação continua e limitada a JANELA_CONF_MAX, o
// tamanho de um lote: cada lote recebe uma confirmação.
#ifndef FIX_JANELA_CONFIRMACAO
#define FIX_JANELA_CONFIRMACAO 1
#endif
// Uma confirmada a cada N retransmissoes. sizeBuffer (5) = um lote de carregaBUFF.
#define JANELA_CONF_MAX sizeBuffer

// FIX_DR_REASSERT - a cada tentativa de uma confirmada sem ACK, o LMIC baixa o
// data rate (DRADJUST: SF9 -> SF10 -> SF11 -> SF12), e só a rede o sobe de
// volta. Depois de uma falta de sinal o dispositivo ficava em SF12, com ~5,6 s
// por transação, e a recuperação não cabia no tempo. A correção reafirma o
// piso DR_PISO_REAFIRMADO a cada EV_TXCOMPLETE, sem nunca baixar um data rate
// mais rápido comandado pela rede.
#ifndef FIX_DR_REASSERT
#define FIX_DR_REASSERT 1
#endif
#ifndef DR_PISO_REAFIRMADO
#define DR_PISO_REAFIRMADO DR_SF9
#endif

// Potencia de transmissao pedida ao LMIC (dBm). Acima de 17 dBm o radio.c do
// LMIC exige LMIC_PA_20DBM=1 (definido no platformio.ini).
#ifndef TX_POTENCIA_DBM
#define TX_POTENCIA_DBM 20
#endif

// ---------------------------------------------------------------------------
// Telemetria do dispositivo
//
//   - os dois payloads levam 5 bytes no fim (19 bytes o ponto novo, 18 a
//     retransmissao):
//       +0  flags: bit0 ultima gravacao no SD falhou, bit1 SD remontado nesta
//           sessao, bit2 GPS sem fix agora, bit3 ultima confirmada sem ACK,
//           bits 4-7 motivo do ultimo reset
//       +1  backlog (pontos ainda nao confirmados), uint16 BE, satura
//       +3  RSSI do ultimo downlink, em -dBm (0 = nenhum downlink ainda)
//       +4  SNR do ultimo downlink, x4, int8
//   - cada EV_TXCOMPLETE vira uma linha em /eventos.csv (id, tamanho,
//     confirmado, ACK, DR, tentativas, backlog, RSSI/SNR do downlink);
//   - o SD e gravado por uma tarefa propria, fora do mutex da maquina de envio,
//     e e remontado sozinho quando falha;
//   - cada linha do data.csv termina com FIX, BACKLOG e MILLIS.
// ---------------------------------------------------------------------------
#define EXTRA_V2 5

#define AtiveInverse 1
#define EvitaEnvioVazio 3
#define sizeBuffer 5

#define SD_MISO 35
#define SD_MOSI 13
// GPIO14 é o mesmo pino de lmic_pins.rst (reset do rádio LoRa). O SCK do
// módulo SD vai ligado no GPIO4, que fica livre no T-Beam.
#define SD_SCK 4
#define SD_CS 25
#define SERIAL_BAUND 115200

// APPEUI, DEVEUI e APPKEY do dispositivo na TTN (copie
// include/credenciais.exemplo.h para include/credenciais.h e preencha).
#include "credenciais.h"

static osjob_t sendjob;

// Pin mapping for Esp32
const lmic_pinmap lmic_pins = {
    .nss = 18,
    .rxtx = LMIC_UNUSED_PIN,
    .rst = 14,
    .dio = {26, 33, 32}, // 26,35,34 | 26,33,32
};

const unsigned TX_INTERVAL = 10;

TinyGPSPlus gps;
HardwareSerial GPS(1);
// setPowerChannelVoltage()/enablePowerOutput() sao "protected" na classe
// concreta XPowersAXP2101 - so ficam acessiveis via o ponteiro para a
// interface comum XPowersLibInterface, exatamente como os exemplos oficiais
// da LilyGo usam.
XPowersLibInterface *PMU = nullptr;
uint32_t LatitudeBinary, LongitudeBinary;
uint16_t altitudeGps, id = 0;
uint8_t hdopGps;
uint8_t satelitesGps;
SPIClass mySPI = SPIClass(HSPI); // SPI virtual

double auxCoord[4];
double latu, lon, alt;
int flagStartProd = 0;
int contEnvio = 0;
int flagThread = 0;
int auxAtraso = 0;
int flagReenvio = 0;
int flagConfV = 0;
int flagEnvioRapido = 0;
int OldSizeBackup = 0;
int flagFalhaBuff = 0; // falha do envio do buff
int linkDead = 0;
int forceSendBigEnd = 0;
int keepALiveTrigger = 0;
int keepALiveCount = 0;
int flagKeepALiveSend = 0;
// Retransmissoes desde o ultimo ponto novo intercalado no dreno.
int drainSinceFresh = 0;
// Pontos do backlog efetivamente transmitidos desde o ultimo avanco do
// ponteiro de entregues. E o numero que confirmaEntrega() usa.
int renvConfirmaveis = 0;
// Quantos pontos ja estavam confirmados na ultima vez que o cursor foi
// rebobinado. Serve de trava: so vale rebobinar de novo se alguma entrega nova
// aconteceu no meio, senao o dispositivo varreria o mesmo trecho para sempre
// queimando airtime.
int entregueNoUltimoRebobinar = -1;

uint8_t mydata[14 + EXTRA_V2];
// uint16_t, não uint8_t: guarda um id de até 65535 (mydata[8]<<8 | mydata[9]).
// Com 1 byte, a comparação com idteste truncava e ficava incorreta depois
// que o id passasse de 255 (~42 min de operação a cada 10s por ponto).
uint16_t lastDataSend[1];
static uint16_t lastIdSent = 0; // só para a guarda anti-duplicado de do_send()

fila *buff = new PROGMEM fila;
fila *backup = new PROGMEM fila;

void do_send(osjob_t *j);
void do_sendRenv(osjob_t *j);
void tcc2();
void carregaBUFF(fila *ptrbackup, fila *ptrbuff);
void printSet(fila *ptrbackup);
void LoadBuffBigEnd(fila *ptrbackup, fila *ptrbuff);
void setPTRconfirmado(fila *ptrBackup);
void confirmaTransmitidos(fila *ptrBackup, bool ackReal);
void loop2(void *z);
void CatCoordGPS();
void LoadBuffLowEnd(fila *ptrbackup, fila *ptrbuff);

void writeFile(fs::FS &fs, const char *path, const char *message)
{
  // Mesmo barramento SPI compartilhado com o rádio LoRa que appendFile()
  // arbitra abaixo — sem isto, escrever aqui corria o risco de conflito com
  // o NSS do LoRa (pino 18) caso já estivesse selecionado.
  digitalWrite(18, HIGH);
  digitalWrite(SD_CS, LOW);
  Serial.printf("Writing file: %s\n", path);

  File file = fs.open(path, FILE_WRITE);
  if (!file)
  {
    Serial.println("Failed to open file for writing");
    digitalWrite(SD_CS, HIGH);
    return;
  }
  if (file.print(message))
  {
    Serial.println("File written");
  }
  else
  {
    Serial.println("Write failed");
  }
  file.close();
  digitalWrite(SD_CS, HIGH);
}

// O SD esta no HSPI (pinos proprios) e o radio no VSPI: nao ha barramento
// compartilhado, e o CS do SD e a propria biblioteca quem controla. Devolve se
// a gravacao deu certo, para quem chama poder remontar o cartao.
bool appendFile(fs::FS &fs, const char *path, const char *message)
{
  File file = fs.open(path, FILE_APPEND);
  if (!file)
  {
    Serial.println("Failed to open file for appending");
    return false;
  }
  bool ok = file.print(message) > 0;
  Serial.println(ok ? "Message appended" : "Append failed");
  file.close();
  return ok;
}

// 4 MHz: o cartao vai em movimento, ligado por fios; a vazao do log e de uma
// linha a cada poucos segundos.
#define SD_FREQ 4000000
#define CAB_DATA "ID; LATITUDE; LONGITUDE; VELOCIDADE; HDOP; SATELITES; DATA_HORA_BR; FIX; BACKLOG; MILLIS; \r\n"
#define CAB_EVENTOS "MILLIS; DATA_HORA_BR; ID; TAMANHO; CONFIRMADO; ACK; DR; TENTATIVAS; BACKLOG; DL_RSSI; DL_SNR; \r\n"

void setupSD()
{
  mySPI.begin(SD_SCK, SD_MISO, SD_MOSI);
  if (!SD.begin(SD_CS, mySPI, SD_FREQ))
  {
    Serial.println("Erro na leitura do arquivo não existe um cartão SD ou o módulo está conectado incorretamente...");
    return;
  }

  uint8_t cardType = SD.cardType();
  if (cardType == CARD_NONE)
  {
    Serial.println("Nenhum cartao SD encontrado");
    return;
  }

  Serial.println("Inicializando cartao SD...");
  // O SD.begin(SD_CS, mySPI, ...) acima já inicializou o cartão com sucesso
  // (senão já teríamos retornado). Chamar SD.begin(SD_CS) de novo aqui, sem
  // mySPI, reinicializava o cartão no barramento SPI padrão — o mesmo
  // compartilhado com o rádio LoRa — em vez do HSPI dedicado, e podia
  // corromper uma inicialização que já tinha funcionado.
  File file = SD.open("/data.csv");
  if (!file)
  {
    Serial.println("SD: arquivo data.csv nao existe");
    Serial.println("SD: Criando arquivo...");
    writeFile(SD, "/data.csv", CAB_DATA);
  }
  else
  {
    Serial.println("SD: arquivo ja existe");
    appendFile(SD, "/data.csv", CAB_DATA);
  }

  file.close();
  // Um cabecalho por boot, como no data.csv: cada bloco e uma sessao.
  appendFile(SD, "/eventos.csv", CAB_EVENTOS);
}

// GPS entrega data/hora em UTC (NMEA). America/Sao_Paulo é UTC-3 fixo desde
// o fim do horário de verão no Brasil em 2019, então o ajuste é uma
// subtração simples de 3h, sem precisar de tabela de DST.
String getTimestampLocalBR()
{
  if (!gps.date.isValid() || !gps.time.isValid())
    return "SEM_FIX";

  struct tm tmUtc = {};
  tmUtc.tm_year = gps.date.year() - 1900;
  tmUtc.tm_mon = gps.date.month() - 1;
  tmUtc.tm_mday = gps.date.day();
  tmUtc.tm_hour = gps.time.hour();
  tmUtc.tm_min = gps.time.minute();
  tmUtc.tm_sec = gps.time.second();

  // mktime() interpreta tmUtc como hora local segundo a TZ configurada; o
  // firmware nunca chama setenv("TZ", ...)/tzset(), então a TZ padrão do
  // ESP32 é UTC e o resultado já é o epoch UTC correto.
  time_t epochUtc = mktime(&tmUtc);
  time_t epochLocal = epochUtc - (3 * 3600);

  // gmtime_r só quebra o epoch em campos, sem reaplicar nenhuma TZ - por
  // isso serve para "renderizar" um epoch que já foi deslocado para local.
  struct tm tmLocal;
  gmtime_r(&epochLocal, &tmLocal);

  char buf[20];
  snprintf(buf, sizeof(buf), "%02d/%02d/%04d %02d:%02d:%02d",
           tmLocal.tm_mday, tmLocal.tm_mon + 1, tmLocal.tm_year + 1900,
           tmLocal.tm_hour, tmLocal.tm_min, tmLocal.tm_sec);
  return String(buf);
}

// Estado da telemetria. Cada campo e escrito por um core e lido pelo outro
// so para compor bytes de telemetria; sao tipos de escrita atomica no ESP32.
volatile bool sdFalhou = false;
volatile bool sdRemontado = false;
volatile bool gpsComFix = false;
volatile bool confSemAck = false;
volatile uint8_t dlRssiNeg = 0; // -dBm do ultimo downlink; 0 = nenhum ainda
volatile int8_t dlSnrX4 = 0;
unsigned long ultimaRemontagem = 0;
// esp_reset_reason() do boot desta sessao (1 = power-on, 4 = panic, 6 = task
// watchdog, 9 = brownout...), nos bits 4-7 das flags: em campo nao ha serial
// para dizer por que a placa reiniciou.
uint8_t motivoReset = 0;
// Se o cartao nao montou no boot, os cabecalhos que abrem o bloco da sessao
// ficaram por gravar; a primeira remontagem que der certo os grava.
bool cabecalhosGravados = false;

struct EventoTx
{
  uint32_t millis;
  uint16_t id;
  uint8_t tamanho, confirmado, ack, dr, tentativas, dlRssiNeg;
  int8_t dlSnrX4;
  uint16_t backlog;
};
QueueHandle_t filaEventos = nullptr;

// Linha pronta do data.csv. Vai por fila para a tarefa do SD: o loop2 drena a
// serial do GPS e gera um ponto a cada 10 s, e um cartao que nao responde
// bloqueia ~1 s por tentativa de montagem.
struct LinhaSD
{
  char txt[160];
};
QueueHandle_t filaLinhas = nullptr;

uint16_t backlogAtual()
{
  int b = backup->getQuantidade() - backup->getQuantidadeConfima();
  return b < 0 ? 0 : (b > 65535 ? 65535 : b);
}

// Escreve os EXTRA_V2 bytes de telemetria a partir de p[base]. Chamado com o
// stateMutex tomado (do_send / do_sendRenv).
void preencheV2(uint8_t *p, int base)
{
  uint16_t bl = backlogAtual();
  p[base] = (sdFalhou ? 0x01 : 0) | (sdRemontado ? 0x02 : 0) | (gpsComFix ? 0 : 0x04) | (confSemAck ? 0x08 : 0) |
            (motivoReset << 4);
  p[base + 1] = bl >> 8;
  p[base + 2] = bl & 0xFF;
  p[base + 3] = dlRssiNeg;
  p[base + 4] = (uint8_t)dlSnrX4;
}

// EV_TXCOMPLETE: o LMIC ainda guarda em pendTxData/pendTxLen/pendTxConf o
// uplink que acabou de sair, entao o evento e montado daqui sem mexer nos
// pontos de envio. Roda no core 1, no contexto do LMIC: so enfileira, quem
// grava no SD e a tarefaSD.
void registraTxV2()
{
  bool ack = LMIC.txrxFlags & TXRX_ACK;
  if (ack || LMIC.dataLen)
  {
    // radio.c guarda rssi como (registro - 125 + 64); na banda alta (915 MHz)
    // o SX1276 da dBm = registro - 157, ou seja rssi - 96.
    int dbm = (int)LMIC.rssi - 96;
    dlRssiNeg = dbm >= 0 ? 0 : (dbm < -255 ? 255 : -dbm);
    dlSnrX4 = LMIC.snr;
  }
  if (LMIC.pendTxConf)
    confSemAck = !ack;
  if (!filaEventos)
    return;
  EventoTx e;
  e.millis = millis();
  e.tamanho = LMIC.pendTxLen;
  e.id = e.tamanho >= 10 ? (LMIC.pendTxData[8] << 8) | LMIC.pendTxData[9] : 0;
  e.confirmado = LMIC.pendTxConf;
  e.ack = ack;
  e.dr = LMIC.datarate;
  e.tentativas = LMIC.txCnt;
  e.dlRssiNeg = dlRssiNeg;
  e.dlSnrX4 = dlSnrX4;
  xSemaphoreTakeRecursive(stateMutex, portMAX_DELAY);
  e.backlog = backlogAtual();
  xSemaphoreGiveRecursive(stateMutex);
  xQueueSend(filaEventos, &e, 0);
}

// So a tarefaSD chama. Com o cartao em falha nada e gravado ate a
// remontagem, para nao repetir a cada linha o bloqueio de um cartao mudo.
void gravaSD(const char *arq, const String &linha)
{
  if (sdFalhou)
    return;
  if (!appendFile(SD, arq, linha.c_str()))
    sdFalhou = true;
}

void servicoSDV2()
{
  if (sdFalhou && millis() - ultimaRemontagem > 15000)
  {
    ultimaRemontagem = millis();
    SD.end();
    if (SD.begin(SD_CS, mySPI, SD_FREQ))
    {
      sdRemontado = true;
      sdFalhou = false;
      if (!cabecalhosGravados)
      {
        gravaSD("/data.csv", CAB_DATA);
        gravaSD("/eventos.csv", CAB_EVENTOS);
        cabecalhosGravados = !sdFalhou;
      }
      // Comentario, nao cabecalho: um cabecalho abriria um bloco (sessao) novo.
      gravaSD("/data.csv", String("#SD remontado; ") + millis() + "; \r\n");
    }
  }
  LinhaSD l;
  while (filaLinhas && xQueueReceive(filaLinhas, &l, 0) == pdTRUE)
    gravaSD("/data.csv", String(l.txt));
  EventoTx e;
  while (filaEventos && xQueueReceive(filaEventos, &e, 0) == pdTRUE)
  {
    char buf[128];
    snprintf(buf, sizeof(buf), "%lu; %s; %u; %u; %u; %u; %u; %u; %u; %u; %.2f; \r\n",
             (unsigned long)e.millis, getTimestampLocalBR().c_str(), e.id, e.tamanho, e.confirmado,
             e.ack, e.dr, e.tentativas, e.backlog, e.dlRssiNeg, e.dlSnrX4 / 4.0);
    gravaSD("/eventos.csv", String(buf));
  }
}

// Tarefa propria no core 0, com a mesma prioridade do loop2: quando o SD
// bloqueia, so ela espera, e o loop2 continua drenando o GPS e gerando pontos.
void tarefaSD(void *)
{
  while (1)
  {
    servicoSDV2();
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

void buildPacket_toSD() {
  String leitura;
  leitura.concat(String(id));
  leitura.concat(";");
  leitura.concat(String(gps.location.lat(), 8));
  leitura.concat(";");
  leitura.concat(String(gps.location.lng(), 8));
  leitura.concat(";");
  leitura.concat(String(gps.speed.kmph()));
  leitura.concat(";");
  leitura.concat(String(gps.hdop.value()));
  leitura.concat(";");
  leitura.concat(String(gps.satellites.value()));
  leitura.concat(";");
  leitura.concat(getTimestampLocalBR());
  leitura.concat("; ");
  leitura.concat(gps.location.isValid() ? "1" : "0");
  leitura.concat("; ");
  leitura.concat(String(backlogAtual()));
  leitura.concat("; ");
  leitura.concat(String(millis()));
  leitura.concat("; \r\n");
  Serial.println(leitura);
  // quem grava e a tarefaSD; aqui so enfileira, sem bloquear (fila cheia = linha perdida)
  LinhaSD l;
  strlcpy(l.txt, leitura.c_str(), sizeof(l.txt));
  if (filaLinhas)
    xQueueSend(filaLinhas, &l, 0);
}

void os_getArtEui(u1_t *buf)
{
  memcpy_P(buf, APPEUI, 8);
}

void os_getDevEui(u1_t *buf)
{
  memcpy_P(buf, DEVEUI, 8);
}

void os_getDevKey(u1_t *buf)
{
  memcpy_P(buf, APPKEY, 16);
}

void setPTRconfirmado(fila *ptrBackup)
{
  if (AtiveInverse && flagEnvioRapido)
  {
    ptrBackup->setPTRconfirmadoMod(2);
    ptrBackup->setPTRconfirmado(3);
  }
  else
    ptrBackup->setPTRconfirmado(5);

  // backup nunca tinha removeFila() chamado nele - crescia para sempre
  // (todo ponto de GPS ja capturado ficava retido na memoria). Libera os
  // pontos que ja nao sao mais referenciados por nenhum mecanismo de
  // confirmacao a cada avanco.
  ptrBackup->liberarConfirmados();
}

// Arma a janela de confirmacao, com teto. Chamada de todo ramo que continua o
// dreno -- com ACK ou sem -- porque exigir um ACK para armar o mecanismo que
// produz ACKs e um impasse (ver FIX_JANELA_CONFIRMACAO no topo).
void armaJanelaConf(int atraso)
{
#if FIX_JANELA_CONFIRMACAO
  if (atraso <= 0)
    return;
  int janela = atraso / 2;
  if (janela < 1)
    janela = 1;
  if (janela > JANELA_CONF_MAX)
    janela = JANELA_CONF_MAX;
  // Nao reduz uma janela ja em andamento nem reinicia a contagem: rearmar a
  // cada ciclo do dreno com o mesmo valor deixaria keepALiveCount sempre
  // aquem do gatilho.
  if (keepALiveTrigger != janela)
  {
    keepALiveTrigger = janela;
    Serial.print(F("**janela conf "));
    Serial.print(janela);
    Serial.println(F("** "));
  }
#else
  keepALiveTrigger = atraso / 2;
#endif
}

// Avanca o ponteiro de confirmados de forma honesta: so por pontos do backlog
// que foram REALMENTE transmitidos, e so quando houve ACK.
//
// ackReal = false (ramo de NACK) nao avanca nada: a transmissao falhou, entao
// nenhum ponto pode ser considerado entregue.
//
// A divisao entre as duas pontas segue a ordem em que LoadBuffBigEnd() carrega
// o buff -- 2 pontos da cauda (BigEnd) seguidos de 3 da cabeca -- e o buff e
// consumido pela cabeca, entao os primeiros n<=2 transmitidos vieram do BigEnd.
void confirmaTransmitidos(fila *ptrBackup, bool ackReal)
{
#if FIX_CONFIRMACAO_HONESTA
  // (1) O CURSOR DE LEITURA avanca sempre, com ACK ou sem -- exatamente como no
  //     codigo original. E ele que faz carregaBUFF() pegar o proximo lote.
  int posAntes = ptrBackup->getPosConfirmada();
  setPTRconfirmado(ptrBackup);
  bool cursorAvancou = ptrBackup->getPosConfirmada() != posAntes;

  // (2) A ENTREGA CONFIRMADA avanca so com ACK real, e so pelo numero de pontos
  //     do backlog que foram de fato entregues ao radio desde o ultimo avanco.
  int n = renvConfirmaveis;
  renvConfirmaveis = 0;
  if (ackReal && n > 0)
    ptrBackup->confirmaEntrega(n);

  // (3) Quando o cursor chega ao fim do backup ele para de avancar. Esse e o
  //     momento de rebobinar para o ultimo ponto confirmado e varrer de novo o
  //     que ficou sem confirmacao -- sem isso os pontos transmitidos e nao
  //     confirmados seriam abandonados em silencio. A trava evita varrer o
  //     mesmo trecho eternamente: exige
  //     que alguma entrega nova tenha acontecido desde a ultima rebobinagem.
  int entregues = ptrBackup->getQuantidadeEntregue();
  if (!cursorAvancou && ptrBackup->getGapNaoEntregue() > 0 &&
      entregues != entregueNoUltimoRebobinar)
  {
    if (ptrBackup->rebobinaCursorParaEntregue())
    {
      entregueNoUltimoRebobinar = entregues;
      Serial.println(F("**conf rebobina** "));
    }
  }

  Serial.print(F("**conf "));
  Serial.print(ackReal ? F("ack") : F("nack"));
  Serial.print(F(" "));
  Serial.print(n);
  Serial.print(F(" gap "));
  Serial.print(ptrBackup->getGapNaoEntregue());
  Serial.println(F("** "));
#else
  (void)ackReal;
  setPTRconfirmado(ptrBackup); // comportamento original: cursor faz os dois papeis
#endif
}

void carregaBUFF(fila *ptrbackup, fila *ptrbuff)
{
  // O "else" é essencial aqui: sem ele, toda vez que o modo BigEnd carrega 5
  // pontos, LoadBuffLowEnd() roda também e carrega outros 5 por cima —
  // dobrando o tamanho do buff recarregado sem necessidade.
  if (AtiveInverse && (flagEnvioRapido || forceSendBigEnd))
  {
    forceSendBigEnd = 0;
    LoadBuffBigEnd(ptrbackup, ptrbuff);
  }
  else
    LoadBuffLowEnd(ptrbackup, ptrbuff);
}

void LoadBuffLowEnd(fila *ptrbackup, fila *ptrbuff)
{
  Serial.println(F("**LoadBuffLowEnd** "));

  for (int i = 0; i < 5; i++)
  {
    double *ptrAuxDado;
    double *ptrAuxInsert = new double[4];

    ptrAuxDado = ptrbackup->getDadoPosConf((i + 1));

    if (!ptrAuxDado)
    {
      Serial.println(F("LoadBuffLowEnd: getDadoPosConf nulo, pulando ponto"));
      delete[] ptrAuxInsert;
      continue;
    }

    for (int i = 0; i < 4; i++)
    {
      Serial.print("teses lowendBuff ");
      Serial.println(i);
      ptrAuxInsert[i] = ptrAuxDado[i];
    }

    Serial.print("id: ");
    Serial.println(ptrAuxDado[3]);
    ptrbuff->insereFinal(ptrAuxInsert);
  }
  Serial.println(F("**LoadBuffLowEnd2** "));
}

void LoadBuffBigEnd(fila *ptrbackup, fila *ptrbuff)
{
  Serial.println(F("**LoadBuffBigEnd1** "));

  for (int i = 0; i < 2; i++)
  {
    double *ptrAuxDado;
    double *ptrAuxInsert = new double[4];

    ptrAuxDado = ptrbackup->getDadoPosConfBigEnd((i));

    if (!ptrAuxDado)
    {
      Serial.println(F("LoadBuffBigEnd: getDadoPosConfBigEnd nulo, pulando ponto"));
      delete[] ptrAuxInsert;
      continue;
    }

    // Copia os 4 valores em vez de inserir o ponteiro do backup direto no
    // buff: o mesmo node não pode pertencer às duas filas, senão o
    // removeFila() de uma delete[] a memória que a outra ainda usa.
    for (int j = 0; j < 4; j++)
      ptrAuxInsert[j] = ptrAuxDado[j];

    Serial.print("id: ");
    Serial.println(ptrAuxDado[3]);
    ptrbuff->insereFinal(ptrAuxInsert);
  }

  for (int i = 0; i < 3; i++)
  {
    double *ptrAuxDado;
    double *ptrAuxInsert = new double[4];

    ptrAuxDado = ptrbackup->getDadoPosConf((i + 1));

    if (!ptrAuxDado)
    {
      Serial.println(F("LoadBuffBigEnd: getDadoPosConf nulo, pulando ponto"));
      delete[] ptrAuxInsert;
      continue;
    }

    for (int j = 0; j < 4; j++)
      ptrAuxInsert[j] = ptrAuxDado[j];

    Serial.print("id: ");
    Serial.println(ptrAuxDado[3]);
    ptrbuff->insereFinal(ptrAuxInsert);
  }
  Serial.println(F("**LoadBuffBigEnd2** "));
}

void printSet(fila *ptrbackup)
{
  Serial.println(F("**//printSet** "));

  double *ptrAuxDado;
  ptrAuxDado = ptrbackup->getDadoPosConf(0);
  Serial.println(*ptrAuxDado, HEX);

  Serial.println(F("**//printSet** "));
}

void do_sendRenv(osjob_t *j)
{
  // Check if there is not a current TX/RX job running
  if (LMIC.opmode & OP_TXRXPEND)
  {
    Serial.println(F("OP_TXRXPEND, not sending"));
  }
  else
  {
    Serial.println(F("**do_sendRenv** "));

    xSemaphoreTakeRecursive(stateMutex, portMAX_DELAY);

#if FIX_CANIBALIZACAO
    // Cede a vez para um ponto NOVO a cada FRESH_EVERY retransmissoes.
    //
    // A exigencia de id novo (idFresco != lastIdSent) nao e detalhe: sem ela a
    // guarda anti-duplicado de do_send() dispararia um EV_TXCOMPLETE sintetico
    // e o ciclo do dreno seria perdido em vez de aproveitado.
    if (flagEnvioRapido)
    {
      int idFresco = ((mydata[8] << 8)) + mydata[9];
      if (idFresco != 0 && idFresco != lastIdSent && ++drainSinceFresh >= FRESH_EVERY)
      {
        drainSinceFresh = 0;
        Serial.println(F("**intercala dado novo no dreno** "));
        // Libera antes de delegar: o mutex e recursivo, mas do_send() faz o
        // seu proprio par take/give e manter o nosso pendurado aqui so
        // aumentaria a secao critica sem necessidade.
        xSemaphoreGiveRecursive(stateMutex);
        do_send(j);
        return;
      }
    }
#endif

    double *ptrAuxDate;
    ptrAuxDate = buff->getDado();

    // buff->getDado() retorna NULL se o buff estiver vazio (ver fila1.cpp).
    // do_sendRenv pode ser reagendado por tcc2() bem no instante em que
    // outro ciclo já esvaziou o buff — sem esta checagem, ptrAuxDate[3]
    // logo abaixo é um acesso a ponteiro nulo (crash/reset).
    if (!ptrAuxDate)
    {
      Serial.println(F("do_sendRenv: buff vazio, nada para enviar - abortando e voltando para do_send"));
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
      xSemaphoreGiveRecursive(stateMutex);
      return;
    }

    Serial.print(F("Enviando o Buffer "));
    Serial.print(ptrAuxDate[3]);
    Serial.println(F(" dado"));
    uint8_t myaux[13 + EXTRA_V2];

    uint32_t LatitudeBinaryAux, LongitudeBinaryAux;
    uint16_t altitudeGpsAux, AuxId;
    uint8_t hdopGpsAux;

    LatitudeBinaryAux = ((ptrAuxDate[0] + 90) / 180) * 16777215;
    LongitudeBinaryAux = ((ptrAuxDate[1] + 180) / 360) * 16777215;
    altitudeGpsAux = ptrAuxDate[2];
    AuxId = (uint16_t)ptrAuxDate[3];
    hdopGpsAux = 2.5;

    myaux[0] = (LatitudeBinaryAux >> 16) & 0xFF;
    myaux[1] = (LatitudeBinaryAux >> 8) & 0xFF;
    myaux[2] = LatitudeBinaryAux & 0xFF;

    myaux[3] = (LongitudeBinaryAux >> 16) & 0xFF;
    myaux[4] = (LongitudeBinaryAux >> 8) & 0xFF;
    myaux[5] = LongitudeBinaryAux & 0xFF;

    altitudeGps = altitudeGpsAux;
    myaux[6] = (altitudeGpsAux >> 8) & 0xFF;
    myaux[7] = altitudeGpsAux & 0xFF;

    myaux[8] = (AuxId >> 8) & 0xFF;
    myaux[9] = AuxId & 0xFF;

    hdopGpsAux = hdopGpsAux * 10;
    myaux[10] = hdopGpsAux & 0xFF;
    myaux[11] = 0;
    myaux[12] = backup->getStartPosConfBigEnd();
    preencheV2(myaux, 13);

    if (buff->getQuantidade() == 1 && !flagConfV && !flagEnvioRapido) // !flagConfV !flagEnvioRapido
    {
      flagFalhaBuff = (EvitaEnvioVazio - 1) > 1 ? EvitaEnvioVazio - 1 : 1;
      flagReenvio = 0;

      LMIC.rxDelay = 5;
      LMIC_setTxData2(1, myaux, sizeof(myaux), 1);
    }
    else
    {
      if (flagEnvioRapido)
        keepALiveCount++;
      if (keepALiveCount > 0 && keepALiveTrigger > 0 && keepALiveCount >= keepALiveTrigger)
      {
        myaux[11] = 1;
        LMIC.rxDelay = 5;
        flagKeepALiveSend = 1;
        LMIC_setTxData2(1, myaux, sizeof(myaux), 1);
      }
      else
      {
        LMIC.rxDelay = 1;
        LMIC_setTxData2(1, myaux, sizeof(myaux), 0);
      }
    }

    buff->removeFila();
    // Este ponto do backlog foi de fato entregue ao radio. E este contador,
    // nao a constante 5, que FIX_CONFIRMACAO_HONESTA usa para avancar os
    // entregues.
    renvConfirmaveis++;
    Serial.println(buff->getQuantidade());

    xSemaphoreGiveRecursive(stateMutex);
  }

  Serial.println(F("Packet queued"));
  Serial.print(F("Sending packet on frequency: "));
  Serial.println(LMIC.freq);
}
// Next TX is scheduled after TX_COMPLETE event.

void do_send(osjob_t *j)
{
  xSemaphoreTakeRecursive(stateMutex, portMAX_DELAY);

  int idteste = ((mydata[8] << 8)) + mydata[9];
  // Guarda anti-duplicado: usa lastIdSent (não lastDataSend[0]) porque
  // lastDataSend[0] alimenta a decisão de contEnvio++ mais abaixo, que
  // compara contra o id da ÚLTIMA solicitação de confirmação — não contra
  // o id do envio imediatamente anterior. Misturar os dois zerava o gatilho
  // de contEnvio++ (lastDataSend[0] já saía igual a idteste antes da checagem).
  if (idteste != 0 && lastIdSent == idteste)
  {
    Serial.print(lastIdSent);
    Serial.print(F("idteste"));
    Serial.print(idteste);
    Serial.println(F("LastDataSend dont send "));
#if FIX_TXCOMPLETE_SINTETICO
    // Apenas reagenda: nao existe transmissao aqui, entao rodar tcc2() seria
    // decidir com LMIC.txrxFlags da transacao ANTERIOR.
    os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(DUP_RETRY_SECS), do_send);
#else
    onEvent(EV_TXCOMPLETE); // reentra em tcc2() na mesma task — o mutex é recursivo
#endif
    xSemaphoreGiveRecursive(stateMutex);
    return;
  }
  lastIdSent = idteste;

  // Check if there is not a current TX/RX job running
  if (LMIC.opmode & OP_TXRXPEND)
  {
    Serial.println(F("OP_TXRXPEND, not sending"));
  }
  else
  {

    Serial.println(F("**do_send** "));
    preencheV2(mydata, 14);

    if (contEnvio <= 4 && !flagFalhaBuff && !flagConfV)
    {

      Serial.println(F("!Envio padrão do Buffer!!"));
      Serial.print(F("Valor a ser enviado  "));
      Serial.println(idteste);

      Serial.print(F("Valor do ultimo dado enviado "));
      Serial.println(lastDataSend[0]);

      contEnvio = (lastDataSend[0] != idteste) && (contEnvio == 0) && (buff->getQuantidade() == 0) ? ++contEnvio : contEnvio;

      LMIC.rxDelay = 1;
      mydata[11] = 0;
      mydata[12] = backup->getStartPosConfBigEnd();
      LMIC_setTxData2(1, mydata, sizeof(mydata), 0);
    }

    else if (contEnvio > 4)
    {
      contEnvio = 0;
      flagReenvio = 1;
      flagThread = 1;
      Serial.println(F("!! Enviado solicitando confirmação  !!"));
      Serial.println(mydata[3]);
      Serial.println(F("!!  Enviado solicitando confirmação !!"));
      lastDataSend[0] = idteste;

      mydata[11] = 1;
      mydata[12] = backup->getStartPosConfBigEnd();
      LMIC.rxDelay = 5;
      LMIC_setTxData2(1, mydata, sizeof(mydata), 1);
    }

    else if (flagFalhaBuff)
    {
      flagFalhaBuff = 0; // y
      mydata[11] = 1;
      mydata[12] = backup->getStartPosConfBigEnd();
      LMIC_setTxData2(1, mydata, sizeof(mydata), 1);
    }

    else if (flagConfV)
    {
      LMIC.rxDelay = 5;
      mydata[11] = 1;
      mydata[12] = backup->getStartPosConfBigEnd();
      LMIC_setTxData2(1, mydata, sizeof(mydata), 1);
    }

    Serial.print(F("VALOR DO pacote enviado "));
    Serial.println(mydata[3]);
    Serial.print(F("Valor Contador "));
    Serial.println(contEnvio);
    Serial.println(F("Packet queued"));

    Serial.print(F("Sending packet on frequency: "));
    Serial.println(LMIC.freq);
  }

  xSemaphoreGiveRecursive(stateMutex);

  // Next TX is scheduled after TX_COMPLETE event.
}

void tcc2()
{
  LMIC_setAdrMode(0);
#if FIX_DR_REASSERT
  // Desfaz a escada de retentativa (SF7->...->SF12) que a confirmada sem ACK
  // deixa para tras. Roda aqui porque EV_TXCOMPLETE dispara uma vez por
  // transacao, ja com a escada encerrada -- nao interfere nas tentativas em
  // curso. So sobe: em AU921 o DR cresce com o SF menor, entao se a rede
  // comandou algo mais rapido que o piso, respeita.
  if (LMIC.datarate < DR_PISO_REAFIRMADO)
    LMIC_setDrTxpow(DR_PISO_REAFIRMADO, TX_POTENCIA_DBM);
#endif
  Serial.println(LMIC.rxDelay);

  Serial.println(F("EV_TXCOMPLETE (includes waiting for RX windows)"));

  // Daqui até o fim da função só se lê/escreve buff, backup e as flags
  // globais compartilhadas com loop2() (core 0) — held durante toda a
  // decisão porque os ramos abaixo leem e alteram várias flags em sequência.
  xSemaphoreTakeRecursive(stateMutex, portMAX_DELAY);

  bool bAuxSumFlags = flagReenvio || flagFalhaBuff || flagConfV || flagThread || flagEnvioRapido;

  // auxAtraso =  AtiveInverse == 1 && flagEnvioRapido == 1 ?  backup->getQuantidade() - ( backup->getQuantidadeConfima() + 2*backup->getQuantidadeConfima()/3 ) :  backup->getQuantidade() - backup->getQuantidadeConfima();
  auxAtraso = backup->getQuantidade() - backup->getQuantidadeConfima();
  OldSizeBackup = backup->getQuantidade();
  Serial.println(F("********Flags********"));
  Serial.print(F("FlagReenvio "));
  Serial.println(flagReenvio);
  Serial.print(F("FlagFalhaBuff "));
  Serial.println(flagFalhaBuff);
  Serial.print(F("FlagConfV "));
  Serial.println(flagConfV);
  Serial.print(F("FlagThread "));
  Serial.println(flagThread);
  Serial.print(F("flagEnvioRapido "));
  Serial.println(flagEnvioRapido);
  Serial.print(F("flagKeepALiveSend "));
  Serial.println(flagKeepALiveSend);
  Serial.print(F("TAMANHO - POSCONF "));
  Serial.println(auxAtraso);
  Serial.print(F("Posição de inicio da HeadBig "));
  Serial.println(backup->getStartPosConfBigEnd());

  if (LMIC.txrxFlags & TXRX_ACK)
  {
    Serial.println(F("Received ack"));
    int auxTamBuff = buff->getQuantidade();

    Serial.print(F("Tamanho Buffer "));
    Serial.println(buff->getQuantidade());
    if (flagKeepALiveSend)
    {
      flagKeepALiveSend = 0;
      keepALiveCount = 0;
      keepALiveTrigger = 0;
      if (((auxAtraso >= (sizeBuffer)) && flagEnvioRapido && buff->getQuantidade() == 0) || (auxAtraso > 15 && !bAuxSumFlags)) // p
      {
        carregaBUFF(backup, buff);
        LMIC.rxDelay = 1;
        confirmaTransmitidos(backup, true);
        // printSet(backup);
        Serial.println(F("**SETCONF flagKeepALiveSend** "));
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
      }
      else if (auxAtraso > 0 && flagEnvioRapido && buff->getQuantidade() > 0)
      {
        LMIC.rxDelay = 1;
        Serial.print(F("Envio rapido inutil flagKeepALiveSend"));
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
      }
      else
      {
        // Nenhuma condição de reenvio bateu (ex.: auxAtraso pequeno e buff vazio):
        // sem isto, nenhum próximo envio era agendado e a transmissão travava.
        flagEnvioRapido = 0;
        flagThread = 0;
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
      }
    }
    else if (flagReenvio && !flagConfV)
    {
      if (buff->getQuantidade() > 0) // add 06/07
        Serial.println(F("Antes do remove  ack"));

      for (int i = 0; i < auxTamBuff; i++) // p
      {
        Serial.println(i);
        Serial.println("remove");
        buff->removeFila();
      }

      Serial.println(F("Deposi do remove  ack"));

      flagReenvio = 0;
      flagFalhaBuff = 0;

      confirmaTransmitidos(backup, true);
      Serial.println(F("**setPTRconfirmado** "));
      flagThread = 0;

      Serial.println("Volta para envio normal");
      int schedulerTime = 0;
      schedulerTime = OldSizeBackup == backup->getQuantidade() ? (TX_INTERVAL / 4) + 2 : 1; // arruamr o cont a mais.
      Serial.println(schedulerTime);
      Serial.println(" schedulerTime");
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
    else if (!flagReenvio && flagFalhaBuff && !flagConfV)
    {
      flagFalhaBuff--;

      if (auxAtraso >= 5 && flagFalhaBuff == 0) //
      {
        carregaBUFF(backup, buff);
        flagEnvioRapido = 1;
        Serial.println(F("*"));
        Serial.print(F(" Tamanho buff apos recarregar "));
        Serial.println(buff->getQuantidade());

        confirmaTransmitidos(backup, true);
        // printSet(backup);
        Serial.println(F("**SETCONF** "));
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
      }

      else
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
    else if (flagConfV) // incluir um else if*
    {
      Serial.println(F("*************"));
      Serial.println(F("FLAGCONFV"));
      Serial.println(F("*************"));

      if (flagConfV > 1)
      {
        Serial.println(F("ANTE VENTO"));
        flagConfV--;
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
        xSemaphoreGiveRecursive(stateMutex);
        return;
      }
      else
      {
        Serial.println(F("VOLTA MEMO VENTO"));
        flagConfV = 0;
        LMIC.rxDelay = 1;
        flagFalhaBuff = 0;   // coloquei*
        forceSendBigEnd = 1; // force use sender bigend
      }

      if (auxAtraso > 5)
      {
        Serial.println(F("*************"));
        Serial.println(F("Atrasso > 5"));
        Serial.println(F("*************"));
        armaJanelaConf(auxAtraso);
        flagEnvioRapido = 1;
        carregaBUFF(backup, buff);

        confirmaTransmitidos(backup, true);
        Serial.println(F("**setPTRconfirmado** "));
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
      }
      else
      {
        // auxAtraso <= 5: nada era agendado aqui, e a transmissão travava
        // com forceSendBigEnd=1 pendente sem nenhum do_sendRenv para consumi-lo.
        os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
      }
    }
    else if (auxAtraso >= 5)
    {
      confirmaTransmitidos(backup, true);
      Serial.println(F("**setPTRconfirmado** "));
      Serial.println(F("Atrasso > 5"));
      armaJanelaConf(auxAtraso);
      flagEnvioRapido = 1;
      carregaBUFF(backup, buff);
      LMIC.rxDelay = 1;
      Serial.println(F("*"));
      Serial.print(F(" Tamanho buff apos recarregar "));
      Serial.println(buff->getQuantidade());
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
    }
    else
    {
      flagConfV = 0;
      flagThread = 0;
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
  }

  //****************************************************************************
  else if (!(LMIC.txrxFlags & TXRX_ACK))
  {
    Serial.println(F("*************"));
    Serial.println(F("Dont Received ack"));
    Serial.print(F("Tamanho buff "));
    Serial.println(buff->getQuantidade());
    if (flagKeepALiveSend)
    {
      Serial.print(F("flagKeepALiveSend "));
      flagKeepALiveSend = 0;
      keepALiveCount = 0;
      keepALiveTrigger = 0;
      backup->resetBigEnd();

      forceSendBigEnd = 0; // force use sender bigend
      flagEnvioRapido = 0;
      flagConfV = EvitaEnvioVazio;
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
    else if (flagReenvio) //! flagFalhaBuff
    {
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv); /// desvio ?
      // break;
    }
    else if (flagFalhaBuff && buff->getQuantidade() < 5)
    {
      Serial.print(F("Tamanho buff apos carga via backup "));
      Serial.println(buff->getQuantidade());
      flagConfV = EvitaEnvioVazio; // yflagEnvioRapido
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
    else if (flagConfV)
    {
      // if(flagConfV == 1)
      flagConfV = EvitaEnvioVazio;

      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }

    else if (((auxAtraso >= (sizeBuffer)) && flagEnvioRapido && buff->getQuantidade() == 0) || (auxAtraso > 15 && !bAuxSumFlags)) // p
    {
      carregaBUFF(backup, buff);
      LMIC.rxDelay = 1;
      confirmaTransmitidos(backup, false);
      // O dreno continua mesmo sem ACK: rearma a janela aqui, senao ela fica
      // fechada para sempre depois do primeiro keep-alive resolver.
      armaJanelaConf(auxAtraso);
      // printSet(backup);
      Serial.println(F("**SETCONF** "));
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
    }
    else if (auxAtraso > 0 && flagEnvioRapido && buff->getQuantidade() > 0)
    {
      LMIC.rxDelay = 1;
      // Ramo mais frequente da recuperacao: sem rearmar aqui, nenhuma
      // confirmada sai durante a recuperacao inteira.
      armaJanelaConf(auxAtraso);
      Serial.print(F("Envio rapido inutil"));
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_sendRenv);
    }
    else
    {
      int auxB = buff->getQuantidade();

      if (auxB > 0 && flagThread)
        for (int i = 0; i < auxB; i++) // p
          buff->removeFila();

      Serial.print("Tamanho do buff ");
      Serial.println(buff->getQuantidade());
      flagEnvioRapido = 0;
      flagThread = 0; /*******/
      Serial.println("envio normal Default");
      int schedulerTime = 0;
      schedulerTime = OldSizeBackup == backup->getQuantidade() ? TX_INTERVAL / 4 : 1;
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(schedulerTime), do_send);
    }
  }

  xSemaphoreGiveRecursive(stateMutex);

  Serial.println("*****Delay***");
  Serial.println(LMIC.rxDelay);
  Serial.println("*****Delay***");
  LMIC.rxDelay = 5;
}

void CatCoordGPS()
{
  if (gps.location.isUpdated())
  {
    latu = gps.location.lat();
    lon = gps.location.lng();
  }
  //  if (gps.altitude.isUpdated())

  LatitudeBinary = ((gps.location.lat() + 90) / 180) * 16777215;
  LongitudeBinary = ((gps.location.lng() + 180) / 360) * 16777215;
  
  id++;
  uint16_t AuxInt = id;

  buildPacket_toSD();

  auxCoord[0] = gps.location.lat();
  auxCoord[1] = gps.location.lng();
  auxCoord[2] = gps.altitude.meters();
  auxCoord[3] = id;

  mydata[0] = (LatitudeBinary >> 16) & 0xFF;
  mydata[1] = (LatitudeBinary >> 8) & 0xFF;
  mydata[2] = LatitudeBinary & 0xFF;

  mydata[3] = (LongitudeBinary >> 16) & 0xFF;
  mydata[4] = (LongitudeBinary >> 8) & 0xFF;
  mydata[5] = LongitudeBinary & 0xFF;

  altitudeGps = gps.altitude.meters();
  mydata[6] = (altitudeGps >> 8) & 0xFF;
  mydata[7] = altitudeGps & 0xFF;

  mydata[8] = (AuxInt >> 8) & 0xFF;
  mydata[9] = AuxInt & 0xFF;

  hdopGps = gps.hdop.hdop() * 10;
  mydata[10] = hdopGps & 0xFF;

  satelitesGps = gps.satellites.value() & 0xFF;
  mydata[13] = satelitesGps;

  Serial.println(gps.location.lat(), 5);
  Serial.println(gps.location.lat(), 5);
  Serial.print("Longitude : ");
  Serial.println(gps.location.lng(), 4);
  Serial.print("Satellites: ");
  Serial.println(gps.satellites.value());
  Serial.print("Altitude  : ");
  Serial.println(gps.altitude.feet() / 3.2808);

  int idteste = ((mydata[8] << 8)) + mydata[9];
  Serial.print("ID**&  : ");
  Serial.println(id);
  Serial.print(F("Valor id decode "));
  Serial.println(idteste);
}

void onEvent(ev_t ev)
{
  Serial.print(os_getTime());
  Serial.print(": ");
  switch (ev)
  {
  case EV_JOINING:
    Serial.println(F("EV_JOINING"));
    Serial.println(LMIC.rxDelay);
    LMIC.rxDelay = 5;
    break;
  case EV_JOINED:
    LMIC.rxDelay = 5;
    Serial.println(F("EV_JOINED"));
    {
      if (AtiveInverse)
        Serial.println(F("Ativado modo centopeia"));
      else
        Serial.println(F("Legacy"));

      flagStartProd = 1;
      Serial.println(LMIC.rxDelay);
      u4_t netid = 0;
      devaddr_t devaddr = 0;
      u1_t nwkKey[16];
      u1_t artKey[16];
      LMIC_getSessionKeys(&netid, &devaddr, nwkKey, artKey);
      Serial.print("netid: ");
      Serial.println(netid, DEC);
      Serial.print("devaddr: ");
      Serial.println(devaddr, HEX);
      Serial.print("artKey: ");
      for (int i = 0; i < sizeof(artKey); ++i)
      {
        Serial.print(artKey[i], HEX);
      }
      Serial.println("");
      Serial.print("nwkKey: ");
      for (int i = 0; i < sizeof(nwkKey); ++i)
      {
        Serial.print(nwkKey[i], HEX);
      }
      Serial.println("");
    }
    Serial.println(F("Successful OTAA Join..."));
    // Disable link check validation (automatically enabled
    // during join, but because slow data rates change max TX
    // size, we don't use it in this example.
    LMIC_setLinkCheckMode(0);
    if (linkDead)
    {
      Serial.println(" Volta do link dead");
      linkDead = 0;
      os_setTimedCallback(&sendjob, os_getTime() + sec2osticks(1), do_send);
    }
    break;

  case EV_JOIN_FAILED:
    Serial.println(F("EV_JOIN_FAILED"));
    break;
  case EV_REJOIN_FAILED:
    LMIC.rxDelay = 5;
    Serial.println(F("EV_REJOIN_FAILED"));
    break;
    break;
  case EV_TXCOMPLETE:
    registraTxV2(); // antes de tcc2(): ele agenda o proximo envio
    tcc2();
    LMIC.rxDelay = 5;

    break;
  case EV_LOST_TSYNC:
    Serial.println(F("EV_LOST_TSYNC"));
    break;
  case EV_RESET:
    Serial.println(F("EV_RESET"));
    break;
  case EV_RXCOMPLETE:
    // data received in ping slot
    Serial.println(F("EV_RXCOMPLETE"));
    break;
  case EV_LINK_DEAD:
    Serial.println(F("EV_LINK_DEAD"));
    LMIC.rxDelay = 5;
    linkDead = 1;
    do_send(&sendjob);
    break;
  case EV_LINK_ALIVE:
    Serial.println(F("EV_LINK_ALIVE"));
    break;

  case EV_TXSTART:
    Serial.println(F("EV_TXSTART"));
    break;
  default:
    Serial.print(F("Unknown event: "));
    LMIC.rxDelay = 5;
    Serial.println((unsigned)ev);
    break;
  }
}

void setup()
{
  Serial.begin(SERIAL_BAUND);

  delay(3000);
  setupSD();
  delay(300);

  Serial.println("SD OK");

  stateMutex = xSemaphoreCreateRecursiveMutex(); // protege buff/backup/mydata/flags entre os dois cores
  filaEventos = xQueueCreate(32, sizeof(EventoTx));
  // setupSD() roda antes deste estado existir: se o cartao nao montou, marca
  // a falha aqui para a remontagem comecar ja, sem esperar o join gerar dados.
  cabecalhosGravados = SD.cardType() != CARD_NONE;
  sdFalhou = !cabecalhosGravados;
  filaLinhas = xQueueCreate(16, sizeof(LinhaSD));
  motivoReset = (uint8_t)esp_reset_reason() & 0x0F;
  Serial.print(F("Motivo do reset: "));
  Serial.println(motivoReset);
  // O driver do SD espera o cartao em laco ocupado (ate 0,5-1 s por tentativa,
  // 3 tentativas por setor). Com um cartao que responde pela metade, a
  // tarefaSD prende o core 0 por mais de 5 s, o task watchdog (que vigia o
  // idle do core 0) da panic e o reboot apaga a fila da RAM. Perder o log do
  // SD e melhor que perder o backlog: o watchdog do core 0 fica desligado.
  disableCore0WDT();
  // 12 KB: a tarefaSD faz snprintf com float e o FatFs guarda o nome longo na
  // pilha (CONFIG_FATFS_LFN_STACK); 6 KB nao deixava folga.
  xTaskCreatePinnedToCore(tarefaSD, "tarefaSD", 12288, NULL, 1, NULL, 0);
  xTaskCreatePinnedToCore(loop2, "loop2", 8192, NULL, 1, NULL, 0); // Cria a tarefa "loop2()" com prioridade 1, atribuída ao core 0
  Serial.print(sizeof(node));
  Serial.println(F("Starting"));
  mydata[0] = 0x00;

  // Essa placa usa PMU AXP2101, nao AXP192: um scan I2C + leitura do
  // registrador IC_TYPE (0x03) confirmou 0x4A (AXP2101), nao 0x03/0x41
  // (AXP192/AXP202). A AXP202X_Library so reconhece AXP192/202/173 e sempre
  // falhava aqui, entao o trilho de energia do GPS (ALDO3 no AXP2101) nunca
  // era ligado de fato. Trocado para XPowersLib, que suporta AXP2101, com a
  // mesma sequencia usada nos exemplos oficiais da LilyGo pro T-Beam.
  PMU = new XPowersAXP2101(Wire, 21, 22);
  if (!PMU->init())
  {
    Serial.println("AXP2101 Begin FAIL");
  }
  else
  {
    Serial.println("AXP2101 Begin PASS");
    PMU->setPowerChannelVoltage(XPOWERS_ALDO3, 3300); // GNSS/GPS VDD
    PMU->enablePowerOutput(XPOWERS_ALDO3);
  }
  // O baud rate real do modulo (confirmado por varredura) e
  // 115200, nao os 9600 "de livro" do NEO-6 - com 9600 a UART amostra a
  // transmissao real no timing errado e nunca fecha uma sentenca NMEA valida.
  GPS.begin(115200, SERIAL_8N1, 34, 12);
  Serial.println(F("Starting"));

  double *ptrAuxInsertBackup = new double[4];
  double *ptrAuxInsertBuff = new double[4];

  for (int i = 0; i < 4; i++)
  {
    ptrAuxInsertBackup[i] = 0.0;
    ptrAuxInsertBuff[i] = 0.0;
  }

  // backup e buff precisam de arrays próprios: se compartilhassem o mesmo
  // ponteiro, o primeiro removeFila() (agora que usa delete[] de fato)
  // liberaria a memória enquanto a outra fila ainda a referencia.
  backup->insereFinal(ptrAuxInsertBackup);
  buff->insereFinal(ptrAuxInsertBuff);
  contEnvio++;
  // LMIC init
  os_init();
  // Reset the MAC state. Session and pending data transfers will be discarded.
  LMIC_reset();
  LMIC_setDrTxpow(DR_SF9, TX_POTENCIA_DBM);
  LMIC_selectSubBand(1);                         // ativa um conjunto especifico de canais
  LMIC_setClockError(MAX_CLOCK_ERROR * 1 / 100); // compensação de atrasso no recebimento de janela de donwlink( necessario no otta) configurado para  um erro de 1%

  // Start job (sending automatically starts OTAA too)  
  do_send(&sendjob);
}

void loop()
{

  os_runloop_once();
}

void loop2(void *z)
{

  Serial.printf("\n**loop2() em core: %d /n", xPortGetCoreID()); // Mostra no monitor em qual core o loop2() foi chamado

  unsigned long lastTick = 0;

  while (1)
  {
    // Drenar a serial do GPS a cada volta do loop (sem bloquear em delay(10000)):
    // o NEO-6 manda ~960 bytes/s a 9600 baud e o buffer de RX do HardwareSerial
    // tem só 256 bytes por padrão. Só ler uma vez a cada 10s deixava o buffer
    // estourar em ~250ms e o resto das sentenças NMEA daquele ciclo era
    // descartado/cortado no meio, então o TinyGPS++ raramente fechava um fix
    // válido e gps.location.lat()/lng() ficava travado no último valor
    // decodificado (tipicamente 0.0 antes do primeiro fix real).
    while (GPS.available())
      gps.encode(GPS.read());

    if (millis() - lastTick >= 10000)
    {
      lastTick = millis();

      double *ptrAuxDate;

      Serial.println("!!!!!!!!!!!");
      Serial.print("Memo ");
      Serial.println(heap_caps_get_free_size(MALLOC_CAP_8BIT));
      Serial.println("!!!!!!!!!!!");

      if (flagStartProd)
      {
        //  mydata[0]++;

        // A partir daqui tocamos mydata[]/auxCoord[]/backup/buff/flags, que
        // também são lidos e escritos pela máquina de envio no core 1.
        xSemaphoreTakeRecursive(stateMutex, portMAX_DELAY);

        CatCoordGPS();

        double *ptrAuxInsert = new double[4];

        for (int i = 0; i < 4; i++)
          ptrAuxInsert[i] = auxCoord[i];

        backup->insereFinal(ptrAuxInsert);
        ptrAuxDate = backup->getDado();

        Serial.print(F(" Novo dado TESTE AUX LAT  "));
        Serial.println(ptrAuxDate[0], 5);

        Serial.println(auxCoord[0], 5);

        Serial.print(F(" Novo dado TESTE AUX LAT  "));

        Serial.print(backup->getQuantidade());
        Serial.println(F(" Tamanho backup"));
        Serial.print(backup->getQuantidadeConfima());
        Serial.println(F(" Confirmados"));

        Serial.print(F(" Novo dado gerado"));
        Serial.println(mydata[0]);

        if (buff->getQuantidade() <= 4 && !flagThread)
        {
          double *ptrAuxInsert = new double[4];
          for (int i = 0; i < 4; i++)
            ptrAuxInsert[i] = auxCoord[i];

          buff->insereFinal(ptrAuxInsert);
          Serial.println(F(" Tamanho buff "));
          Serial.print(buff->getQuantidade());
          contEnvio++;
        }
        else if (buff->getQuantidade() > 10)
        {
          int auxB = buff->getQuantidade();

          for (int i = 0; i < auxB; i++) // p
            buff->removeFila();
          flagConfV = EvitaEnvioVazio;
          flagThread = 1;
          contEnvio = 0;
          Serial.println(F(" Caso extremo "));
        }
        xSemaphoreGiveRecursive(stateMutex);
      }
    }

    gpsComFix = gps.location.isValid() && gps.location.age() < 3000;
    delay(5);
  }
}
