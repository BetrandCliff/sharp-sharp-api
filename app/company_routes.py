from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.auth_routes import get_current_user
from app.auth_schemas import ProfileResponse
from app.database import get_db
from app.domain_models import Company, Driver, ErrantOrder, GasOrder, Profile, User
from app.domain_schemas import (
    CompanyDashboardResponse,
    CompanyProfileUpdate,
    CompanyResponse,
    DriverResponse,
    ErrantResponse,
    GasOrderResponse,
)

router = APIRouter(prefix="/companies/me", tags=["companies"])


def _current_company(user: User, db: Session) -> Company:
    if user.role != "company":
        raise HTTPException(status_code=404, detail="Business profile not found")
    company = (
        db.get(Company, user.company_id)
        if user.company_id
        else db.scalar(select(Company).where(Company.auth_id == user.id))
    )
    if company is None:
        raise HTTPException(status_code=404, detail="Business profile not found")
    return company


@router.get("/overview", response_model=CompanyDashboardResponse)
def get_company_overview(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> CompanyDashboardResponse:
    company = _current_company(user, db)
    profile = db.get(Profile, user.id)
    company_user_ids = select(User.id).where(
        User.company_id == company.id
    )
    drivers = db.scalars(
        select(Driver)
        .where(Driver.company_id == company.id)
        .order_by(Driver.name)
    ).all()
    gas_orders = db.scalars(
        select(GasOrder)
        .where(
            (GasOrder.supplier_id == company.id)
            | GasOrder.user_id.in_(company_user_ids)
        )
        .order_by(GasOrder.created_at.desc())
    ).all()
    errands = db.scalars(
        select(ErrantOrder)
        .options(selectinload(ErrantOrder.items))
        .where(
            (ErrantOrder.company_id == company.id)
            | ErrantOrder.user_id.in_(company_user_ids)
        )
        .order_by(ErrantOrder.created_at.desc())
    ).all()

    return CompanyDashboardResponse(
        company=CompanyResponse.model_validate(company),
        contact=ProfileResponse.model_validate(profile) if profile else None,
        drivers=[
            DriverResponse.model_validate(driver).model_copy(
                update={"company_role": company.role}
            )
            for driver in drivers
        ],
        gas_orders=[GasOrderResponse.model_validate(order) for order in gas_orders],
        errands=[ErrantResponse.model_validate(order) for order in errands],
    )


@router.patch("", response_model=CompanyResponse)
def update_company_profile(
    request: CompanyProfileUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Company:
    company = _current_company(user, db)
    changes = request.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="No business details were provided")

    if "company_name" in changes:
        company_name = (changes["company_name"] or "").strip()
        if not company_name:
            raise HTTPException(status_code=422, detail="Company name cannot be empty")
        company.company_name = company_name
    if "authorization_id" in changes:
        company.authorization_id = (changes["authorization_id"] or "").strip() or None

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="That business authorization ID is already in use",
        ) from exc
    db.refresh(company)
    return company
