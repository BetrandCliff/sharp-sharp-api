from typing import Literal

from pydantic import BaseModel, EmailStr, Field


class CompanyCreate(BaseModel):
    company_name: str = Field(min_length=1, max_length=200)
    role: str = Field(default="supplier", pattern="^(supplier|admin)$")
    auth_user_id: str | None = None
    authorization_id: str | None = Field(default=None, max_length=40)
    plan: Literal["free", "starter", "pro", "enterprise"] = "free"


class AdminBusinessCreate(BaseModel):
    company_name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    user_name: str = Field(min_length=1, max_length=160)
    phone: str | None = Field(default=None, max_length=40)
    authorization_id: str | None = Field(default=None, max_length=40)
    plan: Literal["free", "starter", "pro", "enterprise"] = "free"


class BusinessUserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    user_name: str = Field(min_length=1, max_length=160)
    phone: str | None = Field(default=None, max_length=40)


class CompanyPlanUpdate(BaseModel):
    plan: Literal["free", "starter", "pro", "enterprise"]


class DriverCreate(BaseModel):
    auth_id: str | None = None
    company_id: str
    name: str = Field(min_length=1, max_length=160)
    phone: str = Field(max_length=40)
    email: EmailStr | None = None
