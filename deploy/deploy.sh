#!/bin/sh
# Arranca o actualiza FireWatch en el servidor (perfil production). Idempotente.
#
#   deploy/deploy.sh            despliega la versión que hay en este checkout
#   deploy/deploy.sh v1.3.0     cambia el checkout a esa etiqueta y la despliega
#                               (también sirve para volver a una versión anterior)
#
# Si .env define FIREWATCH_IMAGE (p. ej. ghcr.io/hugogarciapuente/firewatch), las
# imágenes se descargan ya construidas y FIREWATCH_VERSION se ajusta a la
# etiqueta. Si no, se construyen en esta máquina.
set -eu

cd "$(dirname "$0")/.."
compose="docker compose --profile production"

if [ ! -f .env ]; then
	echo "No hay .env: créalo con deploy/init-env.sh --domain <dominio>." >&2
	exit 1
fi

env_value() {
	sed -n "s/^$1=//p" .env | tail -1
}

if [ $# -gt 0 ]; then
	tag="$1"
	git fetch --tags --quiet
	git -c advice.detachedHead=false checkout --quiet "$tag"
	echo "Checkout: $tag ($(git rev-parse --short HEAD))"
	if [ -n "$(env_value FIREWATCH_IMAGE)" ]; then
		version="${tag#v}"
		if grep -q '^FIREWATCH_VERSION=' .env; then
			sed -i "s/^FIREWATCH_VERSION=.*/FIREWATCH_VERSION=$version/" .env
		else
			echo "FIREWATCH_VERSION=$version" >>.env
		fi
	fi
fi

if [ ! -f data/models/hgb.joblib ]; then
	echo "Aviso: falta data/models/hgb.joblib; el servicio forecast no podrá predecir." >&2
	echo "  Cópialo desde tu equipo (ver deploy/README.md, «Datos»)." >&2
fi

if [ -n "$(env_value FIREWATCH_IMAGE)" ]; then
	echo "Descargando $(env_value FIREWATCH_IMAGE):$(env_value FIREWATCH_VERSION)-*"
	$compose pull --quiet
	$compose up -d --no-build --remove-orphans
else
	echo "Construyendo las imágenes en esta máquina"
	$compose up -d --build --remove-orphans
fi

# La API aplica las migraciones al arrancar: si llega a healthy, el esquema
# está al día y el resto de servicios puede trabajar.
printf "Esperando a la API"
status=""
for _ in $(seq 1 60); do
	status="$(docker inspect -f '{{.State.Health.Status}}' firewatch-api 2>/dev/null || true)"
	[ "$status" = "healthy" ] && break
	printf "."
	sleep 5
done
echo " $status"

$compose ps --format 'table {{.Name}}\t{{.Status}}'
# Solo imágenes huérfanas de versiones anteriores; nunca volúmenes.
docker image prune -f >/dev/null

if [ "$status" != "healthy" ]; then
	echo "La API no está healthy. Revisa: docker compose logs --tail 100 api" >&2
	exit 1
fi
domain="$(env_value DOMAIN)"
echo "Desplegado: https://${domain:-localhost}"
