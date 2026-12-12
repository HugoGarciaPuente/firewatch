"""Rutas de lectura de la API, una por dominio.

Todas comparten ``READER_GUARDS`` (límite por cliente y sesión o modo público).
La API no escribe: la ingesta es el servicio ``refresh`` o la CLI.
"""

from firewatch.api.routes import events, forecast, meta, news, statistics

ROUTERS = (meta.router, events.router, news.router, forecast.router, statistics.router)

__all__ = ["ROUTERS"]
