
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright


ALLOWED_HOST = "shop.rooter.gg"


def validate_product_url(product_url):
    parsed = urlparse(product_url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_HOST
        or parsed.username
        or parsed.password
        or not parsed.path.startswith("/product/")
    ):
        raise ValueError(
            "Only HTTPS shop.rooter.gg/product/ URLs are allowed."
        )

    return product_url


def parse_price(text):
    matches = re.findall(
        r"(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)",
        text or "",
        flags=re.IGNORECASE,
    )
    return [value.replace(",", "") for value in matches]


def classify_stock(body_text, controls):
    text = (body_text or "").lower()
    control_text = " ".join(
        f"{item.get('text', '')} {item.get('aria', '')}"
        for item in controls
    ).lower()
    combined = f"{text}\n{control_text}"

    out_patterns = [
        r"\bout of stock\b",
        r"\bsold out\b",
        r"\bcurrently unavailable\b",
        r"\btemporarily unavailable\b",
    ]

    in_patterns = [
        r"\bin stock\b",
        r"\bavailable now\b",
        r"\bavailable for purchase\b",
    ]

    if any(re.search(p, combined) for p in out_patterns):
        return "OUT OF STOCK", "Explicit unavailable wording found"

    if any(re.search(p, combined) for p in in_patterns):
        return "IN STOCK", "Explicit availability wording found"

    return "UNKNOWN", "No reliable stock indicator found"


def is_product_option(label):
    lower = label.lower()

    # Exclude payment, promotional and navigation controls.
    excluded = (
        "rooter credits",
        "save ₹",
        "sign up",
        "create wallet",
        "pay ₹",
        "apply offer",
        "view all",
        "detailed bill",
        "cashback",
        "joining credits",
        "switch to local site",
        "stay on this site",
    )
    if any(word in lower for word in excluded):
        return False

    # Game currencies, memberships and timed packages.
    if re.search(
        r"\b\d[\d,]*(?:\.\d+)?\s*"
        r"(?:uc|diamonds?|coins?|days?|weeks?|months?)\b",
        lower,
    ):
        return True

    # Gift cards and subscriptions can have different label formats.
    return any(
        word in lower
        for word in (
            "gift card",
            "gift voucher",
            "membership",
            "subscription",
        )
    )


async def inspect_product(product_url):
    validate_product_url(product_url)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        storage_path = os.getenv(
            "ROOTER_STORAGE_STATE_PATH", ""
        ).strip()

        context_args = {}
        if storage_path and Path(storage_path).is_file():
            context_args["storage_state"] = storage_path

        context = await browser.new_context(**context_args)
        page = await context.new_page()

        try:
            response = await page.goto(
                product_url,
                wait_until="domcontentloaded",
                timeout=60000,
            )
            await page.wait_for_timeout(3000)

            page_data = await page.evaluate(
                """() => {
                    const visible = el => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                            && s.display !== 'none'
                            && s.visibility !== 'hidden'
                            && s.opacity !== '0';
                    };

                    const clean = el =>
                        (el.innerText || el.value || '')
                        .trim().replace(/\\s+/g, ' ')
                        .slice(0, 220);

                    const elements = [
                        ...document.querySelectorAll(
                            'button, [role="button"], input, select, '
                            + 'option, label, [role="radio"], '
                            + '[role="option"]'
                        )
                    ].filter(visible);

                    const controls = elements.map(el => ({
                        tag: el.tagName,
                        text: clean(el),
                        aria: el.getAttribute('aria-label') || '',
                        role: el.getAttribute('role') || '',
                        disabled: Boolean(el.disabled)
                            || el.getAttribute('aria-disabled') === 'true'
                    })).filter(x => x.text || x.aria).slice(0, 200);

                    return {
                        bodyText: (document.body.innerText || '')
                            .replace(/\\n{3,}/g, '\\n\\n')
                            .slice(0, 12000),
                        controls
                    };
                }"""
            )
            
            diagnostic = await page.locator("label:visible").evaluate_all("""
                els => els.map(el => ({
                    text: (el.innerText || el.textContent || "").trim(),
                    className: el.className
                })).filter(x => /UC|diamonds|gift card|membership/i.test(x.text))
            """)
            print("ROOTER DENOMINATION LABELS:", diagnostic)
            print("ROOTER OPTIONS COUNT:", len(options))
            print("ROOTER OPTIONS DEBUG:", options)


            controls = page_data["controls"]
            body_text = page_data["bodyText"]

            # Parse only likely denomination/product labels.
            
            options = []
            seen = set()

            for control in controls:
                label = (
                    control.get("text") or control.get("aria") or ""
                ).strip()

                if not label or not is_product_option(label):
                    continue

                key = (control["tag"], label)
                if key in seen:
                    continue
                seen.add(key)

                # Parse denomination separately from its prices
                denomination_match = re.search(
                    r"(\d[\d,]*(?:\.\d+)?)\s*"
                    r"(UC|diamonds?|coins?|days?|weeks?|months?)",
                    label,
                    re.IGNORECASE,
                )

                if not denomination_match:
                    continue

                # Remove denomination text before price extraction
                prices = parse_price(label)

                payable_price = None
                original_price = None

                if len(prices) >= 2:
                    payable_price = prices[0]
                    original_price = prices[1]
                elif len(prices) == 1:
                    payable_price = prices[0]

                if re.search(
                    r"\bout of stock\b|\bsold out\b",
                    label,
                    re.IGNORECASE,
                ):
                    option_stock = "OUT OF STOCK"
                elif payable_price is not None:
                    option_stock = "PRICE LISTED - VERIFY"
                else:
                    option_stock = "UNKNOWN"

                options.append({
                    "label": label,
                    "denomination": denomination_match.group(0),
                    "prices_found": prices,
                    "payable_price_candidate": payable_price,
                    "original_price_candidate": original_price,
                    "tag": control["tag"],
                    "disabled": control["disabled"],
                    "stock_status": option_stock,
                    "price_semantics": (
                        "Candidates only; verify against DOM price styling."
                    ),
                })


            # Page-wide stock remains conservative.
            stock_status, stock_reason = classify_stock(
                body_text, controls
            )

            # Do not mistake cashback/discounts for wallet balance.
            wallet_matches = re.findall(
                r"(?:wallet balance|available balance|my balance)"
                r"\s*[:\-]?\s*₹\s*([0-9,]+(?:\.[0-9]+)?)",
                body_text,
                flags=re.IGNORECASE,
            )

            wallet_balance = (
                wallet_matches[0].replace(",", "")
                if wallet_matches
                else None
            )

            return {
                "status": response.status if response else None,
                "title": await page.title(),
                "url": page.url,
                "body_text": body_text,
                "controls": controls,
                "options": options,
                "stock_status": stock_status,
                "stock_reason": stock_reason,
                "wallet_balance": wallet_balance,
                "wallet_note": (
                    "Balance-labelled amount detected; login "
                    "and authenticated session still need verification."
                    if wallet_balance is not None
                    else "Not detected. No balance is being assumed."
                ),
            }

        finally:
            await context.close()
            await browser.close()


async def inspect_rooter():
    base_url = os.getenv(
        "ROOTER_BASE_URL",
        "https://shop.rooter.gg",
    ).rstrip("/")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        try:
            response = await page.goto(
                base_url,
                wait_until="domcontentloaded",
                timeout=60000,
            )
            await page.wait_for_timeout(3000)

            products = await page.locator("a:visible").evaluate_all(
                """els => els.map(a => ({
                    text: (a.innerText || '')
                        .trim().replace(/\\s+/g, ' ').slice(0, 160),
                    href: a.href
                })).filter(a =>
                    a.text &&
                    a.href.startsWith(
                        'https://shop.rooter.gg/product/'
                    )
                ).slice(0, 100)"""
            )

            return {
                "status": response.status if response else None,
                "title": await page.title(),
                "url": page.url,
                "products": products,
            }

        finally:
            await browser.close()
