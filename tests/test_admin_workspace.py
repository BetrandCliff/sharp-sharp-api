import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.domain_models import (
    Company,
    Driver,
    ErrantItem,
    ErrantOrder,
    GasOrder,
    Payment,
    Profile,
    User,
)
from app.main import app
from app.security import create_access_token, verify_password


@pytest.fixture
def admin_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-that-is-long-enough-for-tests")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, expire_on_commit=False)

    with testing_session_local() as session:
        admin = User(
            email="admin@example.com",
            password_hash="unused",
            role="admin",
            is_email_verified=True,
        )
        client_user = User(
            email="client@example.com",
            password_hash="unused",
            role="client",
            is_email_verified=True,
        )
        session.add_all([admin, client_user])
        session.flush()
        session.add(
            Profile(
                user_id=client_user.id,
                email=client_user.email,
                user_name="Individual Client",
                phone="+237600000000",
            )
        )
        company_user = User(
            email="owner@example.com",
            password_hash="unused",
            role="company",
            is_email_verified=True,
        )
        session.add(company_user)
        session.flush()
        company = Company(
            auth_id=company_user.id,
            company_name="Company Client",
            authorization_id="RC-100",
            role="supplier",
            plan="starter",
        )
        session.add(company)
        session.flush()
        company_user.company_id = company.id
        session.add(
            Profile(
                user_id=company_user.id,
                email=company_user.email,
                user_name="Company Owner",
                phone="+237611111111",
            )
        )
        driver = Driver(
            company_id=company.id,
            name="Delivery Driver",
            phone="+237622222222",
            email="driver@example.com",
        )
        session.add(driver)
        session.flush()
        gas_order = GasOrder(
            user_id=client_user.id,
            supplier_id=company.id,
            driver_id=driver.id,
            bottle="12.5kg",
            color=0,
            quantity=2,
            time="ASAP",
            destination="Client address",
            status="in_progress",
            payment_method="cash",
            price=18000,
        )
        errand = ErrantOrder(
            title="Office supplies",
            fee=1000,
            location="Main office",
            time="Today",
            user_name="Individual Client",
            status="completed",
            tel="+237600000000",
            user_id=client_user.id,
            company_id=company.id,
            items=[
                ErrantItem(name="Paper", price=500, quantity=2),
            ],
        )
        session.add_all([gas_order, errand])
        session.flush()
        payment = Payment(
            user_id=client_user.id,
            order_id=gas_order.id,
            provider_payment_id="pi_workspace_test",
            amount=1800000,
            currency="xaf",
            status="succeeded",
        )
        session.add(payment)
        session.commit()
        admin_id = admin.id
        client_id = client_user.id
        company_id = company.id

    def override_get_db():
        with testing_session_local() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.state.testing_session_local = testing_session_local
    token, _ = create_access_token(admin_id)
    with TestClient(app) as test_client:
        test_client.headers["Authorization"] = f"Bearer {token}"
        test_client.headers["X-Test-Client-ID"] = client_id
        test_client.headers["X-Test-Company-ID"] = company_id
        yield test_client
    app.dependency_overrides.clear()
    del app.state.testing_session_local
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_admin_lists_business_plan_and_users(admin_client: TestClient) -> None:
    plans = admin_client.get("/admin/business-plans")
    companies = admin_client.get("/admin/companies")
    clients = admin_client.get("/admin/clients")

    assert plans.status_code == 200
    assert {plan["key"] for plan in plans.json()} == {
        "free",
        "starter",
        "pro",
        "enterprise",
    }
    assert companies.status_code == 200
    assert companies.json()[0]["plan"] == "starter"
    assert companies.json()[0]["account_email"] == "owner@example.com"
    assert companies.json()[0]["users"][0]["user_name"] == "Company Owner"
    assert clients.status_code == 200
    assert {user["email"] for user in clients.json()} == {
        "client@example.com",
        "owner@example.com",
    }


def test_admin_creates_business_and_adds_users(admin_client: TestClient) -> None:
    created = admin_client.post(
        "/admin/companies/accounts",
        json={
            "company_name": "New Business",
            "email": "new-owner@example.com",
            "password": "temporary-password",
            "user_name": "New Owner",
            "phone": "+237633333333",
            "authorization_id": "RC-NEW",
            "plan": "pro",
        },
    )

    assert created.status_code == 201, created.text
    company = created.json()
    assert company["company_name"] == "New Business"
    assert company["plan"] == "pro"
    assert company["users"][0]["role"] == "company"

    user = admin_client.post(
        f"/admin/companies/{company['id']}/users",
        json={
            "email": "staff@example.com",
            "password": "staff-password",
            "user_name": "Business Staff",
            "phone": "+237644444444",
        },
    )

    assert user.status_code == 201, user.text
    assert user.json()["role"] == "company"

    with app.state.testing_session_local() as session:
        account = session.get(User, user.json()["id"])
        assert account is not None
        assert account.company_id == company["id"]
        assert verify_password("staff-password", account.password_hash)


def test_admin_updates_plan_and_sees_order_and_payment_details(
    admin_client: TestClient,
) -> None:
    company_id = admin_client.headers["X-Test-Company-ID"]
    updated = admin_client.patch(
        f"/admin/companies/{company_id}",
        json={"plan": "enterprise"},
    )
    orders = admin_client.get("/admin/orders")
    payments = admin_client.get("/admin/payments")

    assert updated.status_code == 200
    assert updated.json()["plan"] == "enterprise"
    assert orders.status_code == 200
    assert {order["order_type"] for order in orders.json()} == {"gas", "errand"}
    gas_order = next(order for order in orders.json() if order["order_type"] == "gas")
    errand = next(order for order in orders.json() if order["order_type"] == "errand")
    assert gas_order["customer_email"] == "client@example.com"
    assert gas_order["company_name"] == "Company Client"
    assert gas_order["driver_name"] == "Delivery Driver"
    assert errand["items"][0]["name"] == "Paper"
    assert payments.status_code == 200
    assert payments.json()[0]["provider_payment_id"] == "pi_workspace_test"
    assert payments.json()[0]["client_name"] == "Individual Client"


def test_admin_workspace_endpoints_reject_regular_users(
    admin_client: TestClient,
) -> None:
    client_token, _ = create_access_token(admin_client.headers["X-Test-Client-ID"])
    admin_client.headers["Authorization"] = f"Bearer {client_token}"

    response = admin_client.get("/admin/payments")

    assert response.status_code == 403
