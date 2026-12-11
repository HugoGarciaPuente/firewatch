"""Tests for the processing service (no Kafka/Postgres required)."""

import json

import pytest
from kafka.structs import OffsetAndMetadata, TopicPartition

from firewatch.config import resolve_regions, settings
from firewatch.services.processing import (
    InvalidRecord,
    OutOfScope,
    _ensure_table,
    consume_and_process,
    detection_details,
    enrich_detections,
    normalize_stored_provinces,
    purge_out_of_scope,
    record_to_row,
    upsert_record,
)


def test_record_to_row_maps_firms_fields():
    record = {
        "acq_date": "2024-08-15",
        "latitude": 19.5,
        "longitude": -155.3,
        "brightness": 320.5,
        "scan": 5,
        "track": 124,
    }

    row = record_to_row(record)

    acq_date, lat, lon, brightness, scan, track, acq = row
    assert acq_date == "2024-08-15"
    assert lat == 19.5
    assert lon == -155.3
    assert brightness == 320.5
    assert scan == 5
    assert track == 124
    assert acq == "2024-08-15"


def test_record_to_row_handles_missing_optionals():
    row = record_to_row({"date": "2024-01-01", "lat": "1.0", "lon": "2.0"})

    acq_date, lat, lon, brightness, scan, track, acq = row
    assert acq_date == "2024-01-01"
    assert lat == 1.0
    assert lon == 2.0
    assert brightness is None
    assert scan is None
    assert track is None
    assert acq == "2024-01-01"


class FakeCursor:
    def __init__(self, log):
        self._log = log

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._log.append(("execute", sql, params))


class FakeConn:
    """Captures SQL executed against it (no real database)."""

    def __init__(self):
        self.log: list = []
        self.commits = 0

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


class FakeMessage:
    def __init__(self, value, topic="firms-ingest", partition=0, offset=0):
        self._value = value
        self.topic = topic
        self.partition = partition
        self.offset = offset

    def error(self):
        return None

    def value(self):
        return self._value


class StubWeather:
    """No network: tests must never build a real WeatherClient."""

    def get_weather(self, lat, lon, date=None, acq_time=None):
        return None


class StubGeocode:
    def get_location(self, lat, lon):
        return None


class FakeConsumer:
    def __init__(self, batches):
        # batches: list of {("topic", 0): [messages]} returned per poll
        self._batches = list(batches)
        self.commits = []

    def poll(self, timeout_ms=None):
        if self._batches:
            return self._batches.pop(0)
        return {}

    def commit(self, offsets=None):
        self.commits.append(offsets)


def test_consume_and_process_upserts_message(firms_sample):
    conn = FakeConn()
    consumer = FakeConsumer(
        [{("firms-ingest", 0): [FakeMessage(firms_sample[0])]}]
    )

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        weather_client=StubWeather(),
        geocode_client=StubGeocode(),
    )

    assert processed == 1
    # First statement: CREATE EXTENSION, then CREATE TABLE / INDEX
    sqls = [sql for kind, sql, _ in conn.log if kind == "execute"]
    assert any("postgis" in s.lower() for s in sqls)
    # The upsert must be idempotent
    upsert_sql = next(s for s in sqls if "INSERT INTO fire_events" in s)
    assert "ON CONFLICT (acq_date, latitude, longitude) DO UPDATE" in upsert_sql
    assert "ST_MakePoint" in upsert_sql  # PostGIS geometry is populated
    assert conn.commits >= 1


def test_consumer_commits_exactly_the_persisted_message_offset(firms_sample):
    conn = FakeConn()
    consumer = FakeConsumer(
        [
            {
                ("firms-ingest", 0): [
                    FakeMessage(firms_sample[0], offset=41),
                ]
            }
        ]
    )

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        weather_client=StubWeather(),
        geocode_client=StubGeocode(),
    )

    assert processed == 1
    assert consumer.commits == [
        {
            TopicPartition("firms-ingest", 0): OffsetAndMetadata(42, ""),
        }
    ]


def test_consumer_commits_invalid_message_offsets():
    """A poison record must not be replayed forever after it is classified as invalid."""
    conn = FakeConn()
    consumer = FakeConsumer(
        [
            {
                ("firms-ingest", 0): [
                    FakeMessage({"brightness": 300.0}, offset=7),
                ]
            }
        ]
    )

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        max_empty_polls=1,
        weather_client=StubWeather(),
        geocode_client=StubGeocode(),
    )

    assert processed == 0
    assert consumer.commits == [
        {
            TopicPartition("firms-ingest", 0): OffsetAndMetadata(8, ""),
        }
    ]


def test_consumer_reconnects_and_retries_the_same_message(monkeypatch):
    """A Postgres restart must not skip the in-flight record."""
    import psycopg2

    import firewatch.services.processing as processing

    initial = FakeConn()
    replacement = FakeConn()
    monkeypatch.setattr(processing, "_connect_db", lambda: initial)
    reconnects = []

    def fake_reconnect(old):
        reconnects.append(old)
        return replacement

    monkeypatch.setattr(processing, "_reconnect_database", fake_reconnect)
    calls = []

    def fake_upsert(conn, record, weather=None, location=None):
        calls.append(conn)
        if len(calls) == 1:
            raise psycopg2.OperationalError("connection lost")
        return {"risk_level": "low", "score": 0.0, "factors": {}}

    monkeypatch.setattr(processing, "upsert_record", fake_upsert)

    message = FakeMessage(
        {"acq_date": "2026-10-08", "latitude": 40.0, "longitude": -3.0},
        offset=11,
    )
    consumer = FakeConsumer([{("firms-ingest", 0): [message]}])

    processed = consume_and_process(
        consumer=consumer,
        conn=None,
        batch_limit=1,
        weather_client=StubWeather(),
        geocode_client=StubGeocode(),
    )

    assert processed == 1
    assert reconnects == [initial]
    assert calls == [initial, replacement]
    assert consumer.commits == [
        {
            TopicPartition("firms-ingest", 0): OffsetAndMetadata(12, ""),
        }
    ]


def test_consume_and_process_accepts_bytes_payload(firms_sample):
    import json

    conn = FakeConn()
    consumer = FakeConsumer(
        [{("firms-ingest", 0): [FakeMessage(json.dumps(firms_sample[1]).encode())]}]
    )

    # The geocode client is stubbed explicitly. Without this the consumer builds
    # a real GeoCodeClient and hits Nominatim over the network: the suite would
    # depend on a third party, burn the 1 req/s rate limit on every run, and
    # return whatever that service felt like (this test once resolved the
    # fixture's coordinates to "Manaus, Brasil").
    class NoGeocode:
        calls = 0

        def get_location(self, lat, lon):
            NoGeocode.calls += 1
            return None

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        weather_client=StubWeather(),
        geocode_client=NoGeocode(),
    )

    assert processed == 1
    assert NoGeocode.calls == 1
    upserts = [
        params
        for kind, sql, params in conn.log
        if kind == "execute" and "INSERT INTO fire_events" in sql
    ]
    assert len(upserts) == 1
    # params = (*row, longitude, latitude, locality_json)
    # The locality column was appended after geom, so it is now the last value.
    assert upserts[0][-3] == -60.0  # longitude (x of ST_MakePoint)
    assert upserts[0][-2] == -3.1  # latitude (y of ST_MakePoint)
    assert upserts[0][-1] is None


def test_consume_and_process_passes_the_acquisition_time_to_weather():
    """A fire must be scored with the weather of its own day and overpass hour."""
    class RecordingWeather:
        calls = []

        def get_weather(self, lat, lon, date=None, acq_time=None):
            RecordingWeather.calls.append((date, acq_time))
            return None

    conn = FakeConn()
    consumer = FakeConsumer(
        [
            {
                ("firms-ingest", 0): [
                    FakeMessage(
                        {
                            "acq_date": "2026-10-07",
                            "acq_time": "211",
                            "latitude": 40.0,
                            "longitude": -3.0,
                            "brightness": 350.0,
                        }
                    )
                ]
            }
        ]
    )

    consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        weather_client=RecordingWeather(),
        geocode_client=StubGeocode(),
    )

    assert RecordingWeather.calls == [("2026-10-07", "211")]


def test_consume_and_process_handles_empty_poll():
    conn = FakeConn()
    consumer = FakeConsumer([{}])

    processed = consume_and_process(
        consumer=consumer, conn=conn, batch_limit=1, max_empty_polls=1
    )

    assert processed == 0

# ---------------------------------------------------------------------------
# Audit fixes: input validation, poison-pill resilience
# ---------------------------------------------------------------------------


def test_record_to_row_rejects_missing_date():
    with pytest.raises(InvalidRecord):
        record_to_row({"latitude": 40.0, "longitude": -3.0, "brightness": 350.0})


def test_record_to_row_rejects_missing_coordinates():
    """Regression: absent lat/lon used to become 0,0 (Gulf of Guinea)."""
    with pytest.raises(InvalidRecord):
        record_to_row({"acq_date": "2026-10-08", "brightness": 350.0})


def test_record_to_row_rejects_out_of_range_coordinates():
    with pytest.raises(InvalidRecord):
        record_to_row({"acq_date": "2026-10-08", "latitude": 999.0, "longitude": 5.0})


def test_record_to_row_keeps_zero_coordinates():
    """A legitimate 0.0 must not be treated as 'absent' by the or-chaining."""
    row = record_to_row({"acq_date": "2026-10-08", "latitude": 0.0, "longitude": 0.0})
    assert row[1] == 0.0
    assert row[2] == 0.0


def test_record_to_row_rejects_algerian_coordinates():
    """Coordinates in North Africa/Algeria must be rejected."""
    with pytest.raises(InvalidRecord):
        record_to_row({"acq_date": "2026-10-08", "latitude": 36.5, "longitude": 1.2})


def test_record_to_row_preserves_fractional_scan_track():
    """Regression: int() truncated FIRMS scan/track angles to 0."""
    row = record_to_row(
        {
            "acq_date": "2026-10-08",
            "latitude": 40.1,
            "longitude": -3.1,
            "scan": "0.39",
            "track": "0.72",
        }
    )
    assert row[4] == pytest.approx(0.39)
    assert row[5] == pytest.approx(0.72)


def test_ensure_table_migrates_scan_track_to_double():
    conn = FakeConn()
    _ensure_table(conn)
    sqls = " ".join(s for kind, s, _ in conn.log if kind == "execute")
    assert "ALTER COLUMN scan TYPE DOUBLE PRECISION" in sqls
    assert "ALTER COLUMN track TYPE DOUBLE PRECISION" in sqls


def test_invalid_record_does_not_kill_the_consumer():
    """A poison message must be skipped, not raise, or the partition blocks forever."""
    good = {"acq_date": "2026-10-08", "latitude": 40.0, "longitude": -3.0, "brightness": 360.0}
    bad = {"brightness": 360.0}  # no date, no coords

    conn = FakeConn()
    consumer = FakeConsumer([{("firms-ingest", 0): [FakeMessage(bad), FakeMessage(good)]}])

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        max_empty_polls=1,
        weather_client=StubWeather(),
        geocode_client=StubGeocode(),
    )

    assert processed == 1  # the good record still made it through
    upserts = [
        p for kind, sql, p in conn.log if kind == "execute" and "INSERT INTO fire_events" in sql
    ]
    assert len(upserts) == 1


def test_trigger_ingest_defaults_to_regions_not_the_whole_planet():
    """Regression: /fire/ingest once fell back to a planet-wide default bbox.

    The handler no longer fetches anything itself -- it schedules a background
    task -- so the assertion is on the regions it *schedules*. If someone
    reintroduces a planet-wide default, this fails without touching the network.
    """
    from fastapi import BackgroundTasks

    from firewatch.api import endpoints

    background = BackgroundTasks()
    body = endpoints.trigger_ingest(background)

    scheduled_regions = background.tasks[0].args[1]
    scheduled_bboxes = [bbox for _, bbox in scheduled_regions]

    assert scheduled_bboxes == [b for _, b in resolve_regions()]
    assert "-90,-180,90,180" not in scheduled_bboxes
    assert {label for label, _ in scheduled_regions} == {label for label, _ in resolve_regions()}
    assert body["status"] == "accepted"
    assert body["job_id"]


def test_ingest_response_bbox_is_not_a_concatenated_string():
    """Regression: the old response joined every region bbox into one string.

    `",".join(...)` over three bboxes produced "35.9,-9.6,43.9,3.6,27.4,...",
    which is not a parseable bbox -- and it is exactly the value the dashboard
    would have sent straight back.
    """
    from fastapi import BackgroundTasks

    from firewatch.api import endpoints

    body = endpoints.trigger_ingest(BackgroundTasks())

    assert isinstance(body["regions"], list)
    assert body["regions"], "at least one region must be reported"
    for entry in body["regions"]:
        assert set(entry) == {"label", "bbox"}
        assert entry["bbox"].count(",") == 3, "a bbox must have exactly 4 numbers"

    # The old flat field is gone, so nothing can round-trip a malformed bbox.
    assert "bbox" not in body


class _StubProducer:
    def close(self):
        pass


# ---------------------------------------------------------------------------
# Territorial scope: the rectangular bboxes reach Portugal and southern France
# ---------------------------------------------------------------------------


def test_upsert_record_rejects_a_foreign_location(monkeypatch):
    """A geocoded Portuguese point must never be stored, even inside the bbox."""
    from firewatch.config import settings

    monkeypatch.setattr(settings, "FIREWATCH_COUNTRY_CODES", "es")
    conn = FakeConn()
    record = {"acq_date": "2026-10-08", "latitude": 37.02, "longitude": -7.93}

    with pytest.raises(OutOfScope) as exc:
        upsert_record(conn, record, location={"country": "Portugal", "country_code": "pt"})

    assert "Portugal" in str(exc.value)
    assert not [s for kind, s, _ in conn.log if "INSERT INTO fire_events" in s]
    assert conn.commits == 0


def test_consumer_discards_out_of_scope_and_keeps_processing(monkeypatch):
    """One Portuguese point must not stop the batch nor reach the database."""
    from firewatch.config import settings

    monkeypatch.setattr(settings, "FIREWATCH_COUNTRY_CODES", "es")

    class PeninsularGeocode:
        def get_location(self, lat, lon):
            if lon < -6.5:  # Algarve
                return {"locality": "Faro", "country": "Portugal", "country_code": "pt"}
            return {"locality": "Madrid", "country": "España", "country_code": "es"}

    portugal = {"acq_date": "2026-10-08", "latitude": 37.02, "longitude": -7.93}
    spain = {"acq_date": "2026-10-08", "latitude": 40.42, "longitude": -3.70}

    conn = FakeConn()
    consumer = FakeConsumer(
        [{("firms-ingest", 0): [FakeMessage(portugal), FakeMessage(spain)]}]
    )

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        max_empty_polls=1,
        weather_client=StubWeather(),
        geocode_client=PeninsularGeocode(),
    )

    assert processed == 1
    upserts = [
        params
        for kind, sql, params in conn.log
        if kind == "execute" and "INSERT INTO fire_events" in sql
    ]
    assert len(upserts) == 1
    # The stored point is Madrid (lon -3.70), not Faro: params[-3] is ST_MakePoint x.
    assert upserts[0][-3] == pytest.approx(-3.70)


class _PurgeCursor:
    def __init__(self, log, rows):
        self._log = log
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._log.append((sql, params))

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return (len(self._rows),)


class _PurgeConn:
    def __init__(self, rows):
        self.log: list = []
        self.commits = 0
        self._rows = rows

    def cursor(self):
        return _PurgeCursor(self.log, self._rows)

    def commit(self):
        self.commits += 1


def test_purge_out_of_scope_deletes_only_known_foreign_countries(monkeypatch):
    from firewatch.config import settings

    monkeypatch.setattr(settings, "FIREWATCH_COUNTRY_CODES", "es")
    conn = _PurgeConn(rows=[(1,), (2,)])

    removed = purge_out_of_scope(conn)

    assert removed == 2
    assert conn.commits == 1
    (sql, params), = conn.log
    assert "DELETE FROM fire_events" in sql
    # Un país desconocido ('' o NULL) no se toca: aún puede geocodificarse.
    assert "COALESCE(locality->>'country_code', '') <> ''" in sql
    assert params == (["es"],)


def test_purge_out_of_scope_dry_run_does_not_delete():
    conn = _PurgeConn(rows=[(1,), (2,), (3,)])

    removed = purge_out_of_scope(conn, dry_run=True)

    assert removed == 3
    assert conn.commits == 0
    (sql, _), = conn.log
    assert sql.startswith("SELECT COUNT(*)")
    assert "DELETE" not in sql


def test_purge_out_of_scope_refuses_an_empty_allowlist(monkeypatch):
    """`<> ALL('{}')` matches every row: an empty scope would wipe the dataset."""
    from firewatch.config import settings

    monkeypatch.setattr(settings, "FIREWATCH_COUNTRY_CODES", " , ")
    conn = _PurgeConn(rows=[])

    with pytest.raises(ValueError):
        purge_out_of_scope(conn)

    assert conn.log == []
    assert conn.commits == 0


def test_consumer_batches_fit_inside_the_poll_interval(monkeypatch):
    """A batch must be processed before Kafka evicts the consumer mid-batch.

    Geocoding costs ``GEOCODE_MIN_INTERVAL`` per record; the old 500-record batch
    took ~9 min and exceeded ``max_poll_interval_ms`` (5 min), so a large backfill
    would rebalance every batch and reprocess records.
    """
    import firewatch.services.processing as processing

    captured = {}

    class FakeKafkaConsumer:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(processing, "KafkaConsumer", FakeKafkaConsumer)
    processing.create_consumer()

    assert captured["enable_auto_commit"] is False
    batch_seconds = captured["max_poll_records"] * settings.GEOCODE_MIN_INTERVAL
    assert batch_seconds < captured["max_poll_interval_ms"] / 1000


def test_normalize_stored_provinces_renames_only_unknown_spellings():
    rows = [
        ("Iruñerria", "Navarra", "", 45),
        ("Comunidad de Madrid", "Comunidad de Madrid", "", 10),
        ("Cáceres", "Extremadura", "10", 7),  # already canonical: untouched
        ("Ribera Inventada", "", "", 3),  # unknown: left for a human to see
    ]
    conn = _PurgeConn(rows=rows)

    changed = normalize_stored_provinces(conn)

    assert changed == 55
    assert conn.commits == 1
    updates = [params for sql, params in conn.log if sql.lstrip().startswith("UPDATE")]
    assert updates == [
        ("Navarra", "31", "Iruñerria", "Navarra", ""),
        ("Madrid", "28", "Comunidad de Madrid", "Comunidad de Madrid", ""),
    ]


def test_normalize_stored_provinces_dry_run_writes_nothing():
    conn = _PurgeConn(rows=[("Iruñerria", "Navarra", "", 45)])

    assert normalize_stored_provinces(conn, dry_run=True) == 45
    assert conn.commits == 0
    assert not any(sql.lstrip().startswith("UPDATE") for sql, _ in conn.log)


# ---------------------------------------------------------------------------
# FIRMS detection details (hour, FRP, confidence, day/night, satellite)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        # VIIRS: acq_time without zero padding, letter confidence, lower-case D/N.
        (
            {"acq_time": "211", "frp": "12.5", "confidence": "n", "daynight": "n", "satellite": "N20"},
            (211, 12.5, "nominal", "N", "N20"),
        ),
        # MODIS: percent confidence, thresholds 30/80.
        ({"acq_time": 1405, "confidence": 85, "daynight": "D"}, (1405, None, "high", "D", None)),
        ({"confidence": "10"}, (None, None, "low", None, None)),
        # Malformed values are dropped field by field, never the whole record.
        (
            {"acq_time": "2460", "frp": "n/a", "confidence": "??", "daynight": "X"},
            (None, None, None, None, None),
        ),
    ],
)
def test_detection_details_parses_firms_fields(record, expected):
    assert detection_details(record) == expected


class _LookupCursor(FakeCursor):
    """FakeCursor whose SELECT returns a stored locality."""

    def __init__(self, log, stored):
        super().__init__(log)
        self._stored = stored

    def fetchone(self):
        return (self._stored,)


class _LookupConn(FakeConn):
    def __init__(self, stored):
        super().__init__()
        self._stored = stored

    def cursor(self):
        return _LookupCursor(self.log, self._stored)


def test_consumer_reuses_a_stored_locality_instead_of_geocoding_again():
    """FIRMS reissues recent days; resolved points must not spend Nominatim's 1 req/s."""
    stored = {"locality": "Gijón", "province": "Asturias", "country_code": "es"}

    class CountingGeocode:
        calls = 0

        def get_location(self, lat, lon):
            CountingGeocode.calls += 1
            return None

    record = {
        "acq_date": "2026-12-09", "latitude": 43.52344, "longitude": -5.72581,
        "acq_time": "1407", "frp": "3.1", "confidence": "n", "daynight": "D", "satellite": "N20",
    }
    conn = _LookupConn(stored)
    consumer = FakeConsumer([{("firms-ingest", 0): [FakeMessage(record)]}])

    processed = consume_and_process(
        consumer=consumer,
        conn=conn,
        batch_limit=1,
        weather_client=StubWeather(),
        geocode_client=CountingGeocode(),
    )

    assert processed == 1
    assert CountingGeocode.calls == 0
    upsert = next(
        params for kind, sql, params in conn.log
        if kind == "execute" and "INSERT INTO fire_events" in sql
    )
    # The stored locality is written back, and the detection details travel
    # in the upsert right after the base row.
    assert json.loads(upsert[-1]) == stored
    start = list(upsert).index(1407)
    assert tuple(upsert[start : start + 5]) == (1407, 3.1, "nominal", "D", "N20")
    assert upsert[-3] == pytest.approx(-5.72581)  # still ST_MakePoint x


class _RowcountCursor(FakeCursor):
    rowcount = 1


class _RowcountConn(FakeConn):
    def cursor(self):
        return _RowcountCursor(self.log)


def test_enrich_detections_only_fills_missing_fields_of_existing_rows():
    conn = _RowcountConn()
    records = [
        {"acq_date": "2026-12-09", "latitude": 43.5, "longitude": -5.7,
         "acq_time": "1407", "frp": "3.1", "confidence": "h", "daynight": "D", "satellite": "N20"},
        {"acq_date": "2026-12-09", "latitude": 41.0, "longitude": -4.0},  # nothing to add
        {"acq_date": "2026-12-09", "acq_time": "1407"},  # no coordinates: skipped
    ]

    updated = enrich_detections(conn, records)

    statements = [(sql, params) for kind, sql, params in conn.log if kind == "execute"]
    assert updated == 1
    assert len(statements) == 1
    sql, params = statements[0]
    assert sql.lstrip().startswith("UPDATE fire_events")
    assert "INSERT" not in sql  # never creates points
    assert "COALESCE(frp, %s)" in sql  # never overwrites a stored value
    assert params[:5] == (1407, 3.1, "high", "D", "N20")
    assert params[5:] == ("2026-12-09", 43.5, -5.7)
    assert conn.commits == 1
