from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from monitor_bot.core.database import AppSetting, CatalogProduct

MIN_MARGIN_PERCENT = Decimal("0.00")
MAX_MARGIN_PERCENT = Decimal("50.00")
TWO_DP = Decimal("0.01")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def validate_margin(percent: float) -> float:
    val = _q2(Decimal(str(percent)))
    if val < MIN_MARGIN_PERCENT or val > MAX_MARGIN_PERCENT:
        raise ValueError(
            f"Margin must be between {MIN_MARGIN_PERCENT}% and {MAX_MARGIN_PERCENT}%."
        )
    return float(val)


def calculate_customer_price(
    rooter_payable_price: float,
    margin_percent: float,
) -> tuple[float, float]:
    """
    Exact Decimal formula matching NestJS decimal.js (ROUND_HALF_UP):
      customer_price = quantize(base * (1 + margin / 100), 0.01)
      net_profit     = quantize(customer_price - base, 0.01)
    """
    base = _q2(Decimal(str(rooter_payable_price)))
    margin = max(Decimal("0"), Decimal(str(margin_percent)))
    customer_price = _q2(base * (Decimal("1") + (margin / Decimal("100"))))
    net_profit = _q2(customer_price - base)
    return float(customer_price), float(net_profit)


def calculate_net_profit(
    customer_price: float,
    rooter_payable_price: float,
) -> float:
    """Exact Decimal profit calculation when live Rooter cost differs slightly from cached cost."""
    cust = _q2(Decimal(str(customer_price)))
    cost = _q2(Decimal(str(rooter_payable_price)))
    return float(_q2(cust - cost))


async def get_global_margin(session: AsyncSession) -> float:
    row = await session.get(AppSetting, "global_margin_percent")
    if row is None:
        return 0.0
    try:
        return float(_q2(Decimal(str(row.value))))
    except Exception:
        return 0.0


async def set_global_margin(session: AsyncSession, percent: float) -> float:
    clean = validate_margin(percent)
    row = await session.get(AppSetting, "global_margin_percent")
    if row is None:
        session.add(AppSetting(key="global_margin_percent", value=str(clean)))
    else:
        row.value = str(clean)
    await session.commit()
    return clean


async def set_product_margin(
    session: AsyncSession,
    keyword: str,
    percent: Optional[float],
) -> Optional[CatalogProduct]:
    result = await session.execute(
        select(CatalogProduct).where(CatalogProduct.keyword == keyword.strip().lower())
    )
    product = result.scalar_one_or_none()
    if product is None:
        return None

    if percent is None:
        product.margin_percent_override = None
    else:
        product.margin_percent_override = validate_margin(percent)

    await session.commit()
    return product


async def resolve_effective_margin(
    session: AsyncSession,
    product_margin_override: Optional[float],
) -> float:
    if product_margin_override is not None:
        return float(_q2(Decimal(str(product_margin_override))))
    return await get_global_margin(session)
