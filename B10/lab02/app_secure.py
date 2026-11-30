import os
import sqlite3
from functools import wraps
from urllib.parse import urlparse

import jwt
from flask import Flask, g, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_talisman import Talisman

# (1) Secrets từ environment
app = Flask(__name__)
app.config["DEBUG"] = False

JWT_SECRET = os.environ["JWT_SECRET"]
DB_URL = os.environ["DATABASE_URL"]
RATE_LIMIT_STORAGE = os.environ.get("RATELIMIT_STORAGE_URI", "redis://redis:6379")
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "true").lower() == "true"

# (2) HTTPS / security headers
Talisman(
    app,
    force_https=FORCE_HTTPS,
    strict_transport_security=True,
    content_security_policy={"default-src": "'none'"},
)


def _get_sqlite_path(db_url: str) -> str:
    if db_url.startswith("sqlite:///"):
        path = db_url[len("sqlite:///"):]
        return path or "items.db"
    parsed = urlparse(db_url)
    if parsed.scheme == "sqlite":
        return parsed.path.lstrip("/") or "items.db"
    raise ValueError("Ví dụ này hỗ trợ DATABASE_URL dạng sqlite:///items.db")


SQLITE_PATH = _get_sqlite_path(DB_URL)


def init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(SQLITE_PATH)), exist_ok=True)
    with sqlite3.connect(SQLITE_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 64),
                owner_sub TEXT NOT NULL
            )
            """
        )
        conn.commit()


def insert_item(name: str, owner_sub: str) -> int:
    with sqlite3.connect(SQLITE_PATH) as conn:
        cursor = conn.execute(
            "INSERT INTO items (name, owner_sub) VALUES (?, ?)",
            (name, owner_sub),
        )
        conn.commit()
        return int(cursor.lastrowid)


init_db()


# (3) Rate-limit: user đã verify hoặc IP
def client_key() -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        try:
            claims = jwt.decode(
                token,
                JWT_SECRET,
                algorithms=["HS256"],
                options={"require": ["sub", "exp"]},
            )
            return f"u:{claims['sub']}"
        except (jwt.PyJWTError, KeyError, TypeError):
            pass
    return f"ip:{get_remote_address()}"


try:
    limiter = Limiter(
        key_func=client_key,
        app=app,
        storage_uri=RATE_LIMIT_STORAGE,
    )
except Exception:
    # Hỗ trợ chạy test nhanh trên máy local khi chưa có Redis
    limiter = Limiter(
        key_func=client_key,
        app=app,
        storage_uri="memory://",
    )


# (4) Decorator: reject invalid JWT
def jwt_required(f):
    @wraps(f)
    def w(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify(err="missing token"), 401
        token = auth[7:].strip()
        try:
            g.user = jwt.decode(
                token,
                JWT_SECRET,
                algorithms=["HS256"],
                options={"require": ["sub", "exp"]},
            )
        except jwt.PyJWTError:
            return jsonify(err="invalid token"), 401
        return f(*args, **kwargs)

    return w


# Thứ tự decorator: @limiter.limit -> @jwt_required -> handler
@app.post("/items")
@limiter.limit("10/minute")
@jwt_required
def create_item():
    body = request.get_json(silent=True)
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not (1 <= len(name) <= 64):
        return jsonify(err="invalid name"), 400

    item_id = insert_item(name=name, owner_sub=str(g.user["sub"]))
    return jsonify(id=item_id, name=name), 201


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)