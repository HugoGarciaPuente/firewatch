"""Aplicación FastAPI para FireWatch."""

from pathlib import Path

import logging

import psycopg2
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from firewatch.api import db
from firewatch.api.auth import SESSION_COOKIE, require_page_session, verify_session
from firewatch.api.auth_routes import router as auth_router
from firewatch.api.endpoints import automation_router, meta_router, router
from firewatch.config import settings, tile_host_source

logger = logging.getLogger(__name__)


def _configure_app_logging() -> None:
    """
    Hace visibles los registros de nivel INFO propios de la aplicación.

    uvicorn instala su propia configuración de logging, lo que deja el logger raíz
    en WARNING. Cualquier mensaje a nivel INFO de `firewatch.*` era descartado.

    El manejador se adjunta al logger `firewatch` en vez de a la raíz para que los
    logs de acceso y error propios de uvicorn conserven su configuración.
    """
    app_logger = logging.getLogger("firewatch")
    if any(getattr(h, "_firewatch", False) for h in app_logger.handlers):
        return  # Ya configurado, ej. reimportado por un test
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s"))
    handler._firewatch = True  # Marcador para que el condicional superior sea fiable
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    # Detener propagación para que los registros no se dupliquen si el root logger está configurado
    app_logger.propagate = False


_configure_app_logging()

# La documentación interactiva expone todo el contrato de la API. Es una ayuda de desarrollo;
# exponerla en un despliegue público ofrece reconocimiento gratuito a atacantes.
IS_PRODUCTION = settings.APP_ENV == "production"

PACKAGE_DIR = Path(__file__).resolve().parents[1]
STATIC_DIR = PACKAGE_DIR / "static"
# Recursos que la página de login necesita antes de que exista una sesión: su
# script, las fuentes y el icono. Nada de aquí revela datos ni la estructura del
# dashboard, por eso puede ser público mientras /static sigue protegido.
PUBLIC_DIR = PACKAGE_DIR / "public"

app = FastAPI(
    title="FireWatch",
    version=settings.APP_VERSION,
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
    description="""
Seguimiento de focos de incendio en España a partir de NASA FIRMS, con índice de
riesgo meteorológico por foco y pronóstico provincial a 24 h.

- Pipeline: NASA FIRMS -> Kafka -> PostgreSQL/PostGIS -> FastAPI
- Autenticación: `POST /auth/login` con `X-API-Key` devuelve una cookie de sesión
- `POST /api/v1/fire/ingest` acepta también `X-API-Key` directamente (automatización)
""",
)

app.include_router(auth_router)
app.include_router(meta_router, prefix="/api/v1")
app.include_router(router, prefix="/api/v1")
app.include_router(automation_router, prefix="/api/v1")

if STATIC_DIR.exists():
    # El montaje estático sirve la estructura del dashboard, por lo que debe situarse tras
    # la misma validación de sesión que /dashboard. Sin esto, /static/index.html sería accesible
    # públicamente y la única barrera sería una redirección JS de cliente eludible desactivando JavaScript.
    #
    # login.html deliberadamente NO se sirve por aquí: el router de auth lo lee directamente
    # con FileResponse, y sus recursos viven en /public.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if PUBLIC_DIR.exists():
    app.mount("/public", StaticFiles(directory=PUBLIC_DIR), name="public")


def _content_security_policy() -> str:
    """
    CSP de la aplicación. Todo el código y las fuentes se sirven desde el propio origen
    (Leaflet y sus plugins están en /static/vendor), así que el único origen externo
    es el proveedor de teselas del mapa base, que sale de ``MAP_TILE_URL``.

    ``style-src 'unsafe-inline'`` es necesario: Leaflet posiciona capas con atributos
    ``style`` y la página de login lleva su CSS en línea. Los scripts, en cambio, no
    admiten código en línea.
    """
    tiles = tile_host_source()
    img_src = " ".join(filter(None, ["'self'", "data:", tiles]))
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            f"img-src {img_src}",
            "font-src 'self'",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


CSP = _content_security_policy()


@app.middleware("http")
async def guard_static_assets(request: Request, call_next):
    """
    Exige sesión activa para cualquier recurso bajo ``/static``.

    El método ``mount()`` de Starlette no admite dependencias por montaje, por lo que este
    middleware cumple dicha función validando la cookie de sesión.
    """
    if request.url.path.startswith("/static/") and not verify_session(
        request.cookies.get(SESSION_COOKIE)
    ):
        return JSONResponse(status_code=401, content={"detail": "Authentication required"})
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Cabeceras defensivas comunes a todas las respuestas."""
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault(
        "Permissions-Policy", "geolocation=(), camera=(), microphone=(), payment=()"
    )
    # /docs carga Swagger UI desde un CDN y con scripts en línea; la CSP estricta
    # lo rompería, y en producción esas rutas no existen.
    if not request.url.path.startswith(("/docs", "/redoc")):
        headers.setdefault("Content-Security-Policy", CSP)
    if settings.SESSION_COOKIE_SECURE:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    # Las respuestas de la API dependen de la sesión: ningún proxy intermedio
    # debe guardarlas ni servírselas a otro usuario.
    if request.url.path.startswith(("/api/", "/auth/")):
        headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(psycopg2.OperationalError)
async def database_unavailable(request: Request, exc: psycopg2.OperationalError):
    """
    Una conexión que se cae a mitad de consulta (reinicio de Postgres, timeout de
    sentencia) es indisponibilidad del servicio, no un error interno: 503, y sin
    filtrar el mensaje del driver, que puede incluir host y usuario.
    """
    logger.warning("Database error on %s: %s", request.url.path, exc)
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})


def _page(name: str) -> FileResponse:
    path = STATIC_DIR / name
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"{name} not found")
    # El HTML de la aplicación cambia con cada despliegue: que el navegador
    # revalide siempre, así los ?v=N de los recursos llegan a aplicarse.
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def root():
    """Un navegador que abre la raíz va al dashboard (y de ahí al login si hace falta)."""
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/dashboard", include_in_schema=False, dependencies=[Depends(require_page_session)])
def dashboard():
    """Dashboard GIS interactivo con mapa. Requiere sesión activa."""
    return _page("index.html")


@app.get("/stats", include_in_schema=False, dependencies=[Depends(require_page_session)])
def stats_page():
    """Sección de estadísticas agregadas por provincia y municipio. Requiere sesión."""
    return _page("stats.html")


@app.get("/forecast", include_in_schema=False, dependencies=[Depends(require_page_session)])
def forecast_page():
    """Mapa provincial de probabilidad de incendio a 24 h. Requiere sesión."""
    return _page("forecast.html")


@app.get("/sources", include_in_schema=False, dependencies=[Depends(require_page_session)])
def sources_page():
    """Fuentes, APIs y metodología del sistema. Requiere sesión."""
    return _page("sources.html")


@app.get("/health", include_in_schema=False)
def health():
    """Sonda de vida: el proceso responde. No toca la base de datos."""
    return {"status": "healthy"}


@app.get("/health/db", include_in_schema=False)
def health_db():
    """
    Comprobación de conectividad con PostgreSQL/PostGIS.

    Es pública (la usan sondas externas), así que el error no incluye el mensaje
    del driver: podía revelar host, puerto y usuario de la base de datos.
    """
    with db.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1;")
    return {"status": "healthy", "database": "connected"}
