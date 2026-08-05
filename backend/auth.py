"""单密码 + 签名cookie鉴权，只保护 /admin 相关路由。公开客户填报页不需要登录。"""

import os

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SESSION_COOKIE_NAME = "intake_admin_session"
SESSION_MAX_AGE = 12 * 60 * 60  # 12小时

_serializer: URLSafeTimedSerializer | None = None


def _get_serializer() -> URLSafeTimedSerializer:
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(os.environ["SESSION_SECRET_KEY"])
    return _serializer


def check_password(password: str) -> bool:
    return password == os.environ.get("ADMIN_PASSWORD", "")


def make_session_token() -> str:
    return _get_serializer().dumps({"admin": True})


def is_valid_session(token: str | None) -> bool:
    if not token:
        return False
    try:
        _get_serializer().loads(token, max_age=SESSION_MAX_AGE)
        return True
    except (BadSignature, SignatureExpired):
        return False


def require_admin(request: Request) -> None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not is_valid_session(token):
        raise HTTPException(status_code=401, detail="未登录或登录已过期")


def cookie_secure() -> bool:
    return os.environ.get("COOKIE_SECURE", "false").lower() == "true"
