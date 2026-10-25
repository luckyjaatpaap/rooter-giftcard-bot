import os
import re
import json
import uuid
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
        raise ValueError("Only HTTPS shop.rooter.gg/product/ URLs are allowed.")
    return product_url


def normalize_text(value):
    return re.sub(r"\s+", " ", value or "").strip()


def clean_card_label(raw_text):
    text = raw_text or ""
    text = re.sub(r"You will get\s*₹[0-9.,]+\s*cashback", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:^|\s)-\s+1\s+\+(?:\s|$)", " ", text)
    return normalize_text(text)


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
        f"{item.get('text', '')} {item.get('aria', '')}" for item in controls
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
    text = clean_card_label(label)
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
        "voucher 9.5% off",
        "unlock reward",
        "shop for ₹",
        "wallet balance:",
        "add money",
    )
    if any(word in lower for word in excluded):
        return False
    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|diamon\w*|coins?|gprc|vp|points?)\b", lower):
        return True
    if re.search(r"\b(gift card|gift voucher|membership|subscription|weekly|monthly)\b", lower):
        return True
    if re.search(r"(?:₹|Rs\.?\s*)\s*[\d,]+", text, re.IGNORECASE):
        return True
    return False


def make_option(label, tag="label", disabled=False):
    label = clean_card_label(label)
    prices = parse_price(label)
    denomination_match = re.search(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|coins?|days?|weeks?|months?)\b",
        label,
        re.IGNORECASE,
    )
    denomination = denomination_match.group(0) if denomination_match else label
    lower = label.lower()

    if re.search(r"\bout of stock\b|\bsold out\b|\bunavailable\b", lower):
        stock_status = "OUT OF STOCK"
    elif disabled:
        stock_status = "OUT OF STOCK"
    elif prices:
        stock_status = "IN STOCK"
    else:
        stock_status = "OUT OF STOCK"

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
    }


async def click_top_up_tab_if_present(page, status_callback=None):
    try:
        topup_coords = await page.evaluate("""
            () => {
                const els = Array.from(document.querySelectorAll('button, div, span, label'));
                for (const el of els) {
                    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    if ((txt === 'top up' || txt === '+ top up' || txt === 'top-up') && el.childElementCount <= 3) {
                        const rect = el.getBoundingClientRect();
                        if (rect.left > 600 && rect.width >= 60 && rect.width <= 320 && rect.height >= 24 && rect.height <= 75 && rect.top >= 140 && rect.top <= 380) {
                            el.click();
                            return {
                                x: rect.left + rect.width / 2,
                                y: rect.top + rect.height / 2,
                                found: true
                            };
                        }
                    }
                }
                return { found: false };
            }
        """)

        if topup_coords and topup_coords.get("found"):
            x = topup_coords["x"]
            y = topup_coords["y"]
            await page.mouse.click(x, y)
            await page.wait_for_timeout(1500)
            return True

    except Exception:
        pass
    return False


async def handle_cookie_import(raw_input: str, caption: str = None, storage_path: str = "session_state.json"):
    try:
        text_data = (raw_input or "").strip()
        if not text_data and caption:
            text_data = caption.strip()

        if not text_data:
            return False, "❌ Koi token ya cookie JSON nahi mila! Kripya sahi format use karein."

        user_auth = ""
        device_id = f"dev_{uuid.uuid4().hex[:16]}"
        client_id = f"client_{uuid.uuid4().hex[:16]}"

        if text_data.startswith("{") or text_data.startswith("["):
            try:
                parsed_json = json.loads(text_data)
                if isinstance(parsed_json, dict):
                    user_auth = parsed_json.get("user_auth") or parsed_json.get("token") or parsed_json.get("cookie", "")
                    device_id = parsed_json.get("deviceId") or parsed_json.get("device_id") or device_id
                    client_id = parsed_json.get("client_id") or client_id
                elif isinstance(parsed_json, list):
                    for cookie in parsed_json:
                        if cookie.get("name") in ["user_auth", "token", "auth"]:
                            user_auth = cookie.get("value", "")
                        if cookie.get("name") in ["deviceId", "device_id"]:
                            device_id = cookie.get("value", "")
            except Exception:
                user_auth = text_data
        else:
            user_auth = text_data

        if not user_auth:
            return False, "❌ Token ya user_auth extract nahi ho paya!"

        storage_data = {
            "cookies": [
                {"name": "COUNTRY", "value": "IN", "domain": ".rooter.gg", "path": "/", "expires": 1800000000, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                {"name": "COUNTRY_LOCALE", "value": "en-IN", "domain": ".rooter.gg", "path": "/", "expires": 1800000000, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                {"name": "LANGUAGE", "value": "en", "domain": ".rooter.gg", "path": "/", "expires": 1800000000, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                {"name": "user_auth", "value": user_auth, "domain": ".rooter.gg", "path": "/", "expires": 1800000000, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                {"name": "deviceId", "value": device_id, "domain": ".rooter.gg", "path": "/", "expires": 1800000000, "httpOnly": False, "secure": True, "sameSite": "Lax"}
            ],
            "origins": [
                {
                    "origin": "https://shop.rooter.gg",
                    "localStorage": [
                        {"name": "user_auth", "value": user_auth},
                        {"name": "deviceId", "value": device_id},
                        {"name": "client_id", "value": client_id}
                    ]
                }
            ]
        }

        target_path = Path(storage_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("w", encoding="utf-8") as f:
            json.dump(storage_data, f, indent=2)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                viewport={"width": 1280, "height": 720},
                storage_state=str(target_path)
            )
            page = await context.new_page()
            try:
                await page.goto("https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(3000)
                body_text = await page.evaluate("() => document.body.innerText")
                
                wallet_match = re.search(r"₹\s*([0-9,]+(?:\.[0-9]+)?)", body_text)
                wallet_info = f"💰 Wallet Balance: ₹{wallet_match.group(1)}" if wallet_match else "✅ Session Active!"

                return True, f"✅ **Cookie / Token Imported Successfully!**\n\n{wallet_info}\n🆔 Device ID: `{device_id[:10]}...`"
            except Exception as e:
                return True, f"⚠️ Cookie saved, but live verification warning: {str(e)[:150]}"
            finally:
                await browser.close()

    except Exception as e:
        return False, f"❌ Cookie import failed: {str(e)[:250]}"


async def fetch_live_denominations(product_url, storage_path=None):
    validate_product_url(product_url)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context_args = {
            "viewport": {"width": 1280, "height": 720},
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        if storage_path and Path(storage_path).is_file():
            context_args["storage_state"] = storage_path

        context = await browser.new_context(**context_args)
        page = await context.new_page()

        try:
            await page.goto(product_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2800)

            try:
                stay_btn = page.get_by_text("stay on this site", exact=False)
                if await stay_btn.count() > 0:
                    await stay_btn.first.click(timeout=3000)
                    await page.wait_for_timeout(800)
            except Exception:
                pass

            is_topup_mode = await click_top_up_tab_if_present(page, status_callback=None)

            allow_custom = False
            try:
                custom_input = page.locator(
                    "input[placeholder*='Enter a value' i], input[placeholder*='Custom' i], input[placeholder*='value between' i]"
                ).first
                if await custom_input.is_visible(timeout=1200):
                    allow_custom = True
            except Exception:
                pass

            raw_cards = await page.evaluate("""
                () => {
                    const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return (
                            style.display !== 'none' &&
                            style.visibility !== 'hidden' &&
                            Number(style.opacity) !== 0 &&
                            rect.width >= 100 &&
                            rect.width <= 360 &&
                            rect.height >= 40 &&
                            rect.height <= 160 &&
                            rect.left >= 580 &&
                            rect.top >= 130
                        );
                    };

                    let elements = Array.from(document.querySelectorAll('label')).filter(visible);
                    const extraDivs = Array.from(document.querySelectorAll('div, button')).filter(el => {
                        if (!visible(el)) return false;
                        const txt = (el.innerText || '').trim();
                        if (!txt.includes('₹') && !/out of stock|sold out/i.test(txt)) return false;
                        if (el.querySelectorAll('label').length > 1) return false;
                        return el.childElementCount >= 1 && el.childElementCount <= 6;
                    });

                    const combined = [...elements, ...extraDivs];
                    combined.sort((a, b) => {
                        const ra = a.getBoundingClientRect();
                        const rb = b.getBoundingClientRect();
                        if (Math.abs(ra.top - rb.top) > 20) return ra.top - rb.top;
                        return ra.left - rb.left;
                    });

                    const results = [];
                    const usedRects = [];

                    for (const el of combined) {
                        const r = el.getBoundingClientRect();
                        const overlaps = usedRects.some(
                            ur => Math.abs(ur.top - r.top) < 25 && Math.abs(ur.left - r.left) < 40
                        );
                        if (overlaps) continue;

                        const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (!txt || txt.length > 140) continue;
                        if (/Select Options|Pay via wallet|Unlock Reward|Apply offer/i.test(txt)) continue;

                        usedRects.push({ top: r.top, left: r.left });
                        const disabled = Boolean(
                            el.disabled ||
                            el.getAttribute('aria-disabled') === 'true' ||
                            el.closest('[aria-disabled="true"], [data-disabled="true"]')
                        );
                        results.push({ text: txt, disabled });
                    }
                    return results;
                }
            """)

            in_stock_options = []
            out_of_stock_count = 0
            seen = set()

            for item in raw_cards:
                text = clean_card_label(item.get("text", ""))
                if not text or not is_product_option(text):
                    continue
                key = text.lower()
                if key in seen:
                    continue
                seen.add(key)

                is_oos = bool(
                    re.search(r"\bout of stock\b|\bsold out\b|\bunavailable\b", key)
                    or item.get("disabled")
                )
                prices = parse_price(text)

                if is_oos or not prices:
                    out_of_stock_count += 1
                    continue

                payable_price = prices[0]
                in_stock_options.append({
                    "label": text,
                    "value": payable_price,
                    "display": f"{text} (Pay ₹{payable_price})" if "₹" not in text else text,
                })

            return {
                "options": in_stock_options,
                "out_of_stock_count": out_of_stock_count,
                "allow_custom": allow_custom,
                "is_topup_mode": is_topup_mode,
            }
        finally:
            await context.close()
            await browser.close()


async def inspect_product(product_url):
    validate_product_url(product_url)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        storage_path = os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
        context_args = {
            "viewport": {"width": 1280, "height": 720},
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        if storage_path and Path(storage_path).is_file():
            context_args["storage_state"] = storage_path

        context = await browser.new_context(**context_args)
        page = await context.new_page()

        try:
            response = await page.goto(
                product_url, wait_until="domcontentloaded", timeout=60000
            )
            await page.wait_for_timeout(3000)

            await click_top_up_tab_if_present(page)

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
                label = clean_card_label(item.get("text", ""))
                if not label or not is_product_option(label):
                    continue
                key = label.lower()
                if key in seen:
                    continue
                seen.add(key)
                options.append(
                    make_option(
                        label=label, tag="label", disabled=item.get("disabled", False)
                    )
                )

            stock_status, stock_reason = classify_stock(body_text, controls)
            wallet_matches = re.findall(
                r"(?:wallet balance|available balance|my balance)\s*[:\-]?\s*₹\s*([0-9,]+(?:\.[0-9]+)?)",
                body_text,
                flags=re.IGNORECASE,
            )
            wallet_balance = (
                wallet_matches[0].replace(",", "") if wallet_matches else None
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
            response = await page.goto(
                base_url, wait_until="domcontentloaded", timeout=60000
            )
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
                if product["url"] in seen_urls:
                    continue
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
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        try:
            await status_callback("🔄 Opening Rooter website...")
            await page.goto(
                "https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=60000
            )
            await page.wait_for_timeout(5000)

            try:
                stay_btn = page.get_by_text("stay on this site", exact=False)
                if await stay_btn.count() > 0:
                    await stay_btn.first.click(timeout=3000)
                    await page.wait_for_timeout(1000)
            except Exception:
                pass

            try:
                banner_close_coords = await page.evaluate("""
                    () => {
                        const candidates = Array.from(document.querySelectorAll('svg, img, button, span, div'));
                        for (const el of candidates) {
                            const rect = el.getBoundingClientRect();
                            if (rect.top >= 4 && rect.bottom <= 42 && rect.left >= 1220 && rect.width <= 40 && rect.height <= 40 && rect.width > 8) {
                                return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, found: true };
                            }
                        }
                        return { found: false };
                    }
                """)
                if banner_close_coords and banner_close_coords.get("found"):
                    await page.mouse.click(banner_close_coords["x"], banner_close_coords["y"])
                    await page.wait_for_timeout(1000)
                else:
                    has_banner = await page.locator("text=/SALE IS LIVE|OFF ON BGMI/i").count()
                    if has_banner > 0:
                        await page.mouse.click(1253, 21)
                        await page.wait_for_timeout(1000)
            except Exception:
                pass

            await status_callback("👤 Clicking profile icon (Sniper Mode)...")

            number_input = page.locator(
                "input[type='tel'], input[type='text'], input[placeholder*='obile' i], input[placeholder*='Number' i]"
            ).last

            profile_coords = await page.evaluate("""
                () => {
                    const icons = Array.from(document.querySelectorAll('svg, img, button, [role="button"]'))
                        .map(el => {
                            const r = el.getBoundingClientRect();
                            return { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height, top: r.top, left: r.left };
                        })
                        .filter(item => item.w >= 16 && item.w <= 60 && item.h >= 16 && item.h <= 60 && item.top >= 22 && item.top <= 120 && item.left >= 1170 && item.left <= 1260);

                    if (icons.length > 0) {
                        icons.sort((a, b) => b.x - a.x);
                        return { x: icons[0].x, y: icons[0].y, found: true };
                    }
                    return { found: false };
                }
            """)

            click_targets = []
            if profile_coords and profile_coords.get("found"):
                click_targets.append((profile_coords["x"], profile_coords["y"]))
            click_targets.extend([
                (1210, 88),
                (1210, 46),
                (1250, 40),
                (1210, 40),
            ])

            modal_opened = False
            for cx, cy in click_targets:
                await page.mouse.click(cx, cy)
                await page.wait_for_timeout(1200)
                if await number_input.is_visible():
                    modal_opened = True
                    break

            if not modal_opened:
                try:
                    await page.locator("header svg, nav svg").last.click(force=True, timeout=2000)
                    await page.wait_for_timeout(1500)
                except Exception:
                    pass

            await number_input.wait_for(state="visible", timeout=12000)
            await number_input.fill(mobile_number)

            continue_btn = page.locator(
                "button:has-text('Continue'), button:has-text('CONTINUE')"
            ).first
            await continue_btn.click()

            await status_callback(
                f"📲 Number {mobile_number} entered!\n\n⏳ Waiting for OTP...\nPlease send OTP using command:\n`/otp 123456`"
            )

            try:
                otp_code = await asyncio.wait_for(otp_future, timeout=300.0)
            except asyncio.TimeoutError:
                await status_callback("❌ OTP timeout. Login cancelled.")
                return False

            otp_input = page.locator(
                "input[type='text'], input[type='number'], input[type='tel']"
            ).last
            await otp_input.wait_for(state="visible", timeout=10000)
            await otp_input.click()
            await otp_input.fill("")
            await otp_input.press_sequentially(str(otp_code), delay=50)

            verify_btn = page.locator(
                "button:has-text('Verify Now'), button:has-text('VERIFY NOW')"
            ).first
            await verify_btn.click(timeout=15000)
            await page.wait_for_timeout(5000)

            if await page.locator("text=Verify Now").is_visible():
                await status_callback("❌ Login failed. OTP might be incorrect.")
                return False

            if storage_path:
                Path(storage_path).parent.mkdir(parents=True, exist_ok=True)
                await context.storage_state(path=storage_path)

            await status_callback("✅ **Login Successful!** Session saved.")
            return True

        except Exception as e:
            try:
                await page.screenshot(path="debug_error.png")
                await status_callback(
                    f"❌ Error aaya! Ye photo dekho:\n{str(e)[:250]}",
                    photo_path="debug_error.png",
                )
            except Exception:
                await status_callback(f"❌ Login error: {str(e)[:250]}")
            return False
        finally:
            await browser.close()


async def purchase_product(
    product_url,
    target_value,
    storage_path,
    status_callback,
    confirm_future=None,
    uid_input_callback=None,
    is_custom=False,
    selected_label=None,
):
    """
    GOD VERSION PURCHASE ENGINE:
    - Smart Payment Router: Checks if order amount < ₹65 or wallet is disabled.
    - Automatically switches to UPI / QR Code (`Pay with QR code`) when wallet cannot be used for low-amount orders.
    - Takes debug screenshots at each critical stage and sends them directly to Telegram chat.
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            storage_state=storage_path if os.path.exists(storage_path) else None,
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        try:
            await page.goto(product_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3000)

            try:
                stay_btn = page.get_by_text("stay on this site", exact=False)
                if await stay_btn.count() > 0:
                    await stay_btn.first.click(timeout=3000)
                    await page.wait_for_timeout(800)
            except Exception:
                pass

            await click_top_up_tab_if_present(page, status_callback=None)

            custom_input_handled = False
            if is_custom:
                try:
                    custom_input = page.locator(
                        "input[placeholder*='Enter a value' i], input[placeholder*='Custom' i], input[placeholder*='value between' i], input[type='number']"
                    ).first
                    if await custom_input.is_visible(timeout=3000):
                        await custom_input.click()
                        await custom_input.fill("")
                        await custom_input.press_sequentially(str(target_value), delay=30)
                        custom_input_handled = True
                        await page.wait_for_timeout(1000)
                except Exception:
                    pass

            if not custom_input_handled:
                try:
                    custom_input = page.locator(
                        "input[placeholder*='Enter a value' i], input[placeholder*='value between' i]"
                    ).first
                    card_match_count = await page.locator(f"label:has-text('{target_value}')").count()
                    if await custom_input.is_visible(timeout=1500) and card_match_count == 0:
                        await custom_input.click()
                        await custom_input.fill("")
                        await custom_input.press_sequentially(str(target_value), delay=30)
                        custom_input_handled = True
                        await page.wait_for_timeout(1000)
                except Exception:
                    pass

            selected_card_details = ""
            if not custom_input_handled:
                search_term = selected_label or str(target_value)

                card_info = await page.evaluate(
                    """
                    ({ targetVal, targetLabel }) => {
                        const visible = (el) => {
                            const style = window.getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            return (
                                style.display !== 'none' &&
                                style.visibility !== 'hidden' &&
                                rect.width >= 100 &&
                                rect.width <= 360 &&
                                rect.height >= 40 &&
                                rect.height <= 160 &&
                                rect.left >= 580 &&
                                rect.top >= 130
                            );
                        };
                        const labels = Array.from(document.querySelectorAll('label, div')).filter(visible);

                        const cleanStr = (s) => (s || '')
                            .replace(/You will get\\s*₹[0-9.,]+\\s*cashback/gi, '')
                            .replace(/(?:^|\\s)-\\s+1\\s+\\+(?:\\s|$)/g, ' ')
                            .replace(/\\s*\\(Pay[^)]*\\)/gi, '')
                            .replace(/\\s+/g, ' ')
                            .trim();

                        const cleanTargetLabel = cleanStr(targetLabel);

                        for (const el of labels) {
                            if (el.tagName !== 'LABEL' && el.childElementCount > 6) continue;
                            const txt = cleanStr(el.innerText);
                            if (!txt || txt.length > 140) continue;
                            if (/Select Options|Pay via wallet|Unlock Reward|Apply offer/i.test(txt)) continue;

                            const regex = new RegExp('(?:₹|\\\\b)' + targetVal.replace('.', '\\\\.') + '(?:\\\\b|\\\\.00|[0-9]*)', 'i');
                            if ((cleanTargetLabel && txt === cleanTargetLabel) || regex.test(txt)) {
                                if (el.tagName === 'LABEL' || txt.includes('₹') || txt.includes('UC') || txt.includes('Diamond') || txt.includes('GPRC')) {
                                    const lower = txt.toLowerCase();
                                    const isOos = lower.includes('out of stock') || lower.includes('sold out') || lower.includes('unavailable');
                                    const rect = el.getBoundingClientRect();
                                    if (!isOos) {
                                        el.click();
                                    }
                                    return {
                                        found: true,
                                        isOos: isOos,
                                        text: txt,
                                        x: rect.left + rect.width / 2,
                                        y: rect.top + rect.height / 2
                                    };
                                }
                            }
                        }
                        return { found: false };
                    }
                    """,
                    {"targetVal": str(target_value), "targetLabel": selected_label or ""},
                )

                if not card_info or not card_info.get("found"):
                    try:
                        option_label = page.locator(f"label:has-text('{target_value}')").first
                        if await option_label.count() > 0 and await option_label.is_visible():
                            lbl_txt = clean_card_label(await option_label.inner_text())
                            if re.search(r"out of stock|sold out", lbl_txt, re.IGNORECASE):
                                await page.screenshot(path="debug_oos_blocked.png")
                                await status_callback(
                                    f"❌ **PRODUCT IS OUT OF STOCK!**\nPack: `{lbl_txt}`",
                                    photo_path="debug_oos_blocked.png",
                                )
                                return {"success": False, "error": "Product is Out of Stock"}
                            await option_label.click(force=True)
                            selected_card_details = lbl_txt
                        else:
                            await page.screenshot(path="debug_pack_not_found.png")
                            await status_callback(
                                f"❌ **Pack Not Available / Out of Stock!** (`{search_term}`)",
                                photo_path="debug_pack_not_found.png",
                            )
                            return {"success": False, "error": "Pack not found"}
                    except Exception:
                        return {"success": False, "error": "Pack selection failed"}
                else:
                    if card_info.get("isOos"):
                        await page.screenshot(path="debug_oos_blocked.png")
                        await status_callback(
                            f"❌ **PRODUCT IS OUT OF STOCK!**\nSelected Pack: `{card_info.get('text')}`",
                            photo_path="debug_oos_blocked.png",
                        )
                        return {"success": False, "error": "Product is Out of Stock"}

                    selected_card_details = card_info.get("text", "")
                    await page.mouse.click(card_info["x"], card_info["y"])

            await page.wait_for_timeout(1000)

            clean_details = clean_card_label(selected_card_details) or f"₹{target_value}"
            if re.search(r"out of stock|sold out", clean_details, re.IGNORECASE):
                await status_callback(
                    f"❌ **OUT OF STOCK DETECTED!**\n`{clean_details}`\nPurchase aborted safely."
                )
                return {"success": False, "error": "Out of Stock"}

            # STEP 3: Click initial checkout button
            checkout_btn = page.locator(
                "button:has-text('Pay via wallet'), button:has-text('Pay ₹')"
            ).first
            if await checkout_btn.is_disabled():
                await status_callback("❌ Checkout button is disabled (Item may be Out of Stock).")
                return {"success": False, "error": "Checkout button disabled"}

            await checkout_btn.click(timeout=10000)
            await page.wait_for_timeout(2000)

            # STEP 4: Check if UID input is required
            uid_input_locator = page.locator(
                "input[placeholder*='gaming ID' i], input[placeholder*='UID' i], input[placeholder*='Game ID' i], input[placeholder*='Player' i], input[placeholder*='User ID' i]"
            ).first

            if await uid_input_locator.is_visible(timeout=2000):
                for attempt in range(3):
                    prompt_text = (
                        "🎮 **Game ID / UID Required!**\nPlease send your BGMI / Gaming UID in chat right now:"
                        if attempt == 0
                        else "❌ **Invalid Game ID / UID!**\nRooter rejected that ID. Please send a valid Game ID / UID in chat:"
                    )
                    if uid_input_callback:
                        user_uid = await uid_input_callback(prompt_text)
                    else:
                        return {"success": False, "error": "UID required"}

                    await uid_input_locator.click()
                    await uid_input_locator.fill("")
                    await uid_input_locator.press_sequentially(
                        str(user_uid).strip(), delay=30
                    )
                    await page.wait_for_timeout(400)

                    verify_btn = page.locator("button:has-text('Verify')").first
                    if await verify_btn.is_visible(timeout=2000):
                        await verify_btn.click(force=True)
                        await page.wait_for_timeout(2200)

                    invalid_err = await page.locator(
                        "text=/ID is invalid|invalid ID|not found/i"
                    ).is_visible()
                    if not invalid_err:
                        break
                    else:
                        await page.screenshot(path="debug_uid_invalid.png")
                        await status_callback(
                            f"⚠️ Rooter says: ID `{user_uid}` is invalid!",
                            photo_path="debug_uid_invalid.png",
                        )

            # STEP 5: SMART PAYMENT ROUTER (Handles <65 INR orders where wallet is restricted)
            page_content = await page.evaluate("() => document.body.innerText")
            is_wallet_disabled = "not applicable for price less than" in page_content.lower() or "add: ₹100" in page_content.lower()

            if is_wallet_disabled:
                await status_callback("⚠️ Amount < ₹65 detected. Switching to **Pay with QR code** (UPI)...")
                try:
                    qr_radio = page.locator("text=/Pay with QR code/i").first
                    if await qr_radio.is_visible(timeout=2000):
                        await qr_radio.click(force=True)
                        await page.wait_for_timeout(1000)
                except Exception:
                    pass

            # TAKE CHECKOUT SCREENSHOT BEFORE FINAL PAYMENT
            await page.screenshot(path="debug_checkout_screen.png")
            await status_callback("📸 Checkout Screen Ready:", photo_path="debug_checkout_screen.png")

            # STEP 6: Click final Pay button
            pay_btn_final = page.locator(
                "button:has-text('Pay via wallet'), button:has-text('Pay ₹')"
            ).last
            await pay_btn_final.click(timeout=10000)

            await page.wait_for_timeout(2800)

            # STEP 7: Extract Code & Pin
            code_found = None
            pin_found = None

            for i in range(15):
                try:
                    recheck_btn = page.locator("text=/recheck/i").first
                    if await recheck_btn.is_visible(timeout=600):
                        await recheck_btn.click(timeout=1200)
                except Exception:
                    pass

                try:
                    show_pin_btn = page.locator(
                        "button:has-text('Show Pin'), div:has-text('Show Pin'), span:has-text('Show Pin')"
                    ).last
                    if await show_pin_btn.is_visible(timeout=800):
                        await show_pin_btn.click(force=True)
                        await page.wait_for_timeout(1200)
                except Exception:
                    pass

                await page.wait_for_timeout(1400)

                extracted_data = await page.evaluate("""
                    () => {
                        let code = null;
                        let pin = null;

                        const lines = (document.body.innerText || '')
                            .split('\\n')
                            .map(l => l.trim())
                            .filter(Boolean);

                        for (let i = 0; i < lines.length; i++) {
                            const line = lines[i];
                            if (/^Code(\\s*#\\d+)?$/i.test(line) && lines[i + 1]) {
                                const candidate = lines[i + 1].replace(/Copy/i, '').trim();
                                if (/^[A-Z0-9-]{8,25}$/i.test(candidate)) {
                                    code = candidate;
                                }
                            }
                            if (/^Pin$/i.test(line) && lines[i + 1]) {
                                const candidatePin = lines[i + 1].replace(/Copy/i, '').trim();
                                if (/^[A-Z0-9]{4,12}$/i.test(candidatePin) && candidatePin.toLowerCase() !== 'copy') {
                                    pin = candidatePin;
                                }
                            }
                        }

                        if (!code) {
                            const bodyText = document.body.innerText || '';
                            const matches = bodyText.match(/\\b([A-Z0-9]{12,22})\\b/g) || [];
                            const blacklist = [
                                "PROCESSING", "DELIVERED", "SUCCESSFUL", "ROOTERSHOP",
                                "FLIPKART", "SUPPORT", "COUPON", "CODES", "TRANSACTION"
                            ];
                            const valid = matches.filter(m => !blacklist.includes(m.toUpperCase()) && !m.startsWith("MO_"));
                            if (valid.length > 0) {
                                code = valid[0];
                            }
                        }

                        return { code, pin };
                    }
                """)

                if extracted_data.get("code"):
                    code_found = extracted_data["code"]
                    pin_found = extracted_data.get("pin")
                    if not pin_found:
                        try:
                            sp_btn = page.locator("text=Show Pin").first
                            if await sp_btn.is_visible(timeout=600):
                                await sp_btn.click(force=True)
                                await page.wait_for_timeout(1200)
                                continue
                        except Exception:
                            pass
                    break

            # FINAL OUTPUT: Receipt Screenshot + Code & Pin in Chat
            await page.screenshot(path="debug_buy_4_success.png")

            if code_found:
                result_msg = f"🎉 **PURCHASE SUCCESSFUL!**\n\n🎟️ **Code:** `{code_found}`"
                if pin_found:
                    result_msg += f"\n🔒 **Pin:** `{pin_found}`"
                await status_callback(result_msg, photo_path="debug_buy_4_success.png")
                return {"success": True, "code": code_found, "pin": pin_found}
            else:
                await status_callback(
                    "✅ **Order Complete!**\n(Direct Top-up credited or check screenshot for receipt details).",
                    photo_path="debug_buy_4_success.png",
                )
                return {"success": True, "code": "TOPUP_OR_SCREENSHOT"}

        except Exception as e:
            try:
                await page.screenshot(path="debug_buy_error.png")
                await status_callback(
                    f"❌ Purchase error:\n{str(e)[:250]}",
                    photo_path="debug_buy_error.png",
                )
            except Exception:
                await status_callback(f"❌ Purchase error: {str(e)[:250]}")
            return {"success": False, "error": str(e)}
        finally:
            await browser.close()
