"""
Riesgo de un foco: probabilidad de que forme parte de un incendio forestal confirmado.

Hasta la versión 1.1 el score era una suma ponderada a mano
(0,45·brillo + 0,35·sequedad + 0,20·viento). Contrastado con los incendios
confirmados de EFFIS de 2026, ese score apenas separaba (ROC-AUC 0,61) y su
término con más peso, el brillo del píxel, era el que menos informaba (0,60):
el canal I4 de VIIRS se satura hacia 367 K y no mide intensidad. Ahora el score
es una regresión logística ajustada con datos (``python -m firewatch.ml.detection``)
sobre señales que sí discriminan:

- potencia radiativa (FRP), la medida física de la intensidad;
- tamaño del grupo: focos del mismo día a menos de 2 km;
- persistencia: días con focos en el mismo sitio en los 60 anteriores (una
  industria o una antorcha "arde" casi a diario y nunca es un incendio);
- día o noche: las quemas agrícolas son diurnas, un incendio sigue de noche.

El viento y la humedad del combustible se probaron y no añadían nada (ROC-AUC
0,833 con ellos, 0,832 sin ellos; la humedad ni siquiera era monótona), así que
se guardan como contexto en ``risk_factors`` pero no entran en el score.

Los coeficientes viven en ``detection_model.json`` (generado, versionado con el
código). Este módulo no importa scikit-learn ni numpy: el procesador aplica la
fórmula con ``math`` y su imagen no crece.

Contrato:
    weather_factors(weather) -> dict | None
    DetectionFeatures(...) ; MODEL.probability(features) -> float
    level_for(probability) -> 'low' | 'moderate' | 'high' | 'extreme'
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, Mapping, Optional

RISK_LEVELS = ("low", "moderate", "high", "extreme")
LEVEL_THRESHOLDS = (0.25, 0.5, 0.75)

MODEL_PATH = Path(__file__).with_name("detection_model.json")

# Sin persistencia por encima de esto: ya es una fuente fija con certeza.
PERSISTENCE_CAP = 20


def level_for(probability: float) -> str:
    """Nivel discreto de una probabilidad 0..1 (umbrales 0,25 / 0,5 / 0,75)."""
    for level, threshold in zip(RISK_LEVELS[:-1], LEVEL_THRESHOLDS, strict=True):
        if probability < threshold:
            return level
    return RISK_LEVELS[-1]


def calculate_fuel_moisture(temperature_c: float, relative_humidity: float) -> float:
    """
    Humedad de equilibrio del combustible fino (%), fórmula de Simard (1968).

    Por debajo del 10 % el combustible fino prende y propaga con facilidad.
    """
    h = max(0.0, min(100.0, relative_humidity))
    t = temperature_c
    if h < 10.0:
        emc = 0.03229 + (0.281073 * h) - (0.000578 * h * t)
    elif h < 50.0:
        emc = 2.22749 + (0.160107 * h) - (0.01478 * t)
    else:
        emc = 21.0606 + (0.005565 * (h**2)) - (0.00035 * h * t) - (0.483199 * h)
    return max(1.0, min(35.0, round(emc, 2)))


def weather_factors(weather: Optional[Mapping]) -> Optional[Dict]:
    """Meteorología del paso del satélite y humedad del combustible, o None."""
    if not weather:
        return None
    try:
        temperature = float(weather["temperature_c"])
        humidity = float(weather["relative_humidity"])
        wind = float(weather["wind_speed_kmh"])
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "temperature_c": temperature,
        "relative_humidity": humidity,
        "wind_speed_kmh": wind,
        "fuel_moisture_pct": calculate_fuel_moisture(temperature, humidity),
    }


@dataclass(frozen=True)
class DetectionFeatures:
    """Lo que el modelo necesita de un foco. Cualquier campo puede faltar."""

    frp: Optional[float] = None
    cluster_size: Optional[int] = None
    persistent_days: Optional[int] = None
    night: Optional[bool] = None

    def vector(self, impute: Mapping[str, float]) -> Dict[str, float]:
        """Variables transformadas, con la imputación del entrenamiento para los huecos."""

        def pick(value, name):
            return impute[name] if value is None else value

        frp = pick(self.frp, "frp")
        cluster = pick(self.cluster_size, "cluster_size")
        persistent = pick(self.persistent_days, "persistent_days")
        return {
            "log_frp": math.log1p(max(0.0, float(frp))),
            "log_cluster": math.log(max(1.0, float(cluster))),
            "log_persistent": math.log1p(min(PERSISTENCE_CAP, max(0, int(persistent)))),
            "night": float(pick(None if self.night is None else float(self.night), "night")),
        }


@dataclass(frozen=True)
class DetectionModel:
    version: str
    intercept: float
    coefficients: Mapping[str, float]
    means: Mapping[str, float]
    scales: Mapping[str, float]
    impute: Mapping[str, float]

    @classmethod
    def from_dict(cls, data: Mapping) -> "DetectionModel":
        model = cls(
            version=str(data["version"]),
            intercept=float(data["intercept"]),
            coefficients=dict(data["coefficients"]),
            means=dict(data["means"]),
            scales=dict(data["scales"]),
            impute=dict(data["impute"]),
        )
        expected = set(DetectionFeatures().vector(model.impute))
        if set(model.coefficients) != expected:
            raise ValueError(
                f"detection model features {sorted(model.coefficients)} != {sorted(expected)}"
            )
        return model

    def probability(self, features: DetectionFeatures) -> float:
        x = features.vector(self.impute)
        z = self.intercept + sum(
            coef * (x[name] - self.means[name]) / self.scales[name]
            for name, coef in self.coefficients.items()
        )
        # Forma estable de la logística para |z| grandes.
        if z >= 0:
            return 1.0 / (1.0 + math.exp(-z))
        ez = math.exp(z)
        return ez / (1.0 + ez)


@lru_cache(maxsize=1)
def load_model(path: Path = MODEL_PATH) -> DetectionModel:
    return DetectionModel.from_dict(json.loads(path.read_text(encoding="utf-8")))


def assess(features: DetectionFeatures, model: Optional[DetectionModel] = None) -> Dict:
    """``{"risk_level", "score", "score_version"}`` de un foco."""
    model = model or load_model()
    probability = model.probability(features)
    return {
        "risk_level": level_for(probability),
        "score": round(probability, 4),
        "score_version": model.version,
    }
