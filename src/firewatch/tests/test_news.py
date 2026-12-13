"""Contraste con prensa: parseo del RSS y reglas de emparejamiento (sin red)."""

from datetime import date, datetime, timezone

import httpx
import pytest

from firewatch.clients.news import GoogleNewsClient, NewsError, NewsItem, parse_rss
from firewatch.services import news

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Un incendio en Almonacid de la Sierra obliga a confinar Alpartir - AraInfo</title>
  <link>https://news.google.com/rss/articles/abc</link>
  <pubDate>Fri, 14 Aug 2026 07:00:00 GMT</pubDate>
  <description>&lt;a href="x"&gt;Un incendio&lt;/a&gt;&amp;nbsp;&lt;font&gt;AraInfo&lt;/font&gt;</description>
  <source url="https://arainfo.org">AraInfo</source>
</item>
<item><title>Sin fecha</title><link>https://example.org/a</link></item>
</channel></rss>"""


def relevant(item, place, start, end, level="municipality"):
    return news.relevance(item, place, start, end, level) is not None


def item(title, day=14, source_url="https://www.heraldo.es", snippet=""):
    return NewsItem(
        title=title,
        url=f"https://news.example/{abs(hash(title))}",
        source_name="Medio",
        source_url=source_url,
        published_at=datetime(2026, 8, day, 9, tzinfo=timezone.utc),
        snippet=snippet,
    )


WINDOW = (date(2026, 8, 13), date(2026, 8, 19))


def test_parse_rss_splits_the_outlet_from_the_title_and_drops_undated_items():
    [parsed] = parse_rss(RSS)
    assert parsed.title == "Un incendio en Almonacid de la Sierra obliga a confinar Alpartir"
    assert parsed.source_name == "AraInfo"
    assert parsed.published_at == datetime(2026, 8, 14, 7, tzinfo=timezone.utc)
    assert "<" not in parsed.snippet


def test_parse_rss_rejects_a_non_xml_body():
    with pytest.raises(NewsError):
        parse_rss("<html>captcha")


def test_a_place_in_parentheses_is_the_province_not_the_scene():
    assert not news.mentions("Un incendio forestal en Lousame (A Coruña)", "A Coruña")
    assert news.mentions("Incendio en Penamoa, en A Coruña", "A Coruña")
    # Palabra entera: "Niebla" no es "nieblas", y se ignoran las tildes.
    assert not news.mentions("Bancos de nieblas en la costa", "Niebla")
    assert news.mentions("Arde el monte en Turon", "Turón")


def test_a_capital_named_as_its_province_is_not_the_city():
    """Badajoz, Lleida o Córdoba son también provincia: "un pueblo de Badajoz" no es la ciudad."""
    assert not news.mentions("Un pueblo de Badajoz suspende sus fiestas", "Badajoz")
    assert not news.mentions("Incendios en la provincia de Lleida", "Lleida")
    assert news.mentions("Incendio de pastos en el Cerro de Reyes, en Badajoz", "Badajoz")
    # La búsqueda provincial sí acepta cualquier mención.
    assert news.mentions("El incendio de Niebla (Huelva)", "Huelva", strict=False)


def test_bilingual_names_match_either_form():
    assert news.mentions("Un incendio en Alicante", "Alacant / Alicante")
    assert news.place_variants("Alacant / Alicante") == ["alacant", "alicante"]


@pytest.mark.parametrize(
    "title",
    [
        "La Noche de los Fuegos de Gijón no lanzará artificios desde el mar",
        "Belén tendrá toro de fuego en Gijón si el tiempo lo permite",
        "Arde un contenedor en Gijón",
        "Un incendio en una cocina de Gijón obliga a desalojar el edificio",
    ],
)
def test_fireworks_and_urban_fires_are_not_wildfire_news(title):
    assert not relevant(item(title), "Gijón", *WINDOW)


@pytest.mark.parametrize(
    "title",
    [
        "Un pueblo de Badajoz adelanta los fuegos artificiales por riesgo alto de incendio",
        "La Sierra de Badajoz ya cuenta con plan de autoprotección frente al fuego",
    ],
)
def test_fireworks_warnings_and_prevention_plans_are_not_a_fire(title):
    assert not relevant(item(title), "Badajoz", *WINDOW)


def test_an_industrial_fire_is_kept_because_the_satellite_sees_it():
    title = "Estabilizado el incendio de una nave de palés en Lleida"
    assert relevant(item(title), "Lleida", *WINDOW)


def test_a_wildfire_story_is_kept_even_if_it_mentions_fireworks():
    title = "Critican los cohetes en La Palma del Condado durante el incendio forestal"
    assert relevant(item(title), "La Palma del Condado", *WINDOW)


def test_dates_outside_the_window_and_foreign_outlets_are_rejected():
    title = "Incendio forestal en Trujillo"
    assert relevant(item(title), "Trujillo", *WINDOW)
    assert not relevant(item(title, day=25), "Trujillo", *WINDOW)
    assert not relevant(item(title, source_url="https://diario.com.pe"), "Trujillo", *WINDOW)
    assert not relevant(item(title, source_url="https://www.instagram.com"), "Trujillo", *WINDOW)


def test_provincial_matches_need_a_concrete_fire_not_prevention():
    concrete = item("Desalojados dos pueblos por un incendio forestal en Huelva")
    generic = item("Huelva presenta su plan de prevención de incendios forestales")
    assert relevant(concrete, "Huelva", *WINDOW, level="province")
    assert not relevant(generic, "Huelva", *WINDOW, level="province")


def test_best_matches_prefers_the_place_in_the_title_and_drops_repeated_headlines():
    in_snippet = item("Incendio forestal declarado esta tarde", snippet="en Turón, Granada")
    in_title = item("Incendio forestal en Turón")
    duplicate = item("Incendio forestal en Turón", day=15)
    ranked = news.best_matches([in_snippet, in_title, duplicate], "Turón", *WINDOW, limit=5)
    assert ranked == [in_title, in_snippet]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.statements.append((" ".join(sql.split()), params))
        if "FROM news_searches" in sql:
            self._result = self.conn.previous_search
        elif "RETURNING id" in sql:
            self.conn.next_id += 1
            self._result = (self.conn.next_id,)
        elif "FROM fire_news" in sql:
            self._result = None
        else:
            self._result = None

    def fetchone(self):
        return self._result


class FakeConn:
    def __init__(self, previous_search=None):
        self.previous_search = previous_search
        self.statements = []
        self.next_id = 0
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class FakeClient:
    def __init__(self, results):
        self.results = list(results)
        self.queries = []

    def search(self, terms, start, end):
        self.queries.append((terms, start, end))
        return self.results.pop(0)


EPISODE = news.Episode("21", "Huelva", "Niebla", date(2026, 8, 14), date(2026, 8, 16), 0.9, 40)


def test_an_episode_with_local_news_stores_the_link_and_skips_the_provincial_search():
    client = FakeClient([[item("El incendio forestal de Niebla supera las 8.000 hectáreas")]])
    conn = FakeConn()
    result = news.check_episode(conn, client, EPISODE, today=date(2026, 12, 12))
    assert result == {"searched": True, "municipality": 1, "province": 0}
    assert len(client.queries) == 1
    terms, start, end = client.queries[0]
    assert '"Niebla"' in terms
    assert (start, end) == (date(2026, 8, 13), date(2026, 8, 21))
    links = [params for sql, params in conn.statements if sql.startswith("INSERT INTO fire_news")]
    assert links == [("21", "Niebla", 1, "municipality", date(2026, 8, 14), date(2026, 8, 16))]


def test_an_important_episode_without_local_news_falls_back_to_the_province():
    client = FakeClient([[], [item("Un incendio forestal en Huelva obliga a desalojar")]])
    result = news.check_episode(FakeConn(), client, EPISODE, today=date(2026, 12, 12))
    assert result == {"searched": True, "municipality": 0, "province": 1}
    assert '"Huelva"' in client.queries[1][0]


def test_a_past_episode_is_searched_only_once():
    searched = (datetime(2026, 9, 1, tzinfo=timezone.utc),)
    client = FakeClient([])
    result = news.check_episode(FakeConn(previous_search=searched), client, EPISODE,
                                today=date(2026, 12, 12))
    assert result["searched"] is False
    assert client.queries == []


def test_a_recent_episode_is_searched_again_after_a_few_hours():
    recent = news.Episode("21", "Huelva", "Niebla", date(2026, 12, 10), date(2026, 12, 11), 0.2, 3)
    stale = (datetime(2026, 12, 1, tzinfo=timezone.utc),)
    client = FakeClient([[]])
    result = news.check_episode(FakeConn(previous_search=stale), client, recent,
                                today=date(2026, 12, 12))
    assert result["searched"] is True
    # La ventana termina hoy: no se pide el futuro.
    assert client.queries[0][2] == date(2026, 12, 12)


def test_the_client_retries_a_429_and_reports_a_persistent_failure(monkeypatch):
    monkeypatch.setattr("firewatch.clients.news.time.sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(200, text=RSS)

    client = GoogleNewsClient(
        min_interval=0, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert len(client.search("incendio", date(2026, 8, 13), date(2026, 8, 19))) == 1
    query = calls[-1].url.params["q"]
    assert query.endswith("after:2026-08-13 before:2026-08-20")

    failing = GoogleNewsClient(
        min_interval=0, retries=1,
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))),
    )
    with pytest.raises(NewsError):
        failing.search("incendio", date(2026, 8, 13), date(2026, 8, 19))


def test_a_persistent_429_stops_the_cycle_instead_of_hammering(monkeypatch):
    monkeypatch.setattr("firewatch.clients.news.time.sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "1"})

    client = GoogleNewsClient(
        min_interval=0, retries=1, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    episodes = [EPISODE, news.Episode("21", "Huelva", "Moguer", date(2026, 8, 14),
                                      date(2026, 8, 14), 0.9, 40)]
    monkeypatch.setattr(news, "find_episodes", lambda *a, **k: episodes)

    summary = news.run_news(FakeConn(), client, date(2026, 8, 1), date(2026, 8, 31),
                            today=date(2026, 12, 12))

    assert summary["rate_limited"] is True
    assert summary["failed"] == 1
    assert len(calls) == 2  # un intento y un reintento del primer episodio; el segundo no se busca
