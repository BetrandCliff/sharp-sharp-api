from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import os
import secrets
from urllib.parse import parse_qsl, urlencode

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth_schemas import (
    Credentials,
    EmailRequest,
    IdentityTokenRequest,
    PasswordResetRequest,
    ProfileResponse,
    ProfileUpdate,
    RegistrationRequest,
    RefreshRequest,
    TokenResponse,
    UserResponse,
    VerifyEmailRequest,
)
from app.database import get_db
from app.domain_models import AuthSession, EmailVerification, Profile, ProviderIdentity, User
from app.email_service import send_email_code
from app.security import (
    ACCESS_TOKEN_MINUTES,
    REFRESH_TOKEN_DAYS,
    create_access_token,
    hash_email_code,
    hash_password,
    hash_refresh_token,
    decode_access_token,
    new_email_code,
    new_refresh_token,
    verify_email_code,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["authentication"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")
CODE_LIFETIME = timedelta(minutes=15)
MAX_CODE_ATTEMPTS = 5
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
GOOGLE_JWKS_CLIENT = jwt.PyJWKClient(GOOGLE_JWKS_URL, timeout=5)
APPLE_JWKS_CLIENT = jwt.PyJWKClient(APPLE_JWKS_URL, timeout=5)
APPLE_ANDROID_CLIENTS = {
    "delivery": "com.betrandcliff.sharp_sharp",
    "driver": "com.betrandcliff.sharp_sharp_driver",
}


def _issue_tokens(user: User, db: Session) -> TokenResponse:
    access_token, access_expires_at = create_access_token(user.id)
    refresh_token = new_refresh_token()
    db.add(
        AuthSession(
            user_id=user.id,
            refresh_token_hash=hash_refresh_token(refresh_token),
            expires_at=datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_DAYS),
        )
    )
    db.commit()
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=access_expires_at,
    )


def _provider_audiences(environment_variable: str) -> list[str]:
    audiences = [
        audience.strip()
        for audience in os.getenv(environment_variable, "").split(",")
        if audience.strip()
    ]
    if not audiences:
        raise HTTPException(
            status_code=503,
            detail=f"{environment_variable} is not configured",
        )
    return audiences


def _verify_identity_token(
    id_token: str,
    *,
    audiences: list[str],
    issuer: str | list[str],
    jwks_client: jwt.PyJWKClient,
) -> dict[str, object]:
    try:
        signing_key = jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audiences,
            issuer=issuer,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise HTTPException(
            status_code=503,
            detail="Identity provider could not be reached",
        ) from exc
    except (jwt.PyJWTError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Invalid identity token") from exc
    return claims


def _verify_google_token(id_token: str) -> dict[str, object]:
    return _verify_identity_token(
        id_token,
        audiences=_provider_audiences("GOOGLE_CLIENT_ID"),
        issuer=["accounts.google.com", "https://accounts.google.com"],
        jwks_client=GOOGLE_JWKS_CLIENT,
    )


def _verify_apple_token(id_token: str) -> dict[str, object]:
    return _verify_identity_token(
        id_token,
        audiences=_provider_audiences("APPLE_CLIENT_ID"),
        issuer="https://appleid.apple.com",
        jwks_client=APPLE_JWKS_CLIENT,
    )


def _provider_sign_in(
    request: IdentityTokenRequest,
    db: Session,
    verify_token: Callable[[str], dict[str, object]],
    provider: str,
) -> TokenResponse:
    claims = verify_token(request.id_token)
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise HTTPException(status_code=401, detail="Identity token has no subject")

    identity = db.scalar(
        select(ProviderIdentity).where(
            ProviderIdentity.provider == provider,
            ProviderIdentity.subject == subject,
        )
    )
    if identity is not None:
        user = db.get(User, identity.user_id)
        if user is None or not user.is_email_verified:
            raise HTTPException(status_code=401, detail="Account is not available")
        return _issue_tokens(user, db)

    email_claim = claims.get("email")
    if not isinstance(email_claim, str) or not email_claim:
        raise HTTPException(status_code=401, detail="Identity token has no email")
    verified_email = claims.get("email_verified")
    if verified_email is not True and verified_email != "true":
        raise HTTPException(status_code=401, detail="Identity provider email is not verified")

    email = email_claim.lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(
            email=email,
            password_hash=hash_password(secrets.token_urlsafe(48)),
            is_email_verified=True,
        )
        db.add(user)
        db.flush()
    elif not user.is_email_verified:
        user.is_email_verified = True

    db.add(ProviderIdentity(provider=provider, subject=subject, user_id=user.id))

    profile_name = request.user_name or claims.get("name")
    if isinstance(profile_name, str) and profile_name.strip():
        profile = db.get(Profile, user.id)
        if profile is None:
            db.add(
                Profile(
                    user_id=user.id,
                    email=email,
                    user_name=profile_name.strip()[:160],
                )
            )
        elif not profile.user_name:
            profile.user_name = profile_name.strip()[:160]

    return _issue_tokens(user, db)


def _save_email_code(user: User, purpose: str, db: Session) -> str:
    code = new_email_code()
    verification = db.scalar(
        select(EmailVerification).where(
            EmailVerification.user_id == user.id,
            EmailVerification.purpose == purpose,
        )
    )
    values = {
        "code_hash": hash_email_code(code),
        "expires_at": datetime.now(timezone.utc) + CODE_LIFETIME,
        "attempts": 0,
    }
    if verification is None:
        db.add(EmailVerification(user_id=user.id, purpose=purpose, **values))
    else:
        for field, value in values.items():
            setattr(verification, field, value)
    db.flush()
    return code


def _verify_code(user: User, purpose: str, code: str, db: Session) -> EmailVerification:
    verification = db.scalar(
        select(EmailVerification).where(
            EmailVerification.user_id == user.id,
            EmailVerification.purpose == purpose,
        )
    )
    if verification is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    expires_at = verification.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc) or verification.attempts >= MAX_CODE_ATTEMPTS:
        db.delete(verification)
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    if not verify_email_code(code, verification.code_hash):
        verification.attempts += 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    return verification


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(request: RegistrationRequest, db: Session = Depends(get_db)) -> dict[str, str]:
    email = str(request.email).lower()
    if db.scalar(select(User).where(User.email == email)) is not None:
        raise HTTPException(status_code=409, detail="An account with this email already exists")

    user = User(email=email, password_hash=hash_password(request.password))
    db.add(user)
    db.flush()
    if request.user_name is not None or request.phone is not None:
        db.add(
            Profile(
                user_id=user.id,
                email=email,
                user_name=request.user_name or "",
                phone=request.phone,
            )
        )
    code = _save_email_code(user, "signup", db)
    try:
        send_email_code(email, code, "signup")
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"detail": "Verification code sent"}


@router.post("/verify-email", response_model=TokenResponse)
def verify_email(request: VerifyEmailRequest, db: Session = Depends(get_db)) -> TokenResponse:
    user = db.scalar(select(User).where(User.email == str(request.email).lower()))
    if user is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    verification = _verify_code(user, "signup", request.code, db)
    user.is_email_verified = True
    db.delete(verification)
    db.commit()
    return _issue_tokens(user, db)


@router.post("/resend-verification")
def resend_verification(request: EmailRequest, db: Session = Depends(get_db)) -> dict[str, str]:
    user = db.scalar(select(User).where(User.email == str(request.email).lower()))
    if user is not None and not user.is_email_verified:
        code = _save_email_code(user, "signup", db)
        try:
            send_email_code(user.email, code, "signup")
            db.commit()
        except Exception:
            db.rollback()
            raise
    return {"detail": "If the account needs verification, a code has been sent"}


@router.post("/login", response_model=TokenResponse)
def login(request: Credentials, db: Session = Depends(get_db)) -> TokenResponse:
    user = db.scalar(select(User).where(User.email == str(request.email).lower()))
    if user is None or not verify_password(request.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.is_email_verified:
        raise HTTPException(status_code=403, detail="Email verification required")
    return _issue_tokens(user, db)


@router.post("/google", response_model=TokenResponse)
def google_sign_in(
    request: IdentityTokenRequest,
    db: Session = Depends(get_db),
) -> TokenResponse:
    return _provider_sign_in(request, db, _verify_google_token, "google")


@router.post("/apple", response_model=TokenResponse)
def apple_sign_in(
    request: IdentityTokenRequest,
    db: Session = Depends(get_db),
) -> TokenResponse:
    return _provider_sign_in(request, db, _verify_apple_token, "apple")


@router.post("/apple/callback/{client}", include_in_schema=False)
async def apple_android_callback(client: str, request: Request) -> RedirectResponse:
    package_name = APPLE_ANDROID_CLIENTS.get(client)
    if package_name is None:
        raise HTTPException(status_code=404, detail="Apple sign-in callback not found")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "application/x-www-form-urlencoded":
        raise HTTPException(status_code=415, detail="Invalid Apple callback content type")

    body = await request.body()
    if len(body) > 16_384:
        raise HTTPException(status_code=413, detail="Apple callback is too large")
    try:
        fields = parse_qsl(
            body.decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=16,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid Apple callback") from exc

    allowed_fields = {
        "code",
        "id_token",
        "state",
        "user",
        "error",
        "error_description",
        "error_uri",
    }
    callback_data: dict[str, str] = {}
    for key, value in fields:
        if key not in allowed_fields or key in callback_data:
            raise HTTPException(status_code=400, detail="Invalid Apple callback")
        callback_data[key] = value
    if not callback_data.get("state") or not any(
        callback_data.get(key) for key in ("code", "id_token", "error")
    ):
        raise HTTPException(status_code=400, detail="Invalid Apple callback")

    redirect_url = (
        f"intent://callback?{urlencode(callback_data)}"
        f"#Intent;package={package_name};scheme=signinwithapple;end"
    )
    return RedirectResponse(
        redirect_url,
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post("/refresh", response_model=TokenResponse)
def refresh_tokens(request: RefreshRequest, db: Session = Depends(get_db)) -> TokenResponse:
    token_hash = hash_refresh_token(request.refresh_token)
    session = db.scalar(
        select(AuthSession).where(AuthSession.refresh_token_hash == token_hash)
    )
    now = datetime.now(timezone.utc)
    if session is None or session.revoked_at is not None:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        session.revoked_at = now
        db.commit()
        raise HTTPException(status_code=401, detail="Refresh token expired")

    user = db.get(User, session.user_id)
    if user is None or not user.is_email_verified:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    session.revoked_at = now
    return _issue_tokens(user, db)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: RefreshRequest,
    db: Session = Depends(get_db),
) -> None:
    session = db.scalar(
        select(AuthSession).where(
            AuthSession.refresh_token_hash == hash_refresh_token(request.refresh_token)
        )
    )
    if session is not None and session.revoked_at is None:
        session.revoked_at = datetime.now(timezone.utc)
        db.commit()


def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    try:
        payload = decode_access_token(token)
        user_id = str(payload["sub"])
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid access token") from exc

    user = db.get(User, user_id)
    if user is None or not user.is_email_verified:
        raise HTTPException(status_code=401, detail="Account is not available")
    return user


@router.get("/me", response_model=UserResponse)
def get_me(user: User = Depends(get_current_user)) -> User:
    return user


@router.get("/profile", response_model=ProfileResponse)
def get_profile(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Profile:
    profile = db.get(Profile, user.id)
    if profile is None:
        # A verified account may not have completed the profile step yet.
        # Return the same shape as an existing profile without creating a row.
        return Profile(user_id=user.id, email=user.email, user_name="")
    return profile


@router.put("/profile", response_model=ProfileResponse)
def update_profile(
    request: ProfileUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Profile:
    profile = db.get(Profile, user.id)
    if profile is None:
        profile = Profile(user_id=user.id, email=user.email, user_name=request.user_name)
        db.add(profile)
    profile.user_name = request.user_name
    profile.email = user.email
    if "phone" in request.model_fields_set:
        profile.phone = request.phone
    db.commit()
    db.refresh(profile)
    return profile


@router.post("/request-password-reset")
def request_password_reset(request: EmailRequest, db: Session = Depends(get_db)) -> dict[str, str]:
    user = db.scalar(select(User).where(User.email == str(request.email).lower()))
    if user is not None and user.is_email_verified:
        code = _save_email_code(user, "password_reset", db)
        try:
            send_email_code(user.email, code, "password_reset")
            db.commit()
        except Exception:
            db.rollback()
            raise
    return {"detail": "If the account exists, a reset code has been sent"}


@router.post("/reset-password")
def reset_password(
    request: PasswordResetRequest,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    user = db.scalar(select(User).where(User.email == str(request.email).lower()))
    if user is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    verification = _verify_code(user, "password_reset", request.code, db)
    user.password_hash = hash_password(request.new_password)
    db.delete(verification)
    for session in db.scalars(
        select(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
    ):
        session.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"detail": "Password reset successfully"}
