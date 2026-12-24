BUSINESS_PLANS = (
    {
        "key": "free",
        "name": "Free",
        "monthly_price": 0,
        "currency": "XAF",
        "features": ["Standard bookings", "Delivery history"],
    },
    {
        "key": "starter",
        "name": "Starter",
        "monthly_price": 10_000,
        "currency": "XAF",
        "features": ["Reporting", "Priority support"],
    },
    {
        "key": "pro",
        "name": "Pro",
        "monthly_price": 25_000,
        "currency": "XAF",
        "features": ["Multiple staff", "Analytics", "Invoicing"],
    },
    {
        "key": "enterprise",
        "name": "Enterprise",
        "monthly_price": None,
        "currency": "XAF",
        "features": ["Negotiated volume pricing", "Contracts", "API integration"],
    },
)

BUSINESS_PLAN_KEYS = frozenset(plan["key"] for plan in BUSINESS_PLANS)
