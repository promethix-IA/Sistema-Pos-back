"""Envía todas las cuentas del POS al portal Login, con la misma contraseña (su hash).

Se usa una vez, al pasar a entrar por el portal, y se puede repetir sin problema
(por ejemplo si el portal no respondió cuando se creó alguna cuenta):

    cd app && python -m user.sync_portal

Necesita SSO_SECRET y PORTAL_URL en el .env del back.
"""

import sys

from db.session import SessionLocal
from shared.config.settings import settings
from shared.portal import sso_enabled, sync_users
from user.infrastructure.repositories.user_repository_impl import UserRepositoryImpl

LOTE = 500


def main() -> int:
    if not settings.portal_url.strip() or not sso_enabled():
        print("Falta PORTAL_URL o SSO_SECRET (mínimo 32 caracteres) en el .env del back.")
        return 1
    session = SessionLocal()
    try:
        users = [u for u in UserRepositoryImpl(session).all() if u.is_active and u.email]
    finally:
        session.close()
    print(f"Cuentas activas del POS: {len(users)}")
    total = {}
    errores = []
    for i in range(0, len(users), LOTE):
        result = sync_users(users[i : i + LOTE], wait=True) or {}
        for key, value in (result.get("result") or {}).items():
            total[key] = total.get(key, 0) + value
        errores += result.get("errors") or []
    print("Resultado en el portal:", ", ".join(f"{k}: {v}" for k, v in sorted(total.items())) or "nada")
    for error in errores:
        print("  error:", error)
    return 1 if errores else 0


if __name__ == "__main__":
    sys.exit(main())
