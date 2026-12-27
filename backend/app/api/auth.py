from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.db import get_db
from app.core.security import hash_password, verify_password, make_token
from app.models.entities import User

router = APIRouter(prefix="/api/auth", tags=["auth"])
class Signup(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8)
    name: str = Field(min_length=1, max_length=120)
class Login(BaseModel):
    email: EmailStr
    password: str

def response(user: User):
    return {"token": make_token(user), "user": {"id": user.id, "email": user.email, "name": user.name, "role": user.role}}
@router.post("/signup", status_code=201)
def signup(body: Signup, db: Session = Depends(get_db)):
    email = str(body.email).lower()
    if db.scalar(select(User).where(User.email == email)): raise HTTPException(409, "Email already registered")
    user = User(email=email, name=body.name, password_hash=hash_password(body.password), role="fan")
    db.add(user)
    db.commit()
    db.refresh(user)
    return response(user)
@router.post("/login")
def login(body: Login, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == str(body.email).lower()))
    if not user or not verify_password(body.password, user.password_hash): raise HTTPException(401, "Invalid credentials")
    return response(user)
