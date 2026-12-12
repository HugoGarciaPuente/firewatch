# Baseline de predicción de incendios a 24 h

Unidad: **provincia-día**. Etiqueta: incendio confirmado EFFIS de **≥ 10 ha** iniciado ese día en la provincia.

## Dataset

| Split | Fechas | Filas | Positivos | Tasa |
|---|---|---:|---:|---:|
| train | 2017-01-04 .. 2024-12-31 | 151,788 | 2,080 | 1.37 % |
| validation | 2025-01-01 .. 2025-12-31 | 18,980 | 444 | 2.34 % |
| test | 2026-01-01 .. 2026-10-25 | 15,496 | 499 | 3.22 % |

HGB: 250 iteraciones, `learning_rate=0.03`, `max_leaf_nodes=15`, `min_samples_leaf=50`, `l2_regularization=1.0`. La calibración isotónica se ajusta en validación 2025, nunca en test.

Variables: meteorología del día (reanálisis ERA5 como proxy de la previsión), lags y acumulados de los días previos, estacionalidad, provincia y los seis índices del sistema canadiense FWI (FFMC, DMC, DC, ISI, BUI, FWI), reiniciados cada 1 de enero para que la inferencia calcule exactamente lo mismo.

## Validación 2025 (donde se eligen variables y se calibra)

| Modelo | PR-AUC | Brier | P@5/día |
|---|---:|---:|---:|
| Climatología | 0.1479 | 0.0214 | 0.1238 |
| Regresión logística | 0.2258 | 0.0205 | 0.0970 |
| HistGradientBoosting | 0.2916 | 0.0199 | 0.1178 |
| HGB calibrado | 0.2826 | 0.0189 | 0.1216 |

## Test 2026 (todas las estaciones)

| Modelo | PR-AUC | ROC-AUC | Brier | ECE | P@1/día | P@3/día | P@5/día | P@10/día |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Climatología | 0.1628 | 0.8058 | 0.0293 | 0.0165 | 0.1779 | 0.1577 | 0.1289 | 0.0940 |
| Regresión logística | 0.2010 | 0.8548 | 0.0286 | 0.0139 | 0.1510 | 0.1376 | 0.1154 | 0.0950 |
| Logística calibrada | 0.1890 | 0.8542 | 0.0285 | 0.0052 | 0.1577 | 0.1320 | 0.1195 | 0.0953 |
| HistGradientBoosting | 0.2701 | 0.8706 | 0.0275 | 0.0154 | 0.1644 | 0.1588 | 0.1416 | 0.1023 |
| HGB calibrado | 0.2461 | 0.8692 | 0.0272 | 0.0068 | 0.1678 | 0.1566 | 0.1416 | 0.1017 |

## Temporada mayo-octubre

| Modelo | PR-AUC | Brier | ECE | P@5/día |
|---|---:|---:|---:|---:|
| Climatología | 0.0821 | 0.0356 | 0.0230 | 0.0921 |
| Regresión logística | 0.1107 | 0.0351 | 0.0190 | 0.0876 |
| Logística calibrada | 0.1050 | 0.0354 | 0.0117 | 0.0944 |
| HistGradientBoosting | 0.1295 | 0.0347 | 0.0196 | 0.1101 |
| HGB calibrado | 0.1230 | 0.0345 | 0.0090 | 0.1124 |

## PR-AUC por año (test)

| Modelo | 2025 (validación) | 2026 (test) |
|---|---:|---:|
| Climatología | 0.1479 | 0.1628 |
| Regresión logística | 0.2258 | 0.2010 |
| HistGradientBoosting | 0.2916 | 0.2701 |

## Lift frente a climatología (test)

| Modelo | PR-AUC | P@5/día |
|---|---:|---:|
| Regresión logística | 1.235 | 0.896 |
| HistGradientBoosting | 1.659 | 1.099 |

## Variables más importantes (HGB, validación 2025)

| Variable | Importancia |
|---|---:|
| `latitude` | 0.1752 |
| `longitude` | 0.1080 |
| `fwi` | 0.0585 |
| `precip_sum_7` | 0.0509 |
| `doy_cos` | 0.0422 |
| `dmc` | 0.0382 |
| `rh_min_lag1` | 0.0324 |
| `days_since_rain` | 0.0206 |
| `ffmc` | 0.0202 |
| `month` | 0.0163 |

Latitud y longitud dominan porque codifican la geografía provincial (qué provincias arden más), no porque el modelo sea puramente espacial: después aparecen la lluvia acumulada, el VPD, el mes y los días sin lluvia.

## Notas

- La meteorología del día D se usa como proxy de la previsión disponible la víspera; la evaluación histórica usa reanálisis ERA5, no una previsión archivada. El resultado es optimista si la previsión real es peor.
- Los lags, la lluvia acumulada y `days_since_rain` usan solo días anteriores al objetivo.
- El test 2026 no se ha usado para ajustar hiperparámetros ni calibración.
- La tasa positiva de test (3.22 %) no es la de entrenamiento (1.37 %): 2026 fue un año de más incendios y los valores absolutos no se trasladan a un año medio.
