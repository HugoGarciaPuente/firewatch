#!/bin/sh
# Copia diaria de PostgreSQL en formato custom de pg_dump (comprimido y
# restaurable con pg_restore). Las conexiones salen de PGHOST/PGUSER/
# PGPASSWORD/PGDATABASE.
#
#   backup.sh          bucle: una copia cada BACKUP_INTERVAL_HOURS (24)
#   backup.sh once     una sola copia y sale (para probar o para cron)
#
# El fichero se escribe como .partial y se renombra al terminar: una copia
# cortada a medias nunca parece válida. Se borran las de más de
# BACKUP_RETENTION_DAYS días (14), nunca la que se acaba de hacer.
set -eu

DIR=/backups
INTERVAL_HOURS="${BACKUP_INTERVAL_HOURS:-24}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"

dump_once() {
	stamp="$(date -u +%Y%m%dT%H%M%SZ)"
	target="$DIR/firewatch-$stamp.dump"
	if pg_dump --format=custom --compress=6 --file="$target.partial"; then
		mv "$target.partial" "$target"
		echo "backup ok: $target ($(du -h "$target" | cut -f1))"
	else
		rm -f "$target.partial"
		echo "backup FAILED at $stamp" >&2
		return 1
	fi
	find "$DIR" -name 'firewatch-*.dump' -type f -mtime "+$RETENTION_DAYS" -print -delete
}

if [ "${1:-}" = "once" ]; then
	dump_once
	exit $?
fi

while true; do
	# Un fallo (Postgres reiniciándose) no mata el bucle: se reintenta en 10 min.
	if dump_once; then
		sleep "$((INTERVAL_HOURS * 3600))"
	else
		sleep 600
	fi
done
