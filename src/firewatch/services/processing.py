"""Consumidor / procesador de Kafka para datos de FIRMS.

Consume registros crudos de FIRMS desde el topic de ingesta, los normaliza, los
enriquece (meteorología del paso, localidad) y los persiste en PostGIS con un
upsert idempotente en la clave natural ``(acq_date, latitude, longitude)``:
reprocesar el mismo mensaje nunca duplica filas.

El riesgo de un foco depende de sus vecinos (cuántos focos hay alrededor ese día
y cuántos días ha habido focos en el mismo sitio), así que no se puede fijar al
insertar: cada fila entra con un score provisional y, al terminar cada lote,
``refresh_detection_context`` recalcula el contexto y el score de los días
tocados. El esquema lo gestiona ``firewatch.db.migrations``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from typing import Dict, Optional

from kafka import KafkaConsumer
from kafka.structs import OffsetAndMetadata, TopicPartition

from firewatch.heartbeat import beat
from firewatch.config import country_in_scope, settings, tracked_country_codes
from firewatch.db import migrate
from firewatch.services.risk import DetectionFeatures, assess, load_model, weather_factors

logger = logging.getLogger(__name__)

DB_RECONNECT_DELAYS = (1.0, 2.0, 5.0)


class DatabaseUnavailable(RuntimeError):
    """The processor could not recover a PostgreSQL connection."""


def create_consumer(
    bootstrap_servers: str | None = None,
    topic: str | None = None,
    group_id: str = "firewatch-processing",
) -> KafkaConsumer:
    """Crea y devuelve un consumidor de Kafka configurado."""
    return KafkaConsumer(
        topic or settings.KAFKA_INGEST_TOPIC,
        bootstrap_servers=bootstrap_servers or settings.KAFKA_BOOTSTRAP_SERVERS,
        group_id=group_id,
        # El offset solo se confirma después de que la fila esté en Postgres.
        # Con auto-commit, Kafka avanza la posición al hacer poll y un crash
        # puede perder mensajes que nunca llegaron a la base de datos.
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        session_timeout_ms=30000,        # 30s (por defecto 10s)
        heartbeat_interval_ms=3000,      # 3s
        max_poll_interval_ms=300000,     # 5min
        # La geocodificación inversa cuesta ~1.1 s por registro. Un lote de 500
        # tardaría ~9 min y superaría max_poll_interval_ms: el grupo expulsa al
        # consumidor a mitad de lote y lo reasigna. 25 lo mantiene por debajo.
        max_poll_records=25
    )


def _connect_db():
    """Open a PostgreSQL connection without importing psycopg2 at module level."""
    import psycopg2

    return psycopg2.connect(settings.POSTGRES_DSN)


def _is_connection_error(exc: BaseException) -> bool:
    """True for failures that a fresh PostgreSQL connection can recover from."""
    try:
        import psycopg2
    except ImportError:
        return False
    return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))


def _reconnect_database(conn):
    """Close a broken connection and retry with bounded exponential backoff."""
    with contextlib.suppress(Exception):
        conn.close()

    last_error = None
    for delay in DB_RECONNECT_DELAYS:
        time.sleep(delay)
        try:
            new_conn = _connect_db()
            migrate(new_conn)
            logger.warning("Reconnected to PostgreSQL; resuming processing")
            return new_conn
        except Exception as exc:
            last_error = exc
            logger.error("PostgreSQL reconnect failed: %s", exc)

    raise DatabaseUnavailable("could not reconnect to PostgreSQL") from last_error


def _upsert_with_reconnect(conn, record: Dict, weather, location, can_reconnect: bool):
    """Persist one record, reconnecting and retrying the same message on connection loss.

    The Kafka offset is not committed until this function returns, so a reconnect
    either persists the current message or stops the consumer; it never skips it.
    """
    attempt = 0
    while True:
        try:
            return conn, upsert_record(conn, record, weather=weather, location=location)
        except Exception as exc:
            if not can_reconnect or not _is_connection_error(exc):
                raise
            if attempt >= len(DB_RECONNECT_DELAYS):
                raise DatabaseUnavailable("could not persist record after reconnect") from exc

            logger.error("PostgreSQL connection lost while persisting record: %s", exc)
            with contextlib.suppress(Exception):
                conn.rollback()
            conn = _reconnect_database(conn)
            attempt += 1


def _commit_message(consumer, message) -> None:
    """Commit exactly the offset of ``message`` once it has been handled.

    Committing after each message (instead of ``consumer.commit()``) avoids
    marking later messages from the same poll as consumed before they are
    processed. Stub consumers used by tests may not expose ``commit``.
    """
    commit = getattr(consumer, "commit", None)
    if commit is None:
        return

    topic = getattr(message, "topic", None)
    partition = getattr(message, "partition", None)
    offset = getattr(message, "offset", None)
    if topic is None or partition is None or offset is None:
        # Compatibility with simple test doubles that only model ``value``.
        commit()
        return

    commit(
        {
            TopicPartition(topic, partition): OffsetAndMetadata(offset + 1, ""),
        }
    )


class InvalidRecord(ValueError):
    """Lanzada cuando un registro no puede persistirse (campos clave ausentes o inválidos)."""


class OutOfScope(InvalidRecord):
    """El punto geocodificado cae en un país fuera de ``FIREWATCH_COUNTRY_CODES``.

    Hereda de ``InvalidRecord`` porque el consumidor ya sabe descartar esos
    mensajes sin detener la partición; la excepción propia solo permite
    contarlos y registrarlos aparte.
    """


def _first_present(record: Dict, *keys: str):
    """
    Devuelve la primera clave presente y no nula.

    Deliberadamente no es ``record.get(k) or record.get(k2)``: eso trataría un
    ``0.0`` legítimo (ej. latitud en el ecuador) como ausente.
    """
    for key in keys:
        value = record.get(key)
        if value is not None and value != "":
            return value
    return None


def record_to_row(record: Dict) -> tuple:
    """
    Convierte un diccionario crudo de FIRMS en una tupla para la base de datos.

    Lanza
    -----
    InvalidRecord
        Cuando ``acq_date`` o las coordenadas faltan o están fuera de rango, o caen en Argelia.
    """
    acq_date = _first_present(record, "acq_date", "date")
    if not acq_date or not isinstance(acq_date, str) or len(acq_date) != 10:
        raise InvalidRecord(f"missing or malformed acq_date: {acq_date!r}")

    raw_lat = _first_present(record, "latitude", "lat")
    raw_lon = _first_present(record, "longitude", "lon")
    if raw_lat is None or raw_lon is None:
        raise InvalidRecord("record has no latitude/longitude")

    try:
        latitude = float(raw_lat)
        longitude = float(raw_lon)
    except (TypeError, ValueError) as exc:
        raise InvalidRecord(f"non-numeric coordinates: {raw_lat!r}, {raw_lon!r}") from exc

    if not (-90.0 <= latitude <= 90.0):
        raise InvalidRecord(f"latitude out of range: {latitude}")
    if not (-180.0 <= longitude <= 180.0):
        raise InvalidRecord(f"longitude out of range: {longitude}")
    if 35.0 <= latitude < 37.0 and longitude > -1.8:
        raise InvalidRecord(
            f"coordinate ({latitude}, {longitude}) is in North Africa/Algeria (outside project scope)"
        )

    raw_brightness = _first_present(record, "brightness", "bright_ti4")
    try:
        brightness = float(raw_brightness) if raw_brightness is not None else None
    except (TypeError, ValueError):
        brightness = None

    def _optional_float(key):
        raw = _first_present(record, key)
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    scan = _optional_float("scan")
    track = _optional_float("track")
    return (acq_date, latitude, longitude, brightness, scan, track)


# FIRMS escribe la confianza de VIIRS como n/l/h y la de MODIS como 0-100.
_CONFIDENCE_CODES = {"l": "low", "n": "nominal", "h": "high"}


def _parse_acq_time(raw) -> Optional[int]:
    """``acq_time`` de FIRMS como entero HHMM, o None si no es una hora válida.

    FIRMS no rellena con ceros: "211" son las 02:11, no las 21:10.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    hours, minutes = divmod(value, 100)
    if 0 <= hours <= 23 and 0 <= minutes <= 59:
        return value
    return None


def _parse_confidence(raw) -> Optional[str]:
    """Normaliza la confianza a low/nominal/high (umbrales MODIS 30/80)."""
    if raw is None or raw == "":
        return None
    text = str(raw).strip().lower()
    if text in ("low", "nominal", "high"):
        return text
    if text in _CONFIDENCE_CODES:
        return _CONFIDENCE_CODES[text]
    try:
        percent = float(text)
    except ValueError:
        return None
    if percent < 30:
        return "low"
    return "nominal" if percent < 80 else "high"


def detection_details(record: Dict) -> tuple:
    """(acq_time, frp, confidence, daynight, satellite) de un registro FIRMS.

    Todos opcionales: un campo ausente o malformado se guarda como NULL, nunca
    descarta el foco.
    """
    frp_raw = _first_present(record, "frp")
    try:
        frp = float(frp_raw) if frp_raw is not None else None
    except (TypeError, ValueError):
        frp = None
    daynight_raw = str(_first_present(record, "daynight") or "").strip().upper()[:1]
    daynight = daynight_raw if daynight_raw in ("D", "N") else None
    satellite = _first_present(record, "satellite")
    return (
        _parse_acq_time(_first_present(record, "acq_time")),
        frp,
        _parse_confidence(_first_present(record, "confidence")),
        daynight,
        str(satellite).strip()[:16] if satellite is not None else None,
    )


def stored_locality(conn, record: Dict) -> Optional[Dict]:
    """Localidad ya guardada para este punto, o None.

    FIRMS reemite los últimos días en cada refresco. Sin esta consulta, cada
    reinicio del procesador volvía a pedir a Nominatim (1 req/s) cientos de
    puntos que ya estaban resueltos. ``{}`` (sin topónimo) también cuenta como
    resuelto. Cualquier error devuelve None y se geocodifica como siempre.
    """
    try:
        row = record_to_row(record)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT locality FROM fire_events
                WHERE acq_date = %s AND latitude = %s AND longitude = %s
                  AND locality IS NOT NULL
                """,
                (row[0], row[1], row[2]),
            )
            found = cur.fetchone()
    except Exception:
        with contextlib.suppress(Exception):
            conn.rollback()
        return None
    if not found:
        return None
    value = found[0]
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else None


def upsert_record(
    conn,
    record: Dict,
    weather: Optional[Dict] = None,
    location: Optional[Dict] = None,
) -> Dict:
    """
    Inserta de forma idempotente un registro de FIRMS en ``fire_events``.

    ``location`` es la toponimia geocodificada. Nunca se sobrescribe con NULL: FIRMS
    reemite días recientes, por lo que una ingesta posterior del mismo punto puede
    llegar mientras la geocodificación está desactivada o Nominatim caído.

    La provincia se resuelve en la base de datos (``firewatch_province_for``): el
    código INE de Nominatim si lo hay, si no el polígono que contiene el punto.
    ``geom`` es una columna generada a partir de latitud y longitud.

    El score se guarda provisional (foco aislado, sin persistencia); el lote lo
    recalcula con ``refresh_detection_context``.

    Lanza ``OutOfScope`` si la localidad resuelta pertenece a un país fuera del
    ámbito (``FIREWATCH_COUNTRY_CODES``).
    """
    row = record_to_row(record)
    if not country_in_scope(location):
        raise OutOfScope(
            f"point ({row[1]}, {row[2]}) is in "
            f"{location.get('country') or location.get('country_code')}, "
            f"outside {sorted(tracked_country_codes())}"
        )
    details = detection_details(record)
    factors = weather_factors(weather) or {}
    risk = assess(
        DetectionFeatures(
            frp=details[1],
            cluster_size=1,
            persistent_days=0,
            night=details[3] == "N" if details[3] else None,
        )
    )
    locality_json = json.dumps(location, ensure_ascii=False) if location else None
    province_hint = (location or {}).get("province_code")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO fire_events
                (acq_date, latitude, longitude, brightness, scan, track,
                 acq_time, frp, confidence, daynight, satellite,
                 risk_level, risk_score, risk_factors, score_version,
                 locality, province_code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,
                    %s::jsonb, firewatch_province_for(%s, %s, %s))
            ON CONFLICT (acq_date, latitude, longitude) DO UPDATE SET
                brightness    = EXCLUDED.brightness,
                scan          = EXCLUDED.scan,
                track         = EXCLUDED.track,
                acq_time      = COALESCE(EXCLUDED.acq_time, fire_events.acq_time),
                frp           = COALESCE(EXCLUDED.frp, fire_events.frp),
                confidence    = COALESCE(EXCLUDED.confidence, fire_events.confidence),
                daynight      = COALESCE(EXCLUDED.daynight, fire_events.daynight),
                satellite     = COALESCE(EXCLUDED.satellite, fire_events.satellite),
                risk_factors  = CASE WHEN EXCLUDED.risk_factors = '{}'::jsonb
                                     THEN fire_events.risk_factors
                                     ELSE EXCLUDED.risk_factors END,
                locality      = COALESCE(EXCLUDED.locality, fire_events.locality),
                -- La pista de Nominatim es la localidad que queda guardada, no
                -- la de esta reemisión: con Nominatim caído no debe ganar el polígono.
                province_code = COALESCE(
                    firewatch_province_for(
                        EXCLUDED.latitude, EXCLUDED.longitude,
                        COALESCE(EXCLUDED.locality, fire_events.locality)->>'province_code'),
                    fire_events.province_code),
                updated_at    = now()
            """,
            (
                *row,
                *details,
                risk["risk_level"],
                risk["score"],
                json.dumps(factors),
                risk["score_version"],
                locality_json,
                row[1],
                row[2],
                province_hint,
            ),
        )
    conn.commit()
    logger.info("Upserted FIRMS record (%s, %s)", row[1], row[2])
    return risk


def spatial_province(conn, latitude: float, longitude: float) -> Optional[str]:
    """Provincia INE por geometría (sin red), o None si el punto no está en España."""
    with conn.cursor() as cur:
        cur.execute("SELECT firewatch_province_for(%s, %s, NULL)", (latitude, longitude))
        found = cur.fetchone()
    return found[0] if found else None


def spain_only() -> bool:
    """True si el ámbito es solo España: entonces la geometría basta para descartar."""
    return tracked_country_codes() == {"es"}


# Ventana de persistencia y radios del contexto. Deben coincidir con los que usa
# ``firewatch.ml.detection`` para ajustar el modelo.
CLUSTER_RADIUS_M = 2000
PERSISTENCE_RADIUS_M = 500
PERSISTENCE_WINDOW_DAYS = 60


def refresh_detection_context(conn, dates) -> int:
    """
    Recalcula ``cluster_size``, ``persistent_days`` y el score de los días dados.

    El tamaño del grupo de un día crece con cada paso del satélite, y la
    persistencia de un día depende de los 60 anteriores, así que un día nuevo
    también cambia la de los 60 siguientes. Todo se hace en SQL por conjuntos
    (índice GiST sobre ``geom``) y el score en Python con los coeficientes del
    modelo. Devuelve las filas cuyo score cambió.
    """
    dates = sorted({str(d) for d in dates if d})
    if not dates:
        return 0
    first, last = dates[0], dates[-1]
    with conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE fire_events e SET cluster_size = c.n
            FROM (
                SELECT a.id, COUNT(*) AS n
                FROM fire_events a
                JOIN fire_events b
                  ON b.acq_date = a.acq_date
                 AND ST_DWithin(a.geom::geography, b.geom::geography, {CLUSTER_RADIUS_M})
                WHERE a.acq_date = ANY(%s::date[])
                GROUP BY a.id
            ) c
            WHERE e.id = c.id AND e.cluster_size IS DISTINCT FROM c.n
            """,
            (dates,),
        )
        cur.execute(
            f"""
            UPDATE fire_events e SET persistent_days = p.n
            FROM (
                SELECT a.id, COUNT(DISTINCT b.acq_date) AS n
                FROM fire_events a
                LEFT JOIN fire_events b
                  ON b.acq_date BETWEEN a.acq_date - {PERSISTENCE_WINDOW_DAYS} AND a.acq_date - 1
                 AND ST_DWithin(a.geom::geography, b.geom::geography, {PERSISTENCE_RADIUS_M})
                WHERE a.acq_date BETWEEN %s::date AND %s::date + {PERSISTENCE_WINDOW_DAYS}
                GROUP BY a.id
            ) p
            WHERE e.id = p.id AND e.persistent_days IS DISTINCT FROM p.n
            """,
            (first, last),
        )
        cur.execute(
            f"""
            SELECT id, frp, cluster_size, persistent_days,
                   daynight, risk_score, score_version
            FROM fire_events
            WHERE acq_date BETWEEN %s::date AND %s::date + {PERSISTENCE_WINDOW_DAYS}
            """,
            (first, last),
        )
        rows = cur.fetchall()
        model = load_model()
        changes = []
        for row_id, frp, cluster, persistent, daynight, old_score, old_version in rows:
            risk = assess(
                DetectionFeatures(
                    frp=frp,
                    cluster_size=cluster,
                    persistent_days=persistent,
                    night=daynight == "N" if daynight else None,
                ),
                model,
            )
            if old_score != risk["score"] or old_version != risk["score_version"]:
                changes.append((row_id, risk["score"], risk["risk_level"], risk["score_version"]))
        for start in range(0, len(changes), 1000):
            chunk = changes[start : start + 1000]
            cur.execute(
                "UPDATE fire_events e SET risk_score = v.score, risk_level = v.level, "
                "score_version = v.version "
                "FROM (SELECT * FROM unnest(%s::int[], %s::float8[], %s::text[], %s::text[])) "
                "AS v(id, score, level, version) WHERE e.id = v.id",
                (
                    [c[0] for c in chunk],
                    [c[1] for c in chunk],
                    [c[2] for c in chunk],
                    [c[3] for c in chunk],
                ),
            )
    conn.commit()
    return len(changes)


def purge_out_of_scope(conn, dry_run: bool = False) -> int:
    """
    Elimina (o cuenta, con ``dry_run``) los focos ya guardados cuyo país
    geocodificado no pertenece a ``FIREWATCH_COUNTRY_CODES``.

    Existe porque el filtro del procesador solo protege las filas nuevas: el
    histórico se ingestó cuando el ámbito se definía únicamente por bbox, y esas
    cajas rectangulares incluyen Portugal y el sur de Francia.

    Si el ámbito es solo España también borra las filas sin provincia: están a
    más de 5 km de cualquier provincia (Portugal, Andorra, mar) aunque Nominatim
    no llegara a resolverlas. Con otro ámbito, las filas sin país resuelto se
    dejan, porque todavía pueden geocodificarse. Es idempotente.
    """
    codes = sorted(tracked_country_codes())
    if not codes:
        # `<> ALL('{}')` es cierto para toda fila con país: un ámbito vacío
        # borraría el dataset entero en silencio.
        raise ValueError("FIREWATCH_COUNTRY_CODES is empty; refusing to purge everything")

    where = """
        (COALESCE(locality->>'country_code', '') <> ''
         AND LOWER(locality->>'country_code') <> ALL(%s))
    """
    if spain_only():
        where += " OR province_code IS NULL"
    with conn.cursor() as cur:
        if dry_run:
            cur.execute(f"SELECT COUNT(*) FROM fire_events WHERE {where}", (codes,))
            return int(cur.fetchone()[0])
        cur.execute(f"DELETE FROM fire_events WHERE {where} RETURNING id", (codes,))
        removed = len(cur.fetchall())
    conn.commit()
    return removed


def enrich_detections(conn, records) -> int:
    """
    Completa hora, FRP, confianza, día/noche y satélite de focos ya guardados.

    Solo actualiza filas existentes (misma clave natural) y solo los campos que
    están a NULL: no crea focos, no recalcula el riesgo y no llama a Open-Meteo
    ni a Nominatim. Es la forma barata de rellenar el histórico guardado antes
    de que el procesador conservara esos campos. Devuelve las filas tocadas.
    """
    updated = 0
    with conn.cursor() as cur:
        for record in records:
            try:
                row = record_to_row(record)
            except InvalidRecord:
                continue
            details = detection_details(record)
            if all(value is None for value in details):
                continue
            cur.execute(
                """
                UPDATE fire_events SET
                    acq_time   = COALESCE(acq_time, %s),
                    frp        = COALESCE(frp, %s),
                    confidence = COALESCE(confidence, %s),
                    daynight   = COALESCE(daynight, %s),
                    satellite  = COALESCE(satellite, %s)
                WHERE acq_date = %s AND latitude = %s AND longitude = %s
                  AND (acq_time IS NULL OR frp IS NULL OR confidence IS NULL
                       OR daynight IS NULL OR satellite IS NULL)
                """,
                (*details, row[0], row[1], row[2]),
            )
            updated += max(cur.rowcount or 0, 0)
    conn.commit()
    return updated


def _refresh_touched(conn, touched_dates: set, can_reconnect: bool):
    """Recalcula el contexto de los días del lote. Un fallo no pierde mensajes.

    Los mensajes ya están confirmados y sus filas guardadas; si el recálculo
    falla, esas filas conservan el score provisional hasta el siguiente lote que
    toque el mismo día o hasta ``runner rescore``. Por eso se registra y se sigue,
    salvo que la base de datos haya caído, que reconecta como el upsert.
    """
    if not touched_dates:
        return conn
    try:
        changed = refresh_detection_context(conn, touched_dates)
        logger.info("Rescored %d detection(s) for %s", changed, sorted(touched_dates))
        touched_dates.clear()
    except Exception as exc:
        with contextlib.suppress(Exception):
            conn.rollback()
        if can_reconnect and _is_connection_error(exc):
            conn = _reconnect_database(conn)
        else:
            logger.exception("Could not refresh detection context: %s", exc)
    return conn


def consume_and_process(
    consumer=None,
    conn=None,
    batch_limit: Optional[int] = None,
    max_empty_polls: Optional[int] = None,
    weather_client=None,
    geocode_client=None,
) -> int:
    """
    Consume mensajes de Kafka, evalúa el riesgo físico y los persiste en PostgreSQL/PostGIS.

    Se ejecuta hasta procesar ``batch_limit`` mensajes (o indefinidamente si es None).
    Si ``max_empty_polls`` está definido, se detiene tras ese número de encuestas vacías consecutivas.

    Los registros inválidos o fuera de ámbito se registran, se confirman y se
    omiten para no bloquear la partición. Un fallo de persistencia no clasificado
    o una base de datos que no se puede recuperar detiene el consumidor para que
    Kafka reentregue el mensaje en lugar de perderlo en silencio.

    El offset de Kafka se confirma después del commit en PostgreSQL, mensaje a
    mensaje. Devuelve el número de mensajes persistidos correctamente.
    """
    close_conn = conn is None
    if conn is None:
        conn = _connect_db()
    migrate(conn)

    if consumer is None:
        consumer = create_consumer()

    if weather_client is None and getattr(settings, "ENABLE_WEATHER_ENRICHMENT", False):
        try:
            from firewatch.clients.weather import WeatherClient

            weather_client = WeatherClient()
        except Exception as exc:
            logger.warning("Could not initialize WeatherClient: %s", exc)

    if geocode_client is None and getattr(settings, "ENABLE_GEOCODING", False):
        try:
            from firewatch.clients.geocode import GeoCodeClient

            geocode_client = GeoCodeClient()
        except Exception as exc:
            logger.warning("Could not initialize GeoCodeClient: %s", exc)

    processed = 0
    skipped = 0
    out_of_scope = 0
    empty_polls = 0
    touched_dates: set = set()
    try:
        while batch_limit is None or processed < batch_limit:
            beat()
            batches: Dict = consumer.poll(timeout_ms=1000)
            if not batches:
                empty_polls += 1
                if max_empty_polls is not None and empty_polls >= max_empty_polls:
                    break
                continue
            empty_polls = 0
            for messages in batches.values():
                for message in messages:
                    err_func = getattr(message, "error", None)
                    if callable(err_func) and err_func():
                        logger.error("Kafka consumer error: %s", err_func())
                        _commit_message(consumer, message)
                        continue
                    val = getattr(message, "value", message)
                    record = val() if callable(val) else val
                    if isinstance(record, (bytes, str)):
                        record = json.loads(record)

                    # Ámbito por geometría, antes de gastar Nominatim (1 req/s) y
                    # Open-Meteo: un punto del Algarve o del sur de Francia se
                    # descarta aquí. Solo cuando el ámbito es exactamente España.
                    weather = None
                    location = None
                    try:
                        lat = float(record.get("latitude") or record.get("lat") or 0)
                        lon = float(record.get("longitude") or record.get("lon") or 0)
                    except (TypeError, ValueError):
                        lat = lon = None
                    if lat is not None and spain_only():
                        try:
                            outside = spatial_province(conn, lat, lon) is None
                        except Exception as exc:
                            logger.debug("Spatial scope check failed: %s", exc)
                            with contextlib.suppress(Exception):
                                conn.rollback()
                            outside = False
                        if outside:
                            out_of_scope += 1
                            logger.info("Discarding FIRMS record outside Spain: (%s, %s)", lat, lon)
                            _commit_message(consumer, message)
                            continue
                    try:
                        if lat is None:
                            raise ValueError("no coordinates")
                        if weather_client is not None:
                            weather = weather_client.get_weather(
                                lat,
                                lon,
                                date=record.get("acq_date"),
                                acq_time=record.get("acq_time"),
                            )
                        if geocode_client is not None:
                            location = stored_locality(conn, record)
                            if location is None:
                                location = geocode_client.get_location(lat, lon)
                    except Exception as exc:
                        logger.debug("Enrichment lookup failed: %s", exc)

                    # Un registro malformado no debe detener el consumidor. Un
                    # fallo de conexión sí: se reintenta con una conexión nueva
                    # antes de confirmar el offset de este mensaje.
                    try:
                        conn, _ = _upsert_with_reconnect(
                            conn,
                            record,
                            weather=weather,
                            location=location,
                            can_reconnect=close_conn,
                        )
                    except OutOfScope as exc:
                        out_of_scope += 1
                        logger.info("Discarding out-of-scope FIRMS record: %s", exc)
                        _commit_message(consumer, message)
                        continue
                    except InvalidRecord as exc:
                        skipped += 1
                        logger.error("Discarding invalid FIRMS record: %s", exc)
                        _commit_message(consumer, message)
                        continue
                    except DatabaseUnavailable:
                        # No se confirma el offset: el mensaje se reintentará
                        # cuando el contenedor arranque de nuevo.
                        raise
                    except Exception as exc:
                        logger.exception(
                            "Failed to persist record (%s): %s", record.get("acq_date"), exc
                        )
                        with contextlib.suppress(Exception):
                            conn.rollback()
                        # Un error no clasificado no debe convertirse en una
                        # pérdida silenciosa: se detiene el consumidor y Kafka
                        # reentrega el mensaje.
                        raise

                    _commit_message(consumer, message)
                    processed += 1
                    touched_dates.add(record.get("acq_date"))

                    if batch_limit is not None and processed >= batch_limit:
                        break
                if batch_limit is not None and processed >= batch_limit:
                    break
            conn = _refresh_touched(conn, touched_dates, close_conn)
        conn = _refresh_touched(conn, touched_dates, close_conn)
    except KeyboardInterrupt:
        logger.info("Consumer interrupted, shutting down")
    finally:
        if close_conn:
            conn.close()
            logger.info("Database connection closed")

    if skipped or out_of_scope:
        logger.warning(
            "Processed %d messages, discarded %d invalid and %d out-of-scope record(s)",
            processed,
            skipped,
            out_of_scope,
        )
    return processed
