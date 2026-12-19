import uuid
import bcrypt
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from app.core.database import get_cursor
from app.core.jwt import create_token, decode_token_for_refresh, require_auth
from app.core.rate_limit import client_key, driver_login_limiter, login_limiter
from app.core.config import FIREBASE_PROJECT_ID

router = APIRouter(prefix="/auth", tags=["auth"])


# ─── Schemas ──────────────────────────────────────────────────────────────────

class RegisterBody(BaseModel):
    username: str
    password: str
    name: str


class LoginBody(BaseModel):
    username: str
    password: str
    device_id: str | None = None


class PassengerRegisterBody(BaseModel):
    email: str
    password: str
    name: str


class PassengerLoginBody(BaseModel):
    email: str
    password: str


class FirebasePassengerBody(BaseModel):
    id_token: str


class DriverRegisterBody(RegisterBody):
    """Datos mínimos para crear una cuenta operativa de chofer."""


def _roles_for_user(cur, user_id: str) -> list[str]:
    cur.execute(
        """SELECT role FROM livre_user_roles WHERE user_id = %s
           UNION ALL
           SELECT 'driver' FROM livre_driver_accounts
            WHERE user_id = %s AND active = TRUE""",
        [user_id, user_id],
    )
    roles = [row["role"] for row in cur.fetchall()]
    if roles:
        return sorted(set(roles))
    return ["passenger"]


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def _verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())


# ─── Endpoints ────────────────────────────────────────────────────────────────

@router.post("/register", status_code=201)
def register(body: RegisterBody):
    """Crea un usuario nuevo de Livre Cloud y devuelve el JWT."""
    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 6 caracteres")
    if len(body.username.strip()) < 3:
        raise HTTPException(status_code=400, detail="El usuario debe tener al menos 3 caracteres")

    user_id = str(uuid.uuid4())
    password_hash = _hash_password(body.password)

    with get_cursor() as cur:
        cur.execute("SELECT id FROM livre_users WHERE username = %s", [body.username])
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="El usuario ya existe")

        cur.execute(
            """
            INSERT INTO livre_users (id, username, name, password_hash)
            VALUES (%s, %s, %s, %s)
            """,
            [user_id, body.username, body.name, password_hash],
        )

    roles = ["passenger"]
    token = create_token(id=user_id, name=body.name, email=body.username, roles=roles)
    return {"token": token, "user": {"id": user_id, "username": body.username, "name": body.name, "roles": roles}}


@router.post("/passenger/register", status_code=201)
def register_passenger(body: PassengerRegisterBody):
    """Crea una cuenta de pasajero sin tocar las cuentas de conductor."""
    email = body.email.strip().casefold()
    name = body.name.strip()
    if "@" not in email or len(email) > 254:
        raise HTTPException(status_code=400, detail="Ingresá un email válido")
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="La contraseña debe tener al menos 8 caracteres")
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="El nombre es obligatorio")

    user_id = str(uuid.uuid4())
    with get_cursor() as cur:
        cur.execute("SELECT id FROM livre_users WHERE email = %s OR username = %s", [email, email])
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="El email ya está registrado")
        cur.execute(
            """INSERT INTO livre_users (id, username, email, name, password_hash)
               VALUES (%s, %s, %s, %s, %s)""",
            [user_id, email, email, name, _hash_password(body.password)],
        )
        cur.execute(
            "INSERT INTO livre_user_roles (user_id, role) VALUES (%s, 'passenger') ON CONFLICT DO NOTHING",
            [user_id],
        )

    roles = ["passenger"]
    token = create_token(id=user_id, name=name, email=email, roles=roles)
    return {"token": token, "user": {"id": user_id, "email": email, "name": name, "roles": roles}}


@router.post("/passenger/login")
def login_passenger(body: PassengerLoginBody, request: Request):
    """Autentica exclusivamente cuentas de pasajero por email."""
    login_limiter.check(client_key(request, "passenger-login"))
    email = body.email.strip().casefold()
    with get_cursor() as cur:
        cur.execute(
            """SELECT u.id, u.name, u.email, u.username, u.password_hash
               FROM livre_users u
               WHERE (u.email = %s OR u.username = %s)
                 AND NOT EXISTS (
                     SELECT 1 FROM livre_driver_accounts a
                     WHERE a.user_id = u.id AND a.active = TRUE
                 )""",
            [email, email],
        )
        user = cur.fetchone()
        if not user or not _verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Credenciales de pasajero inválidas")
        roles = _roles_for_user(cur, user["id"])

    token = create_token(id=user["id"], name=user["name"], email=user["email"] or user["username"], roles=roles)
    return {"token": token, "user": {"id": user["id"], "email": user["email"] or user["username"], "name": user["name"], "roles": roles}}


@router.post("/passenger/firebase")
def login_passenger_firebase(body: FirebasePassengerBody, request: Request):
    """Intercambia un Firebase ID token por la sesión JWT de Livre."""
    login_limiter.check(client_key(request, "passenger-firebase-login"))
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token

        claims = google_id_token.verify_firebase_token(
            body.id_token,
            google_requests.Request(),
            audience=FIREBASE_PROJECT_ID,
        )
    except Exception:
        raise HTTPException(status_code=401, detail="Sesión Firebase inválida")

    email = (claims.get("email") or "").strip().casefold()
    name = (claims.get("name") or email.split("@", 1)[0] or "Pasajero").strip()
    if not email:
        raise HTTPException(status_code=401, detail="Firebase no informó un email de pasajero")

    with get_cursor() as cur:
        cur.execute(
            """SELECT u.id, u.name, u.email, u.username, u.password_hash
               FROM livre_users u
               WHERE (u.email = %s OR u.username = %s)
                 AND NOT EXISTS (
                     SELECT 1 FROM livre_driver_accounts a
                     WHERE a.user_id = u.id AND a.active = TRUE
                 )""",
            [email, email],
        )
        user = cur.fetchone()
        if not user:
            user_id = str(uuid.uuid4())
            cur.execute(
                """INSERT INTO livre_users (id, username, email, name, password_hash)
                   VALUES (%s, %s, %s, %s, %s)
                   RETURNING id, name, email, username""",
                [user_id, email, email, name, _hash_password(uuid.uuid4().hex)],
            )
            user = cur.fetchone()
        roles = _roles_for_user(cur, user["id"])

    token = create_token(id=user["id"], name=user["name"], email=user["email"] or user["username"], roles=roles)
    return {"token": token, "user": {"id": user["id"], "email": user["email"] or user["username"], "name": user["name"], "roles": roles}}


@router.post("/driver/register", status_code=201)
def register_driver(body: DriverRegisterBody):
    """El alta de choferes es administrativa, nunca desde la app."""
    raise HTTPException(
        status_code=410,
        detail="El registro está deshabilitado. Livre debe habilitar tu cuenta.",
    )



@router.post("/driver/login")
def login_driver(body: LoginBody, request: Request):
    """Autentica una cuenta de conductor y vincula la sesión al dispositivo."""
    driver_login_limiter.check(client_key(request, "driver-login"))
    device_id = (body.device_id or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="Falta la identidad del dispositivo")

    with get_cursor() as cur:
        cur.execute(
            """
            SELECT u.id, u.name, u.username, u.password_hash
            FROM livre_users u
            JOIN livre_driver_accounts a ON a.user_id = u.id
            WHERE u.username = %s AND a.active = TRUE
            """,
            [body.username.strip()],
        )
        user = cur.fetchone()
        if not user or not _verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Credenciales de conductor inválidas")
        cur.execute(
            """INSERT INTO livre_driver_device_sessions
                   (user_id, device_id, active, created_at, last_seen_at, revoked_at)
               VALUES (%s, %s, TRUE, NOW(), NOW(), NULL)
               ON CONFLICT (user_id, device_id) DO UPDATE
               SET active = TRUE, last_seen_at = NOW(), revoked_at = NULL""",
            [user["id"], device_id],
        )
        roles = _roles_for_user(cur, user["id"])

    token = create_token(id=user["id"], name=user["name"], email=user["username"], device_id=device_id, roles=roles)
    return {"token": token, "user": {"id": user["id"], "username": user["username"], "name": user["name"], "roles": roles}}


DRIVER_REFRESH_GRACE_SECONDS = 7 * 24 * 3600


@router.post("/driver/refresh")
def refresh_driver_token(authorization: str | None = Header(default=None)):
    """Renueva el token del chofer mientras su sesión de dispositivo siga activa.

    La app Android lo llama sola para que el GPS no se corte cuando vence el
    token. Revocar la sesión del dispositivo sigue cortando el acceso.
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Token requerido")
    payload = decode_token_for_refresh(authorization.removeprefix("Bearer ").strip(), DRIVER_REFRESH_GRACE_SECONDS)
    user_id = payload.get("sub")
    device_id = (payload.get("device_id") or "").strip()
    if "driver" not in (payload.get("roles") or []) or not user_id or not device_id:
        raise HTTPException(status_code=401, detail="Sesión de conductor inválida")
    with get_cursor() as cur:
        cur.execute(
            """SELECT u.id, u.name, u.username
               FROM livre_users u
               JOIN livre_driver_accounts a ON a.user_id = u.id
               JOIN livre_driver_device_sessions s ON s.user_id = u.id
               WHERE u.id = %s AND s.device_id = %s AND s.active = TRUE AND a.active = TRUE""",
            [user_id, device_id],
        )
        user = cur.fetchone()
        if not user:
            raise HTTPException(status_code=401, detail="Sesión de dispositivo revocada")
        cur.execute(
            "UPDATE livre_driver_device_sessions SET last_seen_at = NOW() WHERE user_id = %s AND device_id = %s AND active = TRUE",
            [user_id, device_id],
        )
        roles = _roles_for_user(cur, user["id"])
    if "driver" not in roles:
        raise HTTPException(status_code=401, detail="Sesión de conductor inválida")
    token = create_token(id=user["id"], name=user["name"], email=user["username"], device_id=device_id, roles=roles)
    return {"token": token}


@router.post("/login")
def login(body: LoginBody, request: Request):
    """Autentica con username + password y devuelve el JWT."""
    login_limiter.check(client_key(request, "login"))
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, name, username, password_hash FROM livre_users WHERE username = %s",
            [body.username],
        )
        user = cur.fetchone()
        if not user or not _verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Credenciales inválidas")
        roles = _roles_for_user(cur, user["id"])
        if "driver" in roles:
            raise HTTPException(status_code=403, detail="Esta cuenta debe ingresar como conductor")

    token = create_token(id=user["id"], name=user["name"], email=user["username"], roles=roles)
    return {"token": token, "user": {"id": user["id"], "username": user["username"], "name": user["name"], "roles": roles}}


@router.get("/me")
def me(user: dict = Depends(require_auth)):
    return user


@router.post("/payment/pending")
def save_payment_pending(user: dict = Depends(require_auth)):
    """Guarda el username del usuario como pendiente de pago."""
    with get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS payment_pending (
                username TEXT PRIMARY KEY,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        cur.execute("""
            INSERT INTO payment_pending (username) VALUES (%s)
            ON CONFLICT (username) DO UPDATE SET created_at = NOW()
        """, [user["email"]])
    return {"ok": True}


@router.get("/tutorial")
def tutorial_status(user: dict = Depends(require_auth)):
    """Si el usuario ya vio el recorrido de primer ingreso (vale para pasajero y operador)."""
    with get_cursor() as cur:
        cur.execute("SELECT tutorial_seen_at FROM livre_users WHERE id::text = %s", (str(user["id"]),))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    return {"seen": row["tutorial_seen_at"] is not None}


@router.post("/tutorial/seen")
def tutorial_mark_seen(user: dict = Depends(require_auth)):
    """Marca el recorrido como visto. Idempotente: conserva la primera fecha."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livre_users SET tutorial_seen_at = COALESCE(tutorial_seen_at, NOW()) WHERE id::text = %s",
            (str(user["id"]),),
        )
    return {"seen": True}
