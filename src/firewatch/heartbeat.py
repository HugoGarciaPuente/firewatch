"""Latido de los workers para el healthcheck de Docker.

Los workers (processor, refresh, forecast, news) no sirven HTTP: un proceso
vivo pero colgado (un poll bloqueado, un bucle que ya no avanza) parecía sano en
``docker compose ps``. Cada ciclo completado toca ``FIREWATCH_HEARTBEAT``; el
healthcheck comprueba que el fichero es reciente::

    python -m firewatch.heartbeat --interval-minutes 30

Un latido vale ``2 × intervalo + 15 min``: se tolera un ciclo fallido o lento,
no dos. Sin la variable de entorno (CLI en el host) ``beat`` no hace nada.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import time
from pathlib import Path

GRACE_MINUTES = 15


def _path() -> Path | None:
    value = os.getenv("FIREWATCH_HEARTBEAT", "").strip()
    return Path(value) if value else None


def beat() -> None:
    path = _path()
    if path is None:
        return
    # Un latido perdido no debe tumbar el worker: el healthcheck lo verá.
    with contextlib.suppress(OSError):
        path.touch()


def max_age_seconds(interval_minutes: float) -> float:
    return (2 * interval_minutes + GRACE_MINUTES) * 60


def is_fresh(interval_minutes: float, now: float | None = None) -> bool:
    path = _path()
    if path is None:
        return False
    try:
        age = (now or time.time()) - path.stat().st_mtime
    except OSError:
        return False
    return age <= max_age_seconds(interval_minutes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Healthcheck por latido de un worker")
    parser.add_argument("--interval-minutes", type=float, required=True)
    args = parser.parse_args(argv)
    return 0 if is_fresh(args.interval_minutes) else 1


if __name__ == "__main__":
    sys.exit(main())
