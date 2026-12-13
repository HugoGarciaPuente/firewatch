# FireWatch

Sistema de monitorización de incendios forestales en España. Descarga anomalías térmicas de satélite desde NASA FIRMS, estima para cada foco la probabilidad de que sea un incendio forestal confirmado, lo contrasta con las noticias publicadas y lo muestra en un mapa web junto a un pronóstico provincial a 24 h.

## Cómo funciona

```
NASA FIRMS -> ingesta -> Kafka -> procesador (+ Open-Meteo, Nominatim) -> PostgreSQL/PostGIS -> API FastAPI + dashboard
                                                       Google News -> news ---^
                                         Open-Meteo -> forecast (modelo ML) ---^
```

1. El servicio de ingesta pide a FIRMS los focos de las últimas fechas y los publica en un topic de Kafka.
2. El procesador los consume, les pone municipio y provincia, guarda la meteorología del sobrevuelo como contexto, calcula la probabilidad de incendio y lo escribe en PostGIS.
3. El servicio `news` agrupa los focos de un municipio en días seguidos (un episodio) y busca en Google News las noticias que nombran ese municipio esos días.
4. La API expone los datos y sirve un dashboard con Leaflet: un mapa de focos agrupados por cercanía, un calendario para elegir el día (también con las flechas ← y →), la ficha de cada foco con sus noticias y una descarga en CSV.

La ficha de un foco reúne lo que publica FIRMS (hora del paso del satélite, potencia radiativa en MW, confianza, día o noche, satélite), su contexto (focos a menos de 2 km ese día, días con focos en el mismo punto) y la meteorología del paso. Si la prensa ha publicado algo de ese incendio, la ficha y el popup enlazan las noticias; los focos con noticia llevan un aro claro en el mapa y el filtro «Con noticia» deja solo esos. La URL guarda el día, el filtro y el foco seleccionado (`/dashboard?date=2026-12-10&focus=42.32871,0.59337`), así que un enlace copiado abre la misma vista. No hay mapa de calor: sobre puntos aislados sugería áreas afectadas que nadie ha medido.

El consumidor confirma el offset de Kafka solo después del `commit` en PostgreSQL. Si PostgreSQL se reinicia, reintenta con una conexión nueva el mismo mensaje; si no puede recuperarse, termina con error para que Docker lo reinicie. La API solo lee: la ingesta es el servicio `refresh` o la CLI.

Desde el dashboard se accede a `/stats`, una sección de estadísticas agregadas por provincia y municipio, con filtros de periodo (último día, semana, mes o año, una fecha concreta o un rango) y de provincia, distribución de riesgo, evolución diaria y rankings de focos.

También se accede a `/forecast`, una sección independiente con su propio mapa Leaflet: cada provincia se colorea según la probabilidad calibrada de incendio confirmado ≥10 ha para el día objetivo, y la barra lateral ordena las 52 provincias por score crudo.

La última sección, `/sources`, enumera las APIs y datos externos (NASA FIRMS, EFFIS, Open-Meteo, Nominatim/OpenStreetMap, INE y la cartografía base), explica el modelo del riesgo de un foco, cómo se buscan las noticias y el modelo ML a 24 h, recuerda las limitaciones (puntos, no perímetros; probabilidad, no alerta oficial), muestra el estado del servicio en vivo y resume la política de privacidad (sin analítica ni terceros; una única cookie técnica, y solo en modo privado).

El riesgo de un foco es la probabilidad estimada de que forme parte de un incendio forestal confirmado por EFFIS de 10 ha o más. Es una regresión logística ajustada con los focos de 2026 (`python -m firewatch.ml.detection`) sobre la potencia radiativa, los focos vecinos del mismo día, la persistencia del punto en los 60 días anteriores (las industrias y antorchas arden a diario y nunca son incendio) y el paso nocturno. En validación separa mucho mejor que el índice anterior de brillo, viento y humedad (ROC 0,83 frente a 0,57); el informe está en `reports/detection_score.md`. Se clasifica en `low` (< 25 %), `moderate`, `high` o `extreme` (≥ 75 %).

El contraste con prensa no confirma nada: una noticia que nombra el municipio esos días es contexto enlazado a su fuente, y su ausencia no descarta un incendio. Se descartan fuegos artificiales, planes de prevención, incendios domésticos y medios de otros países; los episodios recientes se vuelven a buscar cada hora mientras la prensa publica.

El clima se pide para el día del foco y, cuando FIRMS da `acq_time`, para la hora del sobrevuelo (UTC): un foco nocturno se describe con la noche, no con el máximo de la tarde. Si no hay hora, se usan los extremos del día (máxima temperatura, mínima humedad y máximo viento). Para fechas fuera de la ventana de previsión de Open-Meteo (~30 días) se consulta su archivo ERA5, con las mismas variables horarias.

Los focos se piden al producto `VIIRS_NOAA20_NRT`. El histórico hasta el 2 de noviembre de 2026 viene de `VIIRS_SNPP_NRT`, que dejó de publicar ese día; `runner daily` comprueba en cada vuelta la disponibilidad del producto configurado y falla con un mensaje claro (y la lista de productos vigentes) si lleva más de 3 días sin datos, en lugar de dar por buena una ingesta vacía.

La zona vigilada es España: península, Baleares y Canarias. Las cajas geográficas están ajustadas para dejar fuera la costa de Argelia. Al ser cajas rectangulares, también capturan puntos de Portugal y del sur de Francia; el país real se conoce al geocodificar el punto, así que el procesador descarta lo que no esté en `FIREWATCH_COUNTRY_CODES` (por defecto `es`) y `runner purge-out-of-scope` limpia el histórico ingestado antes de ese filtro.

Los datos de FIRMS son puntos (centros de píxel), no perímetros de incendio, así que el mapa de focos muestra puntos y no polígonos. La sección `/forecast` colorea límites provinciales administrativos para representar la probabilidad; tampoco son perímetros de incendio.

## Estructura

Hay cinco servicios propios y dos de infraestructura, todos en `docker-compose.yml`. Los propios salen del mismo `Dockerfile` con cuatro targets, y cada uno instala solo las dependencias que necesita (`requirements/`). Por ejemplo, la imagen de ingesta no lleva `psycopg2`, así que no puede escribir en la base de datos aunque alguien lo intente.

| Servicio | Qué hace |
|---|---|
| `refresh` | Bucle de ingesta FIRMS -> Kafka (cada 30 min) |
| `processor` | Kafka -> cálculo de riesgo -> PostGIS |
| `news` | Contraste de los episodios de focos con Google News (cada hora, últimos 7 días) |
| `forecast` | Worker que regenera `fire_predictions` cada 3 h con el modelo ML |
| `api` | FastAPI, dashboard, estadísticas y mapa de pronóstico (puerto 8080, solo en localhost) |
| `kafka` | Broker en modo KRaft, sin ZooKeeper |
| `postgres` | PostgreSQL 16 con PostGIS |
| `caddy` | Solo con `--profile production`: HTTPS automático delante de la API |
| `backup` | Solo con `--profile production`: `pg_dump` diario a `./backups` |

Código:

```
src/firewatch/
├── config.py        # configuración y bounding boxes
├── runner.py        # CLI (ingest, backfill, daily, process, news, migrate, rescore, forecast, ...)
├── heartbeat.py     # latido de los workers para su healthcheck
├── db/              # migraciones versionadas del esquema y tabla de provincias
├── clients/         # FIRMS, EFFIS, Open-Meteo (caché por celda 0.25° y fecha), Nominatim, Google News
├── services/        # ingestion, processing, risk (+ coeficientes), news, labels, provinces, panel, forecast
├── ml/              # modelo de focos (detection), índices FWI, features, entrenamiento e inferencia a 24 h
├── api/             # app FastAPI, routes/ (un router por dominio), esquemas, BD, autenticación, rate limit
├── static/          # páginas protegidas: dashboard, estadísticas, pronóstico, fuentes (+ Leaflet en vendor/)
├── public/          # lo único servido sin sesión: script del login, tipografías, favicon y página 404
└── tests/
deploy/
├── Caddyfile        # proxy HTTPS del perfil production
└── backup.sh        # bucle de pg_dump con retención
```

## Uso

### Puesta en marcha

Hace falta Docker con Compose v2 y una clave gratuita de [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/api/area/).

```bash
cp .env.example .env
```

Edita `.env` y rellena:

- `NASA_FIRMS_API_KEY`: tu clave de la NASA.
- `POSTGRES_PASSWORD`: contraseña de la base de datos.
- `API_KEY`: clave para entrar al dashboard (mínimo 16 caracteres).
- `SESSION_SECRET`: secreto para firmar las cookies de sesión (distinto de `API_KEY`).
- `API_PORT`: puerto del dashboard, 8080 por defecto.
- `REFRESH_INTERVAL_MINUTES`: cada cuántos minutos se refresca FIRMS (30 por defecto).
- `FORECAST_INTERVAL_MINUTES`: cada cuántos minutos se regenera el pronóstico (180 por defecto).

Después:

```bash
docker compose up -d --build
docker compose ps
```

El dashboard queda en http://localhost:8080/dashboard (`/` redirige allí). Al entrar pide la `API_KEY` y, si es correcta, crea una cookie de sesión de 12 horas. Con `APP_ENV=production` se desactivan `/docs` y `/redoc`, y la API no arranca si las claves faltan o son débiles.

El servicio `refresh` consulta FIRMS cada `REFRESH_INTERVAL_MINUTES` (30 min por defecto): la latencia NRT es de 1–3 h, así que 30 min recoge cada lote nuevo sin reenviar la ventana de 3 días demasiado a menudo. El servicio `forecast` monta `./data/models` en solo lectura y ejecuta `runner forecast --loop` cada `FORECAST_INTERVAL_MINUTES` (3 h por defecto), que es la cadencia de los modelos regionales de Open-Meteo. Genera antes el artefacto con `python -m firewatch.ml.train`; si falta `data/models/hgb.joblib`, el worker registra el error y conserva las predicciones anteriores. El pronóstico no depende de que termine el refresco de FIRMS, pero con estas cadencias el mapa no queda desfasado. Si cambias los intervalos en `.env`, recrea los workers con `docker compose up -d refresh forecast`.

La contraseña de Postgres solo se aplica la primera vez que se crea el volumen. Si la cambias después, hay que hacer `ALTER USER firewatch WITH PASSWORD '...';` o borrar el volumen con `docker compose down -v` (esto borra los datos).

### Comandos habituales

```bash
docker compose logs -f refresh       # logs de la ingesta
docker compose logs -f processor     # logs del procesador
docker compose logs -f forecast      # logs del worker de pronóstico
docker compose logs -f news          # logs del contraste con prensa
docker compose ps                    # estado y healthcheck (latido) de cada servicio
docker compose build api && docker compose up -d api   # reconstruir un servicio
docker compose down                  # parar conservando los datos
```

### CLI

Todo se lanza con `python -m firewatch.runner <comando>`:

```bash
# Ingesta puntual (hoy, o una fecha o zona concreta)
python -m firewatch.runner ingest
python -m firewatch.runner ingest --date 2026-10-15
python -m firewatch.runner ingest --bbox 37.0,-9.6,43.9,3.6

# Carga de un rango de fechas
python -m firewatch.runner backfill --start-date 2026-10-01 --end-date 2026-10-15
# El NRT solo conserva ~4 meses: junio se pide al producto estándar (SP)
python -m firewatch.runner backfill --start-date 2026-06-01 --end-date 2026-06-30 --source VIIRS_SNPP_SP

# Refresco periódico de los últimos días (es lo que ejecuta el contenedor refresh)
python -m firewatch.runner daily --days 3 --interval-minutes 30
python -m firewatch.runner daily --once --days 3

# Consumir de Kafka y guardar en PostGIS
python -m firewatch.runner process
python -m firewatch.runner process --max-empty-polls 3

# Rellenar municipio y provincia de eventos antiguos
python -m firewatch.runner geocode-backfill --limit 50

# Completar hora, FRP, confianza, día/noche y satélite de focos guardados antes
# de que se conservaran. Solo UPDATE de campos vacíos: sin Kafka, sin Nominatim.
# --source debe ser el producto que generó esas filas (otros satélites tienen
# otros centros de píxel). FIRMS NRT solo guarda ~4 meses: lo anterior queda "N/D".
python -m firewatch.runner enrich-detections --start-date 2026-11-03 --end-date 2026-12-11
python -m firewatch.runner enrich-detections --start-date 2026-07-01 --end-date 2026-11-02 --source VIIRS_SNPP_NRT

# Borrar focos ya guardados fuera del ámbito (Portugal, sur de Francia)
python -m firewatch.runner purge-out-of-scope --dry-run
python -m firewatch.runner purge-out-of-scope

# Aplicar las migraciones pendientes (los servicios también lo hacen al arrancar)
python -m firewatch.runner migrate

# Recalcular contexto (grupo, persistencia) y probabilidad de todos los focos,
# p. ej. tras reajustar el modelo con python -m firewatch.ml.detection
python -m firewatch.runner rescore

# Contrastar con prensa un rango de fechas (sin fechas: los últimos 7 días).
# Una búsqueda cada 6 s; si Google limita, para y la siguiente vuelta retoma.
python -m firewatch.runner news --start-date 2026-06-01 --end-date 2026-09-30

# Panel provincia-día para el modelo (necesita Postgres)
python -m firewatch.runner panel --start-date 2017-01-01 --end-date 2026-10-25 --min-area-ha 10 --output data/panel_province_day.csv

# Meteorología diaria por provincia (Open-Meteo; una petición por provincia)
python -m firewatch.runner province-weather --start-date 2017-01-01 --end-date 2026-10-25 --output data/weather_province_day.csv --sleep 2

# Entrenar el baseline de predicción a 24 h (offline, necesita pandas/scikit-learn)
python -m firewatch.ml.train

# Predecir el siguiente día UTC para las 52 provincias (no escribe en Postgres)
python -m firewatch.runner forecast --dry-run

# Guardar el pronóstico en fire_predictions (necesita Postgres)
python -m firewatch.runner forecast

# Worker periódico: es lo que ejecuta el contenedor forecast
python -m firewatch.runner forecast --loop --interval-minutes 180
```

El modo `daily` vuelve a consultar los últimos días porque la NASA sigue publicando focos de forma tardía. Si alguna región falla tras los reintentos, el proceso termina con código 1; `backfill` hace lo mismo si falla cualquier día. En `geocode-backfill`, un fallo de Nominatim deja la localidad en `NULL` y termina con código 1; `{}` solo se escribe cuando el punto no tiene topónimo.

### Incendios confirmados (etiquetas)

`fire_events` guarda detecciones de FIRMS, no incendios confirmados. Para el
modelo de predicción a 24 h, `runner labels` descarga las áreas quemadas de
EFFIS (fecha, provincia, municipio y superficie) y las guarda en
`confirmed_fires`:

```bash
# Muestra piloto, sin escribir en la base de datos
python -m firewatch.runner labels --start-date 2026-07-01 --end-date 2026-07-31 --limit 20 --dry-run

# Catálogo completo de España (>= 1 ha)
python -m firewatch.runner labels --min-area-ha 1
```

La API de EFFIS no filtra por fecha y tarda unos 15 s por página de 250
registros, así que la primera importación completa tarda varios minutos. El
comando es idempotente: reimportar actualiza la superficie y la fecha de último
cambio sin duplicar incendios. Necesita `psycopg2`, así que se ejecuta en el
contenedor `processor` o `api`, no en `refresh`:

```bash
docker compose exec processor python -m firewatch.runner labels --min-area-ha 1
```

### Modelo de predicción a 24 h (offline)

El modelo trabaja a nivel **provincia-día**: para cada provincia y cada día,
predice si se iniciará al menos un incendio confirmado de ≥ 10 ha. No sustituye
al score de riesgo de FIRMS; es una capa distinta que se entrena con las
etiquetas de EFFIS.

1. Construir el panel provincia-día (52 provincias, 2017-2026):

```bash
python -m firewatch.runner panel --start-date 2017-01-01 --end-date 2026-10-25 --min-area-ha 10 --output data/panel_province_day.csv
```

2. Descargar la meteorología diaria de cada provincia. Es una petición por
   provincia; Open-Meteo limita las peticiones, así que conviene espaciarlas:

```bash
python -m firewatch.runner province-weather --start-date 2017-01-01 --end-date 2026-10-25 --output data/weather_province_day.csv --sleep 2
```

3. Entrenar y evaluar:

```bash
python -m firewatch.ml.train
```

El comando escribe `reports/forecast_baseline.json` y
`reports/forecast_baseline.md`, y deja los artefactos en `data/models/`.

El split es temporal: 2017-2024 entrena, 2025 valida y 2026 es test. No se
mezclan años al azar porque un incendio de la misma provincia y semana en train
y test inflaría las métricas. La etiqueta positiva es un incendio EFFIS de
≥ 10 ha. La meteorología del día D se usa como proxy de la previsión disponible
la víspera; la evaluación histórica usa reanálisis ERA5, no una previsión
archivada, así que el resultado es optimista si la previsión real es peor.

En la ejecución de referencia (`reports/forecast_baseline.md`), el
HistGradientBoosting obtiene PR-AUC 0,267 en test frente a 0,162 de la
climatología (lift 1,65) y precisión diaria en el top-5 de 0,142 frente a
0,126. La regresión logística es solo una línea base y no mejora la
climatología en el top-5. El entrenamiento usa `requirements-dev.txt`; la
inferencia operativa tiene su propia imagen (`forecast.txt`) para no cargar
`pandas` ni `scikit-learn` en la API.

4. Generar el pronóstico operativo. El comando pide 35 días de historia a
   Open-Meteo (el archivo ERA5) y la previsión del día objetivo, construye las
   mismas features del entrenamiento y escribe una fila por provincia en
   `fire_predictions`:

```bash
# Ver las 52 probabilidades sin tocar la base de datos
python -m firewatch.runner forecast --dry-run

# Escribirlas (idempotente: repetir el mismo día reemplaza, no duplica)
python -m firewatch.runner forecast
```

El día objetivo por defecto es **mañana UTC**, no una ventana móvil de 24 h. La
historia se queda en 35 días porque `days_since_rain` satura a los 30: con menos,
el modelo vería una sequía truncada distinta a la del entrenamiento. El día
objetivo se pide siempre a la API de previsión, nunca al archivo. Si una
provincia falla o le falta un día, el comando termina con código 1 y no escribe
nada; el pronóstico anterior se conserva.

El contenedor `forecast` ejecuta ese mismo comando con `--loop`: al arrancar
genera el pronóstico y después repite cada 3 h. `refresh` lo hace cada 30 min.
La inferencia corre en su propia imagen (`pandas` y `scikit-learn` en
`requirements/forecast.txt`), nunca en la API ni en la ingesta. El artefacto se
monta desde `./data/models`; si se reentrena, la siguiente vuelta usa el nuevo
hash de modelo.

La API lee `fire_predictions` en `GET /api/v1/fire/forecast`. El endpoint usa la
última `target_date` disponible (no `date.today()`) y devuelve 404 si todavía no
hay filas. La sección `/forecast` es independiente del dashboard de FIRMS y de su
selector de día: el día objetivo suele ser mañana UTC y todavía no tiene focos.
El mapa colorea los límites provinciales con la probabilidad calibrada; la tabla
ordena por score crudo, que es el que mejor rankea, y muestra ambas cifras. Los
polígonos son límites administrativos, no perímetros de incendio.

### API

Salvo `/`, `/health`, `/health/db`, `/robots.txt`, `/login`, `/auth/*` y `/public/*`, todo requiere sesión. Las páginas sin sesión redirigen a `/login` (303); las rutas `/api/v1/*` responden 401. Con `PUBLIC_ACCESS=true` (ver [Despliegue](#despliegue-en-producción)) las páginas y la API de lectura quedan abiertas. La API no tiene rutas de escritura. La API de lectura admite `API_RATE_LIMIT` peticiones por minuto y cliente (240 por defecto) y responde 429 con `Retry-After` al pasarse. Los parámetros inválidos (fecha mal formada, `bbox` fuera de rango, nivel de riesgo desconocido) devuelven 422, y una caída de PostgreSQL devuelve 503 sin detalles internos.

| Endpoint | Descripción |
|---|---|
| `GET /api/v1/fire/events` | Focos. Filtros: `date`, `risk_level`, `min_risk_score`, `bbox` (`S,W,N,E`), `limit`. La cabecera `X-Total-Count` da el total sin `limit` |
| `GET /api/v1/fire/events.csv` | Los mismos focos y filtros en CSV (UTF-8 con BOM, cabeceras y valores en español), sin el límite de 1000: hasta 100 000 filas |
| `GET /api/v1/fire/stats` | Conteos por nivel de riesgo y score máximo, global o de un día (`?date=`) |
| `GET /api/v1/fire/dates` | Fechas con datos, con total y riesgo máximo de cada una |
| `GET /api/v1/fire/locality-stats` | Agregación por provincia y municipio; filtros `date`, `start_date`, `end_date`, `province`, `limit` |
| `GET /api/v1/fire/provinces` | Provincias con focos (solo el ámbito vigilado), para el selector |
| `GET /api/v1/fire/news` | Episodios activos en `date` (por defecto, el último día con focos) con sus noticias: titular, medio, fecha y enlace. `match_level` es `municipality` o `province` (contexto) |
| `GET /api/v1/fire/forecast` | Pronóstico ML provincial a 24 h; por defecto, la última `target_date` y el modelo más reciente. Filtros opcionales `date`, `model` |
| `GET /api/v1/meta` | Versión, configuración del mapa base, modo público y si hay sesión |
| `GET /api/v1/status` | Estado de los datos: último día con focos, horas desde la última escritura, pendientes de geocodificar y pronóstico vigente. `status` pasa a `degraded` (con la lista de `issues`) si la ingesta lleva más de 6 h parada o el pronóstico ha caducado |
| `GET /dashboard` | Interfaz web (mapa de focos FIRMS) |
| `GET /stats` | Interfaz web de estadísticas |
| `GET /forecast` | Interfaz web del mapa provincial de pronóstico a 24 h |
| `GET /sources` | Fuentes, APIs y metodología del sistema |

### Tests

```bash
python -m pytest
python -m ruff check src
```

La suite unitaria no necesita red ni contenedores: usa `httpx.MockTransport` y fakes en memoria para Kafka y la base de datos. Las migraciones y el SQL espacial se prueban contra un PostGIS real:

```bash
FIREWATCH_TEST_DSN=postgresql://firewatch:CLAVE@localhost:5432/postgres python -m pytest -m integration
```

Cada prueba crea y borra su propia base. GitHub Actions (`.github/workflows/ci.yml`) ejecuta ruff, pytest, las pruebas de integración con un servicio `postgis/postgis` y la construcción de las cuatro imágenes en cada push y pull request.

## Despliegue en producción

**Guía paso a paso: [`deploy/README.md`](deploy/README.md)** (tamaño de máquina medido, Google Cloud o VPS, dominio, imágenes de GHCR, migración de datos, copias externas, actualización y vuelta atrás). Lo que sigue resume qué hace el perfil de producción.

La pila está pensada para una sola máquina con Docker. La API solo escucha en loopback (`127.0.0.1:${API_PORT}`); el perfil `production` de Compose añade lo que falta para publicarla:

- **caddy**: proxy HTTPS con certificado de Let's Encrypt automático para `DOMAIN` (puertos 80 y 443). Tiene la IP fija `172.31.250.10` en la red `edge`, que solo comparte con la API.
- **backup**: `pg_dump` diario a `./backups` (formato custom, restaurable con `pg_restore`), borrando las copias de más de `BACKUP_RETENTION_DAYS` días. La carpeta está en `.gitignore`.

1. Apunta el DNS del dominio a la máquina y abre los puertos 80 y 443.
2. En `.env`:
   - `APP_ENV=production`: desactiva `/docs`, `/redoc` y `/openapi.json`, y la API se niega a arrancar si `API_KEY` o `SESSION_SECRET` faltan, son iguales o son cortos (`SESSION_SECRET` ≥ 32 caracteres).
   - `DOMAIN=firewatch.ejemplo.es` y `SITE_URL=https://firewatch.ejemplo.es`.
   - `SESSION_COOKIE_SECURE=true`: la cookie solo viaja por HTTPS y se activa HSTS.
   - `FORWARDED_ALLOW_IPS=172.31.250.10`: uvicorn solo acepta `X-Forwarded-For` de Caddy. Los límites de peticiones usan la IP del cliente; con `*` cualquiera podría saltárselos cambiando la cabecera.
   - `PUBLIC_ACCESS=true` si el mapa debe ser una web abierta (sin login); déjalo en `false` para un despliegue interno con clave. En modo público, `/robots.txt` permite indexar las páginas (no la API) y `/sitemap.xml` las enumera.
   - `CONTACT_EMAIL` (aparece en `/sources`) y `NOMINATIM_USER_AGENT` con una URL o correo de contacto, como exige la política de uso de Nominatim.
   - `POSTGRES_PASSWORD` fuerte (solo se aplica al crear el volumen).
   `deploy/init-env.sh --domain <dominio> [--public]` genera ese `.env` con secretos aleatorios.
3. Arranca todo (`deploy/deploy.sh` hace esto y espera a que la API esté sana):

   ```bash
   docker compose --profile production up -d --build
   docker compose ps
   curl -fsS https://firewatch.ejemplo.es/health
   curl -fsS https://firewatch.ejemplo.es/api/v1/status   # en modo público
   ```

`GET /api/v1/status` sirve también para una sonda externa (Uptime Kuma, Healthchecks...): `"status": "degraded"` significa que la ingesta o el pronóstico se han parado aunque la web siga respondiendo.

Seguridad incluida: cookie de sesión firmada `HttpOnly` + `SameSite=Strict` que se revoca en el servidor al cerrar sesión; la clave nunca se guarda en el navegador; límite de 5 intentos de login y de `API_RATE_LIMIT` lecturas por minuto y cliente; cabeceras `Content-Security-Policy` (sin scripts inline ni CDN: Leaflet y las tipografías se sirven desde el propio servidor), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy` y `Cache-Control: no-store` en la API. Los recursos estáticos versionados (`?v=N`) se sirven con caché de un año e `immutable`, y las respuestas grandes van comprimidas con gzip.

Mapa base: por defecto se usan las teselas *Dark Gray Canvas* de Esri, que no necesitan clave. Antes de un despliegue público, revisa los términos del proveedor o cambia `MAP_TILE_URL`, `MAP_LABELS_URL` y `MAP_TILE_ATTRIBUTION` (el host se añade solo a la CSP).

Copias de seguridad: los focos viven solo en el volumen `pg_data`; `fire_predictions` se puede regenerar con `runner forecast`, pero `fire_events` no sin repetir el backfill (y FIRMS NRT solo guarda ~4 meses). Para probar el servicio de copias o hacer una a mano:

```bash
docker compose --profile production run --rm --no-deps backup once
# Restaurar (borra la base actual, restaura, migra y vuelve a arrancar todo):
sh deploy/restore.sh backups/firewatch-AAAAMMDDTHHMMSSZ.dump
```

## Atribución de datos

FireWatch usa datos de NASA FIRMS (LANCE/EOSDIS), Copernicus EFFIS, Open-Meteo (CC BY 4.0), OpenStreetMap vía Nominatim (ODbL), los códigos de provincia del INE y los límites provinciales de click_that_hood (MIT). De Google News solo guarda titular, medio, fecha y enlace; los artículos son de cada medio. La página `/sources` detalla cada fuente, su licencia y cómo se usa. No es un sistema oficial de alerta: ante una emergencia, llama al 112.
