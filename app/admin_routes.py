from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.admin_schemas import (
    AdminBusinessCreate,
    BusinessUserCreate,
    CompanyCreate,
    CompanyPlanUpdate,
    DriverCreate,
)
from app.auth_routes import get_current_user
from app.auth_schemas import ProfileResponse
from app.business_plans import BUSINESS_PLANS
from app.database import get_db
from app.domain_models import (
    Activity,
    Company,
    Conversation,
    Driver,
    ErrantOrder,
    GasOrder,
    Payment,
    Profile,
    User,
)
from app.domain_schemas import (
    AdminBusinessUserResponse,
    AdminClientResponse,
    AdminCompanyResponse,
    AdminOrderResponse,
    AdminPaymentResponse,
    BusinessPlanResponse,
    CompanyResponse,
    DriverResponse,
    ErrantItemResponse,
)
from app.security import hash_password

router = APIRouter(prefix="/admin", tags=["administration"])


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def _business_user_response(user: User, db: Session) -> AdminBusinessUserResponse:
    profile = db.get(Profile, user.id)
    return AdminBusinessUserResponse(
        id=user.id,
        email=user.email,
        user_name=(profile.user_name.strip() if profile else "") or user.email,
        phone=profile.phone if profile else None,
        role=user.role,
        is_email_verified=user.is_email_verified,
        created_at=user.created_at,
    )


def _company_admin_response(company: Company, db: Session) -> AdminCompanyResponse:
    accounts = list(
        db.scalars(
            select(User)
            .where(or_(User.company_id == company.id, User.id == company.auth_id))
            .order_by(User.created_at)
        ).all()
    )
    owner = next((account for account in accounts if account.id == company.auth_id), None)
    owner_profile = db.get(Profile, owner.id) if owner else None
    return AdminCompanyResponse(
        id=company.id,
        company_name=company.company_name,
        authorization_id=company.authorization_id,
        role=company.role,
        plan=company.plan,
        auth_user_id=company.auth_id,
        account_email=owner.email if owner else None,
        account_name=(
            (owner_profile.user_name.strip() if owner_profile else "")
            if owner
            else ""
        ),
        account_phone=owner_profile.phone if owner_profile else None,
        user_count=len(accounts),
        created_at=company.created_at,
        users=[_business_user_response(account, db) for account in accounts],
    )


@router.get("/business-plans", response_model=list[BusinessPlanResponse])
def list_business_plans(
    admin: User = Depends(require_admin),
) -> list[dict[str, object]]:
    return list(BUSINESS_PLANS)


@router.post("/companies", response_model=CompanyResponse, status_code=status.HTTP_201_CREATED)
def create_company(
    request: CompanyCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Company:
    account = (
        db.get(User, request.auth_user_id)
        if request.auth_user_id is not None
        else None
    )
    if request.auth_user_id is not None and account is None:
        raise HTTPException(status_code=404, detail="Company account not found")
    if account is not None:
        if account.role not in {"client", "company"}:
            raise HTTPException(status_code=409, detail="Account cannot be linked to a business")
        if account.company_id is not None:
            raise HTTPException(status_code=409, detail="Account is already linked to a business")
    company = Company(
        company_name=request.company_name.strip(),
        role=request.role,
        authorization_id=request.authorization_id,
        plan=request.plan,
    )
    db.add(company)
    db.flush()
    if account is not None:
        company.auth_id = account.id
        account.role = "company"
        account.company_id = company.id
    db.commit()
    db.refresh(company)
    return company


@router.post(
    "/companies/accounts",
    response_model=AdminCompanyResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_business_account(
    request: AdminBusinessCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminCompanyResponse:
    email = str(request.email).lower()
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(status_code=409, detail="An account with this email already exists")

    company = Company(
        company_name=request.company_name.strip(),
        authorization_id=request.authorization_id,
        plan=request.plan,
    )
    db.add(company)
    db.flush()
    account = User(
        email=email,
        password_hash=hash_password(request.password),
        role="company",
        company_id=company.id,
        is_email_verified=True,
    )
    db.add(account)
    db.flush()
    db.add(
        Profile(
            user_id=account.id,
            email=email,
            user_name=request.user_name.strip(),
            phone=request.phone,
        )
    )
    company.auth_id = account.id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="The business authorization ID or email is already in use",
        ) from exc
    db.refresh(company)
    return _company_admin_response(company, db)


@router.get("/companies", response_model=list[AdminCompanyResponse])
def list_companies(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[Company]:
    companies = db.scalars(select(Company).order_by(Company.company_name)).all()
    return [_company_admin_response(company, db) for company in companies]


@router.patch("/companies/{company_id}", response_model=AdminCompanyResponse)
def update_company_plan(
    company_id: str,
    request: CompanyPlanUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminCompanyResponse:
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    company.plan = request.plan
    db.commit()
    db.refresh(company)
    return _company_admin_response(company, db)


@router.post(
    "/companies/{company_id}/users",
    response_model=AdminBusinessUserResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_business_user(
    company_id: str,
    request: BusinessUserCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminBusinessUserResponse:
    company = db.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    email = str(request.email).lower()
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(status_code=409, detail="An account with this email already exists")

    account = User(
        email=email,
        password_hash=hash_password(request.password),
        role="company",
        company_id=company.id,
        is_email_verified=True,
    )
    db.add(account)
    db.flush()
    db.add(
        Profile(
            user_id=account.id,
            email=email,
            user_name=request.user_name.strip(),
            phone=request.phone,
        )
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists",
        ) from exc
    db.refresh(account)
    return _business_user_response(account, db)


@router.get("/clients", response_model=list[AdminClientResponse])
def list_clients(
    search: str | None = Query(default=None, max_length=160),
    limit: int = Query(default=500, ge=1, le=1000),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[AdminClientResponse]:
    query = (
        select(User, Profile, Company)
        .outerjoin(Profile, Profile.user_id == User.id)
        .outerjoin(Company, Company.id == User.company_id)
        .where(User.role.in_(("client", "company")))
        .order_by(User.created_at.desc())
        .limit(limit)
    )
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        query = query.where(
            or_(
                User.email.ilike(pattern),
                Profile.user_name.ilike(pattern),
                Company.company_name.ilike(pattern),
            )
        )
    accounts = db.execute(query).all()
    return [
        AdminClientResponse(
            id=user.id,
            email=user.email,
            role=user.role,
            user_name=(profile.user_name.strip() if profile else "") or user.email,
            phone=profile.phone if profile else None,
            is_email_verified=user.is_email_verified,
            company_id=company.id if company else user.company_id,
            company_name=company.company_name if company else None,
            created_at=user.created_at,
        )
        for user, profile, company in accounts
    ]


@router.get("/orders", response_model=list[AdminOrderResponse])
def list_all_orders(
    limit: int = Query(default=500, ge=1, le=1000),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[AdminOrderResponse]:
    gas_rows = db.execute(
        select(GasOrder, User, Profile, Company, Driver)
        .join(User, User.id == GasOrder.user_id)
        .outerjoin(Profile, Profile.user_id == User.id)
        .outerjoin(Company, Company.id == GasOrder.supplier_id)
        .outerjoin(Driver, Driver.id == GasOrder.driver_id)
        .order_by(GasOrder.created_at.desc())
        .limit(limit)
    ).all()
    errand_rows = db.execute(
        select(ErrantOrder, User, Profile, Company, Driver)
        .options(selectinload(ErrantOrder.items))
        .join(User, User.id == ErrantOrder.user_id)
        .outerjoin(Profile, Profile.user_id == User.id)
        .outerjoin(Company, Company.id == ErrantOrder.company_id)
        .outerjoin(Driver, Driver.id == ErrantOrder.driver_id)
        .order_by(ErrantOrder.created_at.desc())
        .limit(limit)
    ).all()

    orders = [
        AdminOrderResponse(
            id=order.id,
            order_type="gas",
            description=f"{order.bottle} × {order.quantity}",
            destination=order.destination,
            status=order.status,
            amount=float(order.price),
            customer_id=user.id,
            customer_name=(profile.user_name.strip() if profile else "") or user.email,
            customer_email=user.email,
            customer_phone=profile.phone if profile and profile.phone else "",
            company_id=company.id if company else None,
            company_name=company.company_name if company else None,
            driver_id=driver.id if driver else None,
            driver_name=driver.name if driver else None,
            driver_phone=driver.phone if driver else None,
            payment_method=order.payment_method,
            created_at=order.created_at,
            completed_at=order.completed_at,
        )
        for order, user, profile, company, driver in gas_rows
    ]
    orders.extend(
        AdminOrderResponse(
            id=order.id,
            order_type="errand",
            description=order.title,
            destination=order.location,
            status=order.status,
            amount=float(order.fee),
            customer_id=user.id,
            customer_name=(profile.user_name.strip() if profile else "") or user.email,
            customer_email=user.email,
            customer_phone=(profile.phone if profile and profile.phone else order.tel),
            company_id=company.id if company else None,
            company_name=company.company_name if company else None,
            driver_id=driver.id if driver else None,
            driver_name=driver.name if driver else None,
            driver_phone=driver.phone if driver else None,
            payment_method=None,
            created_at=order.created_at,
            completed_at=order.completed_at,
            items=[ErrantItemResponse.model_validate(item) for item in order.items],
        )
        for order, user, profile, company, driver in errand_rows
    )
    return sorted(orders, key=lambda order: order.created_at, reverse=True)[:limit]


@router.get("/payments", response_model=list[AdminPaymentResponse])
def list_all_payments(
    limit: int = Query(default=500, ge=1, le=1000),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[AdminPaymentResponse]:
    rows = db.execute(
        select(Payment, User, Profile)
        .join(User, User.id == Payment.user_id)
        .outerjoin(Profile, Profile.user_id == User.id)
        .order_by(Payment.created_at.desc())
        .limit(limit)
    ).all()
    return [
        AdminPaymentResponse(
            id=payment.id,
            user_id=user.id,
            client_name=(profile.user_name.strip() if profile else "") or user.email,
            client_email=user.email,
            order_id=payment.order_id,
            provider_payment_id=payment.provider_payment_id,
            amount=payment.amount,
            currency=payment.currency,
            status=payment.status,
            created_at=payment.created_at,
        )
        for payment, user, profile in rows
    ]


@router.post("/drivers", response_model=DriverResponse, status_code=status.HTTP_201_CREATED)
def create_driver(
    request: DriverCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Driver:
    if db.get(Company, request.company_id) is None:
        raise HTTPException(status_code=404, detail="Company not found")
    if request.auth_id is not None and db.get(User, request.auth_id) is None:
        raise HTTPException(status_code=404, detail="Driver account not found")
    if request.auth_id and db.scalar(select(Driver.id).where(Driver.auth_id == request.auth_id)):
        raise HTTPException(status_code=409, detail="Account already belongs to a driver")
    driver = Driver(
        auth_id=request.auth_id,
        company_id=request.company_id,
        name=request.name,
        phone=request.phone,
        email=str(request.email or ""),
    )
    if request.auth_id is not None:
        account = db.get(User, request.auth_id)
        account.role = "driver"
    db.add(driver)
    db.commit()
    db.refresh(driver)
    return driver


@router.get("/drivers", response_model=list[DriverResponse])
def list_drivers(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[Driver]:
    return list(db.scalars(select(Driver).order_by(Driver.name)).all())


@router.patch("/users/{user_id}/role")
def update_user_role(
    user_id: str,
    role: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, str]:
    if role not in {"client", "driver", "company", "admin"}:
        raise HTTPException(status_code=422, detail="Unsupported role")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    user.role = role
    db.commit()
    return {"user_id": user.id, "role": user.role}
