"""Noticias publicadas que contrastan los focos (lee ``fire_news``)."""

from __future__ import annotations

from typing import List

from fastapi import APIRouter

from firewatch.api import db
from firewatch.api.routes.common import READER_GUARDS, DateQuery, parse_iso_date
from firewatch.api.schemas import EpisodeNews, NewsArticle

router = APIRouter(prefix="/fire", tags=["news"], dependencies=READER_GUARDS)

# Una noticia del día siguiente al último foco sigue siendo de ese episodio.
NEWS_SQL = """
SELECT fn.province_code, fn.municipality, fn.first_date, fn.last_date, fn.match_level,
       a.title, a.url, a.source_name, a.published_at
FROM fire_news fn
JOIN news_articles a ON a.id = fn.article_id
WHERE %(day)s::date BETWEEN fn.first_date AND fn.last_date
ORDER BY fn.province_code, fn.municipality, fn.match_level DESC, a.published_at
"""


@router.get("/news")
def fire_news(date: DateQuery = None) -> List[EpisodeNews]:
    """
    Episodios activos en ``date`` (por defecto, el último día con focos) y las
    noticias que los nombran. El dashboard las enlaza a los focos por
    ``province_code`` y ``locality.locality``.

    Antes del primer ``runner news`` la tabla no existe: devuelve una lista vacía.
    Una noticia no confirma un incendio y su ausencia no lo descarta.
    """
    day = parse_iso_date(date, "date")
    with db.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('fire_news') IS NOT NULL")
        if not cur.fetchone()[0]:
            return []
        if day is None:
            cur.execute("SELECT MAX(acq_date) FROM fire_events")
            day = cur.fetchone()[0]
            if day is None:
                return []
        cur.execute(NEWS_SQL, {"day": day})
        rows = cur.fetchall()

    # Un municipio puede tener varios episodios que cubren el día (búsquedas de
    # ciclos distintos): se fusionan en uno por nivel, sin repetir noticias.
    episodes: dict[tuple, EpisodeNews] = {}
    seen: set[tuple] = set()
    for code, municipality, first, last, level, title, url, source, published in rows:
        key = (code, municipality, level)
        episode = episodes.get(key)
        if episode is None:
            episode = episodes[key] = EpisodeNews(
                province_code=code,
                municipality=municipality,
                first_date=first,
                last_date=last,
                match_level=level,
                articles=[],
            )
        episode.first_date = min(episode.first_date, first)
        episode.last_date = max(episode.last_date, last)
        if (key, url) in seen:
            continue
        seen.add((key, url))
        episode.articles.append(
            NewsArticle(title=title, url=url, source_name=source, published_at=published)
        )
    return list(episodes.values())
