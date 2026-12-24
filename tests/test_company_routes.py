import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.domain_models import Company, Driver, ErrantOrder, GasOrder, User
from app.main import app
from app.models import Delivery, DeliveryLocationRecord
from app.security import create_access_token


@pytest.fixture
def company_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-that-is-long-enough-for-tests")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, expire_on_commit=False)

    with testing_session_local() as session:
        business_user = User(
            email="business@example.com",
            password_hash="unused",
            role="company",
            is_email_verified=True,
        )
        customer = User(
            email="customer@example.com",
            password_hash="unused",
            is_email_verified=True,
        )
        other_user = User(
            email="other-business@example.com",
            password_hash="unused",
            role="company",
            is_email_verified=True,
        )
        session.add_all([business_user, customer, other_user])
        session.flush()
        company = Company(
            auth_id=business_user.id,
            company_name="Business One",
            authorization_id="BIZ-001",
            role="supplier",
        )
        other_company = Company(
            auth_id=other_user.id,
            company_name="Business Two",
            role="supplier",
        )
        session.add_all([company, other_company])
        session.flush()
        business_user.company_id = company.id
        session.add(
            Driver(
                company_id=company.id,
                name="Assigned Driver",
                phone="123",
                email="driver@example.com",
            )
        )
        own_gas_order = GasOrder(
            user_id=customer.id,
            supplier_id=company.id,
            bottle="12.5kg",
            color=0,
            quantity=1,
            time="ASAP",
            destination="Customer address",
            status="in_progress",
            payment_method="cash",
            price=2500,
        )
        other_gas_order = GasOrder(
            user_id=customer.id,
            supplier_id=other_company.id,
            bottle="6kg",
            color=0,
            quantity=1,
            time="ASAP",
            destination="Other address",
            status="pending",
            payment_method="cash",
            price=1200,
        )
        own_errand = ErrantOrder(
            title="Business errand",
            fee=500,
            location="Office",
            time="ASAP",
            user_name="Customer",
            status="completed",
            tel="123",
            user_id=customer.id,
            company_id=company.id,
        )
        other_errand = ErrantOrder(
            title="Other business errand",
            fee=100,
            location="Other office",
            time="ASAP",
            user_name="Customer",
            status="pending",
            tel="123",
            user_id=customer.id,
            company_id=other_company.id,
        )
        session.add_all([own_gas_order, other_gas_order, own_errand, other_errand])
        session.commit()
        business_user_id = business_user.id
        customer_id = customer.id
        company_id = company.id
        other_gas_order_id = other_gas_order.id
        other_company_id = other_company.id

    def override_get_db():
        with testing_session_local() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.state.testing_session_local = testing_session_local
    token, _ = create_access_token(business_user_id)
    with TestClient(app) as test_client:
        test_client.headers["Authorization"] = f"Bearer {token}"
        test_client.headers["X-Test-Customer-ID"] = customer_id
        test_client.headers["X-Test-Company-ID"] = company_id
        test_client.headers["X-Test-Other-Delivery-ID"] = other_gas_order_id
        test_client.headers["X-Test-Other-Company-ID"] = other_company_id
        yield test_client

    app.dependency_overrides.clear()
    del app.state.testing_session_local
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_company_overview_returns_only_linked_business_data(
    company_client: TestClient,
) -> None:
    response = company_client.get("/companies/me/overview")

    assert response.status_code == 200, response.text
    overview = response.json()
    assert overview["company"]["company_name"] == "Business One"
    assert overview["company"]["authorization_id"] == "BIZ-001"
    assert [driver["name"] for driver in overview["drivers"]] == ["Assigned Driver"]
    assert len(overview["gas_orders"]) == 1
    assert len(overview["errands"]) == 1
    assert overview["gas_orders"][0]["created_at"]
    assert overview["errands"][0]["created_at"]

    updated = company_client.patch(
        "/companies/me",
        json={"company_name": "Updated Business", "authorization_id": "BIZ-002"},
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["company_name"] == "Updated Business"
    assert updated.json()["authorization_id"] == "BIZ-002"
    assert company_client.get("/companies/me/overview").json()["company"][
        "company_name"
    ] == "Updated Business"


def test_non_company_account_cannot_read_business_overview(
    company_client: TestClient,
) -> None:
    customer_token, _ = create_access_token(company_client.headers["X-Test-Customer-ID"])
    company_client.headers["Authorization"] = f"Bearer {customer_token}"

    response = company_client.get("/companies/me/overview")

    assert response.status_code == 404


def test_company_can_read_location_for_its_own_order(
    company_client: TestClient,
) -> None:
    order_id = company_client.get("/companies/me/overview").json()["gas_orders"][0]["id"]
    with app.state.testing_session_local() as session:
        other_order_id = company_client.headers["X-Test-Other-Delivery-ID"]
        session.add_all(
            [
                Delivery(delivery_id=order_id),
                Delivery(delivery_id=other_order_id),
                DeliveryLocationRecord(
                    delivery_id=order_id,
                    lat=5.6037,
                    lng=-0.187,
                ),
                DeliveryLocationRecord(
                    delivery_id=other_order_id,
                    lat=6.1,
                    lng=-0.3,
                ),
            ]
        )
        session.commit()

    response = company_client.get(f"/delivery/{order_id}/location")
    other_response = company_client.get(
        f"/delivery/{company_client.headers['X-Test-Other-Delivery-ID']}/location"
    )

    assert response.status_code == 200, response.text
    assert response.json()["lat"] == 5.6037
    assert other_response.status_code == 404


def test_business_users_see_and_track_orders_they_place(
    company_client: TestClient,
) -> None:
    gas_order = company_client.post(
        "/gas-orders",
        json={
            "bottle": "12.5kg",
            "color": 0,
            "quantity": 1,
            "time": "ASAP",
            "destination": "Business office",
            "status": "in_progress",
            "paymentMethod": "cash",
            "price": 2500,
            "supplier_id": company_client.headers["X-Test-Other-Company-ID"],
        },
    )
    errand = company_client.post(
        "/errants",
        json={
            "title": "Business supplies",
            "fee": 100,
            "location": "Business office",
            "time": "ASAP",
            "userName": "Business user",
            "status": "pending",
            "tel": "123",
            "items": [{"name": "Paper", "price": 100, "quantity": 1}],
        },
    )

    assert gas_order.status_code == 201, gas_order.text
    assert errand.status_code == 201, errand.text
    overview = company_client.get("/companies/me/overview").json()
    assert gas_order.json()["id"] in {
        order["id"] for order in overview["gas_orders"]
    }
    assert errand.json()["id"] in {order["id"] for order in overview["errands"]}
    assert errand.json()["company_id"] == company_client.headers["X-Test-Company-ID"]
