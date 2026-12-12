"""Focos detectados: listado, exportación CSV, días con datos y resumen diario."""

from __future__ import annotations

import csv
import io
import logging
from typing import Annotated, Any, Iterator, List, Optional

from fastapi import APIRouter, Query, Response
from fastapi.responses import StreamingResponse
from psycopg2.extras import RealDictCursor

from firewatch.api import db
from firewatch.api.schemas import (
    DaySummary,
    FireEvent,
    FireStats,
)

from firewatch.api.routes.common import (
    READER_GUARDS,
    parse_iso_date,
    event_filters,
    format_acq_time,
    EVENT_COLUMNS,
    EVENT_ORDER,
    BboxQuery,
    RiskQuery,
    MinScoreQuery,
    DateQuery,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/fire", tags=["events"], dependencies=READER_GUARDS)

@router.get("/events")
def list_fire_events(
    response: Response,
    bbox: BboxQuery = None,
    risk_level: RiskQuery = None,
    min_risk_score: MinScoreQuery = None,
    date: DateQuery = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> List[FireEvent]:
    """
    Lista eventos de fuego almacenados en PostgreSQL/PostGIS, opcionalmente
    filtrados por caja delimitadora, nivel de riesgo, score mínimo y fecha concreta.

    La cabecera ``X-Total-Count`` lleva el número de focos que cumplen el filtro
    antes de aplicar ``limit``: sin ella, un día con más focos que el límite se
    mostraba recortado sin que el dashboard pudiera saberlo.
    """
    where_clause, sql_params = event_filters(bbox, risk_level, min_risk_score, date)
    sql_params.append(limit)

    with db.connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT {EVENT_COLUMNS}, COUNT(*) OVER () AS total_count
            FROM fire_events
            WHERE {where_clause}
            ORDER BY {EVENT_ORDER}
            LIMIT %s
            """,
            tuple(sql_params),
        )
        rows = [dict(row) for row in cur.fetchall()]

    total = rows[0].pop("total_count") if rows else 0
    for row in rows:
        row.pop("total_count", None)
        row["acq_time"] = format_acq_time(row.get("acq_time"))
    response.headers["X-Total-Count"] = str(total)
    return [FireEvent(**row) for row in rows]


# Una descarga razonable: un año entero de focos en España son ~50k filas.
CSV_MAX_ROWS = 100_000
CSV_HEADER = [
    "fecha_utc", "hora_utc", "latitud", "longitud", "municipio", "provincia",
    "nivel_riesgo", "score", "brillo_k", "frp_mw", "confianza", "dia_noche", "satelite",
]


# El CSV es para abrirlo en una hoja de cálculo: cabeceras y valores en español.
# La API JSON mantiene los códigos (``moderate``, ``nominal``, ``D``, ``N20``).
CSV_RISK_LABELS = {"low": "bajo", "moderate": "moderado", "high": "alto", "extreme": "extremo"}
CSV_CONFIDENCE_LABELS = {"low": "baja", "nominal": "normal", "high": "alta"}
CSV_DAYNIGHT_LABELS = {"D": "día", "N": "noche"}
CSV_SATELLITE_LABELS = {
    "N": "Suomi NPP",
    "N20": "NOAA-20",
    "N21": "NOAA-21",
    "1": "NOAA-20",
    "2": "NOAA-21",
    "T": "Terra",
    "A": "Aqua",
    "Terra": "Terra",
    "Aqua": "Aqua",
}


def _csv_label(labels: dict[str, str], value: str | None) -> str:
    """Etiqueta en español; un código desconocido se exporta tal cual."""
    if not value:
        return ""
    return labels.get(value, value)


def _csv_cell(value: Any) -> Any:
    """Neutraliza fórmulas: una celda que empieza por = + - @ la ejecutaría Excel."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@router.get("/events.csv", response_class=StreamingResponse)
def export_fire_events(
    bbox: BboxQuery = None,
    risk_level: RiskQuery = None,
    min_risk_score: MinScoreQuery = None,
    date: DateQuery = None,
) -> StreamingResponse:
    """
    Los mismos focos que ``/events``, en CSV (UTF-8 con BOM para Excel) y sin el
    límite de 1000 de la vista: hasta ``CSV_MAX_ROWS`` filas, las de mayor score.
    """
    where_clause, sql_params = event_filters(bbox, risk_level, min_risk_score, date)
    sql_params.append(CSV_MAX_ROWS)

    with db.connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT acq_date, acq_time, latitude, longitude,
                   locality->>'locality',
                   (SELECT name FROM provinces p WHERE p.code = fire_events.province_code),
                   risk_level, risk_score, brightness, frp, confidence, daynight, satellite
            FROM fire_events
            WHERE {where_clause}
            ORDER BY {EVENT_ORDER}
            LIMIT %s
            """,
            tuple(sql_params),
        )
        rows = cur.fetchall()

    def generate() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        buffer.write("\ufeff")
        writer.writerow(CSV_HEADER)
        for row in rows:
            (acq_date, acq_time, lat, lon, place, province, level, score,
             brightness, frp, confidence, daynight, satellite) = row
            writer.writerow(
                [
                    acq_date.isoformat(),
                    format_acq_time(acq_time) or "",
                    f"{lat:.5f}",
                    f"{lon:.5f}",
                    _csv_cell(place or ""),
                    _csv_cell(province or ""),
                    _csv_label(CSV_RISK_LABELS, level),
                    "" if score is None else f"{score:.4f}",
                    "" if brightness is None else f"{brightness:.2f}",
                    "" if frp is None else f"{frp:.2f}",
                    _csv_label(CSV_CONFIDENCE_LABELS, confidence),
                    _csv_label(CSV_DAYNIGHT_LABELS, daynight),
                    _csv_cell(_csv_label(CSV_SATELLITE_LABELS, satellite)),
                ]
            )
            if buffer.tell() > 64_000:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        yield buffer.getvalue()

    suffix = parse_iso_date(date, "date") or "todos"
    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="firewatch-focos-{suffix}.csv"'},
    )


@router.get("/dates")
def list_available_dates() -> List[DaySummary]:
    """
    Devuelve cada fecha de adquisición almacenada en la base de datos con su desglose
    diario, ordenadas de más reciente a más antigua. Alimenta el selector del dashboard:
    cada entrada incluye totales y distribución de riesgo para que la interfaz muestre
    el contenido de cada día sin necesidad de descargar todos los eventos individuales.
    """
    with db.connection() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT acq_date,
                       COUNT(*) AS total,
                       MAX(risk_score) AS max_risk_score,
                       COUNT(*) FILTER (WHERE risk_level = 'extreme') AS extreme,
                       COUNT(*) FILTER (WHERE risk_level = 'high')     AS high,
                       COUNT(*) FILTER (WHERE risk_level = 'moderate') AS moderate,
                       COUNT(*) FILTER (WHERE risk_level = 'low')      AS low
                FROM fire_events
                GROUP BY acq_date
                ORDER BY acq_date DESC
                """
            )
            return [
                {
                    "date": row["acq_date"].isoformat(),
                    "total": row["total"],
                    "max_risk_score": round(float(row["max_risk_score"] or 0), 4),
                    "by_risk_level": {
                        "extreme": row["extreme"],
                        "high": row["high"],
                        "moderate": row["moderate"],
                        "low": row["low"],
                    },
                }
                for row in cur.fetchall()
            ]


@router.get("/stats")
def fire_stats(
    date: Annotated[Optional[str], Query(description="Día exacto AAAA-MM-DD")] = None,
) -> FireStats:
    """
    Devuelve totales y distribución de riesgo de los eventos de fuego almacenados.

    Cuando se especifica ``date``, los cálculos reflejan exclusivamente ese día de
    adquisición, de modo que los KPIs del dashboard sigan el día seleccionado en vez
    del archivo histórico completo.
    """
    date = parse_iso_date(date, "date")
    with db.connection() as conn:
        with conn.cursor() as cur:
            conditions = "WHERE acq_date = %s" if date else ""
            sql_params = (date,) if date else ()

            cur.execute(
                f"""
                SELECT COUNT(*) AS total,
                       MIN(acq_date) AS first_date,
                       MAX(acq_date) AS last_date,
                       COALESCE(MAX(risk_score), 0) AS max_risk_score
                FROM fire_events
                {conditions};
                """,
                sql_params,
            )
            total, first_date, last_date, max_score = cur.fetchone()

            cur.execute(
                f"""
                SELECT COALESCE(risk_level, 'unknown') AS level, COUNT(*)
                FROM fire_events
                {conditions}
                GROUP BY risk_level;
                """,
                sql_params,
            )
            by_level = {row[0]: row[1] for row in cur.fetchall()}

        return {
            "total": total,
            "first_date": first_date.isoformat() if first_date else None,
            "last_date": last_date.isoformat() if last_date else None,
            "max_risk_score": round(float(max_score or 0), 4),
            "scope": date or "all",
            "by_risk_level": by_level,
        }
