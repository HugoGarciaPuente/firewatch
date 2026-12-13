# Despliegue de FireWatch

Guía para publicar FireWatch en un servidor Linux propio (Google Cloud o
cualquier VPS) con un dominio y HTTPS. Todo corre en una sola máquina con
Docker Compose; no hace falta Kubernetes ni servicios gestionados.

| Fichero | Para qué |
|---|---|
| `server-setup.sh` | Prepara un Debian/Ubuntu recién creado: Docker, swap, cortafuegos, parches automáticos |
| `init-env.sh` | Genera el `.env` de producción con secretos aleatorios |
| `deploy.sh` | Arranca o actualiza la pila (y vuelve a una versión anterior) |
| `restore.sh` | Carga un volcado de la base de datos (migración inicial o desastre) |
| `offsite-backup.sh` | Sube las copias diarias fuera del servidor con rclone |
| `backup.sh` | Bucle de `pg_dump` del servicio `backup` (lo usa Compose) |
| `Caddyfile` | Proxy HTTPS con certificado automático (lo usa Compose) |

## 1. Qué máquina hace falta

Consumo medido con la pila completa (7 servicios, ~18k detecciones):

| Servicio | En reposo | Techo (`mem_limit`) |
|---|---|---|
| kafka | ~320 MB | 640 MB |
| postgres | ~60–100 MB | 1 GB |
| forecast | ~140 MB, **pico ~550 MB** durante un ciclo | 768 MB |
| api | ~45 MB | 384 MB |
| processor, news, refresh | ~35 MB cada uno | 256 / 192 / 192 MB |
| caddy, backup | ~20 MB cada uno | 128 / 256 MB |
| **Total** | **~0,7 GB**, ~1,1 GB en el pico | |

- **Mínimo:** 2 vCPU, 2 GB de RAM y 2 GB de swap (`server-setup.sh` lo crea).
  Construir las imágenes en una máquina así es lento: usa las de GHCR (paso 4).
- **Recomendado:** 2 vCPU y 4 GB de RAM. 20–30 GB de disco (imágenes ~2 GB,
  base de datos ~100 MB, 14 copias diarias, logs rotados a 50 MB por servicio).
- Arquitectura **x86-64** (amd64). Las imágenes publicadas son amd64 y
  `postgis/postgis` no garantiza imágenes ARM.

### Google Cloud

En la región de Madrid (`europe-southwest1`), una **e2-medium** (2 vCPU, 4 GB)
es la opción cómoda y una **e2-small** (2 GB) la mínima. La prueba gratuita de
300 $ cubre la e2-medium durante sus 90 días; después se paga al precio normal.
La e2-micro gratuita (1 GB) no basta. Consulta los precios actuales en la
calculadora de Google Cloud antes de decidir.

```bash
# IP fija (el DNS apuntará aquí) y la máquina
gcloud compute addresses create firewatch-ip --region=europe-southwest1
gcloud compute instances create firewatch \
  --zone=europe-southwest1-a --machine-type=e2-medium \
  --image-family=debian-12 --image-project=debian-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-balanced \
  --address=firewatch-ip --tags=firewatch-web

# Cortafuegos de la VPC: HTTP (redirección y validación de Let's Encrypt),
# HTTPS y HTTP/3. SSH ya está permitido en la red por defecto.
gcloud compute firewall-rules create firewatch-web \
  --network=default --target-tags=firewatch-web --source-ranges=0.0.0.0/0 \
  --allow=tcp:80,tcp:443,udp:443

gcloud compute ssh firewatch --zone=europe-southwest1-a
```

### Cualquier otro VPS

Cualquier proveedor con Debian 12/13 o Ubuntu 22.04/24.04, IPv4 pública y
acceso SSH con clave. Si el proveedor tiene cortafuegos propio, abre 80/tcp,
443/tcp y 443/udp.

## 2. Preparar el servidor (una vez)

```bash
curl -fsSLO https://raw.githubusercontent.com/HugoGarciaPuente/firewatch/main/deploy/server-setup.sh
sudo sh server-setup.sh
exit   # vuelve a entrar para que el grupo docker tenga efecto
```

## 3. Dominio y `.env`

1. Crea un registro DNS `A` del dominio (o subdominio) hacia la IP del servidor.
   Caddy no puede obtener el certificado hasta que el DNS resuelva.
2. Clona el repositorio y genera el `.env`:

   ```bash
   sudo mkdir -p /opt/firewatch && sudo chown "$USER" /opt/firewatch
   git clone https://github.com/HugoGarciaPuente/firewatch.git /opt/firewatch
   cd /opt/firewatch
   sh deploy/init-env.sh --domain incendios.ejemplo.es --public \
     --firms-key TU_CLAVE_FIRMS \
     --image ghcr.io/hugogarciapuente/firewatch
   ```

   - `--public`: la web se abre sin login. Sin él, el mapa pide la clave de
     operador (`grep '^API_KEY=' .env`).
   - `--image`: descarga las imágenes ya construidas (paso 4). Sin él se
     construyen en el servidor.
   - `--email`: el contacto que muestra `/sources`. Será público.

   El script fija `APP_ENV=production`, `SESSION_COOKIE_SECURE=true`,
   `FORWARDED_ALLOW_IPS=172.31.250.10` (la IP fija de Caddy) y un
   `NOMINATIM_USER_AGENT` con la URL del despliegue, como pide la política de
   Nominatim. Se niega a sobrescribir un `.env` existente: regenerarlo cambiaría
   la contraseña de Postgres.

## 4. Imágenes

Hay dos formas, elegidas por `FIREWATCH_IMAGE` en `.env`:

- **Descargar de GHCR (recomendado).** Al empujar una etiqueta `vX.Y.Z` a
  GitHub, CI construye y publica `ghcr.io/hugogarciapuente/firewatch:X.Y.Z-<tier>`
  (también `latest-<tier>`). La etiqueta debe coincidir con la versión de
  `pyproject.toml`, o CI falla.

  ```bash
  git tag v1.3.0 && git push origin v1.3.0     # en tu equipo
  ```

  La primera vez que se publica, el paquete de GHCR es **privado**. Hazlo
  público en GitHub (perfil → Packages → firewatch → Package settings →
  Change visibility) o inicia sesión en el servidor con
  `docker login ghcr.io` y un token con permiso `read:packages`.
- **Construir en el servidor.** No definas `FIREWATCH_IMAGE`. Tarda unos
  minutos y necesita más memoria: con 2 GB, mejor GHCR.

## 5. Datos

FIRMS NRT solo guarda unos 4 meses, así que el histórico que ya tienes en tu
equipo no se puede volver a descargar entero. Llévate la base de datos:

```bash
# En tu equipo: copia nueva y modelo entrenado
docker compose --profile production run --rm --no-deps backup once
scp backups/firewatch-<fecha>.dump data/models/hgb.joblib usuario@servidor:/tmp/
# (en Google Cloud: gcloud compute scp ... firewatch:/tmp/ --zone=europe-southwest1-a)

# En el servidor
cd /opt/firewatch
mkdir -p data/models && mv /tmp/hgb.joblib data/models/
sh deploy/restore.sh /tmp/firewatch-<fecha>.dump
```

`restore.sh` borra la base del servidor, restaura el volcado, deja que las
migraciones lo pongan al día (un volcado antiguo también sirve) y arranca
todo. Se ha probado con un volcado anterior a la 1.2: las 7 migraciones se
aplican y las detecciones se conservan.

`data/models/hgb.joblib` no está en git. Sin él, el servicio `forecast` arranca
pero no publica pronósticos. Regenerarlo exige el panel y la meteorología
(`runner panel`, `runner province-weather`, `python -m firewatch.ml.train`).

Para empezar sin datos, salta `restore.sh` y ejecuta directamente el paso 6. El
servicio `refresh` trae los últimos 3 días en cada pasada; para más histórico,
`docker compose exec processor python -m firewatch.runner backfill --start-date ... --end-date ...`.

## 6. Arrancar y verificar

```bash
sh deploy/deploy.sh
curl -fsS https://incendios.ejemplo.es/health
curl -fsS https://incendios.ejemplo.es/api/v1/status    # en modo público
```

`deploy.sh` descarga o construye las imágenes, arranca el perfil `production`
(Caddy y copias incluidos), espera a que la API esté sana y borra imágenes
antiguas. Nunca borra volúmenes.

Los workers tardan hasta 15 minutos en pasar a `healthy`: su healthcheck
espera al primer ciclo completo. `docker compose ps` lo muestra.

## 7. Operación

**Actualizar o volver atrás.** Publica una etiqueta nueva y, en el servidor:

```bash
sh deploy/deploy.sh v1.3.1     # actualizar
sh deploy/deploy.sh v1.3.0     # volver a la anterior
```

Las migraciones solo avanzan. Volver a una versión anterior a una migración
nueva funciona si esa migración solo añade (todas lo hacen hasta ahora), pero
haz una copia antes de cualquier actualización:
`docker compose --profile production run --rm --no-deps backup once`.

**Copias fuera del servidor.** El servicio `backup` guarda 14 días de
volcados en `./backups`, en el mismo disco. Súbelos a otro sitio:

```bash
sudo apt-get install -y rclone && rclone config     # p. ej. un bucket de Cloud Storage
crontab -e
# 30 4 * * * /opt/firewatch/deploy/offsite-backup.sh gcs:mi-bucket/firewatch >>/var/log/firewatch-offsite.log 2>&1
```

**Vigilancia.** Compose no reinicia un contenedor `unhealthy`, solo uno que
termina. Apunta un servicio de disponibilidad externo (Uptime Kuma,
Healthchecks.io, UptimeRobot...) a:

- `https://<dominio>/health`: la web responde.
- `https://<dominio>/api/v1/status` (modo público): `"status": "degraded"`
  significa que la ingesta lleva más de 6 h parada o el pronóstico está
  caducado, aunque la web siga respondiendo.

**Logs.** `docker compose logs -f --tail 100 refresh` (o `processor`, `news`,
`forecast`, `api`, `caddy`). Docker los rota a 5 × 10 MB por servicio.

## 8. Antes de abrirlo al público

- **Mapa base (Esri).** Revisa los términos de uso de las teselas de Esri para
  una web pública. Si no encajan, cambia `MAP_TILE_URL`, `MAP_LABELS_URL` y
  `MAP_TILE_ATTRIBUTION` en `.env`; la CSP se ajusta sola.
- **Open-Meteo.** El plan gratuito es para uso no comercial.
- **Google News RSS.** Solo se envían nombres de lugar y palabras clave, pero el
  uso automatizado está en zona gris de los términos de Google. Si da problemas,
  para el servicio con `docker compose stop news`: el resto no depende de él.
- **Nominatim.** Su política permite este uso (1 petición/s, caché, atribución,
  User-Agent identificable). Un tráfico mucho mayor necesitaría una instancia propia.
- **Aviso.** `/sources` ya indica que no es un sistema oficial de alerta y que
  ante una emergencia hay que llamar al 112. No lo quites.
