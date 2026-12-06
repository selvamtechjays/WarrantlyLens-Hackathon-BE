from fastapi import Depends, HTTPException, WebSocketException, status
from starlette.requests import HTTPConnection

from app.core.auth import Principal, read_token


async def current_user(conn: HTTPConnection) -> Principal:
    """Bearer token from the Authorization header, or ?token= for WebSockets (browsers cannot set WS headers)."""
    header = conn.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else conn.query_params.get("token")
    principal = read_token(token)
    if principal is None:
        if conn.scope["type"] == "websocket":
            raise WebSocketException(code=4401, reason="Sign in required")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required")
    return principal


async def staff_user(user: Principal = Depends(current_user)) -> Principal:
    """Warranty staff (showroom, mechanic, manufacturer). Suppliers only reach the supplier portal."""
    if user.roles == ["supplier"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Suppliers can only use the supplier portal")
    return user


def require_role(*roles: str):
    async def check(user: Principal = Depends(current_user)) -> Principal:
        if not set(user.roles) & set(roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"This action needs the {' or '.join(roles)} role")
        return user

    return check
