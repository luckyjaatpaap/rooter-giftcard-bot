import os
import re
import asyncio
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


def normalize_text(value):
    return re.sub(r"\s+", " ", value or "").strip()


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

    if any(re.search(pattern, combined) for pattern in out_patterns):
        return "OUT OF STOCK", "Explicit unavailable wording found"

    if any(re.search(pattern, combined) for pattern in in_patterns):
        return "IN STOCK", "Explicit availability wording found"

    return "UNKNOWN", "No reliable stock indicator found"


def is_product_option(label):
    text = normalize_text(label)
    lower = text.lower()

    excluded = (
        "rooter credits",
        "sign up",
        "create wallet",
        "apply offer",
        "view all",
        "detailed bill",
        "cashback",
        "joining credits",
        "switch to local site",
        "stay on this site",
        "voucher 10% off",
    )

    if any(word in lower for word in excluded):
        return False

    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|coins?)\b", lower):
        return True

    if re.search(r"\b(gift card|gift voucher|membership|subscription)\b", lower):
        return True

    if re.search(r"(?:₹|Rs\.?\s*)\s*[\d,]+", text, re.IGNORECASE):
        return any(word in lower for word in ("gift", "voucher", "recharge", "top-up", "top up"))

    return False


def make_option(label, tag="label", disabled=False):
    label = normalize_text(label)
    prices = parse_price(label)

    denomination_match = re.search(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|coins?|days?|weeks?|months?)\b",
        label,
        re.IGNORECASE,
    )

    denomination = denomination_match.group(0) if denomination_match else label
    lower = label.lower()

    if re.search(r"\bout of stock\b|\bsold out\b", lower):
        stock_status = "OUT OF STOCK"
    elif disabled:
        stock_status = "UNKNOWN"
    elif prices:
        stock_status = "PRICE LISTED - VERIFY"
    else:
        stock_status = "UNKNOWN"

    payable_candidate = prices[0] if len(prices) >= 1 else None
    original_candidate = prices[1] if len(prices) >= 2 else None

    return {
        "label": label,
        "denomination": denomination,
        "prices_found": prices,
        "payable_price_candidate": payable_candidate,
        "original_price_candidate": original_candidate,
        "tag": tag,
        "disabled": disabled,
        "stock_status": stock_status,
        "price_semantics": (
            "Candidate amounts only; original/payable price "
            "not yet verified from DOM styling."
        ),
    }


async def inspect_product(product_url):
    validate_product_url(product_url)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        storage_path = os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
        context_args = {}

        if storage_path and Path(storage_path).is_file():
            context_args["storage_state"] = storage_path

        context = await browser.new_context(**context_args)
        page = await context.new_page()

        try:
            response = await page.goto(product_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3000)

            page_data = await page.evaluate("""
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return (style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity) !== 0 && rect.width > 0 && rect.height > 0);
                    };

                    const selectors = ["button", '[role="button"]', "input", "select", "option", "label", '[role="radio"]', '[role="option"]'];
                    const controls = Array.from(document.querySelectorAll(selectors.join(",")))
                    .filter(visible).map(el => ({
                        tag: el.tagName.toLowerCase(),
                        text: (el.innerText || el.textContent || el.value || "").trim(),
                        aria: (el.getAttribute("aria-label") || el.getAttribute("title") || ""),
                        disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true")
                    }));

                    const labels = Array.from(document.querySelectorAll("label"))
                    .filter(visible).map(el => ({
                        text: (el.innerText || el.textContent || "").trim(),
                        className: (typeof el.className === "string" ? el.className : ""),
                        disabled: Boolean(el.closest('[aria-disabled="true"], [data-disabled="true"]'))
                    }));

                    return { bodyText: document.body ? document.body.innerText : "", controls, labels };
                }
            """)

            controls = page_data["controls"]
            body_text = page_data["bodyText"]
            labels = page_data["labels"]

            options = []
            seen = set()

            for item in labels:
                label = normalize_text(item.get("text", ""))
                if not label or not is_product_option(label): continue
                key = label.lower()
                if key in seen: continue
                seen.add(key)
                options.append(make_option(label=label, tag="label", disabled=item.get("disabled", False)))

            if not options:
                for control in controls:
                    label = normalize_text(control.get("text") or control.get("aria") or "")
                    if not label or not is_product_option(label): continue
                    key = label.lower()
                    if key in seen: continue
                    seen.add(key)
                    options.append(make_option(label=label, tag=control.get("tag", ""), disabled=control.get("disabled", False)))

            stock_status, stock_reason = classify_stock(body_text, controls)

            wallet_matches = re.findall(
                r"(?:wallet balance|available balance|my balance)\s*[:\-]?\s*₹\s*([0-9,]+(?:\.[0-9]+)?)",
                body_text, flags=re.IGNORECASE,
            )
            wallet_balance = (wallet_matches[0].replace(",", "") if wallet_matches else None)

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
                    "Balance-labelled amount detected; authenticated login status still needs verification."
                    if wallet_balance is not None else "Not detected. No balance is being assumed."
                ),
            }

        finally:
            await context.close()
            await browser.close()


async def inspect_rooter():
    base_url = os.getenv("ROOTER_BASE_URL", "https://shop.rooter.gg").rstrip("/")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        try:
            response = await page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3000)

            products = await page.locator("a:visible").evaluate_all("""
                links => links.map(a => ({
                    name: (a.innerText || a.getAttribute("aria-label") || "").trim(),
                    url: a.href
                })).filter(item => item.url.startsWith("https://shop.rooter.gg/product/"))
            """)

            unique_products = []
            seen_urls = set()

            for product in products:
                if product["url"] in seen_urls: continue
                seen_urls.add(product["url"])
                unique_products.append(product)

            return {
                "status": response.status if response else None,
                "title": await page.title(),
                "url": page.url,
                "products": unique_products,
            }
        finally:
            await browser.close()


async def perform_login(mobile_number, otp_future, storage_path, status_callback):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720}
        )
        page = await context.new_page()

        try:
            await status_callback("🔄 Opening Rooter website...")
            await page.goto("https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)

            # SCREENSHOT 1 (Optional: Uncomment below line if you want to see initial load)
            # await page.screenshot(path="debug_home.png")
            # await status_callback("📸 Website open ho gayi!", photo_path="debug_home.png")

            # 1. Handle location popup if exists (FIXED: Stronger Selector)
            try:
                await status_callback("🔍 Checking for location popup...")
                stay_btn = page.get_by_text("stay on this site", exact=False)
                await stay_btn.wait_for(state="visible", timeout=5000)
                await stay_btn.first.click()
                await status_callback("✅ Location popup removed!")
                await page.wait_for_timeout(2000)
            except Exception:
                pass

            )
            # 2. Click Profile Icon to open Login popup
            await status_callback("👤 Clicking profile icon for login...")
            
            try:
                # Playwright native locator to find the exact last icon in header
                profile_icon = page.locator("header svg").last
                await profile_icon.wait_for(state="visible", timeout=5000)
                
                # Asli Insaan (Native) jaisa mouse click coordinate nikal kar
                box = await profile_icon.bounding_box()
                if box:
                    await page.mouse.click(
                        box["x"] + box["width"] / 2, 
                        box["y"] + box["height"] / 2
                    )
                else:
                    await profile_icon.click(force=True)
            except Exception as e:
                # Agar mouse click fail ho toh Javascript fallback
                await page.evaluate("""
                    () => {
                        const icons = document.querySelectorAll('header svg');
                        if (icons.length > 0) {
                            const profile = icons[icons.length - 1];
                            const clickable = profile.closest('div[role="button"], button, a') || profile;
                            clickable.click();
                        }
                    }
                """)
            
            await page.wait_for_timeout(3000)

            # SCREENSHOT 3: Dekhte hain click ke baad login popup khula ya nahi
            await page.screenshot(path="debug_login_popup.png")
            await status_callback("📸 Click ke baad ki screen:", photo_path="debug_login_popup.png")

            # 3. Enter Mobile Number
            await status_callback("🔎 Finding mobile number input...")
            
            number_input = page.locator("input[placeholder*='Mobile'], input[placeholder*='mobile'], input[type='tel']").first
            await number_input.wait_for(state="visible", timeout=10000)
            await number_input.fill(mobile_number)
            
            continue_btn = page.locator("button:has-text('Continue'), button:has-text('CONTINUE')").first
            await continue_btn.click()

            await status_callback(f"📲 Number {mobile_number} entered!\n\n⏳ Waiting for OTP...\nPlease send OTP using command:\n/otp 123456")

            # 4. Enter OTP
            otp_input = page.locator("input[type='text'], input[type='number'], input[maxlength='6']").last
            await otp_input.wait_for(state="visible", timeout=10000)
            await otp_input.fill(str(otp_code))

            verify_btn = page.locator("button:has-text('Verify Now'), button:has-text('VERIFY NOW')").first
            await verify_btn.click()
            await page.wait_for_timeout(5000)

            if await page.locator("text=Verify Now").is_visible():
                await status_callback("❌ Login failed. OTP might be incorrect.")
                return False

            # 5. Save Session
            if storage_path:
                Path(storage_path).parent.mkdir(parents=True, exist_ok=True)
                await context.storage_state(path=storage_path)

            await status_callback("✅ Login Successful! Session saved.")
            return True

        except Exception as e:
            try:
                await page.screenshot(path="debug_error.png")
                await status_callback(f"❌ Error aaya! Kahan atka, ye photo dekho:\n{str(e)[:150]}", photo_path="debug_error.png")
            except:
                await status_callback(f"❌ Login error: {str(e)[:150]}")
            return False
        finally:
            await browser.close()
