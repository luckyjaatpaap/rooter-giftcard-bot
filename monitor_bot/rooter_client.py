
import os
from pathlib import Path

from playwright.async_api import async_playwright


async def inspect_rooter():
    base_url = os.getenv(
        "ROOTER_BASE_URL",
        "https://shop.rooter.gg",
    ).rstrip("/")

    state_path = Path(
        os.getenv(
            "ROOTER_STORAGE_STATE_PATH",
            "rooter_login_state.json",
        )
    )

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)

        context_options = {}
        if state_path.is_file():
            context_options["storage_state"] = str(state_path)

        context = await browser.new_context(**context_options)
        page = await context.new_page()

        try:
            response = await page.goto(
                base_url,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            await page.wait_for_timeout(3000)

            title = await page.title()
            url = page.url

            # Inspect visible controls without clicking purchase buttons.
            controls = await page.locator(
                "input:visible, button:visible, "
                "[role='button']:visible, a:visible"
            ).evaluate_all(
                """elements => elements.slice(0, 60).map(el => ({
                    tag: el.tagName,
                    text: (el.innerText || el.value || '')
                        .trim().replace(/\\s+/g, ' ').slice(0, 100),
                    placeholder: el.getAttribute('placeholder') || '',
                    ariaLabel: el.getAttribute('aria-label') || ''
                }))"""
            )

            return {
                "status": response.status if response else None,
                "title": title,
                "url": url,
                "controls": controls,
            }

        finally:
            await context.close()
            await browser.close()
