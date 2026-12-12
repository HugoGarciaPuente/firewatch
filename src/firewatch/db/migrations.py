"""
Migraciones versionadas del esquema de FireWatch.

Antes cada servicio creaba "sus" tablas con ``CREATE TABLE IF NOT EXISTS`` y una
lista creciente de ``ALTER TABLE`` que se ejecutaba en cada arranque; uno de esos
``ALTER COLUMN ... TYPE ... USING`` reescribía ``fire_events`` entera con un
bloqueo exclusivo cada vez que arrancaban la API o el procesador. Aquí hay una
sola fuente de verdad:

- Cada migración tiene un número y se aplica una vez, en su propia transacción,
  y queda anotada en ``schema_migrations``.
- ``pg_advisory_lock`` serializa a los servicios que arrancan a la vez (api,
  processor, forecast): el segundo espera y luego no encuentra nada pendiente.
- Las tres primeras son la línea base idempotente del esquema que ya existía,
  así que una base de datos creada por versiones anteriores se adopta sin
  perder datos; una vacía se crea desde cero con las mismas sentencias.

Las migraciones nunca se editan una vez publicadas: un cambio es una migración
nueva. ``test_db_integration.py`` las aplica sobre un PostGIS real.

Este módulo no importa psycopg2: recibe la conexión. Así puede importarse desde
cualquier nivel sin arrastrar el driver a la imagen de adquisición.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Clave arbitraria pero fija del bloqueo consultivo ("FIREWATC" en hex).
ADVISORY_LOCK_KEY = 0x4649524557415443

PROVINCES_GEOJSON = Path(__file__).resolve().parent.parent / "static" / "data" / "spain-provinces.geojson"

# Un foco fuera de todos los polígonos (costa simplificada, puertos) se asigna a
# la provincia más cercana si está a menos de esta distancia.
PROVINCE_SNAP_METERS = 5000


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[object], None]


def _sql(statement: str) -> Callable[[object], None]:
    def run(cur) -> None:
        cur.execute(statement)

    return run


# ---------------------------------------------------------------------------
# 1-3: línea base (el esquema de la versión 1.1, idempotente)
# ---------------------------------------------------------------------------

BASELINE_FIRE_EVENTS = """
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS fire_events (
    id SERIAL PRIMARY KEY,
    acq_date DATE NOT NULL,
    latitude DOUBLE PRECISION NOT NULL,
    longitude DOUBLE PRECISION NOT NULL,
    brightness DOUBLE PRECISION,
    scan DOUBLE PRECISION,
    track DOUBLE PRECISION,
    acquisition_date DATE,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    geom geometry(Point, 4326),
    risk_level VARCHAR(20) DEFAULT 'low',
    risk_score DOUBLE PRECISION DEFAULT 0.0,
    risk_factors JSONB DEFAULT '{}'::jsonb,
    locality JSONB,
    CONSTRAINT fire_events_natural_key UNIQUE (acq_date, latitude, longitude)
);

ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS risk_level VARCHAR(20) DEFAULT 'low';
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS risk_score DOUBLE PRECISION DEFAULT 0.0;
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS risk_factors JSONB DEFAULT '{}'::jsonb;
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS locality JSONB;
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS acq_time SMALLINT;
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS frp DOUBLE PRECISION;
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS confidence VARCHAR(10);
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS daynight CHAR(1);
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS satellite VARCHAR(16);

-- Las primeras versiones guardaban scan/track como INTEGER (truncaba a 0). Solo
-- se convierte si sigue siendo entero: la conversión reescribe la tabla.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'fire_events' AND column_name IN ('scan', 'track')
          AND data_type = 'integer'
    ) THEN
        ALTER TABLE fire_events
            ALTER COLUMN scan TYPE DOUBLE PRECISION USING scan::DOUBLE PRECISION,
            ALTER COLUMN track TYPE DOUBLE PRECISION USING track::DOUBLE PRECISION;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS fire_events_geom_idx ON fire_events USING GIST (geom);
CREATE INDEX IF NOT EXISTS fire_events_risk_level_idx ON fire_events (risk_level);
"""

BASELINE_CONFIRMED_FIRES = """
CREATE TABLE IF NOT EXISTS confirmed_fires (
    source VARCHAR(32) NOT NULL,
    source_id TEXT NOT NULL,
    country VARCHAR(2),
    firedate DATE NOT NULL,
    firedate_ts TIMESTAMPTZ,
    province TEXT,
    province_code CHAR(2),
    municipality TEXT,
    municipality_code TEXT,
    area_ha DOUBLE PRECISION,
    latitude DOUBLE PRECISION NOT NULL,
    longitude DOUBLE PRECISION NOT NULL,
    bbox DOUBLE PRECISION[],
    last_update TIMESTAMPTZ,
    geom geometry(Point, 4326),
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT confirmed_fires_natural_key PRIMARY KEY (source, source_id)
);
ALTER TABLE confirmed_fires ADD COLUMN IF NOT EXISTS province_code CHAR(2);
CREATE INDEX IF NOT EXISTS confirmed_fires_firedate_idx ON confirmed_fires (firedate);
CREATE INDEX IF NOT EXISTS confirmed_fires_province_idx ON confirmed_fires (province);
CREATE INDEX IF NOT EXISTS confirmed_fires_municipality_idx ON confirmed_fires (municipality);
CREATE INDEX IF NOT EXISTS confirmed_fires_geom_idx ON confirmed_fires USING GIST (geom);
CREATE INDEX IF NOT EXISTS confirmed_fires_province_code_idx ON confirmed_fires (province_code);
"""

BASELINE_FIRE_PREDICTIONS = """
CREATE TABLE IF NOT EXISTS fire_predictions (
    target_date DATE NOT NULL,
    province_code TEXT NOT NULL,
    province_name TEXT NOT NULL,
    probability DOUBLE PRECISION NOT NULL
        CHECK (probability >= 0 AND probability <= 1),
    probability_calibrated DOUBLE PRECISION NOT NULL
        CHECK (probability_calibrated >= 0 AND probability_calibrated <= 1),
    model_name TEXT NOT NULL,
    model_version TEXT NOT NULL,
    weather_source TEXT NOT NULL DEFAULT 'open-meteo-archive+forecast',
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fire_predictions_natural_key
        PRIMARY KEY (target_date, province_code, model_name)
);
CREATE INDEX IF NOT EXISTS fire_predictions_date_prob_idx
    ON fire_predictions (target_date, probability DESC);
"""

# ---------------------------------------------------------------------------
# 4: provincias como tabla de referencia
# ---------------------------------------------------------------------------

PROVINCES_TABLE = """
CREATE TABLE IF NOT EXISTS provinces (
    code CHAR(2) PRIMARY KEY CHECK (code ~ '^[0-9]{2}$'),
    name TEXT NOT NULL UNIQUE,
    geom geometry(MultiPolygon, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS provinces_geom_idx ON provinces USING GIST (geom);
"""


def _load_provinces(cur) -> None:
    """Carga las 52 provincias INE desde el GeoJSON que también pinta el mapa.

    Son límites generalizados (~30k vértices): sirven para asignar provincia a un
    punto sin red y para decidir si está en España, no para medir superficies.
    En la frontera entre provincias Nominatim (límites OSM exactos) acierta más,
    por eso la asignación espacial es la alternativa y no la primera opción.
    """
    from firewatch.services.provinces import PROVINCES

    data = json.loads(PROVINCES_GEOJSON.read_text(encoding="utf-8"))
    for feature in data["features"]:
        code = feature["properties"]["province_code"]
        # El nombre sale del catálogo INE de la aplicación, no del GeoJSON
        # ("Araba/Álava", "Santa Cruz De Tenerife"): una sola forma por provincia.
        cur.execute(
            """
            INSERT INTO provinces (code, name, geom)
            VALUES (%s, %s, ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)))
            ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name, geom = EXCLUDED.geom
            """,
            (code, PROVINCES[code].name, json.dumps(feature["geometry"])),
        )


PROVINCE_FUNCTION = f"""
-- Provincia INE de un punto: la que da el geocodificador si es un código válido;
-- si no, la que contiene el punto; si no, la más cercana a menos de
-- {PROVINCE_SNAP_METERS} m (costa generalizada). NULL = fuera de España.
CREATE OR REPLACE FUNCTION firewatch_province_for(
    lat DOUBLE PRECISION, lon DOUBLE PRECISION, hint TEXT DEFAULT NULL
) RETURNS CHAR(2) LANGUAGE sql STABLE AS $$
    WITH pt AS (SELECT ST_SetSRID(ST_MakePoint(lon, lat), 4326) AS g)
    SELECT COALESCE(
        (SELECT code FROM provinces WHERE code = hint),
        (SELECT p.code FROM provinces p, pt WHERE ST_Contains(p.geom, pt.g) LIMIT 1),
        (SELECT p.code FROM provinces p, pt
          WHERE ST_DWithin(p.geom::geography, pt.g::geography, {PROVINCE_SNAP_METERS})
          ORDER BY p.geom <-> pt.g LIMIT 1)
    )
$$;
"""

def _provinces_migration(cur) -> None:
    cur.execute(PROVINCES_TABLE)
    _load_provinces(cur)
    cur.execute(PROVINCE_FUNCTION)


# ---------------------------------------------------------------------------
# 5: limpieza de fire_events
# ---------------------------------------------------------------------------

FIRE_EVENTS_CLEANUP = """
-- acquisition_date era una copia exacta de acq_date en todas las filas.
ALTER TABLE fire_events DROP COLUMN IF EXISTS acquisition_date;

-- updated_at se escribía con CURRENT_TIMESTAMP de un servidor en UTC.
ALTER TABLE fire_events
    ALTER COLUMN updated_at TYPE TIMESTAMPTZ USING updated_at AT TIME ZONE 'UTC',
    ALTER COLUMN updated_at SET DEFAULT now();

-- geom deja de escribirse a mano: se deriva siempre de latitude/longitude, así
-- que no pueden contradecirse.
DROP INDEX IF EXISTS fire_events_geom_idx;
ALTER TABLE fire_events DROP COLUMN IF EXISTS geom;
ALTER TABLE fire_events ADD COLUMN geom geometry(Point, 4326)
    GENERATED ALWAYS AS (ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)) STORED;
CREATE INDEX fire_events_geom_idx ON fire_events USING GIST (geom);

-- Valores que la aplicación ya restringía; ahora también la base de datos.
UPDATE fire_events SET risk_level = 'low' WHERE risk_level IS NULL;
UPDATE fire_events SET risk_score = 0 WHERE risk_score IS NULL;
UPDATE fire_events SET risk_factors = '{}'::jsonb WHERE risk_factors IS NULL;
ALTER TABLE fire_events
    ALTER COLUMN risk_level SET NOT NULL,
    ALTER COLUMN risk_score SET NOT NULL,
    ALTER COLUMN risk_factors SET NOT NULL,
    ADD CONSTRAINT fire_events_risk_level_check
        CHECK (risk_level IN ('low', 'moderate', 'high', 'extreme')),
    ADD CONSTRAINT fire_events_risk_score_check
        CHECK (risk_score >= 0 AND risk_score <= 1),
    ADD CONSTRAINT fire_events_coordinates_check
        CHECK (latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180),
    ADD CONSTRAINT fire_events_acq_time_check
        CHECK (acq_time BETWEEN 0 AND 2359 AND acq_time % 100 < 60),
    ADD CONSTRAINT fire_events_confidence_check
        CHECK (confidence IN ('low', 'nominal', 'high')),
    ADD CONSTRAINT fire_events_daynight_check CHECK (daynight IN ('D', 'N')),
    ADD CONSTRAINT fire_events_frp_check CHECK (frp >= 0);

-- Provincia como columna con clave foránea, en lugar de un texto dentro del
-- JSON de Nominatim: las estadísticas agrupan y filtran por ella.
DROP INDEX IF EXISTS fire_events_province_idx;
ALTER TABLE fire_events
    ADD COLUMN IF NOT EXISTS province_code CHAR(2) REFERENCES provinces (code);
UPDATE fire_events
   SET province_code = firewatch_province_for(latitude, longitude, locality->>'province_code');
CREATE INDEX IF NOT EXISTS fire_events_province_date_idx
    ON fire_events (province_code, acq_date);
"""

# ---------------------------------------------------------------------------
# 6: contexto de cada foco (agrupación y persistencia) para el score
# ---------------------------------------------------------------------------

DETECTION_CONTEXT = """
-- Focos del mismo día a menos de 2 km (incluido el propio). Un incendio grande
-- deja decenas de píxeles; un foco aislado rara vez es un incendio confirmado.
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS cluster_size INTEGER
    CHECK (cluster_size >= 1);
-- Días distintos de los 60 anteriores con algún foco a menos de 500 m. Una
-- fuente que "arde" casi a diario es una industria o una antorcha, no un
-- incendio forestal.
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS persistent_days INTEGER
    CHECK (persistent_days BETWEEN 0 AND 60);
-- Versión del modelo que calculó risk_score, para poder recalcular solo lo viejo.
ALTER TABLE fire_events ADD COLUMN IF NOT EXISTS score_version TEXT;
CREATE INDEX IF NOT EXISTS fire_events_acq_date_idx ON fire_events (acq_date);
"""


# 7: noticias que contrastan los episodios de focos (municipio + días seguidos).
NEWS = """
CREATE TABLE news_articles (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    source_name TEXT,
    source_url TEXT,
    published_at TIMESTAMPTZ NOT NULL,
    provider TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Un artículo enlazado a un episodio: provincia + municipio y el rango de días
-- de los focos. ``province`` marca las noticias que solo nombran la provincia.
CREATE TABLE fire_news (
    province_code CHAR(2) NOT NULL REFERENCES provinces(code),
    municipality TEXT NOT NULL,
    article_id BIGINT NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE,
    match_level TEXT NOT NULL CHECK (match_level IN ('municipality', 'province')),
    first_date DATE NOT NULL,
    last_date DATE NOT NULL CHECK (last_date >= first_date),
    PRIMARY KEY (province_code, municipality, article_id)
);
CREATE INDEX fire_news_lookup_idx ON fire_news (province_code, municipality, first_date, last_date);
CREATE INDEX fire_news_article_idx ON fire_news (article_id);

-- Búsquedas hechas, para no repetirlas: un episodio pasado se busca una vez y
-- uno reciente se vuelve a buscar cada pocas horas mientras sigue activo.
CREATE TABLE news_searches (
    query TEXT PRIMARY KEY,
    province_code CHAR(2) NOT NULL REFERENCES provinces(code),
    municipality TEXT NOT NULL,
    first_date DATE NOT NULL,
    last_date DATE NOT NULL,
    results INTEGER NOT NULL CHECK (results >= 0),
    matched INTEGER NOT NULL CHECK (matched >= 0),
    searched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline fire_events", _sql(BASELINE_FIRE_EVENTS)),
    Migration(2, "baseline confirmed_fires", _sql(BASELINE_CONFIRMED_FIRES)),
    Migration(3, "baseline fire_predictions", _sql(BASELINE_FIRE_PREDICTIONS)),
    Migration(4, "provinces reference table", _provinces_migration),
    Migration(5, "fire_events types, constraints and province_code", _sql(FIRE_EVENTS_CLEANUP)),
    Migration(6, "detection context columns", _sql(DETECTION_CONTEXT)),
    Migration(7, "news cross-check", _sql(NEWS)),
)


def applied_versions(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('schema_migrations') IS NOT NULL")
        if not cur.fetchone()[0]:
            return set()
        cur.execute("SELECT version FROM schema_migrations")
        return {row[0] for row in cur.fetchall()}


def migrate(conn, migrations: tuple[Migration, ...] = MIGRATIONS) -> list[int]:
    """Aplica las migraciones pendientes en orden y devuelve las versiones aplicadas.

    Cada una va en su propia transacción: si falla, se revierte entera, no se
    anota y la excepción sube (el servicio no arranca con un esquema a medias).
    """
    conn.autocommit = False
    applied: list[int] = []
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
    conn.commit()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        conn.commit()
        done = applied_versions(conn)
        for migration in sorted(migrations, key=lambda m: m.version):
            if migration.version in done:
                continue
            try:
                with conn.cursor() as cur:
                    migration.apply(cur)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                        (migration.version, migration.name),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                logger.exception("Migration %d (%s) failed", migration.version, migration.name)
                raise
            logger.info("Applied migration %d: %s", migration.version, migration.name)
            applied.append(migration.version)
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
        conn.commit()
    return applied
