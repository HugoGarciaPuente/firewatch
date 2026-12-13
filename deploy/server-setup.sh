#!/bin/sh
# Prepara un servidor Debian 12 / Ubuntu 22.04+ recién creado para FireWatch.
# Se ejecuta una vez, como root:
#
#   curl -fsSLO https://raw.githubusercontent.com/HugoGarciaPuente/firewatch/main/deploy/server-setup.sh
#   sudo sh server-setup.sh
#
# Hace, y nada más:
#   1. Instala Docker Engine + Compose desde el repositorio oficial de Docker.
#   2. Crea un fichero de swap (SWAP_SIZE, 2G) si la máquina no tiene ninguno:
#      en 2-4 GB de RAM es lo que evita que un pico del pronóstico mate Postgres.
#   3. Cortafuegos ufw: entrada denegada salvo SSH (SSH_PORT, 22), 80 y 443.
#   4. Actualizaciones de seguridad automáticas (unattended-upgrades).
#   5. Añade el usuario que llamó con sudo al grupo docker.
#
# Docker publica puertos saltándose ufw. FireWatch solo publica 80/443 (Caddy)
# hacia fuera; Postgres, Kafka y la API escuchan en 127.0.0.1.
set -eu

SWAP_SIZE="${SWAP_SIZE:-2G}"
SSH_PORT="${SSH_PORT:-22}"

if [ "$(id -u)" -ne 0 ]; then
	echo "Ejecuta este script como root (sudo sh $0)." >&2
	exit 1
fi

. /etc/os-release
case "$ID" in
debian | ubuntu) ;;
*)
	echo "Solo probado en Debian y Ubuntu (detectado: $ID)." >&2
	exit 1
	;;
esac

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q ca-certificates curl git ufw unattended-upgrades

# --- 1. Docker -----------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
	install -m 0755 -d /etc/apt/keyrings
	curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
	chmod a+r /etc/apt/keyrings/docker.asc
	echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$ID $VERSION_CODENAME stable" \
		>/etc/apt/sources.list.d/docker.list
	apt-get update -q
	apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

# --- 2. Swap -------------------------------------------------------------
if [ -z "$(swapon --show --noheadings)" ]; then
	fallocate -l "$SWAP_SIZE" /swapfile
	chmod 600 /swapfile
	mkswap /swapfile >/dev/null
	swapon /swapfile
	grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
	echo "swap: $SWAP_SIZE en /swapfile"
fi
# Swap como red de seguridad, no como memoria de trabajo.
echo 'vm.swappiness=10' >/etc/sysctl.d/99-firewatch.conf
sysctl -q -p /etc/sysctl.d/99-firewatch.conf

# --- 3. Cortafuegos ------------------------------------------------------
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow "$SSH_PORT/tcp" >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
# HTTP/3 (QUIC): Caddy lo sirve si el puerto UDP está abierto.
ufw allow 443/udp >/dev/null
ufw --force enable >/dev/null

# --- 4. Actualizaciones de seguridad -------------------------------------
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

# --- 5. Grupo docker -----------------------------------------------------
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
	usermod -aG docker "$SUDO_USER"
	echo "$SUDO_USER añadido al grupo docker: cierra la sesión SSH y vuelve a entrar."
fi

echo
docker --version
docker compose version
ufw status | sed -n '1,12p'
free -h | sed -n '1,3p'
echo
echo "Servidor listo. Siguiente paso: clonar el repositorio y ejecutar deploy/init-env.sh."
