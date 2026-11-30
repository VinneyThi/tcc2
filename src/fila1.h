#ifndef FILA_H_INCLUDED
#define FILA_H_INCLUDED

#include <lmic.h>
#include <hal/hal.h>
#include <SPI.h>
#include <stdlib.h>

// ---------------------------------------------------------------------------
// FIX_CONFIRMACAO_HONESTA fica AQUI, e nao no main.cpp, porque a correcao mexe
// na classe fila: os dois arquivos de traducao precisam ver o MESMO valor.
// Sobrescreva por -D no platformio.ini (o env ttgo-t-beam-original faz isso).
//
// Problema que resolve: posConfirmada acumulava dois papeis incompativeis --
//   (a) "ate aqui esta confirmado entregue", usado por liberarConfirmados() e
//       por getQuantidadeConfima() (que alimenta o auxAtraso); e
//   (b) o CURSOR DE LEITURA do proximo lote, porque carregaBUFF() ->
//       LoadBuffLowEnd/LoadBuffBigEnd leem a partir de ptrConfirmado.
//
// Os dois papeis precisam andar de forma independente: se o cursor de leitura
// so avancasse com ACK, a recuperacao recarregaria o mesmo lote para sempre.
// Aqui eles ficam em ponteiros SEPARADOS:
//   ptrConfirmado / posConfirmada -> cursor de leitura, avanca por lote lido
//                                    (comportamento original preservado)
//   ptrEntregue   / posEntregue   -> entrega confirmada, avanca SO com ACK real
//                                    e SO pelo numero de pontos transmitidos
// ---------------------------------------------------------------------------
#ifndef FIX_CONFIRMACAO_HONESTA
#define FIX_CONFIRMACAO_HONESTA 1
#endif

// Teto de pontos transmitidos e ainda nao confirmados que a fila retem para uma
// eventual re-varredura. Acima disso os mais antigos sao abandonados, senao um
// link ruim prolongado faria o backup crescer sem limite. ~64 B por ponto, entao
// 2000 pontos ~= 128 KB de um heap de ~4,4 MB.
#define LIMITE_GAP_NAO_ENTREGUE 2000
class node
{
  public:
    node();
    ~node();
    int insereDado(double *);
    int excluiDado(void *);
    int atualizaPTR(void *);
    int atualizaPTRAnt(void *);
    double * getDado();
    void* getPtrProx();
    void* getPtrAnt();
    void SetPos(int pos);
    int getPos();

    private:
      double *ptrDado;
      void *ptrProxNode;
      void *ptrAntNode;
      int pos;

};


class fila
{
  public:
    fila();
    ~fila();
    void* criaFila();
    int insereFinal(double *ptrDado);
    int removeFila();
    int getQuantidade();
    int getPos();
    int getQuantidadeConfima();
    void setPTRconfirmado(int );
    void setPTRconfirmadoMod(int);

    // --- entrega confirmada (separada do cursor de leitura) ---------------
    // Avanca o ponteiro de entregues em qtn posicoes, nunca passando do cursor
    // de leitura: nao se pode confirmar a entrega do que ainda nao foi lido.
    void confirmaEntrega(int qtn);
    int getQuantidadeEntregue();
    // Pontos ja gerados que ainda nao tiveram entrega confirmada.
    int getGapNaoEntregue();
    // Posicao atual do cursor de leitura, para detectar quando ele nao avancou.
    int getPosConfirmada();
    // Rebobina o cursor de leitura de volta para o ultimo ponto confirmado
    // entregue, para uma segunda varredura do que ficou sem confirmacao.
    // Retorna true se rebobinou de fato.
    bool rebobinaCursorParaEntregue();

    double * getDadoPosConf(int pos);
    double * getDado();
    double * getDadoFinal();
    double * getDadoConf();
    double * getDadoConfBigEnd();
    double * getDadoPosConfBigEnd(int pos);
    int getStartPosConfBigEnd();
    void resetBigEnd();
    node* criaNode();
    int liberarConfirmados();

      private:
      int quantidadeNode;
      int posConfirmada;    // CURSOR DE LEITURA (ver comentario no topo)
      int posEntregue;      // entrega confirmada por ACK
      node *ptrEntregue;
      int posConfirmadaBigEnd;
      int posStartBigEndConf;
      node *ptrInicio;
      node *ptrFinal;
      node *ptrConfirmado;
      node *ptrConfirmadoBigEnd;
};




#endif // FILA_H_INCLUDED
