from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from monitor_bot.core.database import AppSetting, CatalogProduct

MIN_MARGIN_PERCENT = 0.0
MAX_MARGIN_PERCENT = 50.0


def validate_margin(percent: float) -> float:
    val = round(float(percent), 2)
    if val < MIN_MARGIN_PERCENT or val > MAX_MARGIN_PERCENT:
        raise ValueError(
            f"Margin must be between {MIN_MARGIN_PERCENT}% and {MAX_MARGIN_PERCENT}%."
        )
    return val


def calculate_customer_price(
    rooter_payable_price: float,
    margin_percent: float,
) -> tuple[float, float]:
    """
    Exact flexible margin formula:
      customer_price = rooter_payable_price + (rooter_payable_price * margin_percent / 100)
      net_profit     = customer_price - rooter_payable_price
    """
    base = round(float(rooter_payable_price), 2)
    margin = max(0.0, float(margin_percent))
    customer_price = round(base * (1.0 + (margin / 100.0)), 2)
    net_profit = round(customer_price - base, 2)
    return customer_price, net_profit


async def get_global_margin(session: AsyncSession) -> float:
    row = await session.get(AppSetting, "global_margin_percent")
    if row is None:
        return 0.0
    try:
        return round(float(row.value), 2)
    except ValueError:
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
        return round(float(product_margin_override), 2)
    return await get_global_margin(session)
