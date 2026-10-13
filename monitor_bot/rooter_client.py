import os
import re
from urllib.parse import urlparse
from pathlib import Path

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
    """Extract rupee amounts without guessing which amount is payable."""
    matches = re.findall(
        r"(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)",
        text,
        flags=re.IGNORECASE,
    )
    return [value.replace(",", "") for value in matches]


def classify_stock(body_text, controls):
    """
    Conservative classification:
    visible purchase button alone is not proof of stock.
    """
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

    # Explicit unavailable evidence takes priority.
    if any(re.search(pattern, combined) for pattern in out_patterns):
        return "OUT OF STOCK", "Explicit unavailable wording found"

    # Do not treat generic Pay/Buy buttons as stock evidence.
    if any(re.search(pattern, combined) for pattern in in_patterns):
        return "IN STOCK", "Explicit availability wording found"

    return "UNKNOWN", "No reliable stock indicator found"


async def inspect_product(product_url):
    validate_product_url(product_url)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        # Optional saved session. Do not commit this file to GitHub.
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
                        .trim().replace(/\\\\s+/g, ' ')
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
                    }))
                    .filter(x => x.text || x.aria)
                    .slice(0, 200);

                    return {
                        bodyText: (document.body.innerText || '')
                            .replace(/\\\\n{3,}/g, '\\\\n\\\\n')
                            .slice(0, 12000),
                        controls
                    };
                }"""
            )
            
            diagnostic = await page.evaluate(
                """() => {
                    const visible = el => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                            && s.display !== 'none'
                            && s.visibility !== 'hidden';
                    };

                    return [...document.querySelectorAll(
                        'label, button, [role="button"], '
                        + '[role="radio"], [role="option"]'
                    )]
                    .filter(visible)
                    .map(el => {
                        const r = el.getBoundingClientRect();
                        return {
                            tag: el.tagName,
                            role: el.getAttribute('role') || '',
                            text: (el.innerText || '')
                                .trim().replace(/\\s+/g, ' ')
                                .slice(0, 220),
                            disabled: Boolean(el.disabled)
                                || el.getAttribute('aria-disabled') === 'true',
                            className: String(el.className || '').slice(0, 160),
                            bounds: {
                                x: Math.round(r.x),
                                y: Math.round(r.y),
                                width: Math.round(r.width),
                                height: Math.round(r.height)
                            }
                        };
                    }).slice(0, 100);
                }"""
            )
            print("ROOTER DOM DIAGNOSTIC:", diagnostic)


            controls = page_data["controls"]
            body_text = page_data["bodyText"]

            # Keep raw option labels. Price fields are clues, not
            # guaranteed payable/list-price semantics.
            options = []
            seen = set()

            for control in controls:
                label = (control.get("text") or control.get("aria") or "").strip()
                print(
                "OPTION DEBUG:",
                repr(label),
                "TAG:",
                control.get("tag"),
                            )

                if not label:
                    continue

                prices = parse_price(label)

                            lower_label = label.lower()

            # Ignore promotional and payment-related labels
            if any(word in lower_label for word in (
                "rooter credits",
                "save ₹",
                "sign up",
                "create wallet",
                "pay ₹",
                "apply offer",
                "view all",
                "detailed bill",
                "cashback",
            )):
                continue

            # Keep actual product/denomination labels
            looks_like_option = (
                bool(re.search(
                    r"\b\d[\d,]*(?:\.\d+)?\s*"
                    r"(?:uc|diamonds?|coins?|"
                    r"days?|weeks?|months?)\b",
                    lower_label,
                ))
                or any(word in lower_label for word in (
                    "gift card",
                    "gift voucher",
                    "membership",
                    "subscription",
                    "wallet",
                ))
            )

            if not looks_like_option:
                continue
                    
                key = (control["tag"], label)
                if key in seen:
                    continue
                seen.add(key)

                options.append({
                    "label": label,
                    "prices_found": prices,
                    "tag": control["tag"],
                    "disabled": control["disabled"],
                    "stock_status": (
                        "OUT OF STOCK"
                        if re.search(
                            r"\bout of stock\b|\bsold out\b",
                            label,
                            re.IGNORECASE,
                        )
                        else "AVAILABLE"
                        if prices
                        else "UNKNOWN"
                    ),
                    "price_semantics": (
                        "unclassified: inspect label before deciding "
                        "listed price vs payable price"
                    ),
                })

            stock_status, stock_reason = classify_stock(
                body_text, controls
            )

            # Only report a balance when the page explicitly contains
            # a balance-labelled amount. This is still not proof that
            # the user is authenticated; session verification is separate.
            wallet_matches = re.findall(
                r"(?:wallet balance|available balance|my balance)"
                r"\s*[:\-]?\s*₹\s*([0-9,]+(?:\.[0-9]+)?)",
                body_text,
                flags=re.IGNORECASE,
            )
            wallet_balance = (
                wallet_matches[0].replace(",", "")
                if wallet_matches else None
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
                    "Balance-labelled amount found; authentication "
                    "must still be verified."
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
                        .trim().replace(/\\\\s+/g, ' ').slice(0, 160),
                    href: a.href
                })).filter(a =>
                    a.text &&
                    a.href.startsWith('https://shop.rooter.gg/product/')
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
