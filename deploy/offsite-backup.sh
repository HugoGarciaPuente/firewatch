#!/bin/sh
# Copia los volcados de ./backups fuera del servidor con rclone.
#
# El servicio backup escribe en el mismo disco que la base de datos: si se
# pierde la máquina, se pierden las copias con ella. Este script las sube a
# cualquier destino que rclone conozca (Google Cloud Storage, S3, Backblaze B2,
# Google Drive...). Configura el destino una vez con `rclone config` y
# prográmalo en el cron del host, después de la copia diaria:
#
#   30 4 * * * /opt/firewatch/deploy/offsite-backup.sh gcs:mi-bucket/firewatch >>/var/log/firewatch-offsite.log 2>&1
#
# Solo sube los volcados de los últimos 3 días que aún no estén en el destino;
# la retención remota se fija en el propio almacenamiento (regla de ciclo de
# vida del bucket), no aquí.
set -eu

remote="${1:-}"
if [ -z "$remote" ]; then
	echo "Uso: $0 <remoto:ruta>   (p. ej. gcs:mi-bucket/firewatch)" >&2
	exit 2
fi
if ! command -v rclone >/dev/null 2>&1; then
	echo "rclone no está instalado: sudo apt-get install rclone" >&2
	exit 1
fi

cd "$(dirname "$0")/.."
date -u +"%Y-%m-%dT%H:%M:%SZ offsite backup -> $remote"
rclone copy backups "$remote" --include 'firewatch-*.dump' --max-age 72h --ignore-existing
