"""Contratos de respuesta de la API pública ``/api/v1``.

Hasta ahora los endpoints devolvían ``dict`` sin esquema: el OpenAPI publicaba
"cualquier objeto" y un cambio de nombre en una columna llegaba al navegador sin
que nada fallase. Con estos modelos FastAPI valida, filtra y documenta cada
respuesta, y el dashboard tiene un contrato que leer.

Los nombres de campo son los que ya consumía el frontend: cambiarlos aquí es un
cambio incompatible de la API.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

RiskLevel = Literal["low", "moderate", "high", "extreme"]


class RiskCounts(BaseModel):
    """Focos por nivel de riesgo."""

    extreme: int = 0
    high: int = 0
    moderate: int = 0
    low: int = 0


class FireEvent(BaseModel):
    """Una anomalía térmica de FIRMS: un centro de píxel, no un perímetro."""

    acq_date: date
    latitude: float
    longitude: float
    brightness: float | None = None
    scan: float | None = None
    track: float | None = None
    acq_time: str | None = Field(None, description="Hora del sobrevuelo, HH:MM UTC")
    frp: float | None = Field(None, description="Potencia radiativa del fuego (MW)")
    confidence: str | None = Field(None, description="Confianza de FIRMS: low, nominal o high")
    daynight: str | None = Field(None, description="D (día) o N (noche)")
    satellite: str | None = Field(None, description="Satélite que detectó el foco")
    updated_at: datetime | None = None
    risk_level: str | None = Field(None, description="low, moderate, high o extreme")
    risk_score: float | None = Field(
        None,
        ge=0,
        le=1,
        description="Probabilidad estimada de que el foco forme parte de un incendio "
        "forestal confirmado de 10 ha o más (modelo ajustado con EFFIS)",
    )
    province_code: str | None = Field(None, description="Código INE de la provincia")
    cluster_size: int | None = Field(
        None, description="Focos del mismo día a menos de 2 km, incluido este"
    )
    persistent_days: int | None = Field(
        None, description="Días de los 60 anteriores con focos a menos de 500 m"
    )
    risk_factors: dict[str, Any] | None = Field(
        None, description="Meteorología y humedad del combustible usadas en el score"
    )
    locality: dict[str, Any] | None = Field(
        None,
        description="Toponimia de Nominatim. {} = consultado sin resultado; null = pendiente",
    )


class DaySummary(BaseModel):
    """Resumen de un día con datos, para el calendario del dashboard."""

    date: date
    total: int
    max_risk_score: float
    by_risk_level: RiskCounts


class FireStats(BaseModel):
    total: int
    first_date: date | None
    last_date: date | None
    max_risk_score: float
    scope: str = Field(description="'all' o el día consultado")
    by_risk_level: dict[str, int]


class ForecastProvince(BaseModel):
    province_code: str
    province_name: str
    probability: float = Field(description="Score crudo del modelo; el que mejor ordena")
    probability_calibrated: float = Field(description="Probabilidad tras calibración isotónica")
    latitude: float | None = None
    longitude: float | None = None


class Forecast(BaseModel):
    target_date: date
    model_name: str
    model_version: str | None
    weather_source: str | None
    # ISO 8601 con desfase explícito (+00:00), tal y como lo escribe Postgres.
    generated_at: str | None
    count: int
    provinces: list[ForecastProvince]


class ProvinceOption(BaseModel):
    province: str
    community: str
    country: str
    events: int


class LocalityFilters(BaseModel):
    date: date | None
    start_date: date | None
    end_date: date | None
    province: str | None


class LocalityTotals(BaseModel):
    events: int
    located: int
    municipalities: int
    provinces: int
    days: int
    first_date: date | None
    last_date: date | None
    max_risk_score: float


class ProvinceRanking(BaseModel):
    province: str
    community: str
    country: str
    events: int
    municipalities: int
    high: int
    max_risk_score: float


class MunicipalityRanking(BaseModel):
    municipality: str
    province: str
    community: str
    country: str
    events: int
    high: int
    max_risk_score: float


class DailyCount(BaseModel):
    date: date
    events: int
    high: int
    max_risk_score: float


class LocalityStats(BaseModel):
    scope: str
    filters: LocalityFilters
    totals: LocalityTotals
    by_risk_level: dict[str, int]
    provinces: list[ProvinceRanking]
    municipalities: list[MunicipalityRanking]
    daily: list[DailyCount]


class IngestRegion(BaseModel):
    label: str
    bbox: str


class MapTiles(BaseModel):
    url: str
    labels_url: str | None = Field(None, description="Capa opcional de topónimos")
    attribution: str
    max_zoom: int


class AppMeta(BaseModel):
    """Lo que el frontend necesita saber del despliegue."""

    name: str
    version: str
    tiles: MapTiles
    public: bool = Field(description="Lectura sin sesión (PUBLIC_ACCESS)")
    authenticated: bool = Field(description="La petición trae una sesión válida")
    contact_email: str | None = None


class ServiceStatus(BaseModel):
    """Frescura de cada parte del sistema, para operadores y para la portada."""

    status: Literal["ok", "degraded"]
    checked_at: datetime
    last_detection_date: date | None = Field(
        None, description="Último día UTC con focos en la base de datos"
    )
    last_ingest_at: datetime | None = Field(
        None, description="Última escritura del procesador (UTC)"
    )
    ingest_lag_hours: float | None = None
    events_total: int
    pending_geocoding: int = Field(description="Focos aún sin localidad resuelta")
    forecast_target_date: date | None = None
    forecast_generated_at: datetime | None = None
    issues: list[str] = Field(default_factory=list)


class NewsArticle(BaseModel):
    """Una noticia publicada que nombra el sitio de un episodio de focos."""

    title: str
    url: str = Field(..., description="Enlace a la noticia (Google News redirige al medio)")
    source_name: str | None = None
    published_at: datetime


class EpisodeNews(BaseModel):
    """Noticias de un episodio: focos de un municipio en días consecutivos.

    ``match_level`` = ``municipality`` si la noticia nombra el municipio y
    ``province`` si solo nombra la provincia (contexto, no confirmación).
    """

    province_code: str
    municipality: str
    first_date: date
    last_date: date
    match_level: Literal["municipality", "province"]
    articles: list[NewsArticle]
