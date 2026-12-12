"""Búsqueda de noticias en Google News (RSS) para contrastar focos.

Se usa el RSS público de búsqueda de Google News: admite los operadores
``after:``/``before:`` y devuelve titular, medio, fecha y un enlace que abre la
noticia en el medio. FireWatch guarda solo eso; nunca el texto del artículo.

GDELT era la primera opción (API pensada para esto, sin clave), pero responde
429 a cualquier ritmo desde una sola IP. Si vuelve a estar disponible, basta con
otro cliente con el mismo ``search``.

Una petición cada ``min_interval`` segundos (6 por defecto): a 3 s Google
empezó a responder 429 tras ~200 búsquedas seguidas. Ante un 429 se respeta
``Retry-After`` o se espera 30/60/120 s; si sigue, ``RateLimited`` para el ciclo.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Optional
from xml.etree import ElementTree

import httpx

logger = logging.getLogger(__name__)

SEARCH_URL = "https://news.google.com/rss/search"
USER_AGENT = "FireWatch (wildfire monitoring; news cross-check)"


class NewsError(RuntimeError):
    """La búsqueda falló (red, HTTP o XML); no significa "sin noticias"."""


class RateLimited(NewsError):
    """El servicio sigue respondiendo 429 tras esperar: hay que parar el ciclo.

    Seguir con el siguiente episodio solo alarga el bloqueo. Las búsquedas ya
    hechas quedan registradas, así que el ciclo siguiente retoma donde quedó.
    """


@dataclass(frozen=True)
class NewsItem:
    title: str
    url: str
    source_name: Optional[str]
    source_url: Optional[str]
    published_at: datetime
    snippet: str = ""


def parse_rss(xml_text: str) -> list[NewsItem]:
    """Items de un RSS de Google News. Los que no tienen enlace o fecha se descartan."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise NewsError(f"invalid RSS: {exc}") from exc
    items = []
    for node in root.iter("item"):
        url = (node.findtext("link") or "").strip()
        title = (node.findtext("title") or "").strip()
        raw_date = node.findtext("pubDate")
        # Solo http(s): el enlace acaba en un href del navegador.
        if not url.lower().startswith(("https://", "http://")) or not title or not raw_date:
            continue
        try:
            published = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        source = node.find("source")
        source_name = source.text.strip() if source is not None and source.text else None
        source_url = source.attrib.get("url") if source is not None else None
        # Google añade " - Medio" al titular: se guarda aparte.
        if source_name and title.endswith(f" - {source_name}"):
            title = title[: -len(source_name) - 3].rstrip()
        items.append(
            NewsItem(
                title=title,
                url=url,
                source_name=source_name,
                source_url=source_url,
                published_at=published.astimezone(timezone.utc),
                snippet=_strip_tags(node.findtext("description") or ""),
            )
        )
    return items


def _strip_tags(html: str) -> str:
    out, depth = [], 0
    for char in html:
        if char == "<":
            depth += 1
        elif char == ">":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(char)
    return " ".join("".join(out).split())


class GoogleNewsClient:
    def __init__(
        self,
        min_interval: float = 6.0,
        retries: int = 3,
        timeout: float = 20.0,
        client: Optional[httpx.Client] = None,
    ):
        self.min_interval = min_interval
        self.retries = retries
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._last_request = 0.0

    def close(self) -> None:
        self._client.close()

    def _wait(self) -> None:
        delay = self.min_interval - (time.monotonic() - self._last_request)
        if delay > 0:
            time.sleep(delay)
        self._last_request = time.monotonic()

    def search(self, terms: str, start: date, end: date) -> list[NewsItem]:
        """Noticias en español de España publicadas entre ``start`` y ``end`` (incluidos)."""
        query = f"{terms} after:{start.isoformat()} before:{(end + timedelta(days=1)).isoformat()}"
        params = {"q": query, "hl": "es", "gl": "ES", "ceid": "ES:es"}
        last_error: Exception | None = None
        throttled = False
        for attempt in range(self.retries + 1):
            self._wait()
            delay = min(60.0, 5.0 * 2**attempt)
            try:
                response = self._client.get(SEARCH_URL, params=params)
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                if response.status_code == 200:
                    return parse_rss(response.text)
                last_error = NewsError(f"HTTP {response.status_code}")
                throttled = response.status_code == 429
                if throttled:
                    delay = _retry_after(response) or 30.0 * 2**attempt
                elif response.status_code not in (500, 502, 503, 504):
                    break
            if attempt < self.retries:
                time.sleep(min(delay, 300.0))
        if throttled:
            raise RateLimited(f"news search rate-limited for {terms!r}")
        raise NewsError(f"news search failed for {terms!r}: {last_error}")


def _retry_after(response: httpx.Response) -> Optional[float]:
    try:
        return max(0.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return None
