import hashlib
import hmac
import re
import secrets
import time
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, ProgrammingError

from .catalogue import normalize_allergens
from .database import carts, genie_sessions, open_engine, sessions, users

DAY_MS = 86400000
MISSING_SALT = secrets.token_hex(16)


class AppError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details

    def payload(self):
        value = {"code": self.code, "message": self.message}
        if self.details is not None:
            value["details"] = self.details
        return value


def now_ms():
    return time.time_ns() // 1_000_000


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def password_key(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1, dklen=64).hex()


def decode_user(row):
    if row is None:
        return None
    return {"id": row["id"], "name": row["name"], "email": row["email"],
            "profile": row["profile"], "kind": row["kind"]}


class Store:
    def __init__(self, database_url):
        self.engine = open_engine(database_url)

    def close(self):
        self.engine.dispose()

    def ping(self):
        with self.connection() as conn:
            conn.execute(select(1))

    def check_schema(self):
        try:
            with self.connection() as conn:
                conn.execute(select(genie_sessions.c.revision).limit(0))
        except ProgrammingError as error:
            if getattr(error.orig, "sqlstate", None) in {"42P01", "42703"}:
                raise RuntimeError("Initialize the PostgreSQL schema with python -m alembic upgrade head.") from error
            raise

    def transaction(self):
        return self.engine.begin()

    @contextmanager
    def connection(self, existing=None):
        if existing is not None:
            yield existing
        else:
            with self.engine.connect() as conn:
                yield conn

    def issue(self, conn, user, ttl):
        token = secrets.token_urlsafe(32)
        conn.execute(sessions.insert().values(digest=digest(token), user_id=user["id"], expires_at=now_ms() + ttl))
        return {"token": token, "user": user}

    def create(self, name, profile, kind, ttl, email=None, password_hash=None):
        with self.transaction() as conn:
            profile = {**profile, "allergens": normalize_allergens(profile["allergens"]),
                       "address": profile.get("address", f"{profile['city']} city centre")}
            user = {"id": str(uuid4()), "name": name, "email": email, "kind": kind, "profile": profile}
            conn.execute(users.insert().values(**user, password_hash=password_hash))
            conn.execute(carts.insert().values(user_id=user["id"]))
            conn.execute(genie_sessions.insert().values(user_id=user["id"]))
            return self.issue(conn, user, ttl)

    def signup(self, name, email, password, profile):
        salt = secrets.token_hex(16)
        key = password_key(password, salt)
        try:
            return self.create(name, profile, "account", 14 * DAY_MS, email, f"{salt}:{key}")
        except IntegrityError as error:
            if getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "uq_users_email":
                raise AppError("EMAIL_IN_USE", "An account already uses that email address.", 409) from error
            raise

    def login(self, email, password):
        with self.connection() as conn:
            row = conn.execute(select(users).where(users.c.email == email)).mappings().one_or_none()
        salt, key = row["password_hash"].split(":") if row and row["password_hash"] else (MISSING_SALT, "0" * 128)
        if not hmac.compare_digest(password_key(password, salt), key) or row is None:
            raise AppError("BAD_LOGIN", "Email or password did not match.", 401)
        with self.transaction() as conn:
            return self.issue(conn, decode_user(row), 14 * DAY_MS)

    def authenticate(self, token):
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return None
        stmt = select(users).join(sessions, sessions.c.user_id == users.c.id).where(
            sessions.c.digest == digest(token), sessions.c.expires_at > now_ms(),
        )
        with self.connection() as conn:
            return decode_user(conn.execute(stmt).mappings().one_or_none())

    def get_user(self, user_id, conn=None):
        with self.connection(conn) as connection:
            return decode_user(connection.execute(select(users).where(users.c.id == user_id)).mappings().one_or_none())

    def revoke(self, token):
        with self.transaction() as conn:
            conn.execute(delete(sessions).where(sessions.c.digest == digest(token)))

    def new_demo(self, profile, kind="eval"):
        return self.create("Demo guest" if kind == "demo" else "Evaluator", profile, kind, DAY_MS)

    def get_genie(self, user_id):
        with self.connection() as conn:
            row = conn.execute(select(genie_sessions).where(genie_sessions.c.user_id == user_id)).mappings().one()
            return row["state"], row["revision"]

    def save_genie(self, user_id, state, revision):
        with self.transaction() as conn:
            conn.execute(update(genie_sessions).where(
                genie_sessions.c.user_id == user_id, genie_sessions.c.revision == revision,
            ).values(state=state, revision=genie_sessions.c.revision + 1))

    @staticmethod
    def reset_genie(conn, user_id):
        conn.execute(update(genie_sessions).where(genie_sessions.c.user_id == user_id).values(
            state={}, revision=genie_sessions.c.revision + 1,
        ))
