# Comparação dos testes de campo

7 testes em 2 coletas. Gerado por `analise/catalogo.py comparar`; não edite à mão.

| teste | data | firmware | sem cobertura | entrega | entrega sem cobertura | atraso mediano | dreno ÷ apagão | pulados / pendentes | airtime |
|---|---|---|---|---|---|---|---|---|---|
| [C01](fichas/C01.md) | 2026-10-26 20:21 | ttgo-t-beam | 379 s | 80,5% | 89,5% | 9,4 min | 1.46 | 11 / 11 | 26.5 s |
| [C02](fichas/C02.md) | 2026-10-26 20:41 | ttgo-t-beam | 377 s | 91,8% | 97,4% | 8,2 min | 1.24 | 3 / 6 | 31.7 s |
| [C03](fichas/C03.md) | 2026-10-30 17:02 | ttgo-t-beam | 432 s | 77,9% | 90,7% | 9,8 min | 1.43 | 10 / 20 | 35.7 s |
| [C04](fichas/C04.md) | 2026-10-30 17:25 | ttgo-t-beam | 384 s | 73,6% | 84,2% | 8,7 min | 1.4 | 14 / 18 | 32.8 s |
| [C05](fichas/C05.md) | 2026-10-30 17:47 | ttgo-t-beam | 373 s | 66,2% | 83,8% | 8,8 min | 1.51 | 6 / 40 | 32.2 s |
| [C06](fichas/C06.md) | 2026-10-30 18:10 | ttgo-t-beam | 373 s | 81,1% | 94,6% | 9,2 min | 1.64 | 8 / 17 | 36.9 s |
| [C07](fichas/C07.md) | 2026-10-30 18:32 | ttgo-t-beam | 364 s | 73,9% | 86,1% | 8,9 min | 1.46 | 24 / 11 | 35.0 s |

## Como ler

- **Entrega sem cobertura** é a métrica central: fração dos pontos gerados sem sinal que chegaram à TTN.
- **Dreno ÷ apagão** normaliza o tempo de recuperação pela duração da falta de sinal, permitindo comparar testes com apagões de tamanhos diferentes. Abaixo de 1, a fila esvazia mais rápido do que encheu.
- **Pulados** são perda real; **pendentes** ainda estavam na fila quando a placa foi desligada (o teste acabou antes do dreno).
- **Airtime** acima de 30 s num dia estoura a cota da TTN comunitária (some os testes do dia).
- Compare testes com o mesmo firmware; a coluna diz qual env estava gravado.

## Figuras

![comparacao_testes](fig/comparacao_testes.png)
