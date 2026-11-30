from datetime import datetime, timedelta, timezone
import hmac
import re
import secrets
import uuid

from flask import Flask, g, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_talisman import Talisman
import jwt
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.config["DEBUG"] = False
app.config["SECRET_KEY"] = "dev-secret-key-change-in-prod"
app.config["JWT_ALGORITHM"] = "HS256"
app.config["ACCESS_TOKEN_EXPIRES_SECONDS"] = 900
app.config["REFRESH_TOKEN_EXPIRES_SECONDS"] = 86400

# Lớp 1: Security Headers qua Flask-Talisman
# force_https=False ở local HTTP để test dễ dàng bằng curl.exe http://...
Talisman(
    app,
    force_https=False,
    content_security_policy={
        "default-src": "'self'",
    },
    frame_options="DENY",
    referrer_policy="strict-origin-when-cross-origin",
)

# Lớp 2: Rate Limiting qua Flask-Limiter
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["120 per minute"],
    storage_uri="memory://",
)

# --- Dữ liệu mẫu (in-memory) theo đặc tả Social Network API ---
USERS = {
    "user@example.com": {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "email": "user@example.com",
        "password_hash": generate_password_hash("P@ssw0rd123!"),
        "scopes": "posts:read posts:write",
        "friends": {"223e4567-e89b-12d3-a456-426614174001"},
    },
    "other@example.com": {
        "id": "223e4567-e89b-12d3-a456-426614174001",
        "email": "other@example.com",
        "password_hash": generate_password_hash("OtherP@ss123!"),
        "scopes": "posts:read",
        "friends": {"123e4567-e89b-12d3-a456-426614174000"},
    },
}

POSTS = {
    "550e8400-e29b-41d4-a716-446655440000": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "author_id": "123e4567-e89b-12d3-a456-426614174000",
        "content": "Hôm nay trời đẹp quá!",
        "visibility": "public",
        "created_at": "2026-10-22T10:30:00Z",
    },
    "660e8400-e29b-41d4-a716-446655440001": {
        "id": "660e8400-e29b-41d4-a716-446655440001",
        "author_id": "223e4567-e89b-12d3-a456-426614174001",
        "content": "Ghi chú riêng tư của tác giả khác.",
        "visibility": "private",
        "created_at": "2026-10-23T08:15:00Z",
    },
}

# Lưu trữ Refresh Token để hỗ trợ Rotation + Reuse Detection
REFRESH_TOKENS = {}
REVOKED_FAMILIES = set()

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DUMMY_HASH = generate_password_hash("DummyPassword@123")


def error_response(code: str, message: str, status_code: int, headers: dict | None = None):
    resp = jsonify({"error": {"code": code, "message": message}})
    resp.status_code = status_code
    if headers:
        for k, v in headers.items():
            resp.headers[k] = str(v)
    return resp


def is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def create_token_pair(user: dict, family_id: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    expires_in = app.config["ACCESS_TOKEN_EXPIRES_SECONDS"]
    access_payload = {
        "sub": user["id"],
        "email": user["email"],
        "scope": user["scopes"],
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expires_in)).timestamp()),
    }
    access_token = jwt.encode(
        access_payload, app.config["SECRET_KEY"], algorithm=app.config["JWT_ALGORITHM"]
    )

    fam = family_id or secrets.token_hex(16)
    refresh_token = secrets.token_urlsafe(32)
    REFRESH_TOKENS[refresh_token] = {
        "user_id": user["id"],
        "email": user["email"],
        "family_id": fam,
        "revoked": False,
        "expires_at": now + timedelta(seconds=app.config["REFRESH_TOKEN_EXPIRES_SECONDS"]),
    }

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "scope": user["scopes"],
    }


def require_auth(required_scope: str | None = None):
    def decorator(fn):
        from functools import wraps

        @wraps(fn)
        def wrapper(*args, **kwargs):
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return error_response(
                    "UNAUTHENTICATED",
                    "Access Token không hợp lệ hoặc đã hết hạn.",
                    401,
                )
            token = auth_header.split(" ", 1)[1].strip()
            try:
                payload = jwt.decode(
                    token,
                    app.config["SECRET_KEY"],
                    algorithms=[app.config["JWT_ALGORITHM"]],
                )
            except jwt.PyJWTError:
                return error_response(
                    "UNAUTHENTICATED",
                    "Access Token không hợp lệ hoặc đã hết hạn.",
                    401,
                )

            if payload.get("type") != "access":
                return error_response(
                    "UNAUTHENTICATED",
                    "Access Token không hợp lệ hoặc đã hết hạn.",
                    401,
                )

            scopes = set((payload.get("scope") or "").split())
            if required_scope and required_scope not in scopes:
                return error_response(
                    "INSUFFICIENT_PERMISSIONS",
                    f"Yêu cầu scope '{required_scope}' để thực hiện thao tác này.",
                    403,
                )

            g.current_user = payload
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def serialize_post(post: dict) -> dict:
    return {
        "id": post["id"],
        "author_id": post["author_id"],
        "content": post["content"],
        "visibility": post["visibility"],
        "created_at": post["created_at"],
    }


@app.errorhandler(429)
def handle_rate_limit(e):
    retry_after = getattr(e, "retry_after", 60) or 60
    return error_response(
        "RATE_LIMIT_EXCEEDED",
        f"Quá nhiều yêu cầu. Vui lòng thử lại sau {int(retry_after)} giây.",
        429,
        headers={"Retry-After": int(retry_after)},
    )


@app.errorhandler(400)
def handle_bad_request(e):
    return error_response(
        "INVALID_INPUT",
        "Dữ liệu yêu cầu không hợp lệ.",
        400,
    )


@app.errorhandler(Exception)
def handle_unexpected_exception(e):
    app.logger.error("Unhandled error: %s", e)
    return error_response(
        "INTERNAL_ERROR",
        "Đã xảy ra lỗi hệ thống. Vui lòng thử lại sau.",
        500,
    )


# --- 1. Auth Endpoints ---
@app.route("/v1/auth/login", methods=["POST"])
@limiter.limit("5 per minute")
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response(
            "INVALID_INPUT",
            "Email không đúng định dạng hoặc mật khẩu ngắn hơn 8 ký tự.",
            400,
        )

    email = data.get("email")
    password = data.get("password")
    if (
        not isinstance(email, str)
        or not isinstance(password, str)
        or not EMAIL_REGEX.match(email.strip())
        or len(password) < 8
    ):
        return error_response(
            "INVALID_INPUT",
            "Email không đúng định dạng hoặc mật khẩu ngắn hơn 8 ký tự.",
            400,
        )

    normalized_email = email.strip().lower()
    user = USERS.get(normalized_email)
    target_hash = user["password_hash"] if user else DUMMY_HASH
    password_ok = check_password_hash(target_hash, password)

    # Dùng so sánh hằng thời gian & thông báo chung tránh User Enumeration
    if not user or not hmac.compare_digest("1" if password_ok else "0", "1"):
        return error_response(
            "INVALID_CREDENTIALS",
            "Email hoặc mật khẩu không chính xác.",
            401,
        )

    return jsonify(create_token_pair(user)), 200


@app.route("/v1/auth/refresh", methods=["POST"])
@limiter.limit("10 per minute")
def refresh():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"].strip():
        return error_response(
            "MISSING_REFRESH_TOKEN",
            "Trường refresh_token là bắt buộc.",
            400,
        )

    old_rt = data["refresh_token"].strip()
    record = REFRESH_TOKENS.get(old_rt)
    if not record:
        return error_response(
            "EXPIRED_OR_INVALID_TOKEN",
            "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
            401,
        )

    family_id = record["family_id"]
    if family_id in REVOKED_FAMILIES or record["revoked"]:
        REVOKED_FAMILIES.add(family_id)
        return error_response(
            "TOKEN_REVOKED",
            "Token đã bị vô hiệu hóa vì lý do bảo mật.",
            403,
        )

    if datetime.now(timezone.utc) > record["expires_at"]:
        record["revoked"] = True
        return error_response(
            "EXPIRED_OR_INVALID_TOKEN",
            "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
            401,
        )

    # Token Rotation: thu hồi refresh token cũ
    record["revoked"] = True
    user = USERS.get(record["email"])
    if not user:
        return error_response(
            "EXPIRED_OR_INVALID_TOKEN",
            "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.",
            401,
        )

    return jsonify(create_token_pair(user, family_id=family_id)), 200


# --- 2. Posts CRUD Endpoints ---
@app.route("/v1/posts", methods=["GET"])
@require_auth("posts:read")
def list_posts():
    caller_id = g.current_user["sub"]
    caller_user = next((u for u in USERS.values() if u["id"] == caller_id), None)
    friends = caller_user["friends"] if caller_user else set()

    visible_posts = []
    for post in POSTS.values():
        vis = post["visibility"]
        author_id = post["author_id"]
        if vis == "public" or author_id == caller_id or (vis == "friends" and author_id in friends):
            visible_posts.append(serialize_post(post))

    return jsonify({"items": visible_posts}), 200


@app.route("/v1/posts/<post_id>", methods=["GET"])
@require_auth("posts:read")
def get_post(post_id: str):
    if not is_valid_uuid(post_id):
        return error_response(
            "INVALID_POST_ID",
            "ID bài viết phải là định dạng UUID hợp lệ.",
            400,
        )

    post = POSTS.get(post_id)
    if not post:
        return error_response(
            "POST_NOT_FOUND",
            "Không tìm thấy bài viết yêu cầu.",
            404,
        )

    caller_id = g.current_user["sub"]
    author_id = post["author_id"]
    visibility = post["visibility"]

    if visibility == "public" or caller_id == author_id:
        return jsonify(serialize_post(post)), 200

    author_user = next((u for u in USERS.values() if u["id"] == author_id), None)
    is_friend = bool(author_user and caller_id in author_user["friends"])

    if visibility == "friends":
        if is_friend:
            return jsonify(serialize_post(post)), 200
        return error_response(
            "INSUFFICIENT_PERMISSIONS",
            "Bạn không có quyền xem bài viết chế độ bạn bè này.",
            403,
        )

    # Bài viết private của người khác: trả 404 để tránh rò rỉ sự tồn tại
    return error_response(
        "POST_NOT_FOUND",
        "Không tìm thấy bài viết yêu cầu.",
        404,
    )


@app.route("/v1/posts", methods=["POST"])
@require_auth("posts:write")
def create_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response("INVALID_INPUT", "Body phải là JSON object hợp lệ.", 400)

    content = data.get("content")
    visibility = data.get("visibility", "public")

    if not isinstance(content, str) or not (1 <= len(content.strip()) <= 1000):
        return error_response(
            "INVALID_INPUT",
            "Trường content phải là chuỗi từ 1 đến 1000 ký tự.",
            400,
        )
    if visibility not in {"public", "friends", "private"}:
        return error_response(
            "INVALID_INPUT",
            "Trường visibility phải thuộc [public, friends, private].",
            400,
        )

    new_id = str(uuid.uuid4())
    post = {
        "id": new_id,
        "author_id": g.current_user["sub"],
        "content": content.strip(),
        "visibility": visibility,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    POSTS[new_id] = post
    return jsonify(serialize_post(post)), 201


@app.route("/v1/posts/<post_id>", methods=["PUT"])
@require_auth("posts:write")
def update_post(post_id: str):
    if not is_valid_uuid(post_id):
        return error_response("INVALID_POST_ID", "ID bài viết phải là định dạng UUID hợp lệ.", 400)

    post = POSTS.get(post_id)
    if not post:
        return error_response("POST_NOT_FOUND", "Không tìm thấy bài viết yêu cầu.", 404)

    if post["author_id"] != g.current_user["sub"]:
        return error_response(
            "INSUFFICIENT_PERMISSIONS",
            "Bạn không có quyền chỉnh sửa bài viết này.",
            403,
        )

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response("INVALID_INPUT", "Body phải là JSON object hợp lệ.", 400)

    if "content" in data:
        if not isinstance(data["content"], str) or not (1 <= len(data["content"].strip()) <= 1000):
            return error_response("INVALID_INPUT", "Trường content không hợp lệ.", 400)
        post["content"] = data["content"].strip()

    if "visibility" in data:
        if data["visibility"] not in {"public", "friends", "private"}:
            return error_response("INVALID_INPUT", "Trường visibility không hợp lệ.", 400)
        post["visibility"] = data["visibility"]

    return jsonify(serialize_post(post)), 200


@app.route("/v1/posts/<post_id>", methods=["DELETE"])
@require_auth("posts:write")
def delete_post(post_id: str):
    if not is_valid_uuid(post_id):
        return error_response("INVALID_POST_ID", "ID bài viết phải là định dạng UUID hợp lệ.", 400)

    post = POSTS.get(post_id)
    if not post:
        return error_response("POST_NOT_FOUND", "Không tìm thấy bài viết yêu cầu.", 404)

    if post["author_id"] != g.current_user["sub"]:
        return error_response(
            "INSUFFICIENT_PERMISSIONS",
            "Bạn không có quyền xóa bài viết này.",
            403,
        )

    del POSTS[post_id]
    return "", 204


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)