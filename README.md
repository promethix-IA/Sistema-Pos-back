# Promethixia POS — backend

API del punto de venta **Promethixia**. Recibe el login, aísla los datos de cada negocio y expone productos, inventario, clientes, ventas, caja, créditos e integraciones.

El front que consume esta API está en `Sistema-Pos-Front`. La web comercial está en `Landing-Page`.

## Qué hace

- Autentica con correo y contraseña y entrega un JWT (HS256) con `iss`, `aud`, `iat`, `nbf`, `jti` y `typ`.
- Separa negocios: el admin de plataforma crea usuarios padre (`owner`); el padre crea a su equipo y les asigna rol.
- Filtra catálogo, ventas, caja y créditos por el `user_id` del negocio (el padre o su `owner_id`).
- Cubre el POS: productos (unidad o granel), categorías, inventario, clientes, proveedores, ventas, dashboard, turnos de caja, créditos y periféricos/DIAN.

## Stack

- FastAPI + Uvicorn
- SQLAlchemy 2 y Postgres (pooler de Supabase)
- Pydantic Settings
- PyJWT
- Docker (opcional)

Arquitectura hexagonal por módulo: `HTTP → caso de uso → puerto → repositorio Postgres`.

```text
app/
  main.py
  db/
  shared/          # auth JWT, CORS, tenancy, cabeceras, rate limit
  user/
  product/
  category/
  inventory/
  client/
  supplier/
  sale/
  shift/
  credit/
  integration/
    domain/
    application/
    infrastructure/
    presentation/
```

## Roles

| Rol | Quién lo crea | Qué ve |
| --- | --- | --- |
| `admin` | cuenta de plataforma (`admin@…`) | solo usuarios/negocios; no comparte datos del POS |
| `owner` | el admin | POS completo + equipo de su negocio |
| `administrador` | el padre | POS completo + usuarios del negocio |
| `cajero` | el padre | dashboard, ventas, caja, créditos, clientes |
| `inventario` | el padre | dashboard, productos, inventario, proveedores |

## Endpoints

Públicos:

| Método | Ruta | Uso |
| --- | --- | --- |
| `GET` | `/health` | salud |
| `POST` | `/users/login` | inicia sesión y devuelve JWT |
| `POST` | `/users/password/forgot` | envía un código de 6 dígitos al correo |
| `POST` | `/users/password/verify` | comprueba el código |
| `POST` | `/users/password/reset` | cambia la contraseña si el código es válido |

El resto exige `Authorization: Bearer`.

| Prefijo | Módulo |
| --- | --- |
| `/users` | cuentas, `/me`, cambio de rol |
| `/products` | catálogo |
| `/categories` | categorías |
| `/inventory` | movimientos y ajustes |
| `/clients` | clientes |
| `/suppliers` | proveedores y órdenes |
| `/sales` | ventas, cancelaciones y devoluciones |
| `/dashboard` | KPIs del día/semana/año |
| `/shifts` | apertura y cierre de caja |
| `/credits` | deudas y abonos |
| `/integrations` | periféricos, impresora y DIAN |
| `/assistant/chat` | asistente de IA: responde con los datos del negocio (solo lectura) |

En producción (`APP_ENV` distinto de `development`) Swagger y OpenAPI se apagan.

## Asistente de IA

`POST /assistant/chat` recibe `{ "messages": [{ "role": "user", "content": "..." }] }` y devuelve `{ "reply": "..." }`.

- Arma una foto de los datos del negocio (`app/assistant/context.py`): ventas por día, semana, mes y año, más vendidos, ganancia estimada, agotados y stock bajo, caja, créditos, clientes y proveedores. También agrega los productos y clientes que se nombran en la pregunta.
- Cada rol ve solo sus secciones: el cajero no ve costos ni inventario; el rol inventario no ve caja, créditos ni clientes. El admin de plataforma recibe 403.
- No envía teléfonos, correos, documentos ni direcciones de clientes.
- Solo lee: no vende ni modifica nada.
- Usa cualquier API compatible con OpenAI (por defecto, modelos gratis de OpenRouter). Prueba los modelos en orden hasta que uno responde.
- Límite: 20 preguntas cada 10 minutos por usuario.

Variables: `LLM_API_KEY` (obligatoria; sin ella responde 503), `LLM_BASE_URL` y `LLM_MODELS` (opcionales).

## Seguridad

- CORS solo con orígenes de `CORS_ORIGINS` (POS en `pos.promethixia.com`, Netlify y localhost).
- Cabeceras HTTP (`X-Frame-Options`, `nosniff`, `Referrer-Policy`, etc.).
- Tope de intentos de login (`LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW_SECONDS`).
- Recuperación de contraseña con código de un solo uso (10 minutos, 5 intentos).
- `JWT_SECRET` de al menos 32 caracteres. No uses el valor de ejemplo.
- Para enviar el código configura `SMTP_PASSWORD` (contraseña de aplicación de Gmail de `promethixia@gmail.com`). No subas esa clave.

## Portal Login (inicio de sesión único)

En la web se entra por el portal `promethix-IA/Login`, que abre el POS con un token de un solo uso (`POST /users/sso`).

- `SSO_SECRET`: la misma clave del portal (mínimo 32 caracteres).
- `PORTAL_URL`: dirección del portal. Con ella, cada cuenta que se crea, cambia de contraseña o se elimina se le avisa al portal, con la misma contraseña (su hash).
- `PASSWORD_LOGIN=false` en la nube: `/users/login` queda cerrado y solo se entra por el portal. El POS de escritorio la deja en `true` (por defecto).
- Para pasar todas las cuentas al portal (una vez, y se puede repetir): `cd app && python -m user.sync_portal`.

## Arranque

Copia `.env.example` a `.env` y completa `SUPABASE_DB_PASSWORD`, `JWT_SECRET` y `SMTP_PASSWORD`. No subas `.env`.

```bash
docker compose up --build
```

O en local, desde `app/`:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

- API: http://localhost:8000
- Salud: http://localhost:8000/health
- Swagger (solo development): http://localhost:8000/docs

Producción actual: [https://sistema-pos-back.onrender.com](https://sistema-pos-back.onrender.com).
