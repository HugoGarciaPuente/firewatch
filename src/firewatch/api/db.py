"""Acceso a PostgreSQL para la API.

Cada endpoint abría su propia conexión con el mismo bloque ``try/except`` copiado
seis veces. Aquí vive una sola vez, con dos límites que antes no existían:

- ``connect_timeout``: con la base de datos caída, la petición falla en segundos
  con un 503 en vez de colgar un worker del threadpool.
- ``statement_timeout``: una consulta patológica (un rango de fechas enorme sobre
  una tabla grande) se corta en el servidor en lugar de bloquear el dashboard.

Se usa como gestor de contexto y no como dependencia de FastAPI a propósito: los
filtros se validan antes de conectar, de modo que una fecha mal escrita es un 422
inmediato aunque la base de datos no responda.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg2
from fastapi import HTTPException, status

from firewatch.config import settings

CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 15_000


@contextmanager
def connection() -> Iterator["psycopg2.extensions.connection"]:
    """Abre una conexión de solo lectura para una petición y la cierra siempre."""
    try:
        conn = psycopg2.connect(
            settings.POSTGRES_DSN,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
        )
    except psycopg2.OperationalError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from exc

    try:
        yield conn
    finally:
        conn.close()
