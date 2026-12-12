"""Tests for the FastAPI app (no external services needed)."""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Secrets must exist before config is imported, otherwise production
# validation would reject the import.
os.environ.setdefault("API_KEY", "test-key-1234567890")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-abcdef")

from firewatch.api.main import app  # noqa: E402

API_KEY = os.environ["API_KEY"]
AUTH = {"X-API-Key": API_KEY}

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolate_cookies():
    """Stop session cookies leaking between tests via the shared client."""
    client.cookies.clear()
    yield
    client.cookies.clear()


@pytest.fixture
def authed():
    """A client that has exchanged the API key for a session cookie."""
    c = TestClient(app)
    c.post("/auth/login", headers=AUTH)
    return c


def test_health_endpoint():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_openapi_document_generated():
    response = client.get("/openapi.json")

    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/v1/fire/events" in paths
    assert "/api/v1/fire/stats" in paths
    # Verify risk query parameters are documented
    parameters = [p["name"] for p in paths["/api/v1/fire/events"]["get"]["parameters"]]
    assert "risk_level" in parameters
    assert "min_risk_score" in parameters
    # Day-granularity filtering
    assert "date" in parameters
    # Per-day history breakdown powers the day selector
    assert "/api/v1/fire/dates" in paths
    # /stats accepts a day so the top KPIs follow the selected day
    stats_params = [p["name"] for p in paths["/api/v1/fire/stats"]["get"]["parameters"]]
    assert "date" in stats_params
    # Statistics section: aggregated by province/municipality, optional day/range/province
    assert "/api/v1/fire/locality-stats" in paths
    locality_params = [
        p["name"] for p in paths["/api/v1/fire/locality-stats"]["get"]["parameters"]
    ]
    assert {"date", "start_date", "end_date", "province", "limit"} <= set(locality_params)
    # The province selector needs the full list, not only the top N ranking
    assert "/api/v1/fire/provinces" in paths
    # The ML forecast is read from fire_predictions, with an optional date/model
    assert "/api/v1/fire/forecast" in paths
    forecast_params = [
        p["name"] for p in paths["/api/v1/fire/forecast"]["get"]["parameters"]
    ]
    assert {"date", "model"} <= set(forecast_params)


def _assert_redirects_to_login(path):
    """Without a session a page answers 303 -> /login and never ships its HTML."""
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303, path
    assert response.headers["location"] == "/login"
    assert "<html" not in response.text.lower()


def test_dashboard_endpoint_requires_session(authed):
    """The dashboard is browser-only: no session, no dashboard."""
    _assert_redirects_to_login("/dashboard")

    response = authed.get("/dashboard")
    assert response.status_code == 200
    assert "FireWatch" in response.text


def test_stats_page_requires_session(authed):
    """The statistics page is another dashboard shell: it must not be public."""
    _assert_redirects_to_login("/stats")

    response = authed.get("/stats")
    assert response.status_code == 200
    assert "Estadísticas" in response.text


def test_forecast_page_requires_session(authed):
    """The forecast map is a separate dashboard shell and must stay protected."""
    _assert_redirects_to_login("/forecast")

    response = authed.get("/forecast")
    assert response.status_code == 200
    assert "Pronóstico 24 h" in response.text
    assert 'id="forecast-map"' in response.text


def test_sources_page_requires_session(authed):
    """The sources page is part of the protected shell, not a public readme."""
    _assert_redirects_to_login("/sources")

    response = authed.get("/sources")
    assert response.status_code == 200
    assert "Fuentes, método y estado" in response.text
    for source in ("NASA FIRMS", "EFFIS", "Open-Meteo", "Nominatim"):
        assert source in response.text


def test_login_page_is_public():
    """Must stay reachable, otherwise nobody can ever authenticate."""
    response = client.get("/login")
    assert response.status_code == 200
    assert "api-key" in response.text


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query, expected_filters, expected_scope",
    [
        (
            "date=2026-10-12",
            {
                "date": "2026-10-12",
                "start_date": None,
                "end_date": None,
                "province": None,
            },
            "2026-10-12",
        ),
        (
            "start_date=2026-10-01&end_date=2026-10-12&province=Cáceres",
            {
                "date": None,
                "start_date": "2026-10-01",
                "end_date": "2026-10-12",
                "province": "Cáceres",
            },
            "2026-10-01..2026-10-12",
        ),
    ],
)
def test_locality_stats_shapes_the_aggregations(
    authed, monkeypatch, query, expected_filters, expected_scope
):
    """The endpoint exposes totals, levels, rankings and daily, for a day or a range."""
    from datetime import date

    import psycopg2

    class FakeCursor:
        def __init__(self, calls):
            self.calls = calls
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.calls.append((sql, params))
            if "COUNT(DISTINCT acq_date)" in sql:
                self._rows = [
                    (1017, 1014, 334, 36, 29, date(2026, 9, 28), date(2026, 10, 26), 0.91)
                ]
            elif "GROUP BY risk_level" in sql:
                self._rows = [("high", 400), ("moderate", 350), ("low", 267)]
            elif "GROUP BY 1, 2" in sql:
                self._rows = [
                    ("Cedillo", "Cáceres", "Extremadura", "España", 31, 10, 0.8)
                ]
            elif "GROUP BY p.name" in sql:
                self._rows = [
                    ("Cáceres", "Extremadura", "España", 120, 15, 40, 0.82)
                ]
            elif "GROUP BY acq_date" in sql:
                self._rows = [(date(2026, 9, 28), 30, 12, 0.8)]

        def fetchone(self):
            return self._rows[0]

        def fetchall(self):
            return self._rows

    class FakeConn:
        def __init__(self):
            self.calls = []

        def cursor(self, *args, **kwargs):
            return FakeCursor(self.calls)

        def close(self):
            pass

    conn = FakeConn()
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: conn)

    response = authed.get(f"/api/v1/fire/locality-stats?{query}&limit=5")

    assert response.status_code == 200
    data = response.json()
    assert data["scope"] == expected_scope
    assert data["filters"] == expected_filters
    assert data["totals"] == {
        "events": 1017,
        "located": 1014,
        "municipalities": 334,
        "provinces": 36,
        "days": 29,
        "first_date": "2026-09-28",
        "last_date": "2026-10-26",
        "max_risk_score": 0.91,
    }
    assert data["by_risk_level"] == {
        "extreme": 0,
        "high": 400,
        "moderate": 350,
        "low": 267,
    }
    assert data["provinces"][0]["province"] == "Cáceres"
    assert data["provinces"][0]["high"] == 40
    assert data["municipalities"][0]["municipality"] == "Cedillo"
    assert data["municipalities"][0]["max_risk_score"] == 0.8
    assert data["daily"] == [
        {"date": "2026-09-28", "events": 30, "high": 12, "max_risk_score": 0.8}
    ]
    # Every aggregate query must receive the whole range and the province filter.
    for _, params in conn.calls:
        params = params or ()
        if expected_filters["date"]:
            assert expected_filters["date"] in params
        else:
            assert expected_filters["start_date"] in params
            assert expected_filters["end_date"] in params
        if expected_filters["province"]:
            assert expected_filters["province"] in params


def test_forecast_defaults_to_latest_date_and_model(authed, monkeypatch):
    """The dashboard must open on the latest forecast, not on an empty today."""
    from datetime import date, datetime, timezone

    import psycopg2

    class FakeCursor:
        def __init__(self):
            self.calls = []
            self._one = None
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.calls.append((sql, params))
            if "MAX(target_date)" in sql:
                self._one = (date(2026, 10, 29),)
            elif "SELECT model_name" in sql:
                self._one = ("hgb",)
            elif "FROM fire_predictions" in sql:
                self._rows = [
                    (
                        "28",
                        "Madrid",
                        0.1007123,
                        0.1658653,
                        "590c93d9b521",
                        "open-meteo-archive+forecast",
                        datetime(2026, 10, 28, 8, 43, 45, tzinfo=timezone.utc),
                    ),
                    (
                        "33",
                        "Asturias",
                        0.0715243,
                        0.0838815,
                        "590c93d9b521",
                        "open-meteo-archive+forecast",
                        datetime(2026, 10, 28, 8, 43, 45, tzinfo=timezone.utc),
                    ),
                ]

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._rows

    class FakeConn:
        def __init__(self):
            self.cursor_instance = None

        def cursor(self):
            self.cursor_instance = FakeCursor()
            return self.cursor_instance

        def close(self):
            pass

    conn = FakeConn()
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: conn)

    response = authed.get("/api/v1/fire/forecast")

    assert response.status_code == 200
    data = response.json()
    assert data["target_date"] == "2026-10-29"
    assert data["model_name"] == "hgb"
    assert data["model_version"] == "590c93d9b521"
    assert data["weather_source"] == "open-meteo-archive+forecast"
    assert data["generated_at"] == "2026-10-28T08:43:45+00:00"
    assert data["count"] == 2
    assert data["provinces"] == [
        {
            "province_code": "28",
            "province_name": "Madrid",
            "probability": 0.1007,
            "probability_calibrated": 0.1659,
            "latitude": 40.4168,
            "longitude": -3.7038,
        },
        {
            "province_code": "33",
            "province_name": "Asturias",
            "probability": 0.0715,
            "probability_calibrated": 0.0839,
            "latitude": 43.3619,
            "longitude": -5.8494,
        },
    ]

    calls = conn.cursor_instance.calls
    assert any("MAX(target_date)" in sql for sql, _ in calls)
    assert [params for sql, params in calls if "ORDER BY probability DESC" in sql] == [
        ("2026-10-29", "hgb")
    ]


def test_forecast_returns_404_for_an_absent_date(authed, monkeypatch):
    import psycopg2

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: FakeConn())

    response = authed.get("/api/v1/fire/forecast?date=2026-10-30")

    assert response.status_code == 404
    assert "2026-10-30" in response.json()["detail"]


def test_forecast_returns_404_when_the_table_is_empty(authed, monkeypatch):
    import psycopg2

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return (None,)

        def fetchall(self):
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: FakeConn())

    response = authed.get("/api/v1/fire/forecast")

    assert response.status_code == 404
    assert response.json()["detail"] == "No forecast available"


def test_forecast_rejects_an_invalid_date(authed):
    response = authed.get("/api/v1/fire/forecast?date=2026-13-01")

    assert response.status_code == 422
    assert "YYYY-MM-DD" in response.json()["detail"]


@pytest.mark.parametrize(
    "query",
    [
        "date=2026-10-12&start_date=2026-10-01",
        "start_date=2026-10-12&end_date=2026-10-01",
        "date=2026-13-01",
    ],
)
def test_locality_stats_rejects_invalid_filters(authed, query):
    """Bad dates and contradictory filters are a 4xx, not a Postgres 500."""
    response = authed.get(f"/api/v1/fire/locality-stats?{query}")

    assert response.status_code == 422


@pytest.mark.parametrize(
    "query",
    ["date=2026-13-01", "risk_level=apocalyptic", "bbox=1,2,3", "bbox=50,-9,40,3"],
)
def test_events_rejects_invalid_filters_before_touching_the_database(authed, query):
    """These used to reach Postgres and come back as a 500."""
    assert authed.get(f"/api/v1/fire/events?{query}").status_code == 422


def test_stats_rejects_an_invalid_date(authed):
    assert authed.get("/api/v1/fire/stats?date=yesterday").status_code == 422


def test_events_reports_the_total_before_the_limit(authed, monkeypatch):
    """A day with more points than `limit` must not look complete."""
    from datetime import date

    import psycopg2

    rows = [
        {
            "acq_date": date(2026, 8, 12),
            "latitude": 42.0 + i,
            "longitude": -7.0,
            "brightness": 330.0,
            "scan": 0.4,
            "track": 0.4,
            "acquisition_date": date(2026, 8, 12),
            "updated_at": None,
            "risk_level": "high",
            "risk_score": 0.6,
            "risk_factors": {},
            "locality": None,
            "total_count": 740,
        }
        for i in range(2)
    ]

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.sql = sql

        def fetchall(self):
            return rows

    class FakeConn:
        def cursor(self, *args, **kwargs):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: FakeConn())

    response = authed.get("/api/v1/fire/events?date=2026-08-12&limit=2")

    assert response.status_code == 200
    assert response.headers["x-total-count"] == "740"
    body = response.json()
    assert len(body) == 2
    assert "total_count" not in body[0]


def test_database_outage_is_a_503_without_driver_details(authed, monkeypatch):
    import psycopg2

    def refuse(*args, **kwargs):
        raise psycopg2.OperationalError('connection to server at "db.internal" failed')

    monkeypatch.setattr(psycopg2, "connect", refuse)

    for path in ("/api/v1/fire/stats", "/health/db"):
        response = authed.get(path)
        assert response.status_code == 503, path
        assert "db.internal" not in response.text


def test_meta_exposes_version_and_tiles(authed):
    from firewatch.config import settings

    data = authed.get("/api/v1/meta").json()
    assert data["version"] == settings.APP_VERSION
    assert "{z}" in data["tiles"]["url"]
    assert TestClient(app).get("/api/v1/meta").status_code == 401


def test_fire_endpoints_require_a_session():
    """Unauthenticated reads must be refused, not served."""
    for path in (
        "/api/v1/fire/stats",
        "/api/v1/fire/dates",
        "/api/v1/fire/events",
        "/api/v1/fire/forecast",
        "/api/v1/fire/locality-stats",
        "/api/v1/fire/provinces",
    ):
        assert client.get(path).status_code == 401, path


def test_login_rejects_wrong_key():
    response = client.post("/auth/login", headers={"X-API-Key": "wrong-key"})

    assert response.status_code == 401
    assert "firewatch_session" not in response.cookies


def test_login_rejects_missing_key():
    assert client.post("/auth/login").status_code == 401


def test_login_issues_httponly_session_cookie():
    response = client.post("/auth/login", headers=AUTH)

    assert response.status_code == 200
    raw_cookie = response.headers.get("set-cookie", "")
    assert "firewatch_session" in raw_cookie
    assert "HttpOnly" in raw_cookie
    assert "SameSite=strict" in raw_cookie.replace("samesite", "SameSite")


def test_session_endpoint_reports_state():
    anonymous = TestClient(app)
    assert anonymous.get("/auth/session").json() == {"authenticated": False}

    signed_in = TestClient(app)
    signed_in.post("/auth/login", headers=AUTH)
    assert signed_in.get("/auth/session").json() == {"authenticated": True}


def test_logout_invalidates_the_session(authed):
    """Logout must kill the token server-side, not only delete the browser cookie.

    The old test hit /fire/stats, so it needed a live database. A copy of the
    cookie (another tab, a stolen value) presented after logout is the case that
    matters, and it needs no database: /auth/session and /static answer alone.
    """
    from firewatch.api.auth import SESSION_COOKIE

    token = authed.cookies.get(SESSION_COOKIE)
    assert authed.get("/auth/session").json() == {"authenticated": True}

    assert authed.post("/auth/logout").status_code == 200

    replay = TestClient(app)
    replay.cookies.set(SESSION_COOKIE, token)
    assert replay.get("/auth/session").json() == {"authenticated": False}
    assert replay.get("/static/app.js").status_code == 401


def test_session_cookie_cannot_be_forged():
    from firewatch.api import auth

    # Tampered payload, original signature.
    forged = auth.issue_session()[:-4] + "AAAA"
    assert auth.verify_session(forged) is False
    # Signed with the wrong secret.
    import hmac as _hmac
    from hashlib import sha256

    import base64
    import json

    payload = base64.urlsafe_b64encode(
        json.dumps({"iat": 0, "exp": 9999999999}).encode()
    ).rstrip(b"=").decode()
    sig = _hmac.new(b"attacker-secret", payload.encode(), sha256).digest()
    evil = payload + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    assert auth.verify_session(evil) is False


def test_expired_session_is_rejected():
    from firewatch.api import auth

    assert auth.verify_session(auth.issue_session(max_age=-1)) is False


def test_empty_key_never_authenticates():
    """A blank configured key must not behave as 'no key required'."""
    from firewatch.api import auth
    from firewatch.config import settings

    original = settings.API_KEY
    try:
        settings.API_KEY = ""
        assert auth.verify_api_key("") is False
        assert auth.verify_api_key(None) is False
        assert auth.verify_api_key("anything") is False
    finally:
        settings.API_KEY = original


def test_missing_session_secret_disables_sessions():
    from firewatch.api import auth
    from firewatch.config import settings

    original = settings.SESSION_SECRET
    try:
        settings.SESSION_SECRET = ""
        assert auth.verify_session(auth.issue_session()) is False
    finally:
        settings.SESSION_SECRET = original


def test_static_dashboard_shell_requires_session():
    """Regression: /static/index.html was publicly reachable.

    Serving the dashboard shell without auth means the only gate is the
    client-side JS redirect, which anyone can bypass by disabling JavaScript.
    """
    for path in (
        "/static/index.html",
        "/static/stats.html",
        "/static/forecast.html",
        "/static/sources.html",
        "/static/app.js",
        "/static/stats.js",
        "/static/forecast.js",
        "/static/style.css",
        "/static/data/spain-provinces.geojson",
    ):
        assert client.get(path).status_code == 401, path


def test_static_assets_served_with_session(authed):
    for path in (
        "/static/index.html",
        "/static/stats.html",
        "/static/forecast.html",
        "/static/sources.html",
        "/static/app.js",
        "/static/stats.js",
        "/static/forecast.js",
        "/static/style.css",
        "/static/data/spain-provinces.geojson",
    ):
        assert authed.get(path).status_code == 200, path


def test_login_page_does_not_depend_on_protected_static():
    """The login page renders before any session exists.

    Anything it loads from /static would be a 401, so it must only reference
    public assets, and those must actually be reachable without a cookie.
    """
    import re

    body = client.get("/login").text
    assert "/static/" not in body, "login page would render broken"
    public_refs = re.findall(r'(?:src|href)="(/public/[^"?]+)', body)
    assert public_refs, "login page should load its script from /public"
    for ref in public_refs:
        assert client.get(ref).status_code == 200, ref


def test_root_sends_browsers_to_the_dashboard():
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


def test_responses_carry_security_headers():
    """The CSP forbids inline and third-party scripts on every page."""
    response = client.get("/login")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_csp_allows_the_configured_tile_host():
    from firewatch.api.main import CSP
    from firewatch.config import tile_host_source

    host = tile_host_source()
    assert host.startswith("https://")
    assert host in CSP.split("img-src")[1].split(";")[0]


def test_pages_only_load_scripts_from_the_own_origin():
    """Third-party CDNs would be blocked by the CSP, and leak visits to them."""
    import re

    static_dir = Path(__file__).resolve().parents[1] / "static"
    for name in ("index.html", "stats.html", "forecast.html", "sources.html", "login.html"):
        body = (static_dir / name).read_text(encoding="utf-8")
        for ref in re.findall(r'<(?:script|link)[^>]+(?:src|href)="([^"]+)"', body):
            assert ref.startswith("/"), f"{name} loads {ref}"
        assert not re.search(r"<script>(?!\s*</script>)", body), f"{name} has inline script"


def test_forecast_is_a_separate_page_with_a_province_map():
    """Forecasts live on /forecast, not inside the FIRMS dashboard."""
    static_dir = Path(__file__).resolve().parents[1] / "static"
    dashboard_html = (static_dir / "index.html").read_text(encoding="utf-8")
    forecast_html = (static_dir / "forecast.html").read_text(encoding="utf-8")
    forecast_js = (static_dir / "forecast.js").read_text(encoding="utf-8")

    assert 'href="/forecast"' in dashboard_html
    assert "forecast-list" not in dashboard_html
    assert 'id="forecast-map"' in forecast_html
    assert "/api/v1/fire/forecast" in forecast_js
    assert "/static/data/spain-provinces.geojson" in forecast_js
    assert "colorForProbability" in forecast_js


def test_sources_page_is_linked_from_every_section():
    """The last section must be reachable from every protected page."""
    static_dir = Path(__file__).resolve().parents[1] / "static"

    for name in ("index.html", "stats.html", "forecast.html"):
        body = (static_dir / name).read_text(encoding="utf-8")
        assert 'href="/sources"' in body, name


def test_stats_js_ignores_stale_filter_responses():
    """Two quick filter changes must not let the older response repaint the page.

    There is no JS runtime in the test image, so this pins the guard in the
    asset; the browser-level check was done manually when the race was fixed.
    """
    source = (Path(__file__).resolve().parents[1] / "static" / "stats.js").read_text(
        encoding="utf-8"
    )

    assert "this.requestId += 1" in source
    assert "requestId !== this.requestId" in source


# ---------------------------------------------------------------------------
# Public read-only mode, crawlers and error pages
# ---------------------------------------------------------------------------


@pytest.fixture
def public_mode(monkeypatch):
    from firewatch.config import settings

    monkeypatch.setattr(settings, "PUBLIC_ACCESS", True)
    monkeypatch.setattr(settings, "SITE_URL", "https://firewatch.example.org")
    return settings


def test_public_mode_opens_the_read_side(public_mode):
    """PUBLIC_ACCESS publishes pages and reads; nothing else changes."""
    anonymous = TestClient(app)

    for page in ("/dashboard", "/stats", "/forecast", "/sources", "/static/app.js"):
        response = anonymous.get(page, follow_redirects=False)
        assert response.status_code == 200, page

    meta = anonymous.get("/api/v1/meta").json()
    assert meta["public"] is True
    assert meta["authenticated"] is False


def test_the_api_has_no_write_route_besides_authentication():
    """Ingest is the refresh service or the CLI. A POST under /api/ would reopen
    the attack surface removed in 1.2 (an HTTP trigger for FIRMS + Kafka)."""
    paths = app.openapi()["paths"]
    assert "/api/v1/fire/events" in paths
    writes = {
        path: sorted(set(operations) - {"get", "head"})
        for path, operations in paths.items()
        if set(operations) - {"get", "head"} and not path.startswith("/auth/")
    }
    assert writes == {}


def test_public_mode_sends_the_login_page_to_the_dashboard(public_mode):
    response = TestClient(app).get("/login", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


def test_meta_reports_the_session_so_the_ui_can_offer_logout(authed):
    meta = authed.get("/api/v1/meta").json()
    assert meta["public"] is False
    assert meta["authenticated"] is True


def test_private_deployment_asks_crawlers_to_stay_out():
    response = client.get("/robots.txt")
    assert response.status_code == 200
    assert response.text.splitlines() == ["User-agent: *", "Disallow: /"]
    assert client.get("/sitemap.xml").status_code == 404


def test_public_deployment_indexes_pages_but_not_the_api(public_mode):
    robots = client.get("/robots.txt").text.splitlines()
    assert "Disallow: /api/" in robots
    assert "Disallow: /" not in robots
    assert "Sitemap: https://firewatch.example.org/sitemap.xml" in robots

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert "<loc>https://firewatch.example.org/forecast</loc>" in sitemap.text
    assert "/login" not in sitemap.text


def test_unknown_page_is_html_for_browsers_and_json_for_the_api():
    page = client.get("/no-existe", headers={"Accept": "text/html"})
    assert page.status_code == 404
    assert page.headers["content-type"].startswith("text/html")
    assert "Esta página no existe" in page.text

    api = client.get("/api/v1/no-existe", headers={"Accept": "text/html"})
    assert api.status_code == 404
    assert api.headers["content-type"].startswith("application/json")


def test_read_api_is_rate_limited_per_client(authed, monkeypatch):
    from firewatch.api import ratelimit

    monkeypatch.setattr(ratelimit.api_limiter, "limit", 2)
    for _ in range(2):
        assert authed.get("/api/v1/meta").status_code == 200

    blocked = authed.get("/api/v1/meta")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


# ---------------------------------------------------------------------------
# CSV export and service status
# ---------------------------------------------------------------------------


class _ScriptedCursor:
    """Answers fetchone/fetchall from a script, and records every query."""

    def __init__(self, log, one=(), many=()):
        self._log = log
        self._one = list(one)
        self._many = many

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._log.append((sql, params))

    def fetchone(self):
        return self._one.pop(0)

    def fetchall(self):
        return self._many


def _scripted_db(monkeypatch, one=(), many=()):
    import psycopg2

    log: list = []
    cursor = _ScriptedCursor(log, one, many)

    class Conn:
        def cursor(self, *args, **kwargs):
            return cursor

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: Conn())
    return log


def test_csv_export_is_spanish_filtered_and_formula_safe(authed, monkeypatch):
    from datetime import date

    log = _scripted_db(
        monkeypatch,
        many=[
            (date(2026, 12, 9), 211, 43.52344, -5.72581, "=HYPERLINK(\"x\")", "Asturias",
             "moderate", 0.4804, 341.09, 3.1, "nominal", "N", "N20"),
            (date(2026, 12, 9), None, 40.1, -3.2, None, None,
             "low", 0.1, None, None, None, None, None),
        ],
    )

    response = authed.get("/api/v1/fire/events.csv?date=2026-12-09&risk_level=moderate")

    assert response.status_code == 200
    assert response.headers["content-disposition"] == (
        'attachment; filename="firewatch-focos-2026-12-09.csv"'
    )
    assert response.text.startswith("﻿")  # Excel needs the BOM to read UTF-8
    lines = response.text.lstrip("﻿").splitlines()
    assert lines[0].startswith("fecha_utc,hora_utc,latitud,longitud,municipio")
    # "211" is 02:11 UTC; codes become Spanish labels; the formula is neutralised.
    assert lines[1] == (
        "2026-12-09,02:11,43.52344,-5.72581,\"'=HYPERLINK(\"\"x\"\")\",Asturias,"
        "moderado,0.4804,341.09,3.10,normal,noche,NOAA-20"
    )
    assert lines[2] == "2026-12-09,,40.10000,-3.20000,,,bajo,0.1000,,,,,"
    sql, params = log[0]
    assert "2026-12-09" in params and "moderate" in params


def test_csv_export_rejects_bad_filters_before_querying(authed, monkeypatch):
    log = _scripted_db(monkeypatch)
    assert authed.get("/api/v1/fire/events.csv?date=09/12/2026").status_code == 422
    assert log == []


def test_status_is_ok_when_data_and_forecast_are_fresh(authed, monkeypatch):
    from datetime import date, datetime, timedelta, timezone

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tomorrow = date.today() + timedelta(days=1)
    _scripted_db(
        monkeypatch,
        one=[
            (date.today(), now - timedelta(minutes=20), 19729, 3),
            (True,),
            (tomorrow, now - timedelta(hours=1)),
        ],
    )

    body = authed.get("/api/v1/status").json()

    assert body["status"] == "ok"
    assert body["issues"] == []
    assert body["events_total"] == 19729
    assert body["pending_geocoding"] == 3
    assert body["forecast_target_date"] == tomorrow.isoformat()
    assert body["ingest_lag_hours"] < 1


def test_status_is_degraded_when_ingest_stalls_and_no_forecast_exists(authed, monkeypatch):
    from datetime import date, datetime, timedelta, timezone

    stale = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=30)
    log = _scripted_db(
        monkeypatch,
        one=[(date(2026, 12, 1), stale, 100, 0), (False,)],
    )

    body = authed.get("/api/v1/status").json()

    assert body["status"] == "degraded"
    assert body["issues"] == ["No llegan focos nuevos desde hace 30 h", "Todavía no hay pronóstico"]
    # The table check short-circuits: fire_predictions is never queried when absent.
    assert not any("FROM fire_predictions" in sql for sql, _ in log)


def test_status_requires_a_reader():
    assert client.get("/api/v1/status").status_code == 401


def _news_db(monkeypatch, table_exists, rows):
    import psycopg2

    executed = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))

        def fetchone(self):
            return (table_exists,)

        def fetchall(self):
            return rows

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: FakeConn())
    return executed


def test_news_groups_articles_by_episode(authed, monkeypatch):
    from datetime import date, datetime, timezone

    published = datetime(2026, 8, 14, 7, tzinfo=timezone.utc)
    episode = ("21", "Niebla", date(2026, 8, 13), date(2026, 8, 20), "municipality")
    rows = [
        (*episode, "El incendio de Niebla supera las 8.000 ha", "https://n/1", "EL PAÍS", published),
        (*episode, "Estabilizado el incendio de Niebla", "https://n/2", "20 Minutos", published),
        # Otro episodio del mismo municipio que también cubre el día, con una
        # noticia repetida: se fusiona en uno.
        ("21", "Niebla", date(2026, 8, 15), date(2026, 8, 22), "municipality",
         "Estabilizado el incendio de Niebla", "https://n/2", "20 Minutos", published),
        ("21", "Villarrasa", date(2026, 8, 14), date(2026, 8, 14), "province",
         "Nuevo incendio forestal en Huelva", "https://n/3", None, published),
    ]
    executed = _news_db(monkeypatch, True, rows)

    response = authed.get("/api/v1/fire/news?date=2026-08-15")

    assert response.status_code == 200
    body = response.json()
    assert [(e["municipality"], e["match_level"], len(e["articles"])) for e in body] == [
        ("Niebla", "municipality", 2),
        ("Villarrasa", "province", 1),
    ]
    assert body[0]["articles"][0]["url"] == "https://n/1"
    assert (body[0]["first_date"], body[0]["last_date"]) == ("2026-08-13", "2026-08-22")
    assert executed[-1][1] == {"day": "2026-08-15"}


def test_news_is_empty_before_the_first_news_run(authed, monkeypatch):
    _news_db(monkeypatch, False, [])

    response = authed.get("/api/v1/fire/news?date=2026-08-15")

    assert response.status_code == 200
    assert response.json() == []
