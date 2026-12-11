"""
Autenticación para la API de FireWatch.

Dos mecanismos deliberadamente separados:

- :func:`require_api_key` -- autenticación de máquina/servicio. El cliente presenta la
  ``API_KEY`` compartida en la cabecera ``X-API-Key``. Utilizado por ``POST /auth/login``
  para intercambiar la clave por una sesión de navegador.
- :func:`require_session` -- autenticación de navegador. El cliente presenta una cookie
  de sesión firmada emitida por dicho intercambio. Utilizado por cada endpoint que invoca el dashboard.

Mantenerlos separados es fundamental: la clave de API nunca reside en el código
JavaScript del navegador ni en una URL, por lo que un ataque XSS persistente o un
enlace compartido no pueden filtrarla.

La cookie de sesión está firmada con HMAC-SHA256 de la biblioteca estándar en lugar de
añadir dependencias externas. La carga útil es deliberadamente mínima (identificador,
emisión y expiración) -- la cookie concede acceso, no transporta datos.

El identificador (``jti``) existe para poder revocar: sin él, ``/auth/logout`` solo
borraba la cookie del navegador y una copia robada seguía valiendo hasta expirar.
La lista de revocación vive en memoria del proceso; con un único worker de uvicorn
(el despliegue de Compose) es suficiente. Varios workers necesitarían un almacén
compartido, o rotar ``SESSION_SECRET`` para cerrar todas las sesiones a la vez.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import secrets
import threading
import time
from hashlib import sha256
from typing import Optional

from fastapi import Cookie, Header, HTTPException, Request, status

from firewatch.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "firewatch_session"
_UNAUTHORIZED = status.HTTP_401_UNAUTHORIZED


def client_address(request: Request) -> str:
    """
    Dirección del cliente para el límite de tasa y el registro de auditoría.

    Se usa ``request.client.host`` y nunca la cabecera ``X-Forwarded-For`` en bruto:
    cualquiera puede enviarla, y leerla aquí permitía estrenar un cubo del limitador
    en cada intento cambiando su valor. Detrás de un proxy inverso de confianza,
    uvicorn (``--proxy-headers`` + ``FORWARDED_ALLOW_IPS``) ya reescribe
    ``client.host`` con la IP real, y solo cuando la petición viene de ese proxy.
    """
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Clave de API (API key)
# ---------------------------------------------------------------------------


def verify_api_key(provided: Optional[str]) -> bool:
    """
    Comparación en tiempo constante contra la clave configurada.

    ``compare_digest`` evita la filtración de la clave mediante análisis de tiempos de respuesta.
    """
    expected = settings.API_KEY
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided, expected)


async def require_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    """
    Dependencia que protege los endpoints de servicio: exige una cabecera ``X-API-Key`` válida.

    Los rechazos se registran con la dirección de origen y el User-Agent. Este nivel de detalle
    es esencial: sin él, un acierto tras miles de intentos produciría una línea de log idéntica
    y resultaría imposible de detectar.
    """
    if not verify_api_key(x_api_key):
        logger.warning(
            "Petición rechazada con API key ausente o inválida desde %s ua=%r",
            client_address(request),
            request.headers.get("user-agent", "-")[:80],
        )
        raise HTTPException(
            status_code=_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return "api_key"


# ---------------------------------------------------------------------------
# Cookie de sesión
# ---------------------------------------------------------------------------


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


class _RevokedSessions:
    """Identificadores de sesión cerrados, conservados solo hasta su expiración."""

    def __init__(self) -> None:
        self._entries: dict[str, int] = {}
        self._lock = threading.Lock()

    def add(self, jti: str, exp: int) -> None:
        with self._lock:
            self._prune(int(time.time()))
            self._entries[jti] = exp

    def __contains__(self, jti: object) -> bool:
        with self._lock:
            return jti in self._entries

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _prune(self, now: int) -> None:
        # Un token expirado ya es inválido por sí mismo: guardarlo más no aporta.
        for key in [k for k, exp in self._entries.items() if exp <= now]:
            del self._entries[key]


revoked_sessions = _RevokedSessions()


def issue_session(max_age: Optional[int] = None) -> str:
    """Crea un token de sesión firmado válido durante ``max_age`` segundos."""
    ttl = max_age if max_age is not None else settings.SESSION_MAX_AGE
    now = int(time.time())
    claims = {"jti": secrets.token_urlsafe(12), "iat": now, "exp": now + ttl}
    payload = _b64encode(json.dumps(claims).encode())
    signature = hmac.new(
        settings.SESSION_SECRET.encode(), payload.encode(), sha256
    ).digest()
    return payload + "." + _b64encode(signature)


def _session_claims(token: Optional[str]) -> Optional[dict]:
    """
    Devuelve las claims de un token válido, o ``None``.

    La firma se comprueba antes de confiar en la carga útil, y una entrada malformada
    nunca eleva una excepción: una cookie no válida simplemente no es una sesión válida.
    """
    secret = settings.SESSION_SECRET
    if not secret or not token:
        return None

    payload, _, signature = token.rpartition(".")
    if not payload or not signature:
        return None

    expected = hmac.new(secret.encode(), payload.encode(), sha256).digest()
    try:
        provided_sig = _b64decode(signature)
    except Exception:
        return None
    if not hmac.compare_digest(provided_sig, expected):
        return None

    try:
        claims = json.loads(_b64decode(payload))
        expires = int(claims.get("exp", 0))
    except Exception:
        return None

    if int(time.time()) >= expires:
        return None
    if claims.get("jti") in revoked_sessions:
        return None
    return claims


def verify_session(token: Optional[str]) -> bool:
    """Indica si el token es una sesión firmada, vigente y no revocada."""
    return _session_claims(token) is not None


def revoke_session(token: Optional[str]) -> bool:
    """
    Invalida una sesión en el servidor. Devuelve si había una sesión que cerrar.

    Los tokens sin ``jti`` (emitidos por versiones anteriores) no pueden revocarse
    individualmente; caducan solos con ``SESSION_MAX_AGE``.
    """
    claims = _session_claims(token)
    if not claims or not claims.get("jti"):
        return False
    revoked_sessions.add(claims["jti"], int(claims["exp"]))
    return True


async def require_session(firewatch_session: Optional[str] = Cookie(default=None)) -> str:
    """Dependencia que protege los endpoints del navegador: exige una cookie de sesión válida."""
    if not verify_session(firewatch_session):
        logger.warning("Petición rechazada sin una sesión válida")
        raise HTTPException(
            status_code=_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Session"},
        )
    return "session"


async def require_page_session(
    firewatch_session: Optional[str] = Cookie(default=None),
) -> str:
    """
    Igual que :func:`require_session`, pero para páginas HTML.

    Un navegador sin sesión que abre ``/dashboard`` debe acabar en el formulario
    de login, no ante un JSON ``{"detail": ...}``. La página sigue sin servirse:
    la respuesta es una redirección 303, sin el HTML protegido.
    """
    if not verify_session(firewatch_session):
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            detail="Authentication required",
            headers={"Location": "/login"},
        )
    return "session"


async def require_reader(firewatch_session: Optional[str] = Cookie(default=None)) -> str:
    """
    Lectura de datos: libre con ``PUBLIC_ACCESS``, con sesión en otro caso.

    Solo para endpoints GET que el dashboard consume. Nada que escriba o que
    dispare trabajo externo (la ingesta) puede colgar de esta dependencia.
    """
    if settings.PUBLIC_ACCESS:
        return "public"
    return await require_session(firewatch_session)


async def require_page_reader(firewatch_session: Optional[str] = Cookie(default=None)) -> str:
    """Como :func:`require_reader`, pero redirige al login en las páginas HTML."""
    if settings.PUBLIC_ACCESS:
        return "public"
    return await require_page_session(firewatch_session)


async def require_session_or_api_key(
    request: Request,
    firewatch_session: Optional[str] = Cookie(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    """
    Acepta una sesión de navegador o la cabecera ``X-API-Key``.

    Solo para endpoints de automatización (``POST /api/v1/fire/ingest``): un cron
    o un script no tiene por qué simular un login para disparar una ingesta.
    """
    if verify_session(firewatch_session):
        return "session"
    return await require_api_key(request, x_api_key)


def set_session_cookie(response, token: str) -> None:
    """
    Adjunta la cookie de sesión a la respuesta.

    ``httponly`` impide el acceso desde JS, ``secure`` previene su envío en HTTP plano,
    y ``samesite=strict`` bloquea envíos cruzados entre sitios (CSRF).
    """
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=settings.SESSION_MAX_AGE,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(key=SESSION_COOKIE, path="/")
