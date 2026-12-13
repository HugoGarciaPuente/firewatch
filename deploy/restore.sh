#!/bin/sh
# Restaura un volcado de pg_dump (formato custom, como los de ./backups) en la
# base de datos de FireWatch. BORRA la base actual y la sustituye por el volcado.
#
#   deploy/restore.sh backups/firewatch-20261211T175255Z.dump
#   deploy/restore.sh firewatch.dump --yes      sin pregunta (scripts)
#
# Sirve para llevar los datos de tu equipo a un servidor nuevo (evita repetir
# el backfill: horas de Nominatim y de búsquedas de prensa) y para recuperarse
# de un desastre. Para los servicios que escriben, recrea la base desde
# template0, restaura con --exit-on-error y vuelve a arrancar todo.
set -eu

cd "$(dirname "$0")/.."

dump="${1:-}"
if [ -z "$dump" ] || [ ! -f "$dump" ]; then
	echo "Uso: $0 <fichero.dump> [--yes]" >&2
	exit 2
fi

env_value() {
	[ -f .env ] && sed -n "s/^$1=//p" .env | tail -1
}
db="$(env_value POSTGRES_DB)"; db="${db:-firewatch}"
user="$(env_value POSTGRES_USER)"; user="${user:-firewatch}"
compose="docker compose --profile production"

if [ "${2:-}" != "--yes" ]; then
	echo "Esto BORRA la base de datos '$db' y la sustituye por $dump."
	printf "Escribe el nombre de la base para continuar: "
	read -r answer
	if [ "$answer" != "$db" ]; then
		echo "Cancelado." >&2
		exit 1
	fi
fi

# Nada debe escribir mientras se restaura.
$compose stop caddy api processor news forecast refresh backup >/dev/null 2>&1 || true
$compose up -d --wait postgres

psql() {
	docker compose exec -T postgres psql -U "$user" -v ON_ERROR_STOP=1 "$@"
}
psql -d postgres -q -c "DROP DATABASE IF EXISTS \"$db\" WITH (FORCE);"
psql -d postgres -q -c "CREATE DATABASE \"$db\" OWNER \"$user\" TEMPLATE template0;"

echo "Restaurando $dump ($(du -h "$dump" | cut -f1))..."
docker compose exec -T postgres pg_restore -U "$user" -d "$db" --no-owner --exit-on-error <"$dump"

psql -d "$db" -At -c "SELECT 'fire_events: ' || count(*) FROM fire_events;"
echo "Restauración completa. Arrancando el resto de servicios..."
sh deploy/deploy.sh
