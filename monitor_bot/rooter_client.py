
import os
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
    ):
        raise ValueError("Only HTTPS shop.rooter.gg product URLs are allowed")

    return product_url


async def inspect_product(product_url):
    validate_product_url(product_url)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()

        try:
            response = await page.goto(
                product_url,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            await page.wait_for_timeout(3000)
            
            # Read-only inspection of visible product options.
            option_data = await page.evaluate(
                """() => {
                    const visible = el => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                            && s.display !== 'none'
                            && s.visibility !== 'hidden';
                    };

                    return [...document.querySelectorAll(
                        'button, [role="button"], input, label, '
                        '[role="radio"], [role="option"]'
                    )]
                    .filter(visible)
                    .map(el => ({
                        tag: el.tagName,
                        text: (el.innerText || el.value || '')
                            .trim().replace(/\\s+/g, ' ').slice(0, 140),
                        aria: el.getAttribute('aria-label') || '',
                        role: el.getAttribute('role') || '',
                        disabled: Boolean(el.disabled)
                            || el.getAttribute('aria-disabled') === 'true'
                    }))
                    .filter(x => x.text || x.aria)
                    .slice(0, 150);
                }"""
            )
"""


            page_data = await page.evaluate(
                """() => {
                    const clean = el =>
                        (el.innerText || el.value || '')
                        .trim().replace(/\\s+/g, ' ').slice(0, 180);

                    const controls = [
                        ...document.querySelectorAll(
                            'button, [role="button"], input, select, option'
                        )
                    ]
                    .filter(el => {
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none'
                            && style.visibility !== 'hidden'
                            && rect.width > 0
                            && rect.height > 0;
                    })
                    .map(el => ({
                        tag: el.tagName,
                        text: clean(el),
                        aria: el.getAttribute('aria-label') || '',
                        disabled: Boolean(el.disabled)
                            || el.getAttribute('aria-disabled') === 'true'
                    }))
                    .filter(x => x.text || x.aria)
                    .slice(0, 100);

                    return {
                        bodyText: (document.body.innerText || '')
                            .replace(/\\n{3,}/g, '\\n\\n')
                            .slice(0, 10000),
                        controls
                    };
                }"""
            )

            return {
                "status": response.status if response else None,
                "title": await page.title(),
                "url": page.url,
                "body_text": page_data["bodyText"],
                "controls": page_data["controls"],
                "options": option_data,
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
                })).filter(a => a.text && a.href)
                .slice(0, 60)"""
            )

            return {
                "status": response.status if response else None,
                "title": await page.title(),
                "url": page.url,
                "products": products,
            }

        finally:
            await browser.close()
