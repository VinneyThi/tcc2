#include "fila1.h"
#include <stdlib.h>

#include <lmic.h>
#include <hal/hal.h>
#include <SPI.h>

node::node()
{
  this->ptrDado = NULL;
  this->ptrProxNode = NULL;
  this->ptrAntNode = NULL;
  this->pos = 0;
}

node::~node()
{
  delete[] this->ptrDado;
}

void node::SetPos(int pos)
{
  this->pos = pos;
}

int node::getPos()
{
  return this->pos;
}

double *node::getDado()
{

  return this->ptrDado;
}
void *node::getPtrProx()
{
  return this->ptrProxNode;
}
void *node::getPtrAnt()
{
  return this->ptrAntNode;
}
int node::insereDado(double *ptrDado)
{
  if (!ptrDado)
    return -1;

  this->ptrDado = ptrDado;
  return 1;
}
int node::atualizaPTR(void *ptrProx)
{
  if (!ptrProx)
    return -1;
  this->ptrProxNode = ptrProx;

  return 1;
}

int node::atualizaPTRAnt(void *ptrAnt)
{

  if (!ptrAnt)
    return -1;

  this->ptrAntNode = ptrAnt;
  return 1;
}

fila::fila()
{
  this->quantidadeNode = 0;
  this->posConfirmada = 0;
  this->posStartBigEndConf = 0;
  this->posConfirmadaBigEnd = 0;
  this->ptrFinal = NULL;
  this->ptrInicio = NULL;
  this->ptrConfirmado = NULL;
  this->ptrConfirmadoBigEnd = NULL;
  this->posEntregue = -1;
  this->ptrEntregue = NULL;
}
fila::~fila()
{
  delete ptrInicio;
  delete ptrFinal;
  delete ptrConfirmado;
  delete ptrConfirmadoBigEnd;
}
node *fila::criaNode()
{
  node *ptrAux = new node();
  if (!ptrAux)
    return NULL;
  return ptrAux;
}

double *fila::getDado()
{
  if (!this->quantidadeNode)
    return NULL;
  return this->ptrInicio->getDado();
}

double *fila::getDadoFinal()
{
  if (!this->quantidadeNode)
    return NULL;
  return this->ptrFinal->getDado();
}
int fila::getPos()
{
  return this->ptrInicio->getPos();
}

int fila::getQuantidade()
{
  int aux;
  aux = this->quantidadeNode;
  return aux;
}
int fila::insereFinal(double *ptrDado)
{
  node *ptrAuxNode = criaNode();

  if (!ptrDado || !ptrAuxNode)
    return -1;

  ptrAuxNode->insereDado(ptrDado);
  ptrAuxNode->SetPos(this->quantidadeNode);

  if (this->quantidadeNode == 0)
  {

    this->ptrInicio = ptrAuxNode;
    this->ptrFinal = ptrAuxNode;
    this->ptrConfirmado = ptrAuxNode;
    this->quantidadeNode++;
  }
  else
  {
    this->ptrFinal->atualizaPTR(ptrAuxNode);
    ptrAuxNode->atualizaPTRAnt(this->ptrFinal);
    this->ptrFinal = ptrAuxNode;
    this->quantidadeNode++;
  }

  if (!this->posStartBigEndConf)
    this->ptrConfirmadoBigEnd = this->ptrFinal;

  return 1;
}
int fila::removeFila()
{
  if (!this->quantidadeNode)
    return -1;
  if (this->quantidadeNode == 1)
  {
    delete this->ptrFinal;
    this->ptrFinal = NULL;
    this->ptrInicio = NULL;
    this->ptrConfirmado = NULL;
    this->quantidadeNode = 0;
    return 1;
  }
  node *ptrAux;
  ptrAux = (node *)this->ptrInicio->getPtrProx();
  delete this->ptrInicio;
  ptrAux->atualizaPTR(NULL);
  this->ptrInicio = ptrAux;
  ptrAux = NULL;
  this->quantidadeNode--;

  return 1;
}

void fila::setPTRconfirmado(int qtnConfirmado)
{

  if (this->posConfirmada + qtnConfirmado > this->quantidadeNode - 1)
    return;

  if (!this->ptrConfirmado)
  {
    node *ptrAux = this->ptrInicio;
    int contAux = 0;
    while (contAux < qtnConfirmado - 1)
    {
      if (!ptrAux)
        return;
      ptrAux = (node *)ptrAux->getPtrProx();
      contAux++;
    }
    this->ptrConfirmado = ptrAux;
    this->posConfirmada = qtnConfirmado - 1;
  }
  else
  {
    node *ptrAux = this->ptrConfirmado;
    int contAux = 0;
    int sizeAux = 0;

    sizeAux = qtnConfirmado + this->posConfirmada <= this->getQuantidade() ? qtnConfirmado : qtnConfirmado - 1;
    while (contAux < sizeAux)
    {
      if (!ptrAux)
        return;
      ptrAux = (node *)ptrAux->getPtrProx();
      contAux++;
    }

    if (qtnConfirmado != 5 && ptrAux->getPos() >= this->posStartBigEndConf)
    {
      this->ptrConfirmado = this->ptrConfirmadoBigEnd;
      this->posConfirmada = this->ptrConfirmadoBigEnd->getPos();
      this->ptrConfirmadoBigEnd = this->ptrFinal;
      this->posConfirmadaBigEnd = 0;
      return;
    }
    this->ptrConfirmado = ptrAux;
    this->posConfirmada = this->posConfirmada + qtnConfirmado;
  }
}

void fila::setPTRconfirmadoMod(int qtnConfirmado)
{
  if (!this->posConfirmadaBigEnd)
    posStartBigEndConf = this->ptrConfirmadoBigEnd->getPos();
  // Caso esteja no final da lista
  if (this->posConfirmadaBigEnd + qtnConfirmado > this->quantidadeNode - 1)
    this->posConfirmadaBigEnd = this->quantidadeNode - 1;
  else
    this->posConfirmadaBigEnd = this->posConfirmadaBigEnd + qtnConfirmado;

  int contAux = 0;
  node *ptrAux = this->ptrConfirmadoBigEnd;
  // Caminha n posições para setar o confimadoBig
  while (contAux < qtnConfirmado)
  {
    if (!ptrAux || !(ptrAux->getPtrProx()))
      break;
    ptrAux = (node *)ptrAux->getPtrProx();
    contAux++;
  }
  this->ptrConfirmadoBigEnd = ptrAux;
}

double *fila::getDadoConf()
{
  if (!this->quantidadeNode)
    return NULL;
  return this->ptrConfirmado->getDado();
}
int fila::getQuantidadeConfima()
{
#if FIX_CONFIRMACAO_HONESTA
  // Passa a refletir ENTREGA CONFIRMADA, nao a posicao do cursor de leitura.
  // E daqui que sai o auxAtraso do main.cpp: com o cursor, ele zerava assim que
  // um lote era lido; com o entregue, ele so cai quando algo chega de fato.
  return this->posEntregue + 1;
#else
  int aux;
  aux = this->posConfirmada + 1;
  return aux;
#endif
}

void fila::confirmaEntrega(int qtn)
{
  if (qtn <= 0)
    return;

  // Nunca passa do cursor de leitura: confirmar entrega de um ponto que ainda
  // nao foi lido (logo, nem transmitido) seria repetir o bug original.
  int alvo = this->posEntregue + qtn;
  if (alvo > this->posConfirmada)
    alvo = this->posConfirmada;
  if (alvo <= this->posEntregue)
    return;

  node *ptrAux = this->ptrEntregue
                     ? (node *)this->ptrEntregue->getPtrProx()
                     : this->ptrInicio;
  while (ptrAux && ptrAux->getPos() <= alvo)
  {
    this->ptrEntregue = ptrAux;
    this->posEntregue = ptrAux->getPos();
    if (this->posEntregue >= alvo)
      break;
    ptrAux = (node *)ptrAux->getPtrProx();
  }
}

int fila::getQuantidadeEntregue()
{
  return this->posEntregue + 1;
}

int fila::getGapNaoEntregue()
{
  int gap = this->quantidadeNode - (this->posEntregue + 1);
  return gap < 0 ? 0 : gap;
}

int fila::getPosConfirmada()
{
  return this->posConfirmada;
}

bool fila::rebobinaCursorParaEntregue()
{
  // So faz sentido rebobinar se o cursor esta a frente do que foi entregue.
  if (this->posConfirmada <= this->posEntregue)
    return false;

  this->ptrConfirmado = this->ptrEntregue;
  this->posConfirmada = this->posEntregue;
  return true;
}

double *fila::getDadoConfBigEnd()
{
  if (!this->quantidadeNode)
    return NULL;
  return this->ptrConfirmadoBigEnd->getDado();
}

double *fila::getDadoPosConf(int pos)
{
  if (!this->ptrConfirmado)
    return NULL;

  node *ptrAux = this->ptrConfirmado;
  int contAux = 0;

  while ((contAux < pos) && ((this->posConfirmada + contAux) < this->quantidadeNode - 1))
  {

    if (!ptrAux->getPtrProx())
      return ptrAux->getDado();

    ptrAux = (node *)ptrAux->getPtrProx();
    if (!ptrAux)
      return this->ptrInicio->getDado();
    contAux++;
  }
  return ptrAux->getDado();
}

double *fila::getDadoPosConfBigEnd(int pos)
{
  if (!this->ptrConfirmadoBigEnd)
    return NULL;

  node *ptrAux = this->ptrConfirmadoBigEnd;
  int contAux = 0;
  while ((contAux < pos))
  {
    if (!ptrAux)
      return NULL;

    ptrAux = (node *)ptrAux->getPtrAnt();
    contAux++;
  }
  if (!ptrAux)
    return NULL;
  return ptrAux->getDado();
}

int fila::getStartPosConfBigEnd()
{
  return this->posStartBigEndConf;
}

void fila::resetBigEnd(){
  this->posConfirmadaBigEnd = 0;
  this->ptrConfirmadoBigEnd = this->ptrFinal;
}

// Libera a memoria dos nodes mais antigos que ja foram confirmados por
// TODOS os mecanismos que ainda podem le-los.
//
// A versao anterior parava (por IDENTIDADE de ponteiro) assim que ptrInicio
// alcancava ptrConfirmado, ptrConfirmadoBigEnd ou ptrFinal - o que parece
// seguro, mas nao e: getDadoPosConfBigEnd() anda PARA TRAS a partir de
// ptrConfirmadoBigEnd (via getPtrAnt(), chamado por LoadBuffBigEnd em
// main.cpp com pos=0 e pos=1) para reenviar os pontos mais antigos da
// janela BigEnd. O avanco "padrao" de ptrConfirmado (setPTRconfirmado(5),
// fora do modo flagEnvioRapido) NAO e limitado por posStartBigEndConf - so
// o avanco do modo rapido (qtnConfirmado==3, ver abaixo) tem essa checagem
// - entao ptrConfirmado pode ultrapassar a posicao de ptrConfirmadoBigEnd
// sempre que um ciclo BigEnd fica parado no meio (flagEnvioRapido volta a
// 0 sem ptrConfirmadoBigEnd ter chegado ao fim - acontece em tcc2(), no
// ramo de ACK com flagKeepALiveSend que zera flagEnvioRapido sem chamar
// resetBigEnd()). Quando isso acontece, ptrConfirmadoBigEnd passa a ser o
// ponteiro mais atrasado; o loop antigo parava exatamente nele, mas ja
// tinha apagado o node imediatamente anterior - exatamente o que
// getDadoPosConfBigEnd(1) tenta ler em seguida. Isso liberava memoria
// ainda em uso (use-after-free / heap corrompido), travando o ESP32 antes
// de qualquer envio LoRa.
//
// posStartBigEndConf marca o inicio da janela BigEnd ainda legivel para
// tras (setPTRconfirmadoMod so avanca ptrConfirmadoBigEnd PARA FRENTE a
// partir dele), entao usa-lo como piso extra - alem das posicoes atuais de
// ptrConfirmado e ptrConfirmadoBigEnd - garante que nunca apagamos nada
// que uma leitura para tras a partir de ptrConfirmadoBigEnd ainda possa
// alcancar, nao importa qual dos dois ponteiros de confirmacao esta mais
// atrasado no momento.
//
// quantidadeNode NAO e decrementado aqui: o resto do codigo usa
// getQuantidade() como "total de pontos gerados" (para calcular o atraso
// contra getQuantidadeConfima()), nao como contagem de nodes vivos - so a
// memoria fisica dos nodes ja mortos e liberada.
int fila::liberarConfirmados()
{
  int liberados = 0;

  int posLimite = this->posStartBigEndConf;
  if (this->ptrConfirmado && this->ptrConfirmado->getPos() < posLimite)
    posLimite = this->ptrConfirmado->getPos();
  if (this->ptrConfirmadoBigEnd && this->ptrConfirmadoBigEnd->getPos() < posLimite)
    posLimite = this->ptrConfirmadoBigEnd->getPos();

#if FIX_CONFIRMACAO_HONESTA
  // Nao libera o que ainda nao teve entrega confirmada: rebobinaCursorParaEntregue()
  // pode precisar desses pontos para uma segunda varredura.
  //
  // A excecao e o teto: se o gap passar de LIMITE_GAP_NAO_ENTREGUE, os mais
  // antigos sao abandonados e o piso volta a ser o do cursor. Sem isso, um link
  // ruim prolongado faria o backup crescer sem limite (ele nao tem teto proprio).
  if (this->getGapNaoEntregue() <= LIMITE_GAP_NAO_ENTREGUE)
  {
    int posEnt = this->ptrEntregue ? this->ptrEntregue->getPos() : 0;
    if (posEnt < posLimite)
      posLimite = posEnt;
  }
#endif

  while (this->ptrInicio &&
         this->ptrInicio != this->ptrFinal &&
         this->ptrInicio->getPos() < posLimite)
  {
    node *ptrProx = (node *)this->ptrInicio->getPtrProx();
    delete this->ptrInicio;
    this->ptrInicio = ptrProx;
    liberados++;
  }
  return liberados;
}
