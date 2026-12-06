"""Prototype login: one demo user per role (showroom, mechanic, manufacturer)."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import current_user
from app.core.auth import Principal, issue_token, verify_password
from app.db.session import get_db
from app.models import User

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    username: str
    password: str


@router.post("/login")
async def login(body: LoginIn, db: AsyncSession = Depends(get_db)) -> dict:
    user = (await db.execute(
        select(User).options(selectinload(User.mechanic), selectinload(User.dealership), selectinload(User.supplier)).where(User.username == body.username.strip().lower())
    )).scalar_one_or_none()
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "Wrong username or password")
    principal = Principal(user.username, user.display_name, [user.role], user.title,
                          user.mechanic.employee_code if user.mechanic else None,
                          user.dealership.code if user.dealership else None,
                          user.supplier.code if user.supplier else None)
    out = principal.to_dict()
    if user.dealership:
        out["dealership_name"] = f"{user.dealership.name}, {user.dealership.city}"
    if user.supplier:
        out["supplier_name"] = user.supplier.name
    return {"token": issue_token(principal), "user": out}


@router.get("/me")
async def me(user: Principal = Depends(current_user)) -> dict:
    return user.to_dict()
