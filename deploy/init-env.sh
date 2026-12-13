#!/bin/sh
# Crea el .env de producción a partir de .env.example, con secretos aleatorios.
#
#   deploy/init-env.sh --domain incendios.example.org [opciones]
#
# Opciones:
#   --domain NOMBRE     Dominio público (obligatorio). Caddy pide el certificado.
#   --email CORREO      Contacto que se muestra en /sources (opcional).
#   --public            Abre la lectura sin login (PUBLIC_ACCESS=true).
#   --firms-key CLAVE   Clave de NASA FIRMS (o edita .env después).
#   --image IMAGEN      Descarga imágenes ya construidas, p. ej.
#                       ghcr.io/hugogarciapuente/firewatch (si no, se construyen aquí).
#   --version X.Y.Z     Versión de esas imágenes (por defecto, la de pyproject.toml).
#   --force             Sobrescribe un .env existente. CUIDADO: genera otra
#                       contraseña de Postgres y la base existente deja de abrir.
#
# Nunca imprime los secretos: quedan solo en .env (permisos 600).
set -eu

cd "$(dirname "$0")/.."

domain="" email="" public=false firms_key="" image="" version="" force=false
while [ $# -gt 0 ]; do
	case "$1" in
	--domain) domain="$2"; shift 2 ;;
	--email) email="$2"; shift 2 ;;
	--public) public=true; shift ;;
	--firms-key) firms_key="$2"; shift 2 ;;
	--image) image="$2"; shift 2 ;;
	--version) version="$2"; shift 2 ;;
	--force) force=true; shift ;;
	*) echo "Opción desconocida: $1" >&2; exit 2 ;;
	esac
done

if [ -z "$domain" ]; then
	echo "Falta --domain (el nombre DNS que apunta a este servidor)." >&2
	exit 2
fi
if [ -f .env ] && [ "$force" != true ]; then
	echo ".env ya existe. No se toca: regenerarlo cambiaría la contraseña de Postgres." >&2
	echo "Edítalo a mano, o usa --force si la base de datos aún está vacía." >&2
	exit 1
fi
if [ -z "$version" ]; then
	version="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)"
fi

# Secreto URL-safe sin dependencias (ni python ni openssl).
secret() {
	head -c "$1" /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-"$2"
}

# set_env CLAVE VALOR: sustituye "CLAVE=..." o "# CLAVE=..." o lo añade al final.
set_env() {
	awk -v key="$1" -v value="$2" '
		BEGIN { done = 0 }
		$0 ~ "^(# ?)?" key "=" {
			if (!done) { print key "=" value; done = 1 }
			next
		}
		{ print }
		END { if (!done) print key "=" value }
	' .env >.env.tmp && mv .env.tmp .env
}

umask 077
cp .env.example .env

pg_password="$(secret 48 40)"
set_env APP_ENV production
set_env API_KEY "$(secret 48 43)"
set_env SESSION_SECRET "$(secret 72 64)"
set_env POSTGRES_PASSWORD "$pg_password"
# El DSN de .env es el del host (CLI); los contenedores usan el suyo propio.
set_env POSTGRES_DSN "postgresql://firewatch:$pg_password@localhost:5432/firewatch"
set_env SESSION_COOKIE_SECURE true
set_env FORWARDED_ALLOW_IPS 172.31.250.10
set_env DOMAIN "$domain"
set_env SITE_URL "https://$domain"
set_env PUBLIC_ACCESS "$public"
# Nominatim exige un User-Agent que identifique el despliegue: una URL basta y
# no expone ningún correo personal.
set_env NOMINATIM_USER_AGENT "FireWatch/$version (+https://$domain/sources)"
[ -n "$email" ] && set_env CONTACT_EMAIL "$email"
[ -n "$firms_key" ] && set_env NASA_FIRMS_API_KEY "$firms_key"
if [ -n "$image" ]; then
	set_env FIREWATCH_IMAGE "$image"
	set_env FIREWATCH_VERSION "$version"
fi
chmod 600 .env

echo ".env creado para https://$domain (PUBLIC_ACCESS=$public)."
if ! grep -q '^NASA_FIRMS_API_KEY=.' .env; then
	echo "Falta NASA_FIRMS_API_KEY: sin ella el servicio refresh no descarga focos."
	echo "  Pídela en https://firms.modaps.eosdis.nasa.gov/api/area/ y añádela a .env."
fi
echo "La clave de operador (login) está en .env: grep '^API_KEY=' .env"
