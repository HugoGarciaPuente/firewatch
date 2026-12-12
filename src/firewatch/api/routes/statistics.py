"""Estadísticas por provincia y municipio para un día o un rango."""

from __future__ import annotations

import logging
from typing import Annotated, Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, status

from firewatch.api import db
from firewatch.api.schemas import (
    LocalityStats,
    ProvinceOption,
)

from firewatch.api.routes.common import (
    READER_GUARDS,
    parse_iso_date,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/fire", tags=["statistics"], dependencies=READER_GUARDS)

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
    date = parse_iso_date(date, "date")
    start_date = parse_iso_date(start_date, "start_date")
    end_date = parse_iso_date(end_date, "end_date")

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
                conditions.append(
                    "province_code = (SELECT code FROM provinces WHERE name = %s)"
                )
                params.append(province)

            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            located_conditions = [
                "locality->>'locality' IS NOT NULL",
                "locality->>'locality' <> ''",
            ]
            located_conditions.extend(conditions)
            located_where = "WHERE " + " AND ".join(located_conditions)
            province_where = "WHERE " + " AND ".join(["province_code IS NOT NULL", *conditions])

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
                       COUNT(DISTINCT province_code) AS provinces,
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
                SELECT p.name AS province,
                       COALESCE(MAX(e.locality->>'community'), '') AS community,
                       'España' AS country,
                       COUNT(*) AS events,
                       COUNT(DISTINCT NULLIF(e.locality->>'locality', '')) AS municipalities,
                       COUNT(*) FILTER (WHERE e.risk_level IN ('high', 'extreme')) AS high,
                       COALESCE(MAX(e.risk_score), 0) AS max_risk_score
                FROM fire_events e
                JOIN provinces p ON p.code = e.province_code
                {province_where}
                GROUP BY p.name
                ORDER BY events DESC, province
                LIMIT %s;
                """,
                tuple(params) + (limit,),
            )
            province_rows = cur.fetchall()

            cur.execute(
                f"""
                SELECT e.locality->>'locality' AS municipality,
                       COALESCE(p.name, '') AS province,
                       COALESCE(MAX(e.locality->>'community'), '') AS community,
                       'España' AS country,
                       COUNT(*) AS events,
                       COUNT(*) FILTER (WHERE e.risk_level IN ('high', 'extreme')) AS high,
                       COALESCE(MAX(e.risk_score), 0) AS max_risk_score
                FROM fire_events e
                LEFT JOIN provinces p ON p.code = e.province_code
                {located_where}
                GROUP BY 1, 2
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
                       COUNT(*) FILTER (WHERE risk_level IN ('high', 'extreme')) AS high,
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
                SELECT p.name AS province,
                       COALESCE(MAX(e.locality->>'community'), '') AS community,
                       'España' AS country,
                       COUNT(*) AS events
                FROM fire_events e
                JOIN provinces p ON p.code = e.province_code
                GROUP BY p.name
                ORDER BY p.name;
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
