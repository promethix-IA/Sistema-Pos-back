"""Conexión con el portal Login de Promethixia (inicio de sesión único).

- `verify_sso_token`: valida el token con el que el portal deja entrar a un usuario
  (JWT HS256 firmado con SSO_SECRET, iss=promethixia-login, aud=pos, 60 s, un solo uso).
- `sync_users`: le avisa al portal que una cuenta del POS se creó, cambió de contraseña
  o se eliminó, para que se pueda entrar con ella (o deje de poder). Sin PORTAL_URL no hace nada.
"""

import json
import logging
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional
from uuid import uuid4

import jwt

from shared.config.settings import settings
from shared.exceptions import UnauthorizedError
from user.domain.entities.user import User

logger = logging.getLogger("promethixia.portal")

PORTAL_ISSUER = "promethixia-login"
POS_ISSUER = "promethixia-pos"

_used_jti: Dict[str, float] = {}
_used_lock = threading.Lock()


def sso_enabled() -> bool:
    return len(settings.sso_secret.strip()) >= 32


def verify_sso_token(token: str) -> dict:
    """Devuelve los datos del token del portal o lanza UnauthorizedError."""
    if not sso_enabled():
        raise UnauthorizedError("El ingreso por el portal no está configurado.")
    try:
        claims = jwt.decode(
            token,
            settings.sso_secret,
            algorithms=["HS256"],
            issuer=PORTAL_ISSUER,
            audience="pos",
            options={"require": ["exp", "iat", "iss", "aud", "jti", "email"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("El enlace del portal venció. Vuelve a entrar desde el portal.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Token del portal inválido.") from exc
    if int(claims["exp"]) - int(claims["iat"]) > 300:
        raise UnauthorizedError("Token del portal inválido.")
    now = time.time()
    with _used_lock:
        for jti, exp in list(_used_jti.items()):
            if exp < now:
                del _used_jti[jti]
        if claims["jti"] in _used_jti:
            raise UnauthorizedError("Este enlace del portal ya se usó. Vuelve a entrar desde el portal.")
        _used_jti[claims["jti"]] = float(claims["exp"])
    return claims


def _user_item(user: User, active: bool = True) -> dict:
    item = {"email": user.email.lower().strip(), "active": active}
    if active:
        item["password_hash"] = user.password_hash
    return item


def _post(items: List[dict]) -> dict:
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "iss": POS_ISSUER,
            "aud": "portal-sync",
            "iat": now,
            "exp": now + timedelta(seconds=120),
            "jti": uuid4().hex,
            "users": items,
        },
        settings.sso_secret,
        algorithm="HS256",
    )
    url = settings.portal_url.rstrip("/") + "/api/sync/pos-user"
    request = urllib.request.Request(
        url,
        data=json.dumps({"token": token}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # El portal en Render (plan gratis) puede estar despertando.
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def sync_users(users: Iterable[User], *, active: bool = True, wait: bool = False) -> Optional[dict]:
    """Le avisa al portal. Por defecto en segundo plano: el POS no espera ni falla si el portal no responde."""
    if not settings.portal_url.strip() or not sso_enabled():
        return None
    items = [_user_item(user, active) for user in users if user.email]
    if not items:
        return None

    def run() -> Optional[dict]:
        try:
            return _post(items)
        except Exception as exc:  # noqa: BLE001 - se registra y se sigue: se puede volver a sincronizar
            logger.warning("No se pudo sincronizar %s cuenta(s) con el portal: %s", len(items), exc)
            if wait:
                raise
            return None

    if wait:
        return run()
    threading.Thread(target=run, name="portal-sync", daemon=True).start()
    return None
