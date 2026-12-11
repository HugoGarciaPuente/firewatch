"""Endpoints de la API de FireWatch."""

from __future__ import annotations

import csv
import io
import logging
import uuid
from datetime import date, datetime, timezone
from typing import Annotated, Any, Dict, Iterator, List, Optional

import psycopg2
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Cookie,
    Depends,
    HTTPException,
    Query,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from psycopg2.extras import RealDictCursor

from firewatch.api import db
from firewatch.api.auth import require_reader, require_session_or_api_key, verify_session
from firewatch.api.ratelimit import enforce_api_rate_limit
from firewatch.api.schemas import (
    AppMeta,
    DaySummary,
    FireEvent,
    FireStats,
    Forecast,
    IngestAccepted,
    LocalityStats,
    MapTiles,
    ProvinceOption,
    ServiceStatus,
)
from firewatch.clients.firms import FirmsClient
from firewatch.config import resolve_regions, settings
from firewatch.services.ingestion import create_producer, run_ingestion
from firewatch.services.provinces import PROVINCES

logger = logging.getLogger(__name__)

# Los tests sustituyen ``psycopg2.connect`` a través de este módulo; la referencia
# se mantiene aunque la conexión se abra en ``api.db``.
__all__ = ["router", "automation_router", "meta_router", "psycopg2"]

RISK_LEVELS = ("low", "moderate", "high", "extreme")

# Lectura: sesión de navegador o, con PUBLIC_ACCESS, acceso libre. La clave de
# API compartida nunca entra al navegador; solo se intercambia por una cookie en
# POST /auth/login. El límite por cliente va primero: un 429 no toca la base.
READER_GUARDS = [Depends(enforce_api_rate_limit), Depends(require_reader)]

router = APIRouter(prefix="/fire", tags=["fire"], dependencies=READER_GUARDS)

# Automatización: acepta sesión o X-API-Key. Mismo prefijo, distinta guarda.
automation_router = APIRouter(
    prefix="/fire",
    tags=["automation"],
    dependencies=[Depends(require_session_or_api_key)],
)

meta_router = APIRouter(tags=["meta"], dependencies=READER_GUARDS)


@meta_router.get("/meta")
def app_meta(firewatch_session: Annotated[Optional[str], Cookie()] = None) -> AppMeta:
    """Versión, modo de acceso y mapa base: lo que el frontend necesita al arrancar."""
    return AppMeta(
        name="FireWatch",
        version=settings.APP_VERSION,
        tiles=MapTiles(
            url=settings.MAP_TILE_URL,
            labels_url=settings.MAP_LABELS_URL or None,
            attribution=settings.MAP_TILE_ATTRIBUTION,
            max_zoom=settings.MAP_MAX_ZOOM,
        ),
        public=settings.PUBLIC_ACCESS,
        authenticated=verify_session(firewatch_session),
        contact_email=settings.CONTACT_EMAIL or None,
    )


# El procesador escribe en cuanto llega un lote; FIRMS NRT publica cada pocas
# horas y el refresco corre cada 30 min. Más de 6 h sin escrituras indica que
# `refresh` o `processor` no están trabajando.
INGEST_STALE_HOURS = 6.0


@meta_router.get("/status")
def service_status() -> ServiceStatus:
    """
    Estado de los datos: último día con focos, última escritura, pronóstico vigente
    y focos pendientes de geocodificar. ``status`` es ``degraded`` si algo está
    parado; la página /sources lo muestra y una sonda externa puede vigilarlo.
    """
    now = datetime.now(timezone.utc)
    with db.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT MAX(acq_date), MAX(updated_at), COUNT(*),
                   COUNT(*) FILTER (WHERE locality IS NULL)
            FROM fire_events
            """
        )
        last_date, last_write, total, pending = cur.fetchone()
        forecast_date = forecast_generated = None
        cur.execute("SELECT to_regclass('fire_predictions') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute(
                "SELECT target_date, generated_at FROM fire_predictions "
                "ORDER BY target_date DESC, generated_at DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row:
                forecast_date, forecast_generated = row

    issues: list[str] = []
    lag_hours = None
    if last_write is not None:
        # updated_at es TIMESTAMP sin zona escrito por CURRENT_TIMESTAMP en UTC.
        if last_write.tzinfo is None:
            last_write = last_write.replace(tzinfo=timezone.utc)
        lag_hours = round((now - last_write).total_seconds() / 3600, 1)
        if lag_hours > INGEST_STALE_HOURS:
            issues.append(f"No llegan focos nuevos desde hace {lag_hours:.0f} h")
    else:
        issues.append("La base de datos no tiene focos")
    if forecast_generated is not None and forecast_generated.tzinfo is None:
        forecast_generated = forecast_generated.replace(tzinfo=timezone.utc)
    if forecast_date is None:
        issues.append("Todavía no hay pronóstico")
    elif forecast_date < now.date():
        issues.append("El pronóstico está desactualizado")

    return ServiceStatus(
        status="degraded" if issues else "ok",
        checked_at=now,
        last_detection_date=last_date,
        last_ingest_at=last_write,
        ingest_lag_hours=lag_hours,
        events_total=total,
        pending_geocoding=pending,
        forecast_target_date=forecast_date,
        forecast_generated_at=forecast_generated,
        issues=issues,
    )


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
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


def _parse_iso_date(value: Optional[str], field: str) -> Optional[str]:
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


def _event_filters(
    bbox: Optional[str],
    risk_level: Optional[str],
    min_risk_score: Optional[float],
    day: Optional[str],
) -> tuple[str, list[Any]]:
    """WHERE y parámetros comunes a /events y /events.csv, ya validados."""
    day = _parse_iso_date(day, "date")
    level = None
    if risk_level:
        level = risk_level.strip().lower()
        if level not in RISK_LEVELS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"risk_level must be one of: {', '.join(RISK_LEVELS)}",
            )
    envelope = _parse_bbox(bbox) if bbox else None

    conditions = ["1=1"]
    params: List[Any] = []
    if envelope:
        south, west, north, east = envelope
        conditions.append("geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
        params.extend([west, south, east, north])
    if level:
        conditions.append("LOWER(risk_level) = %s")
        params.append(level)
    if min_risk_score is not None:
        conditions.append("risk_score >= %s")
        params.append(min_risk_score)
    if day:
        conditions.append("acq_date = %s")
        params.append(day)
    return " AND ".join(conditions), params


def _format_acq_time(value: Optional[int]) -> Optional[str]:
    """HHMM entero (211) -> "02:11"."""
    if value is None:
        return None
    hours, minutes = divmod(int(value), 100)
    return f"{hours:02d}:{minutes:02d}"


EVENT_COLUMNS = """
    acq_date, latitude, longitude, brightness, scan, track, acquisition_date,
    acq_time, frp, confidence, daynight, satellite, updated_at,
    risk_level, risk_score, risk_factors, locality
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
    where_clause, sql_params = _event_filters(bbox, risk_level, min_risk_score, date)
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
        row["acq_time"] = _format_acq_time(row.get("acq_time"))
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
    where_clause, sql_params = _event_filters(bbox, risk_level, min_risk_score, date)
    sql_params.append(CSV_MAX_ROWS)

    with db.connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT acq_date, acq_time, latitude, longitude,
                   locality->>'locality', locality->>'province',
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
                    _format_acq_time(acq_time) or "",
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

    suffix = _parse_iso_date(date, "date") or "todos"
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
                       COUNT(*) FILTER (WHERE LOWER(risk_level) = 'extreme') AS extreme,
                       COUNT(*) FILTER (WHERE LOWER(risk_level) = 'high')     AS high,
                       COUNT(*) FILTER (WHERE LOWER(risk_level) = 'moderate') AS moderate,
                       COUNT(*) FILTER (WHERE LOWER(risk_level) = 'low')      AS low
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


@router.get("/forecast")
def fire_forecast(
    date: Annotated[
        Optional[str],
        Query(description="Día objetivo AAAA-MM-DD; por defecto, el último disponible"),
    ] = None,
    model: Annotated[
        Optional[str],
        Query(
            max_length=64,
            description="Modelo (por ejemplo hgb); por defecto, el último generado",
        ),
    ] = None,
) -> Forecast:
    """
    Devuelve el pronóstico provincial a 24 h almacenado en ``fire_predictions``.

    La fecha objetivo por defecto es la última con pronóstico, no ``date.today()``:
    el modelo predice el día siguiente y la tabla puede contener una fecha futura.
    Si la tabla no existe o está vacía, devuelve 404 en vez de un 500. Las
    coordenadas son las de la capital provincial del catálogo INE y se usan solo
    como punto representativo del marcador del mapa.
    """
    target = _parse_iso_date(date, "date")

    with db.connection() as conn, conn.cursor() as cur:
        try:
            if target is None:
                cur.execute("SELECT MAX(target_date) FROM fire_predictions")
                latest = cur.fetchone()
                if not latest or latest[0] is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="No forecast available",
                    )
                target = latest[0].isoformat()

            if model is None:
                cur.execute(
                    """
                        SELECT model_name
                        FROM fire_predictions
                        WHERE target_date = %s
                        ORDER BY generated_at DESC, model_name
                        LIMIT 1
                        """,
                    (target,),
                )
                model_row = cur.fetchone()
                if model_row is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"No forecast available for {target}",
                    )
                model_name = model_row[0]
            else:
                model_name = model

            cur.execute(
                """
                    SELECT province_code, province_name, probability,
                           probability_calibrated, model_version, weather_source,
                           generated_at
                    FROM fire_predictions
                    WHERE target_date = %s AND model_name = %s
                    ORDER BY probability DESC, province_code
                    """,
                (target, model_name),
            )
            rows = cur.fetchall()
        except psycopg2.errors.UndefinedTable as exc:
            # La tabla la crea `runner forecast`, no la API. En una base
            # recién levantada todavía no existe y eso es "sin pronóstico",
            # no un fallo del servicio.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No forecast available",
            ) from exc

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No forecast available for {target}",
        )

    provinces = []
    for row in rows:
        province = PROVINCES.get(row[0])
        provinces.append(
            {
                "province_code": row[0],
                "province_name": row[1],
                "probability": round(float(row[2]), 4),
                "probability_calibrated": round(float(row[3]), 4),
                "latitude": province.latitude if province else None,
                "longitude": province.longitude if province else None,
            }
        )

    first = rows[0]
    return Forecast(
        target_date=target,
        model_name=model_name,
        model_version=first[4],
        weather_source=first[5],
        generated_at=first[6].isoformat() if first[6] else None,
        count=len(provinces),
        provinces=provinces,
    )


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
    date = _parse_iso_date(date, "date")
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


@router.get("/locality-stats")
def locality_stats(
    date: Annotated[Optional[str], Query(description="Día exacto AAAA-MM-DD")] = None,
    start_date: Annotated[
        Optional[str], Query(description="Primer día del intervalo (AAAA-MM-DD), inclusive")
    ] = None,
    end_date: Annotated[
        Optional[str], Query(description="Último día del intervalo (AAAA-MM-DD), inclusive")
    ] = None,
    province: Annotated[
        Optional[str],
        Query(max_length=120, description="Provincia, departamento o distrito exacto"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 15,
) -> LocalityStats:
    """
    Agrega los focos por provincia y municipio para la sección de estadísticas.

    Acepta un día concreto (``date``), un intervalo inclusivo
    (``start_date``/``end_date``) o ninguno de los dos (todo el histórico). El
    filtro ``province`` es exacto y se aplica después de la geocodificación.

    ``locality`` es el JSONB que escribe el geocodificador inverso. ``province`` es
    la unidad administrativa intermedia (la provincia española) y ``community`` el
    nivel superior (comunidad autónoma). Las filas sin localidad resuelta (mar
    abierto, fallo de Nominatim) no entran en los rankings, pero sí en los totales.
    """
    date = _parse_iso_date(date, "date")
    start_date = _parse_iso_date(start_date, "start_date")
    end_date = _parse_iso_date(end_date, "end_date")

    if date and (start_date or end_date):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Use either date or start_date/end_date, not both",
        )
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_date must be earlier than or equal to end_date",
        )

    with db.connection() as conn:
        with conn.cursor() as cur:
            conditions: List[str] = []
            params: List[Any] = []
            if date:
                conditions.append("acq_date = %s")
                params.append(date)
            else:
                if start_date:
                    conditions.append("acq_date >= %s")
                    params.append(start_date)
                if end_date:
                    conditions.append("acq_date <= %s")
                    params.append(end_date)
            if province:
                conditions.append("locality->>'province' = %s")
                params.append(province)

            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            located_conditions = [
                "locality->>'locality' IS NOT NULL",
                "locality->>'locality' <> ''",
            ]
            located_conditions.extend(conditions)
            located_where = "WHERE " + " AND ".join(located_conditions)

            cur.execute(
                f"""
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (
                           WHERE locality->>'locality' IS NOT NULL
                             AND locality->>'locality' <> ''
                       ) AS located,
                       COUNT(DISTINCT locality->>'locality') FILTER (
                           WHERE locality->>'locality' IS NOT NULL
                             AND locality->>'locality' <> ''
                       ) AS municipalities,
                       COUNT(DISTINCT locality->>'province') FILTER (
                           WHERE locality->>'province' IS NOT NULL
                             AND locality->>'province' <> ''
                       ) AS provinces,
                       COUNT(DISTINCT acq_date) AS days,
                       MIN(acq_date) AS first_date,
                       MAX(acq_date) AS last_date,
                       COALESCE(MAX(risk_score), 0) AS max_risk_score
                FROM fire_events
                {where};
                """,
                tuple(params),
            )
            (
                total,
                located,
                municipalities,
                provinces,
                days,
                first_date,
                last_date,
                max_score,
            ) = cur.fetchone()

            cur.execute(
                f"""
                SELECT COALESCE(risk_level, 'unknown') AS level, COUNT(*)
                FROM fire_events
                {where}
                GROUP BY risk_level;
                """,
                tuple(params),
            )
            by_level = {"extreme": 0, "high": 0, "moderate": 0, "low": 0}
            for level, count in cur.fetchall():
                by_level[str(level).lower()] = count

            cur.execute(
                f"""
                SELECT COALESCE(locality->>'province', 'Sin provincia') AS province,
                       COALESCE(locality->>'community', '') AS community,
                       COALESCE(locality->>'country', '') AS country,
                       COUNT(*) AS events,
                       COUNT(DISTINCT locality->>'locality') AS municipalities,
                       COUNT(*) FILTER (
                           WHERE LOWER(risk_level) IN ('high', 'extreme')
                       ) AS high,
                       COALESCE(MAX(risk_score), 0) AS max_risk_score
                FROM fire_events
                {located_where}
                GROUP BY 1, 2, 3
                ORDER BY events DESC, province
                LIMIT %s;
                """,
                tuple(params) + (limit,),
            )
            province_rows = cur.fetchall()

            cur.execute(
                f"""
                SELECT locality->>'locality' AS municipality,
                       COALESCE(locality->>'province', '') AS province,
                       COALESCE(locality->>'community', '') AS community,
                       COALESCE(locality->>'country', '') AS country,
                       COUNT(*) AS events,
                       COUNT(*) FILTER (
                           WHERE LOWER(risk_level) IN ('high', 'extreme')
                       ) AS high,
                       COALESCE(MAX(risk_score), 0) AS max_risk_score
                FROM fire_events
                {located_where}
                GROUP BY 1, 2, 3, 4
                ORDER BY events DESC, municipality
                LIMIT %s;
                """,
                tuple(params) + (limit,),
            )
            municipality_rows = cur.fetchall()

            cur.execute(
                f"""
                SELECT acq_date,
                       COUNT(*) AS events,
                       COUNT(*) FILTER (
                           WHERE LOWER(risk_level) IN ('high', 'extreme')
                       ) AS high,
                       COALESCE(MAX(risk_score), 0) AS max_risk_score
                FROM fire_events
                {where}
                GROUP BY acq_date
                ORDER BY acq_date;
                """,
                tuple(params),
            )
            daily_rows = cur.fetchall()

        if date:
            scope = date
        elif start_date or end_date:
            scope = f"{start_date or ''}..{end_date or ''}"
        else:
            scope = "all"

        return {
            "scope": scope,
            "filters": {
                "date": date,
                "start_date": start_date,
                "end_date": end_date,
                "province": province,
            },
            "totals": {
                "events": total,
                "located": located,
                "municipalities": municipalities,
                "provinces": provinces,
                "days": days,
                "first_date": first_date.isoformat() if first_date else None,
                "last_date": last_date.isoformat() if last_date else None,
                "max_risk_score": round(float(max_score or 0), 4),
            },
            "by_risk_level": by_level,
            "provinces": [
                {
                    "province": row[0],
                    "community": row[1],
                    "country": row[2],
                    "events": row[3],
                    "municipalities": row[4],
                    "high": row[5],
                    "max_risk_score": round(float(row[6] or 0), 4),
                }
                for row in province_rows
            ],
            "municipalities": [
                {
                    "municipality": row[0],
                    "province": row[1],
                    "community": row[2],
                    "country": row[3],
                    "events": row[4],
                    "high": row[5],
                    "max_risk_score": round(float(row[6] or 0), 4),
                }
                for row in municipality_rows
            ],
            "daily": [
                {
                    "date": row[0].isoformat(),
                    "events": row[1],
                    "high": row[2],
                    "max_risk_score": round(float(row[3] or 0), 4),
                }
                for row in daily_rows
            ],
        }


@router.get("/provinces")
def list_provinces() -> List[ProvinceOption]:
    """
    Lista las provincias con al menos un foco localizado.

    La sección de estadísticas usa esta lista para el selector. Solo aparecen las
    provincias del ámbito vigilado: el procesador descarta los puntos cuyo país
    geocodificado no está en ``FIREWATCH_COUNTRY_CODES``, y ``purge-out-of-scope``
    limpia los que se guardaron antes de existir ese filtro.
    """
    with db.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
                SELECT locality->>'province' AS province,
                       COALESCE(locality->>'community', '') AS community,
                       COALESCE(locality->>'country', '') AS country,
                       COUNT(*) AS events
                FROM fire_events
                WHERE locality->>'province' IS NOT NULL
                  AND locality->>'province' <> ''
                GROUP BY 1, 2, 3
                ORDER BY province;
                """
        )
        rows = cur.fetchall()

    return [
        {
            "province": row[0],
            "community": row[1],
            "country": row[2],
            "events": row[3],
        }
        for row in rows
    ]


@automation_router.post("/ingest", status_code=status.HTTP_202_ACCEPTED)
def trigger_ingest(
    background: BackgroundTasks,
    bbox: Annotated[
        Optional[str], Query(description="Caja 'sur,oeste,norte,este'; por defecto, las regiones")
    ] = None,
    date: Annotated[
        Optional[str], Query(description="Día AAAA-MM-DD; por defecto, hoy")
    ] = None,
) -> IngestAccepted:
    """
    Planifica una ejecución de ingesta de FIRMS y responde inmediatamente.

    El trabajo se delega a una tarea en segundo plano (background task) para evitar
    bloqueos por denegación de servicio contra el dashboard. Este handler es síncrono,
    por lo que FastAPI lo ejecuta en el threadpool realizando llamadas HTTP bloqueantes
    a FIRMS con un tiempo de espera de 30s por región. Tres regiones podrían bloquear
    un worker durante 90s, dejando esperando a `/fire/events` -- el endpoint vital para el
    dashboard.

    Devuelve 202 con el identificador del trabajo. El progreso se puede observar mediante
    ``/api/v1/fire/stats``: una vez el procesador consuma los registros publicados, los
    conteos del día aumentan.
    """
    date = _parse_iso_date(date, "date")
    if bbox:
        _parse_bbox(bbox)
    regions = resolve_regions(bbox, None)

    # `resolve_regions` lanza excepción ante un nombre de región desconocido. Validar aquí
    # asegura que un error tipográfico devuelva un 4xx inmediato que el cliente pueda ver,
    # en lugar de un fallo oculto en una tarea en segundo plano tras haber respondido 202.
    job_id = uuid.uuid4().hex[:12]
    logger.info(
        "Ingest job %s scheduled: regions=%s date=%s",
        job_id,
        [label for label, _ in regions],
        date or "today",
    )

    background.add_task(_run_ingest, job_id, list(regions), date or None)

    return {
        "status": "accepted",
        "job_id": job_id,
        "regions": [{"label": label, "bbox": r_bbox} for label, r_bbox in regions],
        "date": date or "today",
        "note": (
            "Ingestion runs in the background. Poll /api/v1/fire/stats to see "
            "the new records once the processor has consumed them."
        ),
    }


def _run_ingest(job_id: str, regions: list, date: Optional[str]) -> None:
    """
    Realiza la descarga y publicación real para un trabajo planificado.

    Se ejecuta tras haberse enviado la respuesta HTTP. Los fallos se registran, no se elevan:
    una excepción aquí quedaría huérfana de petición y el emisor ya recibió su código 202.
    """
    try:
        client = FirmsClient()
    except ValueError as exc:
        # La respuesta 202 ya se envió: un fallo aquí no puede elevarse, solo
        # registrarse con el suficiente detalle para diagnosticarlo.
        logger.error("Ingest job %s: FIRMS client unavailable: %s", job_id, exc)
        return

    records: list = []
    per_region: Dict[str, int] = {}

    for label, region_bbox in regions:
        try:
            fetched = client.fetch_by_bbox(region_bbox, date=date)
        except Exception as exc:  # httpx.HTTPError y errores de parseo
            logger.error("Ingest job %s: FIRMS fetch failed for %s: %s", job_id, label, exc)
            continue
        per_region[label] = len(fetched)
        records.extend(fetched)

    if not records:
        logger.warning("Ingest job %s produced no records", job_id)
        return

    try:
        producer = create_producer()
    except Exception as exc:
        logger.error("Ingest job %s: Kafka unavailable: %s", job_id, exc)
        return

    try:
        published = run_ingestion(records, producer, topic=settings.KAFKA_INGEST_TOPIC)
    finally:
        producer.close()

    logger.info(
        "Ingest job %s done: fetched=%d published=%d per_region=%s",
        job_id,
        len(records),
        published,
        per_region,
    )
