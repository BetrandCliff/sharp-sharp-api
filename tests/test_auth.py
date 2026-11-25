from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import domain_models
from app.database import Base, get_db
from app.main import app


@pytest.fixture(autouse=True)
def configure_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-that-is-long-enough-for-tests")


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        with testing_session_local() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_signup_verification_profile_and_refresh_rotation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_codes: list[str] = []
    monkeypatch.setattr(
        "app.auth_routes.send_email_code",
        lambda email, code, purpose: sent_codes.append(code),
    )

    signup = client.post(
        "/auth/register",
        json={"email": "driver@example.com", "password": "delivery-password"},
    )
    assert signup.status_code == 201
    assert len(sent_codes) == 1

    verification = client.post(
        "/auth/verify-email",
        json={"email": "driver@example.com", "code": sent_codes[0]},
    )
    assert verification.status_code == 200
    tokens = verification.json()

    current_user = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert current_user.status_code == 200
    assert current_user.json()["email"] == "driver@example.com"

    profile = client.put(
        "/auth/profile",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        json={"userName": "Test Driver", "phone": "+237600000000"},
    )
    assert profile.status_code == 200
    assert profile.json()["userName"] == "Test Driver"

    rotated = client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert rotated.status_code == 200
    assert rotated.json()["refresh_token"] != tokens["refresh_token"]

    reused = client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert reused.status_code == 401


def test_login_rejects_unverified_account(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.auth_routes.send_email_code", lambda *args: None)
    client.post(
        "/auth/register",
        json={"email": "unverified@example.com", "password": "delivery-password"},
    )

    response = client.post(
        "/auth/login",
        json={"email": "unverified@example.com", "password": "delivery-password"},
    )

    assert response.status_code == 403


def test_google_and_apple_sign_in_issue_api_tokens_for_verified_email(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = {
        "email": "social@example.com",
        "email_verified": True,
        "name": "Social User",
        "sub": "google-user-id",
    }
    monkeypatch.setattr("app.auth_routes._verify_google_token", lambda token: claims)
    google_response = client.post("/auth/google", json={"idToken": "google-id-token"})

    assert google_response.status_code == 200
    google_tokens = google_response.json()
    google_user = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {google_tokens['access_token']}"},
    )
    assert google_user.status_code == 200
    assert google_user.json()["email"] == "social@example.com"
    assert google_user.json()["is_email_verified"] is True
    profile = client.get(
        "/auth/profile",
        headers={"Authorization": f"Bearer {google_tokens['access_token']}"},
    )
    assert profile.json()["userName"] == "Social User"

    apple_claims = {**claims, "sub": "apple-user-id"}
    monkeypatch.setattr("app.auth_routes._verify_apple_token", lambda token: apple_claims)
    apple_response = client.post(
        "/auth/apple",
        json={"id_token": "apple-id-token", "userName": "Apple Profile"},
    )
    assert apple_response.status_code == 200
    apple_user = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {apple_response.json()['access_token']}"},
    )
    assert apple_user.json()["id"] == google_user.json()["id"]

    monkeypatch.setattr(
        "app.auth_routes._verify_apple_token",
        lambda token: {"sub": "apple-user-id"},
    )
    apple_returning_response = client.post(
        "/auth/apple",
        json={"idToken": "apple-returning-id-token"},
    )
    assert apple_returning_response.status_code == 200
    apple_returning_user = client.get(
        "/auth/me",
        headers={
            "Authorization": f"Bearer {apple_returning_response.json()['access_token']}"
        },
    )
    assert apple_returning_user.json()["id"] == google_user.json()["id"]


def test_provider_sign_in_rejects_unverified_email(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.auth_routes._verify_apple_token",
        lambda token: {
            "sub": "unverified-user",
            "email": "unverified@example.com",
            "email_verified": "false",
        },
    )

    response = client.post("/auth/apple", json={"idToken": "apple-id-token"})

    assert response.status_code == 401


def test_google_identity_token_signature_issuer_and_audience_are_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth_routes import _verify_google_token

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        "app.auth_routes.GOOGLE_JWKS_CLIENT.get_signing_key_from_jwt",
        lambda token: SimpleNamespace(key=private_key.public_key()),
    )
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "google-client-id")
    now = datetime.now(timezone.utc)
    claims = {
        "sub": "google-user-id",
        "email": "social@example.com",
        "email_verified": True,
        "iss": "https://accounts.google.com",
        "aud": "google-client-id",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    }
    valid_token = jwt.encode(claims, private_key, algorithm="RS256")

    assert _verify_google_token(valid_token)["sub"] == "google-user-id"

    invalid_audience_token = jwt.encode(
        {**claims, "aud": "another-client-id"},
        private_key,
        algorithm="RS256",
    )
    with pytest.raises(HTTPException) as exception:
        _verify_google_token(invalid_audience_token)
    assert exception.value.status_code == 401


def test_apple_android_callback_returns_to_the_matching_app(
    client: TestClient,
) -> None:
    response = client.post(
        "/auth/apple/callback/driver",
        content=urlencode(
            {
                "state": "expected-state",
                "code": "authorization-code",
                "id_token": "apple-id-token",
            }
        ),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "package=com.betrandcliff.sharp_sharp_driver" in location
    parsed_location = urlparse(location.split("#", 1)[0])
    assert parsed_location.scheme == "intent"
    assert parsed_location.netloc == "callback"
    assert parse_qs(parsed_location.query) == {
        "state": ["expected-state"],
        "code": ["authorization-code"],
        "id_token": ["apple-id-token"],
    }
