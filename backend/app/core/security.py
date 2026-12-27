from datetime import datetime, timedelta, timezone
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from app.core.config import settings
from app.models.entities import User
from pwdlib import PasswordHash

hasher = PasswordHash.recommended()
bearer = HTTPBearer()
def hash_password(password: str) -> str: return hasher.hash(password)
def verify_password(password: str, hashed: str) -> bool: return hasher.verify(password, hashed)
def make_token(user: User) -> str:
    payload = {"sub": str(user.id), "exp": datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_exp_minutes)}
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")
def current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(bearer),
) -> User:
    try:
        payload = jwt.decode(creds.credentials, settings.jwt_secret, algorithms=["HS256"])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        raise HTTPException(401, "Invalid or expired token")
    with request.app.state.session_factory() as db:
        user = db.get(User, user_id)
    if not user: raise HTTPException(401, "Invalid or expired token")
    return user
def admin_only(user: User = Depends(current_user)) -> User:
    if user.role != "admin": raise HTTPException(403, "Admin only")
    return user
