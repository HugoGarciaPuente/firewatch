"""Metadatos de la aplicación y estado de los datos (/meta, /status)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Cookie

from firewatch.api import db
from firewatch.api.auth import verify_session
from firewatch.api.schemas import (
    AppMeta,
    MapTiles,
    ServiceStatus,
)
from firewatch.config import settings

from firewatch.api.routes.common import (
    READER_GUARDS,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["meta"], dependencies=READER_GUARDS)

@router.get("/meta")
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


@router.get("/status")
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
