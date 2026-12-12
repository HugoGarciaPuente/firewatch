"""Guardas, parámetros y utilidades compartidas por las rutas de lectura."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, List, Optional

from fastapi import Depends, HTTPException, Query, status

from firewatch.api.auth import require_reader
from firewatch.api.ratelimit import enforce_api_rate_limit

RISK_LEVELS = ("low", "moderate", "high", "extreme")

# Lectura: sesión de navegador o, con PUBLIC_ACCESS, acceso libre. La clave de
# API compartida nunca entra al navegador; solo se intercambia por una cookie en
# POST /auth/login. El límite por cliente va primero: un 429 no toca la base.
READER_GUARDS = [Depends(enforce_api_rate_limit), Depends(require_reader)]


def parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    """Parsea y valida 'sur,oeste,norte,este' en grados WGS84."""
    try:
        south, west, north, east = (float(p) for p in bbox.split(","))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="bbox must be 'south,west,north,east'",
        ) from exc
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="bbox must satisfy -90 <= south < north <= 90 and -180 <= west < east <= 180",
        )
    return south, west, north, east


def parse_iso_date(value: Optional[str], field: str) -> Optional[str]:
    """Valida AAAA-MM-DD antes de mandarlo a Postgres, que devolvería un 500."""
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field} must be a date in YYYY-MM-DD format",
        ) from exc


def event_filters(
    bbox: Optional[str],
    risk_level: Optional[str],
    min_risk_score: Optional[float],
    day: Optional[str],
) -> tuple[str, list[Any]]:
    """WHERE y parámetros comunes a /events y /events.csv, ya validados."""
    day = parse_iso_date(day, "date")
    level = None
    if risk_level:
        level = risk_level.strip().lower()
        if level not in RISK_LEVELS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"risk_level must be one of: {', '.join(RISK_LEVELS)}",
            )
    envelope = parse_bbox(bbox) if bbox else None

    conditions = ["1=1"]
    params: List[Any] = []
    if envelope:
        south, west, north, east = envelope
        conditions.append("geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
        params.extend([west, south, east, north])
    if level:
        conditions.append("risk_level = %s")
        params.append(level)
    if min_risk_score is not None:
        conditions.append("risk_score >= %s")
        params.append(min_risk_score)
    if day:
        conditions.append("acq_date = %s")
        params.append(day)
    return " AND ".join(conditions), params


def format_acq_time(value: Optional[int]) -> Optional[str]:
    """HHMM entero (211) -> "02:11"."""
    if value is None:
        return None
    hours, minutes = divmod(int(value), 100)
    return f"{hours:02d}:{minutes:02d}"


EVENT_COLUMNS = """
    acq_date, latitude, longitude, brightness, scan, track,
    acq_time, frp, confidence, daynight, satellite, updated_at,
    risk_level, risk_score, risk_factors, locality, province_code,
    cluster_size, persistent_days
"""
EVENT_ORDER = "acq_date DESC, risk_score DESC, latitude, longitude"


BboxQuery = Annotated[Optional[str], Query(description="Caja delimitadora 'sur,oeste,norte,este'")]
RiskQuery = Annotated[
    Optional[str], Query(description="Filtrar por nivel de riesgo: low, moderate, high, extreme")
]
MinScoreQuery = Annotated[
    Optional[float], Query(ge=0.0, le=1.0, description="Puntuación mínima de riesgo (0.0 a 1.0)")
]
DateQuery = Annotated[Optional[str], Query(description="Fecha de adquisición exacta AAAA-MM-DD")]
