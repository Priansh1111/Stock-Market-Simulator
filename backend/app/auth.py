"""Accounts and login.

Passwords are stored only as Argon2id hashes. Logging in creates a row in `sessions`
and a signed JWT naming that session. The JWT travels in an HttpOnly cookie, so page
scripts can't read it, and deleting the row ends the session at once.
"""
import os
import secrets
import threading
import time
from collections import deque
from typing import Callable

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from email_validator import EmailNotValidError, validate_email
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .config import SECRET_PATH, SESSION_DAYS
from .db import LoginSession, User

ALGORITHM = "HS256"
MIN_PASSWORD, MAX_PASSWORD = 10, 128
COMMON = {"1234567890", "12345678910", "0123456789", "0987654321", "qwertyuiop", "1q2w3e4r5t",
          "password12", "password123", "password1234", "passw0rd123", "iloveyou123", "qwerty12345",
          "qwerty123456", "welcome123", "admin12345", "india12345", "abcdefghij", "abcd123456"}


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def load_secret() -> str:
    """The JWT signing key: from the environment, or a random one made on first run."""
    if value := os.environ.get("SIMULATOR_JWT_SECRET"):
        if len(value) < 32:
            raise RuntimeError("SIMULATOR_JWT_SECRET must be at least 32 characters")
        return value
    try:
        with open(SECRET_PATH, "x", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    value = SECRET_PATH.read_text(encoding="ascii").strip()
    if len(value) < 32:
        raise RuntimeError(f"{SECRET_PATH} is damaged. Delete it to make a new one; everyone is then logged out")
    return value


class Limiter:
    """Counts recent attempts in memory, which is enough for a single server process."""

    def __init__(self, now: Callable[[], float]):
        self.now = now
        self.lock = threading.Lock()
        self.hits: dict[str, tuple[int, deque]] = {}

    def hit(self, key: str, limit: int, window: int) -> None:
        now = self.now()
        with self.lock:
            if len(self.hits) > 10_000:
                self.hits = {k: (w, q) for k, (w, q) in self.hits.items() if q and q[-1] > now - w}
            _, q = self.hits.setdefault(key, (window, deque()))
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                wait = int(q[0] + window - now) + 1
                raise AuthError(f"Too many attempts. Try again in {-(-wait // 60)} min.", 429, wait)
            q.append(now)

    def forgive(self, *keys: str) -> None:
        """Successful logins don't count towards the limit."""
        with self.lock:
            for key in keys:
                if key in self.hits and self.hits[key][1]:
                    self.hits[key][1].pop()


class Auth:
    def __init__(self, sessions, secret: str | None = None, now: Callable[[], float] = time.time):
        self.sessions = sessions
        self.secret = secret or load_secret()
        self.now = now
        self.limiter = Limiter(now)
        self.hasher = PasswordHasher()  # Argon2id, 64 MiB per hash
        self.hash_slots = threading.Semaphore(4)  # caps the memory a login flood can use
        self.dummy = self.hasher.hash(secrets.token_hex(16))

    # --- passwords ----------------------------------------------------------
    def _hash(self, password: str) -> str:
        with self.hash_slots:
            return self.hasher.hash(password)

    def _matches(self, stored: str, password: str) -> bool:
        with self.hash_slots:
            try:
                return self.hasher.verify(stored, password)
            except (VerificationError, InvalidHashError):
                return False

    @staticmethod
    def _check_password(password: str, email: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise AuthError(f"Use at least {MIN_PASSWORD} characters for your password")
        if len(password) > MAX_PASSWORD:
            raise AuthError(f"Use at most {MAX_PASSWORD} characters for your password")
        lowered = password.lower()
        if lowered in COMMON or len(set(lowered)) < 4 or lowered in (email, email.split("@")[0]):
            raise AuthError("That password is too easy to guess. Try a few unrelated words")

    @staticmethod
    def _email(raw: str) -> str:
        try:
            return validate_email(raw.strip(), check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            raise AuthError("Enter a valid email address")

    # --- accounts -----------------------------------------------------------
    def register(self, name: str, email: str, password: str, ip: str) -> tuple[dict, str]:
        name, email = " ".join(name.split()), self._email(email)
        if not 1 <= len(name) <= 50:
            raise AuthError("Enter your name, up to 50 characters")
        self._check_password(password, email)
        self.limiter.hit(f"register:{ip}", 10, 3600)
        user = User(name=name, email=email, password_hash=self._hash(password),
                    created_at=int(self.now()))
        try:
            with self.sessions.begin() as db:
                db.add(user)
                db.flush()
                return self._view(user), self._start(db, user.id)
        except IntegrityError:
            raise AuthError("An account with this email already exists. Log in instead", 409)

    def login(self, email: str, password: str, ip: str) -> tuple[dict, str]:
        email = email.strip().lower()[:254]
        keys = f"login:{ip}:{email}", f"login:{ip}"
        # Counted before checking, so parallel guesses can't slip past the limit.
        self.limiter.hit(keys[0], 5, 900)
        self.limiter.hit(keys[1], 30, 900)
        with self.sessions() as db:
            user = db.scalar(select(User).where(User.email == email))
        # Unknown emails do the same work, so timing doesn't reveal who has an account.
        ok = self._matches(user.password_hash if user else self.dummy, password)
        if not user or not ok:
            raise AuthError("Wrong email or password", 401)
        self.limiter.forgive(*keys)
        fresh = self._hash(password) if self.hasher.check_needs_rehash(user.password_hash) else None
        with self.sessions.begin() as db:
            if fresh:
                db.get(User, user.id).password_hash = fresh
            db.execute(delete(LoginSession).where(LoginSession.expires_at <= int(self.now())))
            return self._view(user), self._start(db, user.id)

    def change_password(self, user_id: int, session_id: str, current: str, new: str) -> None:
        self.limiter.hit(f"password:{user_id}", 5, 900)
        with self.sessions() as db:
            user = db.get(User, user_id)
        if not self._matches(user.password_hash, current):
            raise AuthError("Your current password is wrong")
        self.limiter.forgive(f"password:{user_id}")
        if new == current:
            raise AuthError("Choose a password different from your current one")
        self._set_password(user, new, keep=session_id)

    def reset_password(self, email: str, new: str) -> None:
        """For whoever runs the server; see reset_password.py."""
        with self.sessions() as db:
            user = db.scalar(select(User).where(User.email == self._email(email)))
        if not user:
            raise AuthError("No account has that email", 404)
        self._set_password(user, new)

    def _set_password(self, user: User, new: str, keep: str | None = None) -> None:
        """Changing a password logs out every other device."""
        self._check_password(new, user.email)
        hashed = self._hash(new)
        with self.sessions.begin() as db:
            db.get(User, user.id).password_hash = hashed
            db.execute(delete(LoginSession).where(LoginSession.user_id == user.id,
                                                  LoginSession.id != (keep or "")))

    @staticmethod
    def _view(user: User) -> dict:
        return {"id": user.id, "name": user.name, "email": user.email}

    # --- sessions -----------------------------------------------------------
    def _start(self, db, user_id: int) -> str:
        now = int(self.now())
        row = LoginSession(id=secrets.token_urlsafe(32), user_id=user_id, created_at=now,
                           expires_at=now + SESSION_DAYS * 86400)
        db.add(row)
        return jwt.encode({"sub": str(user_id), "sid": row.id, "iat": now, "exp": row.expires_at},
                          self.secret, algorithm=ALGORITHM)

    def identify(self, token: str | None) -> tuple[dict, str] | None:
        """(user, session id) for a valid token whose session is still open."""
        if not token:
            return None
        try:
            # Expiry is checked below against the session row, using this object's clock.
            claims = jwt.decode(token, self.secret, algorithms=[ALGORITHM],
                                options={"require": ["sub", "sid", "exp"], "verify_exp": False,
                                         "verify_iat": False})
        except jwt.InvalidTokenError:
            return None
        with self.sessions() as db:
            row = db.get(LoginSession, claims["sid"]) if isinstance(claims["sid"], str) else None
            if not row or min(row.expires_at, claims["exp"]) <= self.now() \
                    or str(row.user_id) != claims["sub"]:
                return None
            user = db.get(User, row.user_id)
            return (self._view(user), row.id) if user else None

    def logout(self, user_id: int, session_id: str, everywhere: bool) -> None:
        with self.sessions.begin() as db:
            query = delete(LoginSession).where(LoginSession.user_id == user_id)
            db.execute(query if everywhere else query.where(LoginSession.id == session_id))
