import logging
import os
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Carga el archivo .env desde la raíz del proyecto (src/firewatch/config.py -> subir 2 niveles)
load_dotenv(dotenv_path=Path(__file__).resolve().parents[2] / ".env")


def _package_version() -> str:
    """Versión instalada del paquete: una sola fuente de verdad (pyproject.toml)."""
    try:
        return version("firewatch")
    except PackageNotFoundError:  # ejecutado desde el árbol sin instalar
        return "0.0.0+local"


class Settings:
    """Configuración cargada a partir de variables de entorno.

    ``os.getenv`` siempre devuelve ``str``, así que todo valor numérico se
    convierte explícitamente (``int(...)``/``float(...)``). Sin la conversión la
    anotación de tipo miente y el consumidor falla con ``TypeError`` en mitad
    de una operación, lejos del origen del problema.
    """

    # NASA FIRMS
    NASA_FIRMS_BASE_URL: str = os.getenv(
        "NASA_FIRMS_BASE_URL", "https://firms.modaps.eosdis.nasa.gov/api"
    )
    NASA_FIRMS_DATE: str = os.getenv("NASA_FIRMS_DATE", "")  # vacío = hoy
    # Secreto: registrarse en https://firms.modaps.eosdis.nasa.gov/api/area/
    NASA_FIRMS_API_KEY: str = os.getenv("NASA_FIRMS_API_KEY", "")
    # Producto de FIRMS. Cada uno cubre una ventana distinta: el NRT solo llega
    # ~4 meses atrás y el SP (producto estándar) tarda meses en procesarse.
    # VIIRS_SNPP_NRT dejó de publicarse el 2026-11-02 (Suomi-NPP); NOAA-20 lleva
    # el mismo sensor VIIRS y sigue al día. `runner daily` comprueba la
    # disponibilidad y falla si el producto configurado deja de actualizarse.
    NASA_FIRMS_SOURCE: str = os.getenv("NASA_FIRMS_SOURCE", "VIIRS_NOAA20_NRT")

    # EFFIS / etiquetas de incendios confirmados.
    # FIRMS detecta anomalías térmicas, no incendios confirmados. EFFIS publica
    # las áreas quemadas perimetradas y es la fuente de las etiquetas del modelo
    # de predicción a 24 h. La API no filtra por fecha: se pagina y se filtra
    # localmente. El catálogo español ronda los 12.700 registros.
    EFFIS_BASE_URL: str = os.getenv(
        "EFFIS_BASE_URL",
        "https://api.effis.emergency.copernicus.eu/rest/2/burntareas/current",
    )
    EFFIS_COUNTRY: str = os.getenv("EFFIS_COUNTRY", "ES")
    # 250 tarda ~15 s por página y es estable; una página de 500 no llegó a
    # responder dentro del tiempo de espera usado al probar la API.
    EFFIS_PAGE_SIZE: int = int(os.getenv("EFFIS_PAGE_SIZE", "250"))
    EFFIS_MIN_AREA_HA: float = float(os.getenv("EFFIS_MIN_AREA_HA", "1.0"))

    # Regiones de seguimiento. El área continental europea genera decenas de
    # miles de focos diarios que no aportan a un aviso de riesgo sobre estos
    # territorios, así que el scope se limita a España (península e islas).
    #
    # Para la Península se usan dos cajas para seguir la diagonal SW-NE de la costa:
    # 1. `peninsula`: cuerpo principal y norte (37.0°N a 43.9°N, -9.6°W a 3.6°E),
    #    llegando hasta Cap de Creus al este (3.32°E) pero manteniéndose al norte
    #    de la costa argelina (que termina en ~36.91°N).
    # 2. `peninsula_sur`: franja sur de Andalucía (35.9°N a 37.1°N, -9.6°W a -1.8°W),
    #    incluyendo Tarifa (36.0°N) y Cabo de Gata (-2.19°W), pero cortando en
    #    -1.8°W para no captar la costa argelina que se sitúa al este.
    REGION_BBOXES: dict = {
        "peninsula": "37.0,-9.6,43.9,3.6",
        "peninsula_sur": "35.9,-9.6,37.1,-1.8",
        "canarias": "27.4,-18.7,29.6,-13.1",
        "baleares": "38.5,1.2,40.7,4.7",
    }
    # Regiones activas por defecto (se pueden sobreescribir por CLI).
    FIREWATCH_REGIONS: str = os.getenv(
        "FIREWATCH_REGIONS", "peninsula,peninsula_sur,canarias,baleares"
    )
    # Ámbito territorial por código ISO-3166 alpha-2. Las cajas son rectángulos:
    # la península incluye el Algarve portugués y los Pirineos franceses, y esos
    # focos no pertenecen al seguimiento. El país solo se conoce después de
    # geocodificar el punto, así que el filtro se aplica sobre
    # `locality.country_code` en el procesador (evita ingerirlos) y en
    # `runner purge-out-of-scope` (limpia los que ya estaban guardados).
    FIREWATCH_COUNTRY_CODES: str = os.getenv("FIREWATCH_COUNTRY_CODES", "es")

    # Kafka
    KAFKA_BOOTSTRAP_SERVERS: str = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
    KAFKA_INGEST_TOPIC: str = os.getenv("KAFKA_INGEST_TOPIC", "firms-ingest")

    # Adaptador de meteorología / Open-Meteo (Fase 2)
    OPEN_METEO_BASE_URL: str = os.getenv(
        "OPEN_METEO_BASE_URL", "https://api.open-meteo.com/v1/forecast"
    )
    # /v1/forecast solo conserva ~30 días con datos (más atrás responde series
    # vacías o 400); el archivo ERA5 sí tiene el histórico completo. Un backfill
    # de verano pide fechas más antiguas: sin este host secundario Open-Meteo
    # responde 400 y el foco se puntúa solo por brillo.
    OPEN_METEO_ARCHIVE_URL: str = os.getenv(
        "OPEN_METEO_ARCHIVE_URL", "https://archive-api.open-meteo.com/v1/archive"
    )
    OPEN_METEO_FORECAST_DAYS: int = int(os.getenv("OPEN_METEO_FORECAST_DAYS", "30"))
    ENABLE_WEATHER_ENRICHMENT: bool = os.getenv(
        "ENABLE_WEATHER_ENRICHMENT", "true"
    ).lower() in ("true", "1", "yes")
    # Tamaño de celda (grados) de la caché de clima. 0.25 ≈ 25 km: el clima no
    # varía de forma apreciable en esa escala y reduce las llamadas a Open-Meteo
    # de una por registro a una por celda.
    # float(): os.getenv devuelve str; dividir por un str lanza TypeError.
    WEATHER_CACHE_CELL: float = float(os.getenv("WEATHER_CACHE_CELL", "0.25"))

    # Geocodificación inversa / Nominatim. FIRMS solo devuelve coordenadas, así
    # que la localidad hay que resolverla contra OpenStreetMap.
    NOMINATIM_BASE_URL: str = os.getenv(
        "NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org"
    )
    # La política de uso de Nominatim exige identificar el cliente y limita a
    # 1 petición/segundo. Un User-Agent honrado es un requisito, no una cortesía.
    NOMINATIM_USER_AGENT: str = os.getenv(
        "NOMINATIM_USER_AGENT", "FireWatch/1.0 (university practice project)"
    )
    # Segundos mínimos entre peticiones. 1.1 da margen sobre el límite de 1/s.
    GEOCODE_MIN_INTERVAL: float = float(os.getenv("GEOCODE_MIN_INTERVAL", "1.1"))

    # Contraste con prensa (runner news / servicio "news"): cada hora repasa los
    # episodios de la última semana; la prensa publica horas o días después.
    NEWS_INTERVAL_MINUTES: int = int(os.getenv("NEWS_INTERVAL_MINUTES", "60"))
    # La geocodificación es un extra: si Nominatim está caído, el foco se guarda
    # sin localidad y `runner geocode-backfill` rellena los huecos después.
    ENABLE_GEOCODING: bool = os.getenv("ENABLE_GEOCODING", "true").lower() in (
        "true",
        "1",
        "yes",
    )

    # PostgreSQL/PostGIS
    POSTGRES_DSN: str = os.getenv(
        "POSTGRES_DSN", "postgresql://firewatch:firewatch@localhost:5432/firewatch"
    )

    # Aplicación
    APP_NAME: str = os.getenv("APP_NAME", "firewatch")
    # Sale de los metadatos del paquete, no del entorno: un APP_VERSION olvidado
    # en un .env antiguo hacía que la API anunciara una versión que no era.
    APP_VERSION: str = _package_version()
    APP_ENV: str = os.getenv("APP_ENV", "development")  # development | production

    # Mapa base de Leaflet. Por defecto, el lienzo gris oscuro de Esri, que no
    # exige clave ni registro de dominio. Stadia (el proveedor anterior) solo
    # responde sin clave en localhost y CARTO pide ya una clave: con cualquiera de
    # los dos, un despliegue público mostraba el mapa vacío. Los hosts de estas
    # URLs se añaden a la CSP (img-src), así que cambiar de proveedor no exige
    # tocar código. MAP_LABELS_URL es opcional (capa de topónimos encima).
    MAP_TILE_URL: str = os.getenv(
        "MAP_TILE_URL",
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
        "World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    )
    MAP_LABELS_URL: str = os.getenv(
        "MAP_LABELS_URL",
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
        "World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
    )
    MAP_TILE_ATTRIBUTION: str = os.getenv(
        "MAP_TILE_ATTRIBUTION",
        "Mapa base &copy; Esri, HERE, Garmin, "
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    )
    MAP_MAX_ZOOM: int = int(os.getenv("MAP_MAX_ZOOM", "16"))

    # Acceso de lectura. Con PUBLIC_ACCESS=true las páginas y los GET de la API
    # se sirven sin sesión (un mapa público de focos: los datos de FIRMS son
    # abiertos). La ingesta manual sigue exigiendo sesión o X-API-Key. Por defecto
    # es privado: abrir los datos debe ser una decisión explícita del operador.
    PUBLIC_ACCESS: bool = os.getenv("PUBLIC_ACCESS", "false").lower() in ("true", "1", "yes")
    # Peticiones por minuto y cliente a la API de lectura. Las páginas hacen unas
    # pocas por interacción; el límite solo frena a quien descarga en bucle.
    API_RATE_LIMIT: int = int(os.getenv("API_RATE_LIMIT", "240"))
    # URL pública (https://firewatch.example.es), sin barra final. Opcional: con
    # ella se publican sitemap.xml y la URL canónica en robots.txt.
    SITE_URL: str = os.getenv("SITE_URL", "").rstrip("/")
    # Contacto del responsable del despliegue, visible en /sources. Opcional.
    CONTACT_EMAIL: str = os.getenv("CONTACT_EMAIL", "")

    # Autenticación (ver api/auth.py). API_KEY es la clave de operador compartida;
    # SESSION_SECRET firma las cookies del navegador y debe ser un secreto *distinto*,
    # para que la filtración de uno no comprometa el otro.
    API_KEY: str = os.getenv("API_KEY", "")
    SESSION_SECRET: str = os.getenv("SESSION_SECRET", "")
    SESSION_MAX_AGE: int = int(os.getenv("SESSION_MAX_AGE", "43200"))  # 12h
    # Activar a true al servir sobre HTTPS; false para desarrollo local en HTTP.
    SESSION_COOKIE_SECURE: bool = os.getenv(
        "SESSION_COOKIE_SECURE", "false"
    ).lower() in ("true", "1", "yes")


settings = Settings()


def _validate_settings() -> None:
    """
    Falla de forma explícita en tiempo de importación cuando faltan secretos de producción.

    Una clave ausente que degrade silenciosamente a "sin autenticación" es mucho
    peor que un proceso que se niegue a arrancar.
    """
    if settings.APP_ENV != "production":
        return

    missing = [n for n in ("API_KEY", "SESSION_SECRET") if not getattr(settings, n)]
    if missing:
        raise RuntimeError(
            "APP_ENV=production requires these environment variables: "
            + ", ".join(missing)
            + '. Generate SESSION_SECRET with: python -c "import secrets;'
            ' print(secrets.token_urlsafe(48))"'
        )
    if settings.API_KEY == settings.SESSION_SECRET:
        raise RuntimeError(
            "API_KEY and SESSION_SECRET must differ. Using the same value means "
            "anyone holding one credential can forge sessions."
        )
    if len(settings.API_KEY) < 16:
        raise RuntimeError("API_KEY must be at least 16 characters.")
    if len(settings.SESSION_SECRET) < 32:
        raise RuntimeError("SESSION_SECRET must be at least 32 characters.")
    if not settings.SESSION_COOKIE_SECURE:
        # No es un error: detrás de un proxy local sin TLS sigue funcionando.
        # Pero en un despliegue público la cookie viajaría en claro.
        logger.warning(
            "APP_ENV=production with SESSION_COOKIE_SECURE=false: the session cookie "
            "will be sent over plain HTTP. Enable it when serving over HTTPS."
        )


def _csp_origin(url: str) -> str:
    """Origen CSP de una URL de teselas, p. ej. ``https://*.tile.example.org``.

    Leaflet sustituye ``{s}`` por un subdominio (a, b, c...), así que se
    traduce a un comodín de subdominio, que es lo que CSP sabe expresar.
    """
    parts = urlsplit(url)
    host = parts.netloc
    if host.startswith("{s}."):
        host = "*." + host[len("{s}."):]
    if parts.scheme not in ("http", "https") or not host or "{" in host:
        return ""
    return f"{parts.scheme}://{host}"


def tile_host_source() -> str:
    """Orígenes CSP (separados por espacio) del mapa base y la capa de topónimos."""
    origins = []
    for url in (settings.MAP_TILE_URL, settings.MAP_LABELS_URL):
        origin = _csp_origin(url) if url else ""
        if origin and origin not in origins:
            origins.append(origin)
    return " ".join(origins)


_validate_settings()


def resolve_regions(bbox_arg=None, regions_arg=None):
    """
    Devuelve ``[(etiqueta, bbox), ...]`` para las áreas a monitorizar.

    Prioridad: ``bbox`` explícito > ``regions`` explícito > ``FIREWATCH_REGIONS``
    del entorno. Lanza ``SystemExit`` ante una región desconocida para que un error
    tipográfico falle de inmediato en lugar de no ingerir nada en silencio.

    Reside aquí (no en ``runner``) para que tanto la CLI como la API puedan usarlo
    sin que la API tenga que importar la capa de la CLI.
    """
    if bbox_arg:
        return [("bbox", bbox_arg)]

    source = regions_arg or settings.FIREWATCH_REGIONS
    names = [r.strip().lower() for r in source.split(",") if r.strip()]

    # Si se pide 'peninsula' sin especificar 'peninsula_sur', incluir ambas
    # para que cubra la península completa de forma transparente.
    expanded = []
    for r in names:
        expanded.append(r)
        if r == "peninsula" and "peninsula_sur" not in names and "peninsula_sur" in settings.REGION_BBOXES:
            expanded.append("peninsula_sur")

    unknown = [r for r in expanded if r not in settings.REGION_BBOXES]
    if unknown:
        raise ValueError(
            f"Unknown region(s): {', '.join(unknown)}. "
            f"Available: {', '.join(sorted(settings.REGION_BBOXES))}"
        )
    return [(name, settings.REGION_BBOXES[name]) for name in expanded]


def tracked_country_codes() -> set:
    """Códigos ISO-3166 (minúscula) del ámbito vigilado, p. ej. ``{"es"}``."""
    return {
        code.strip().lower()
        for code in settings.FIREWATCH_COUNTRY_CODES.split(",")
        if code.strip()
    }


def country_in_scope(location=None) -> bool:
    """
    Indica si un punto geocodificado pertenece al ámbito vigilado.

    Los bboxes son rectángulos y alcanzan Portugal y el sur de Francia, así que
    ser "visible" para FIRMS no basta. El país real llega en
    ``locality.country_code``; sin él (``locality`` NULL, ``{}`` o una respuesta de
    Nominatim con solo ``display_name``) el punto se conserva: no hay evidencia de
    que esté fuera y borrarlo impediría resolverlo en un ``geocode-backfill``
    posterior.
    """
    if not location:
        return True
    code = str(location.get("country_code") or "").strip().lower()
    if not code:
        return True
    return code in tracked_country_codes()
