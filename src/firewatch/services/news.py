"""Contraste de los focos con noticias publicadas.

La unidad no es el foco (un incendio grande deja cientos) sino el **episodio**:
los focos de un mismo municipio en días consecutivos. Para cada episodio que
merece la pena (no es una fuente persistente y tiene riesgo o varios focos) se
busca en prensa y se guardan las noticias que cumplen tres condiciones:

1. publicadas entre la víspera del primer foco y cinco días después del último;
2. hablan de fuego (incendio, fuego, llamas, quema, conato...);
3. nombran el municipio del episodio (sin tildes ni mayúsculas, palabra entera).

Si un episodio importante (riesgo ≥ 50 % y al menos 5 focos) no tiene ninguna,
se buscan noticias de incendios que nombren la **provincia** esos días; se
guardan con ``match_level = 'province'`` y el mapa las presenta como contexto,
no como confirmación del foco.

Una noticia no confirma un incendio y su ausencia no lo descarta: es contexto
contrastable, enlazado a la fuente.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

from firewatch.clients.news import NewsError, NewsItem, RateLimited

logger = logging.getLogger(__name__)

PROVIDER = "google-news-rss"

# Raíces normalizadas (sin tildes). "quema" incluye quemas agrícolas: también
# son fuego real visto por el satélite.
FIRE_WORDS = ("incendi", "llamas", "quema", "arde", "ardio", "conato", "calcin")
# "fuego" solo en singular: "fuegos" son casi siempre artificiales.
FIRE_EXACT = ("fuego",)
# Fiestas con fuego: sin vocabulario de monte no es un incendio, aunque hable
# del "riesgo de incendio" que obliga a adelantar los fuegos artificiales.
FESTIVE_WORDS = ("artificial", "pirotecn", "cohete", "traca", "polvora", "hoguera", "festej")
FESTIVE_PHRASES = ("toro de fuego", "noche de los fuegos", "fuego de campamento")
# Un incendio concreto, no la prevención, la previsión del tiempo o el riesgo.
EVENT_WORDS = (
    "declarad", "activo", "estabilizad", "controlad", "extinguid", "desaloj", "evacu",
    "confin", "hectarea", "medios", "afecta", "calcin", "arrasa",
)
# Temas que no son un incendio: valen a cualquier nivel.
OFF_TOPIC_WORDS = (
    "prevencion", "autoproteccion", "simulacro", "jornada", "formacion", "ordenanza",
    "subvencion", "comunicaciones",
)
# Solo para las noticias provinciales, que además deben contar un hecho.
GENERIC_WORDS = OFF_TOPIC_WORDS + ("riesgo", "prevision", "campana", "plan")

# Fuego en el monte o en el campo frente a fuego doméstico, que el satélite no
# ve. Una noticia doméstica sin ninguna palabra de monte se descarta: en una
# ciudad grande es la mayoría de lo que se publica. Los incendios industriales
# (naves, plantas de residuos, palés) sí se conservan: son lo bastante grandes
# para que el satélite los detecte, y la noticia explica ese foco. Desalojos y
# confinamientos no cuentan como monte: también se desaloja un edificio.
WILDLAND_WORDS = (
    "forestal", "monte", "hectarea", "vegetacion", "pinar", "matorral", "pasto",
    "agricola", "rastrojo", "cosecha", "helicoptero", "brigada", "perimetro",
    "extinguid", "estabilizad", "controlad", "sierra", "paraje",
)
URBAN_WORDS = (
    "vivienda", "piso", "casa", "edificio", "coche", "vehiculo", "contenedor", "cocina",
    "garaje", "taller", "comercio", "chimenea", "colchon", "galpon", "bloque",
    "restaurante", "autobus", "camion",
)
# "Un pueblo de Badajoz" o "la provincia de Lleida" hablan de la provincia, no
# de la capital del mismo nombre.
PROVINCE_PREFIXES = ("provincia de", "pueblo de", "pueblos de", "comarca de", "municipio de la provincia de")
# Redes sociales: no son prensa contrastable.
EXCLUDED_SOURCES = (
    "instagram.com", "facebook.com", "x.com", "twitter.com", "tiktok.com", "youtube.com",
)
# Medios de otros países hispanohablantes: Trujillo, Mérida o Córdoba también
# existen en América, y gl=ES no los excluye.
FOREIGN_TLDS = (
    ".ar", ".bo", ".cl", ".co", ".cr", ".cu", ".do", ".ec", ".gt", ".hn", ".mx",
    ".ni", ".pa", ".pe", ".pr", ".py", ".sv", ".uy", ".ve",
)
MAX_PER_EPISODE = {"municipality": 6, "province": 3}

DAYS_BEFORE = 1
DAYS_AFTER = 5
# Un episodio de los últimos días se vuelve a buscar: la prensa llega tarde.
RECENT_DAYS = 7
RECHECK_HOURS = 6
MIN_PLACE_LENGTH = 4

# Mismo umbral que el dashboard: focos en 10 de los 60 días previos.
PERSISTENT_DAYS = 10

PROVINCE_FALLBACK_SCORE = 0.5
PROVINCE_FALLBACK_DETECTIONS = 5


@dataclass(frozen=True)
class Episode:
    province_code: str
    province_name: str
    municipality: str
    first_date: date
    last_date: date
    max_score: float
    detections: int

    def window(self, today: date) -> tuple[date, date]:
        return (
            self.first_date - timedelta(days=DAYS_BEFORE),
            min(today, self.last_date + timedelta(days=DAYS_AFTER)),
        )


def normalize(text: str) -> str:
    """Minúsculas, sin tildes y solo letras/dígitos separados por un espacio."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^0-9a-z]+", " ", plain.lower()).split())


def place_variants(name: str) -> list[str]:
    """Formas buscables de un topónimo: 'Alacant / Alicante' da las dos."""
    variants = []
    for part in re.split(r"\s*/\s*", name or ""):
        normalized = normalize(part)
        if len(normalized) >= MIN_PLACE_LENGTH and normalized not in variants:
            variants.append(normalized)
    return variants


def _plain(text: str) -> str:
    """Como ``normalize``, pero conserva los paréntesis."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^0-9a-z()]+", " ", plain.lower()).split())


def mentions(text: str, place: str, strict: bool = True) -> bool:
    """Nombra el sitio como lugar del hecho.

    Con ``strict`` (municipio) no cuentan las apariciones como provincia: entre
    paréntesis ("Lousame (A Coruña)") o tras "pueblo de", "provincia de"... Sin
    ``strict`` (búsqueda provincial) vale cualquier aparición.
    """
    plain = _plain(text)
    for variant in place_variants(place):
        word = re.escape(variant)
        loose = re.findall(rf"(?<![0-9a-z]){word}(?![0-9a-z])", plain)
        if not strict:
            if loose:
                return True
            continue
        as_province = len(re.findall(rf"\(\s*{word}\s*\)", plain))
        for prefix in PROVINCE_PREFIXES:
            as_province += len(re.findall(rf"(?<![0-9a-z]){prefix} {word}(?![0-9a-z])", plain))
        if len(loose) > as_province:
            return True
    return False


def _hits(words: list[str], roots: tuple[str, ...]) -> int:
    return sum(1 for root in roots if any(word.startswith(root) for word in words))


def _fire_hits(words: list[str]) -> int:
    return _hits(words, FIRE_WORDS) + sum(1 for word in FIRE_EXACT if word in words)


def talks_about_fire(text: str) -> bool:
    words = normalize(text).split()
    if not _fire_hits(words):
        return False
    festive = _hits(words, FESTIVE_WORDS) or any(
        phrase in normalize(text) for phrase in FESTIVE_PHRASES
    )
    return not festive or _hits(words, WILDLAND_WORDS) > 0


def relevance(
    item: NewsItem, place: str, start: date, end: date, level: str = "municipality"
) -> Optional[float]:
    """Puntuación de una noticia para un sitio y unas fechas, o None si no vale."""
    published = item.published_at.astimezone(timezone.utc).date()
    if not start <= published <= end:
        return None
    host = (item.source_url or "").split("://")[-1].split("/")[0].lower()
    if any(host == d or host.endswith("." + d) for d in EXCLUDED_SOURCES):
        return None
    if any(host.endswith(tld) or f"{tld}." in host + "." for tld in FOREIGN_TLDS):
        return None
    text = f"{item.title} {item.snippet}"
    words = normalize(text).split()
    strict = level == "municipality"
    if not talks_about_fire(text) or not mentions(text, place, strict):
        return None
    wildland = _hits(words, WILDLAND_WORDS)
    if wildland == 0 and _hits(words, URBAN_WORDS):
        return None
    if _hits(words, OFF_TOPIC_WORDS):
        return None
    if not strict and (not _hits(words, EVENT_WORDS) or _hits(words, GENERIC_WORDS)):
        return None
    return 2.0 * mentions(item.title, place, strict) + min(wildland, 3)


def relevant(
    item: NewsItem, place: str, start: date, end: date, level: str = "municipality"
) -> bool:
    return relevance(item, place, start, end, level) is not None


def best_matches(
    items: Iterable[NewsItem],
    place: str,
    start: date,
    end: date,
    limit: int,
    level: str = "municipality",
) -> list[NewsItem]:
    """Las ``limit`` noticias más pertinentes, sin repetir titular."""
    scored, seen = [], set()
    for item in items:
        score = relevance(item, place, start, end, level)
        key = normalize(item.title)
        if score is None or key in seen:
            continue
        seen.add(key)
        scored.append((score, item.published_at, item))
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [item for _, _, item in scored[:limit]]


def _quoted(place: str) -> str:
    names = [part.strip() for part in re.split(r"\s*/\s*", place) if part.strip()]
    return " OR ".join(f'"{name}"' for name in names)


def municipality_query(episode: Episode) -> str:
    return f"(incendio OR fuego OR llamas) ({_quoted(episode.municipality)})"


def province_query(episode: Episode) -> str:
    return f"incendio forestal ({_quoted(episode.province_name)})"


EPISODES_SQL = """
WITH daily AS (
    SELECT e.province_code,
           p.name AS province_name,
           e.locality->>'locality' AS municipality,
           e.acq_date,
           MAX(e.risk_score) AS max_score,
           COUNT(*) AS detections
    FROM fire_events e
    JOIN provinces p ON p.code = e.province_code
    WHERE e.acq_date BETWEEN %(start)s AND %(end)s
      AND COALESCE(e.locality->>'locality', '') <> ''
      -- Las fuentes persistentes (industria, antorchas) no forman episodios.
      AND COALESCE(e.persistent_days, 0) < %(persistent_days)s
    GROUP BY 1, 2, 3, 4
),
runs AS (
    SELECT *, acq_date - (DENSE_RANK() OVER (
               PARTITION BY province_code, municipality ORDER BY acq_date))::int AS run
    FROM daily
)
SELECT province_code, province_name, municipality,
       MIN(acq_date), MAX(acq_date), MAX(max_score), SUM(detections)::int
FROM runs
GROUP BY province_code, province_name, municipality, run
HAVING (MAX(max_score) >= %(min_score)s OR SUM(detections) >= %(min_detections)s)
ORDER BY MIN(acq_date), province_code, municipality
"""


def find_episodes(
    conn, start: date, end: date, min_score: float = 0.25, min_detections: int = 3
) -> list[Episode]:
    with conn.cursor() as cur:
        cur.execute(
            EPISODES_SQL,
            {
                "start": start,
                "end": end,
                "min_score": min_score,
                "min_detections": min_detections,
                "persistent_days": PERSISTENT_DAYS,
            },
        )
        return [
            Episode(code, province, municipality, first, last, float(score or 0), int(count))
            for code, province, municipality, first, last, score, count in cur.fetchall()
        ]


def _already_searched(conn, query: str, episode: Episode, today: date) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT searched_at FROM news_searches WHERE query = %s", (query,))
        row = cur.fetchone()
    if row is None:
        return False
    if episode.last_date < today - timedelta(days=RECENT_DAYS):
        return True
    return row[0] > datetime.now(timezone.utc) - timedelta(hours=RECHECK_HOURS)


def store(conn, episode: Episode, items: Iterable[NewsItem], level: str) -> int:
    """Guarda las noticias y su enlace al episodio. Idempotente; devuelve los enlaces."""
    stored = 0
    with conn.cursor() as cur:
        for item in items:
            cur.execute(
                """
                INSERT INTO news_articles (url, title, source_name, source_url, published_at, provider)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (url) DO UPDATE SET title = EXCLUDED.title
                RETURNING id
                """,
                (item.url, item.title, item.source_name, item.source_url, item.published_at, PROVIDER),
            )
            article_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO fire_news (province_code, municipality, article_id, match_level,
                                       first_date, last_date)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (province_code, municipality, article_id) DO UPDATE SET
                    first_date  = LEAST(fire_news.first_date, EXCLUDED.first_date),
                    last_date   = GREATEST(fire_news.last_date, EXCLUDED.last_date),
                    match_level = CASE WHEN 'municipality' IN (fire_news.match_level,
                                                               EXCLUDED.match_level)
                                       THEN 'municipality' ELSE 'province' END
                """,
                (
                    episode.province_code,
                    episode.municipality,
                    article_id,
                    level,
                    episode.first_date,
                    episode.last_date,
                ),
            )
            stored += 1
    return stored


def _record_search(conn, query: str, episode: Episode, results: int, matched: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO news_searches (query, province_code, municipality, first_date,
                                       last_date, results, matched)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (query) DO UPDATE SET results = EXCLUDED.results,
                matched = EXCLUDED.matched, searched_at = now()
            """,
            (query, episode.province_code, episode.municipality, episode.first_date,
             episode.last_date, results, matched),
        )


def _search(conn, client, episode: Episode, terms: str, place: str, level: str,
            today: date) -> Optional[int]:
    start, end = episode.window(today)
    query = f"{terms} {start.isoformat()}..{end.isoformat()}"
    if _already_searched(conn, query, episode, today):
        return None
    items = client.search(terms, start, end)
    matched = best_matches(items, place, start, end, MAX_PER_EPISODE[level], level)
    stored = store(conn, episode, matched, level)
    _record_search(conn, query, episode, len(items), stored)
    conn.commit()
    return stored


def check_episode(conn, client, episode: Episode, today: date) -> dict:
    """Busca noticias de un episodio. ``searched`` es False si ya estaba al día."""
    found = _search(conn, client, episode, municipality_query(episode),
                    episode.municipality, "municipality", today)
    result = {"searched": found is not None, "municipality": found or 0, "province": 0}
    if found:
        return result
    important = (
        episode.max_score >= PROVINCE_FALLBACK_SCORE
        and episode.detections >= PROVINCE_FALLBACK_DETECTIONS
    )
    has_links = _has_links(conn, episode)
    if important and not has_links:
        province = _search(conn, client, episode, province_query(episode),
                           episode.province_name, "province", today)
        result["searched"] = result["searched"] or province is not None
        result["province"] = province or 0
    return result


def _has_links(conn, episode: Episode) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM fire_news WHERE province_code = %s AND municipality = %s "
            "AND match_level = 'municipality' AND first_date <= %s AND last_date >= %s LIMIT 1",
            (episode.province_code, episode.municipality, episode.last_date, episode.first_date),
        )
        return cur.fetchone() is not None


def run_news(conn, client, start: date, end: date, today: Optional[date] = None,
             min_score: float = 0.25, min_detections: int = 3) -> dict:
    """Recorre los episodios del rango. Un fallo de búsqueda se cuenta y se sigue."""
    today = today or datetime.now(timezone.utc).date()
    episodes = find_episodes(conn, start, end, min_score, min_detections)
    summary = {"episodes": len(episodes), "searched": 0, "with_news": 0,
               "province_only": 0, "failed": 0, "rate_limited": False}
    for index, episode in enumerate(episodes, 1):
        try:
            result = check_episode(conn, client, episode, today)
        except RateLimited as exc:
            conn.rollback()
            summary["failed"] += 1
            summary["rate_limited"] = True
            logger.warning("Stopping this cycle at episode %d/%d: %s", index, len(episodes), exc)
            break
        except NewsError as exc:
            conn.rollback()
            summary["failed"] += 1
            logger.warning("News search failed for %s (%s): %s",
                           episode.municipality, episode.province_code, exc)
            continue
        summary["searched"] += int(result["searched"])
        if result["municipality"]:
            summary["with_news"] += 1
        elif result["province"]:
            summary["province_only"] += 1
        if index % 25 == 0 or index == len(episodes):
            logger.info("  %d/%d episodes, %d with local news, %d failed",
                        index, len(episodes), summary["with_news"], summary["failed"])
    return summary

