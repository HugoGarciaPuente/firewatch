"""Esquema, migraciones y SQL espacial contra un PostGIS real.

Lo que los dobles de prueba no pueden comprobar: que las migraciones corren de
verdad (también sobre una base de la versión 1.1 con datos), que la función de
provincias responde lo esperado y que el contexto de los focos (grupo,
persistencia) sale del SQL que lo calcula.

Se ejecutan solo con ``FIREWATCH_TEST_DSN`` apuntando a un PostgreSQL con
PostGIS en el que el usuario pueda crear bases de datos; cada prueba usa una
base nueva y la borra al terminar. En local:

    FIREWATCH_TEST_DSN=postgresql://firewatch:firewatch@localhost:5432/postgres \
        python -m pytest -m integration

CI levanta un servicio ``postgis/postgis`` para este trabajo.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from firewatch.db import MIGRATIONS, applied_versions, migrate  # noqa: E402
from firewatch.services.processing import (  # noqa: E402
    purge_out_of_scope,
    refresh_detection_context,
    upsert_record,
)

ADMIN_DSN = os.environ.get("FIREWATCH_TEST_DSN")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ADMIN_DSN, reason="FIREWATCH_TEST_DSN not set"),
]


def _dsn_for(database: str) -> str:
    base, _, _ = ADMIN_DSN.rpartition("/")
    return f"{base}/{database}"


@pytest.fixture
def empty_db():
    name = f"firewatch_test_{uuid.uuid4().hex[:10]}"
    admin = psycopg2.connect(ADMIN_DSN)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    conn = psycopg2.connect(_dsn_for(name))
    try:
        yield conn
    finally:
        conn.close()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


@pytest.fixture
def db(empty_db):
    migrate(empty_db)
    return empty_db


def _scalar(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


def _record(day, lat, lon, **extra):
    record = {"acq_date": str(day), "latitude": lat, "longitude": lon, "brightness": 330.0}
    record.update(extra)
    return record


SPAIN = {"country": "España", "country_code": "es"}


# --- migraciones -----------------------------------------------------------


def test_migrations_build_an_empty_database_and_are_idempotent(empty_db):
    assert migrate(empty_db) == [m.version for m in MIGRATIONS]
    assert migrate(empty_db) == []
    assert applied_versions(empty_db) == {m.version for m in MIGRATIONS}
    assert _scalar(empty_db, "SELECT COUNT(*) FROM provinces") == 52


def test_a_release_1_1_database_is_upgraded_without_losing_rows(empty_db):
    """La base de producción existía antes de las migraciones: se adopta, no se recrea."""
    with empty_db.cursor() as cur:
        cur.execute(
            """
            CREATE EXTENSION IF NOT EXISTS postgis;
            CREATE TABLE fire_events (
                id SERIAL PRIMARY KEY,
                acq_date DATE NOT NULL,
                latitude DOUBLE PRECISION NOT NULL,
                longitude DOUBLE PRECISION NOT NULL,
                brightness DOUBLE PRECISION,
                scan INTEGER,
                track INTEGER,
                acquisition_date DATE,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                geom geometry(Point, 4326),
                risk_level VARCHAR(20) DEFAULT 'low',
                risk_score DOUBLE PRECISION DEFAULT 0.0,
                risk_factors JSONB DEFAULT '{}'::jsonb,
                locality JSONB,
                CONSTRAINT fire_events_natural_key UNIQUE (acq_date, latitude, longitude)
            );
            INSERT INTO fire_events (acq_date, latitude, longitude, scan, track,
                                     acquisition_date, geom, risk_level, risk_score, locality)
            VALUES ('2026-08-12', 42.43, -6.98, 1, 1, '2026-08-12',
                    ST_SetSRID(ST_MakePoint(-6.98, 42.43), 4326), 'high', 0.6,
                    '{"province": "León", "province_code": "24", "country_code": "es"}');
            """
        )
    empty_db.commit()

    migrate(empty_db)

    with empty_db.cursor() as cur:
        cur.execute(
            "SELECT province_code, ST_X(geom), ST_Y(geom), pg_typeof(scan)::text, "
            "pg_typeof(updated_at)::text FROM fire_events"
        )
        assert cur.fetchone() == ("24", -6.98, 42.43, "double precision",
                                  "timestamp with time zone")
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_name = 'fire_events' AND column_name = 'acquisition_date'"
        )
        assert cur.fetchone()[0] == 0


def test_a_failed_migration_is_rolled_back_and_not_recorded(db):
    from firewatch.db.migrations import Migration, _sql

    broken = MIGRATIONS + (
        Migration(999, "broken", _sql("CREATE TABLE half_done (x int); SELECT no_such_fn()")),
    )
    with pytest.raises(psycopg2.Error):
        migrate(db, broken)
    assert 999 not in applied_versions(db)
    assert _scalar(db, "SELECT to_regclass('half_done')") is None


# --- provincias ------------------------------------------------------------


@pytest.mark.parametrize(
    ("lat", "lon", "hint", "expected"),
    [
        (40.4168, -3.7038, None, "28"),  # Madrid
        (39.4713, -6.3722, None, "10"),  # Cáceres, no Badajoz
        (28.4636, -16.2518, None, "38"),  # Santa Cruz de Tenerife
        (37.0194, -7.9304, None, None),  # Faro, Portugal
        (43.6047, 1.4442, None, None),  # Toulouse
        # Andorra la Vella queda a menos de 5 km del polígono simplificado de
        # Lleida y se asignaría a "25"; no llega a guardarse porque Nominatim
        # devuelve country_code "ad" y upsert_record lo rechaza antes.
        (40.4168, -3.7038, "45", "45"),  # el código de Nominatim manda
        (40.4168, -3.7038, "99", "28"),  # un código inválido se ignora
    ],
)
def test_province_for_a_point(db, lat, lon, hint, expected):
    assert _scalar(db, "SELECT firewatch_province_for(%s, %s, %s)", (lat, lon, hint)) == expected


def test_constraints_reject_impossible_detections(db):
    upsert_record(db, _record("2026-08-01", 42.0, -7.0), location=SPAIN)
    for column, value in (("risk_score", 1.5), ("acq_time", 1261), ("daynight", "X")):
        with pytest.raises(psycopg2.errors.CheckViolation), db.cursor() as cur:
            cur.execute(f"UPDATE fire_events SET {column} = %s", (value,))
        db.rollback()


# --- escritura y contexto de los focos --------------------------------------


def test_upsert_generates_geometry_and_never_blanks_the_locality(db):
    point = _record("2026-08-01", 42.43, -6.98, frp="12.5", daynight="N")
    upsert_record(db, point, location={**SPAIN, "locality": "Ponferrada", "province_code": "24"})
    upsert_record(db, point, location=None)  # reemisión de FIRMS con Nominatim caído

    with db.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*), MAX(locality->>'locality'), MAX(province_code), "
            "MAX(ST_X(geom)), MAX(frp) FROM fire_events"
        )
        assert cur.fetchone() == (1, "Ponferrada", "24", -6.98, 12.5)


def test_context_counts_the_cluster_and_flags_a_persistent_site(db):
    day = date(2026, 8, 20)
    # Un frente: tres focos a menos de 2 km el mismo día, y uno aislado a 30 km.
    for i in range(3):
        upsert_record(db, _record(day, 42.40 + i * 0.005, -6.90, frp="20"), location=SPAIN)
    upsert_record(db, _record(day, 42.70, -6.60, frp="20"), location=SPAIN)
    # Una chimenea: el mismo píxel cada día durante las dos semanas anteriores.
    for back in range(1, 15):
        upsert_record(db, _record(day - timedelta(days=back), 41.50, -5.70, frp="20"), location=SPAIN)
    upsert_record(db, _record(day, 41.50, -5.70, frp="20"), location=SPAIN)

    changed = refresh_detection_context(db, [day - timedelta(days=d) for d in range(15)])
    assert changed > 0

    rows = {}
    with db.cursor() as cur:
        cur.execute(
            "SELECT latitude, cluster_size, persistent_days, risk_score, score_version "
            "FROM fire_events WHERE acq_date = %s",
            (day,),
        )
        for lat, cluster, persistent, score, version in cur.fetchall():
            rows[round(lat, 3)] = (cluster, persistent, score, version)

    assert rows[42.40][:2] == (3, 0)
    assert rows[42.70][:2] == (1, 0)
    assert rows[41.50][:2] == (1, 14)
    assert rows[42.40][2] > rows[42.70][2] > rows[41.50][2]
    assert all(version for *_, version in rows.values())
    # Volver a calcular no cambia nada.
    assert refresh_detection_context(db, [day]) == 0


def test_purge_removes_points_outside_every_province(db, monkeypatch):
    from firewatch.config import settings

    monkeypatch.setattr(settings, "FIREWATCH_COUNTRY_CODES", "es")
    upsert_record(db, _record("2026-08-01", 40.4168, -3.7038), location=SPAIN)
    upsert_record(db, _record("2026-08-01", 37.0194, -7.9304), location=None)  # Faro

    assert purge_out_of_scope(db, dry_run=True) == 1
    assert purge_out_of_scope(db) == 1
    assert _scalar(db, "SELECT COUNT(*) FROM fire_events") == 1


# --- noticias --------------------------------------------------------------


def test_news_episodes_group_consecutive_days_and_skip_persistent_sites(db):
    from datetime import datetime, timezone

    from firewatch.clients.news import NewsItem
    from firewatch.services import news

    niebla = {**SPAIN, "locality": "Niebla", "province_code": "21"}
    chimney = {**SPAIN, "locality": "Huelva", "province_code": "21"}
    # Niebla: tres días seguidos, un hueco y otro día -> dos episodios.
    for day in (date(2026, 8, 13), date(2026, 8, 14), date(2026, 8, 15), date(2026, 8, 20)):
        for i in range(3):
            upsert_record(db, _record(day, 37.35 + i * 0.004, -6.68, frp="40"), location=niebla)
    # Una chimenea que arde a diario desde julio no merece búsqueda.
    for back in range(30):
        upsert_record(db, _record(date(2026, 8, 15) - timedelta(days=back), 37.25, -6.95,
                                  frp="40"), location=chimney)
    refresh_detection_context(db, [date(2026, 7, 15) + timedelta(days=d) for d in range(40)])

    episodes = news.find_episodes(db, date(2026, 8, 10), date(2026, 8, 25), min_score=0.0,
                                  min_detections=1)
    spans = [(e.municipality, e.first_date, e.last_date) for e in episodes]
    assert ("Niebla", date(2026, 8, 13), date(2026, 8, 15)) in spans
    assert ("Niebla", date(2026, 8, 20), date(2026, 8, 20)) in spans
    assert all(municipality != "Huelva" for municipality, *_ in spans)

    first = next(e for e in episodes if e.first_date == date(2026, 8, 13))
    article = NewsItem("El incendio de Niebla supera las 8.000 hectáreas", "https://n/1",
                       "EL PAÍS", "https://elpais.com",
                       datetime(2026, 8, 14, 7, tzinfo=timezone.utc))
    assert news.store(db, first, [article], "municipality") == 1
    assert news.store(db, first, [article], "municipality") == 1  # idempotente
    db.commit()
    assert _scalar(db, "SELECT COUNT(*) FROM fire_news") == 1
    assert _scalar(db, "SELECT COUNT(*) FROM news_articles") == 1
