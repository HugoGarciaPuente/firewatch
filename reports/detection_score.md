# Score de riesgo de los focos

Probabilidad de que un foco de FIRMS forme parte de un incendio forestal confirmado
por EFFIS de **≥ 10 ha**. Generado por `python -m firewatch.ml.detection`;
no se edita a mano.

## Datos

- Focos con etiqueta completa (hasta 2026-11-26): 18,180; con FRP: 5,370.
- Entrenamiento: focos con FRP anteriores a 2026-10-01 (3,629 filas, 2026-06-03..2026-09-30).
- Validación: focos con FRP de 2026-10-01 a 2027-01-01 (excluido).
- Etiqueta: EFFIS >= 10 ha, firedate-1..+14 d; radio = 1,5 km + 1,5 × radio equivalente del área.

## Validación (periodo posterior al entrenamiento)

| Score | Filas | Tasa positiva | ROC-AUC | PR-AUC | Brier | ECE |
|---|---:|---:|---:|---:|---:|---:|
| Modelo nuevo | 1,741 | 2.6% | 0.832 | 0.088 | 0.0612 | 0.0972 |
| Score anterior (brillo+sequedad+viento) | 1,741 | 2.6% | 0.832 | 0.088 | 0.0612 | 0.0972 |
| Solo FRP | 1,741 | 2.6% | 0.631 | 0.080 | — | — |
| Solo tamaño del grupo | 1,741 | 2.6% | 0.721 | 0.057 | — | — |

Brier y ECE solo tienen sentido para scores que pretenden ser probabilidades;
FRP y tamaño del grupo se listan para ver cuánto aporta cada señal por separado.

## Coeficientes (variables estandarizadas)

| Variable | Coeficiente |
|---|---:|
| log(focos en 2 km ese día) | +1.941 |
| log(1 + días con focos en 500 m, 60 previos) | -1.421 |
| log(1 + FRP) | +0.787 |
| paso nocturno | +0.577 |

El viento y la humedad del combustible fino se probaron como variables y no
mejoraban la validación; quedan como contexto del foco, fuera del score.

## Calibración por mes (focos con FRP)

| Mes | Focos | Tasa observada | Probabilidad media |
|---|---:|---:|---:|
| 2026-06 | 1,618 | 46.9% | 46.0% |
| 2026-07 | 505 | 66.5% | 64.2% |
| 2026-09 | 1,506 | 26.6% | 28.3% |
| 2026-10 | 1,101 | 3.3% | 15.6% |
| 2026-11 | 640 | 1.4% | 6.6% |

La probabilidad está calibrada en campaña (junio-septiembre). En otoño la tasa real
cae por debajo y el modelo la sobreestima: ordena bien, pero su valor absoluto
fuera de campaña es una cota superior. Corregirlo exige más de una temporada.

## Qué significa cada nivel (todos los focos etiquetados)

| Nivel | Focos | Tasa observada | Probabilidad media |
|---|---:|---:|---:|
| Bajo | 5,114 | 15.1% | 6.3% |
| Moderado | 1,436 | 58.8% | 37.0% |
| Alto | 2,258 | 86.0% | 63.7% |
| Extremo | 9,372 | 95.5% | 89.8% |

Incluye julio y agosto (sin FRP, imputado): son los grandes incendios de la campaña y
por eso dominan el nivel extremo.

## Fuentes persistentes

1,340 focos aparecen en un sitio con focos en ≥ 10 de los 60 días
anteriores; de ellos son incendio confirmado el 0.0%.
Son industrias, antorchas o vertederos: el modelo los lleva a riesgo bajo.

## Limitaciones

- EFFIS publica el centroide y la superficie, no el perímetro: la etiqueta es una
  aproximación espacial y algunos focos del borde de un incendio grande quedan fuera.
- Julio y agosto de 2026 no tienen FRP guardado; en esas filas el modelo usa la mediana.
- El tamaño del grupo crece con cada paso del satélite: un foco recién llegado puede
  subir de riesgo cuando aparecen sus vecinos. El procesador lo recalcula en cada lote.
