"""Índices del sistema canadiense de peligro meteorológico de incendios (FWI).

Ecuaciones de Van Wagner (1987), las mismas del paquete de referencia ``cffdrs``
y del EFFIS para su pronóstico de peligro en Europa:

- FFMC: humedad del combustible fino (hojarasca), memoria de horas.
- DMC: humedad de la capa de materia orgánica, memoria de semanas.
- DC: sequía profunda, memoria de meses.
- ISI: velocidad de propagación inicial (FFMC + viento).
- BUI: combustible disponible (DMC + DC).
- FWI: intensidad del frente (ISI + BUI).

El estándar pide temperatura, humedad y viento a mediodía y la lluvia de 24 h.
Aquí entran la máxima diaria, la humedad mínima y el viento máximo: es la
aproximación habitual con datos diarios y da valores algo más altos. Lo que
importa para el modelo es que entrenamiento e inferencia usen la misma.

Los códigos son acumulativos: el valor de hoy depende del de ayer. Por eso se
calculan sobre la serie continua de cada provincia, arrancando con los valores
de inicio del estándar (FFMC 85, DMC 6, DC 15).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Factores de duración del día por mes (latitudes > 30° N), tablas del estándar.
_DMC_DAY_LENGTH = (6.5, 7.5, 9.0, 12.8, 13.9, 13.9, 12.4, 10.9, 9.4, 8.0, 7.0, 6.0)
_DC_DAY_LENGTH = (-1.6, -1.6, -1.6, 0.9, 3.8, 5.8, 6.4, 5.0, 2.4, 0.4, -1.6, -1.6)

FFMC_START = 85.0
DMC_START = 6.0
DC_START = 15.0

FWI_COLUMNS = ("ffmc", "dmc", "dc", "isi", "bui", "fwi")


def ffmc(previous: float, temp: float, rh: float, wind: float, rain: float) -> float:
    rh = min(100.0, max(0.0, rh))
    mo = 147.2 * (101.0 - previous) / (59.5 + previous)
    if rain > 0.5:
        rf = rain - 0.5
        wet = 42.5 * rf * math.exp(-100.0 / (251.0 - mo)) * (1.0 - math.exp(-6.93 / rf))
        if mo > 150.0:
            wet += 0.0015 * (mo - 150.0) ** 2 * math.sqrt(rf)
        mo = min(250.0, mo + wet)

    ed = (
        0.942 * rh**0.679
        + 11.0 * math.exp((rh - 100.0) / 10.0)
        + 0.18 * (21.1 - temp) * (1.0 - math.exp(-0.115 * rh))
    )
    if mo > ed:
        ko = 0.424 * (1.0 - (rh / 100.0) ** 1.7) + 0.0694 * math.sqrt(wind) * (
            1.0 - (rh / 100.0) ** 8
        )
        kd = ko * 0.581 * math.exp(0.0365 * temp)
        m = ed + (mo - ed) * 10.0 ** (-kd)
    else:
        ew = (
            0.618 * rh**0.753
            + 10.0 * math.exp((rh - 100.0) / 10.0)
            + 0.18 * (21.1 - temp) * (1.0 - math.exp(-0.115 * rh))
        )
        if mo < ew:
            k1 = 0.424 * (1.0 - ((100.0 - rh) / 100.0) ** 1.7) + 0.0694 * math.sqrt(
                wind
            ) * (1.0 - ((100.0 - rh) / 100.0) ** 8)
            kw = k1 * 0.581 * math.exp(0.0365 * temp)
            m = ew - (ew - mo) * 10.0 ** (-kw)
        else:
            m = mo
    return min(101.0, max(0.0, 59.5 * (250.0 - m) / (147.2 + m)))


def dmc(previous: float, temp: float, rh: float, rain: float, month: int) -> float:
    rh = min(100.0, max(0.0, rh))
    if rain > 1.5:
        rw = 0.92 * rain - 1.27
        wmi = 20.0 + math.exp(5.6348 - previous / 43.43)
        if previous <= 33.0:
            b = 100.0 / (0.5 + 0.3 * previous)
        elif previous <= 65.0:
            b = 14.0 - 1.3 * math.log(previous)
        else:
            b = 6.2 * math.log(previous) - 17.2
        wmr = wmi + 1000.0 * rw / (48.77 + b * rw)
        base = max(0.0, 43.43 * (5.6348 - math.log(wmr - 20.0)))
    else:
        base = previous
    drying = 0.0
    if temp > -1.1:
        drying = 1.894 * (temp + 1.1) * (100.0 - rh) * _DMC_DAY_LENGTH[month - 1] * 1e-4
    return max(0.0, base + drying)


def dc(previous: float, temp: float, rain: float, month: int) -> float:
    if rain > 2.8:
        rd = 0.83 * rain - 1.27
        qo = 800.0 * math.exp(-previous / 400.0)
        qr = qo + 3.937 * rd
        base = max(0.0, 400.0 * math.log(800.0 / qr))
    else:
        base = previous
    potential = (0.36 * (max(temp, -2.8) + 2.8) + _DC_DAY_LENGTH[month - 1]) / 2.0
    return max(0.0, base + max(0.0, potential))


def isi(ffmc_value: float, wind: float) -> float:
    fm = 147.2 * (101.0 - ffmc_value) / (59.5 + ffmc_value)
    spread = 19.115 * math.exp(-0.1386 * fm) * (1.0 + fm**5.31 / 4.93e7)
    return spread * math.exp(0.05039 * wind)


def bui(dmc_value: float, dc_value: float) -> float:
    if dmc_value == 0.0 and dc_value == 0.0:
        return 0.0
    if dmc_value <= 0.4 * dc_value:
        value = 0.8 * dc_value * dmc_value / (dmc_value + 0.4 * dc_value)
    else:
        value = dmc_value - (1.0 - 0.8 * dc_value / (dmc_value + 0.4 * dc_value)) * (
            0.92 + (0.0114 * dmc_value) ** 1.7
        )
    return max(0.0, value)


def fwi(isi_value: float, bui_value: float) -> float:
    if bui_value <= 80.0:
        bb = 0.1 * isi_value * (0.626 * bui_value**0.809 + 2.0)
    else:
        bb = 0.1 * isi_value * (1000.0 / (25.0 + 108.64 * math.exp(-0.023 * bui_value)))
    if bb <= 1.0:
        return bb
    return math.exp(2.72 * (0.434 * math.log(bb)) ** 0.647)


@dataclass
class FwiState:
    """Los tres códigos con memoria; ISI, BUI y FWI se derivan cada día."""

    ffmc: float = FFMC_START
    dmc: float = DMC_START
    dc: float = DC_START

    def step(self, temp: float, rh: float, wind: float, rain: float, month: int) -> dict:
        rain = max(0.0, rain)
        wind = max(0.0, wind)
        self.ffmc = ffmc(self.ffmc, temp, rh, wind, rain)
        self.dmc = dmc(self.dmc, temp, rh, rain, month)
        self.dc = dc(self.dc, temp, rain, month)
        isi_value = isi(self.ffmc, wind)
        bui_value = bui(self.dmc, self.dc)
        return {
            "ffmc": self.ffmc,
            "dmc": self.dmc,
            "dc": self.dc,
            "isi": isi_value,
            "bui": bui_value,
            "fwi": fwi(isi_value, bui_value),
        }


def fwi_series(temps, rhs, winds, rains, months) -> list[dict]:
    """Índices de una serie diaria contigua de una sola provincia."""
    state = FwiState()
    return [
        state.step(t, h, w, r, m)
        for t, h, w, r, m in zip(temps, rhs, winds, rains, months, strict=True)
    ]
