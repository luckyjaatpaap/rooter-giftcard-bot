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
        raise ValueError("Only HTTPS shop.rooter.gg/product/ URLs are allowed.")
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
        "voucher 9.5% off",
    )
    if any(word in lower for word in excluded):
        return False
    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|coins?)\b", lower):
        return True
    if re.search(r"\b(gift card|gift voucher|membership|subscription)\b", lower):
        return True
    if re.search(r"(?:₹|Rs\.?\s*)\s*[\d,]+", text, re.IGNORECASE):
        return True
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
        "price_semantics": "Candidate amounts only",
    }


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

            if not options:
                for control in controls:
                    label = normalize_text(
                        control.get("text") or control.get("aria") or ""
                    )
                    if not label or not is_product_option(label):
                        continue
                    key = label.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    options.append(
                        make_option(
                            label=label,
                            tag=control.get("tag", ""),
                            disabled=control.get("disabled", False),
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
                    await stay_btn.first.click(timeout=5000)
                    await status_callback("✅ Location popup removed!")
                    await page.wait_for_timeout(3000)
            except Exception:
                pass

            await status_callback("👤 Clicking profile icon (Sniper Mode)...")
            await page.mouse.click(1250, 40)
            await page.wait_for_timeout(1000)
            await page.mouse.click(1210, 40)
            await page.wait_for_timeout(1000)

            try:
                await page.locator("header svg").last.click(force=True, timeout=2000)
            except Exception:
                pass

            await page.wait_for_timeout(3000)

            number_input = page.locator(
                "input[type='tel'], input[type='text'], input[placeholder*='obile'], input[placeholder*='Number']"
            ).last
            await number_input.wait_for(state="visible", timeout=12000)
            await number_input.fill(mobile_number)

            continue_btn = page.locator(
                "button:has-text('Continue'), button:has-text('CONTINUE')"
            ).first
            await continue_btn.click()

            await status_callback(
                f"📲 Number {mobile_number} entered!\n\n⏳ Waiting for OTP...\nPlease send OTP using command:\n/otp 123456"
            )

            try:
                otp_code = await asyncio.wait_for(otp_future, timeout=300.0)
            except asyncio.TimeoutError:
                await status_callback("❌ OTP timeout. Login cancelled.")
                return False

            await status_callback(f"🔑 Received OTP {otp_code}. Verifying...")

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

            await status_callback("✅ Login Successful! Session saved.")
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


async def click_top_up_tab_if_present(page, status_callback):
    """
    Specifically finds the '+ Top up' toggle button on Rooter product pages (like BGMI UC)
    and clicks its exact center coordinates with real mouse events.
    In 1280x720 desktop layout:
      - 'Voucher' button is around X=660..930, Y=270..320
      - '+ Top up' button is around X=950..1210, Y=270..320 (Center ~ X=1080, Y=295)
    """
    try:
        topup_coords = await page.evaluate("""
            () => {
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
                let node;
                while ((node = walker.nextNode())) {
                    const txt = node.nodeValue.replace(/\\s+/g, ' ').trim().toLowerCase();
                    if (txt === 'top up' || txt === '+ top up' || txt === 'top-up') {
                        let el = node.parentElement;
                        // Climb up to the pill button container
                        for (let i = 0; i < 4; i++) {
                            if (!el) break;
                            const rect = el.getBoundingClientRect();
                            if (rect.width >= 100 && rect.height >= 30 && rect.height <= 80 && rect.top > 150 && rect.top < 450) {
                                return {
                                    x: rect.left + rect.width / 2,
                                    y: rect.top + rect.height / 2,
                                    found: true
                                };
                            }
                            if (el.tagName === 'BUTTON' || el.getAttribute('role') === 'tab' || el.getAttribute('role') === 'button') {
                                const r2 = el.getBoundingClientRect();
                                if (r2.width > 0 && r2.height > 0) {
                                    return {
                                        x: r2.left + r2.width / 2,
                                        y: r2.top + r2.height / 2,
                                        found: true
                                    };
                                }
                            }
                            el = el.parentElement;
                        }
                    }
                }
                return { found: false };
            }
        """)

        if topup_coords and topup_coords.get("found"):
            x = topup_coords["x"]
            y = topup_coords["y"]
            await status_callback(f"➕ Clicking '+ Top up' tab at ({int(x)}, {int(y)})...")
            await page.mouse.move(x, y)
            await page.wait_for_timeout(200)
            await page.mouse.down()
            await page.wait_for_timeout(100)
            await page.mouse.up()
            await page.wait_for_timeout(1500)
            return True

        # Fallback: check if "Voucher" and "Top up" text exist on page, then click exact desktop right-pill coordinates
        has_topup_text = await page.locator("text=/Top\\s*up/i").count()
        if has_topup_text > 0:
            await status_callback("➕ Clicking '+ Top up' tab via exact coordinates (1080, 295)...")
            await page.mouse.click(1080, 295)
            await page.wait_for_timeout(1500)
            return True

    except Exception:
        pass
    return False


async def purchase_product(
    product_url,
    target_value,
    storage_path,
    status_callback,
    confirm_future,
    uid_input_callback=None,
    is_custom=False,
):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720},
            storage_state=storage_path if os.path.exists(storage_path) else None,
        )
        page = await context.new_page()

        try:
            await status_callback(f"🛒 Opening product page...\n{product_url}")
            await page.goto(product_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3500)

            try:
                stay_btn = page.get_by_text("stay on this site", exact=False)
                if await stay_btn.count() > 0:
                    await stay_btn.first.click(timeout=3000)
                    await page.wait_for_timeout(1000)
            except Exception:
                pass

            # STEP 1: Click "+ Top up" tab FIRST (if present on BGMI / Gaming pages)
            await click_top_up_tab_if_present(page, status_callback)

            # STEP 2: Handle Custom Amount input OR Denomination Card selection
            custom_input_handled = False
            if is_custom:
                try:
                    custom_input = page.locator(
                        "input[placeholder*='Enter a value'], input[placeholder*='Custom'], input[placeholder*='value between'], input[type='number']"
                    ).first
                    if await custom_input.is_visible(timeout=3000):
                        await status_callback(f"✍️ Entering custom amount: ₹{target_value}...")
                        await custom_input.click()
                        await custom_input.fill("")
                        await custom_input.press_sequentially(str(target_value), delay=60)
                        custom_input_handled = True
                        await page.wait_for_timeout(1500)
                except Exception:
                    pass

            if not custom_input_handled:
                # Check if user typed a value that isn't a card, and custom input box is available
                try:
                    custom_input = page.locator(
                        "input[placeholder*='Enter a value'], input[placeholder*='value between']"
                    ).first
                    card_match_count = await page.locator(f"label:has-text('{target_value}')").count()
                    if await custom_input.is_visible(timeout=1500) and card_match_count == 0:
                        await status_callback(f"✍️ Entering custom amount: ₹{target_value}...")
                        await custom_input.click()
                        await custom_input.fill("")
                        await custom_input.press_sequentially(str(target_value), delay=60)
                        custom_input_handled = True
                        await page.wait_for_timeout(1500)
                except Exception:
                    pass

            selected_card_details = ""
            if not custom_input_handled:
                await status_callback(f"🎯 Selecting denomination matching: {target_value}...")
                card_info = await page.evaluate(
                    """
                    (target) => {
                        const visible = (el) => {
                            const rect = el.getBoundingClientRect();
                            return rect.width > 40 && rect.height > 30 && rect.top > 200;
                        };
                        const candidates = Array.from(document.querySelectorAll('label, div, button')).filter(visible);
                        
                        // Look for exact price or denomination match inside option cards
                        for (const el of candidates) {
                            const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (!txt || txt.length > 120) continue;
                            if (txt.includes('Select Options') || txt.includes('Pay via wallet') || txt.includes('Unlock Reward')) continue;
                            
                            // Check if target matches price (₹27, ₹75) or UC/amount (60 UC, 100)
                            const regex = new RegExp('(?:₹|\\\\b)' + target.replace('.', '\\\\.') + '(?:\\\\b|\\\\.00|[0-9]*)', 'i');
                            if (regex.test(txt) && (el.tagName === 'LABEL' || txt.includes('₹') || txt.includes('UC') || txt.includes('Diamond'))) {
                                const rect = el.getBoundingClientRect();
                                el.click();
                                return {
                                    clicked: true,
                                    text: txt,
                                    x: rect.left + rect.width / 2,
                                    y: rect.top + rect.height / 2
                                };
                            }
                        }
                        return { clicked: false };
                    }
                    """,
                    str(target_value),
                )

                if card_info and card_info.get("clicked"):
                    selected_card_details = card_info.get("text", "")
                    # Also do a real mouse click on the card center to ensure React state updates
                    await page.mouse.click(card_info["x"], card_info["y"])
                else:
                    try:
                        option_label = page.locator(f"label:has-text('{target_value}')").first
                        if await option_label.count() > 0:
                            selected_card_details = await option_label.inner_text()
                            await option_label.click(force=True)
                    except Exception:
                        pass

            await page.wait_for_timeout(1500)

            # Extract live price/discount/receiving breakdown from the page to show clean summary
            live_summary = await page.evaluate("""
                () => {
                    const body = document.body.innerText;
                    const priceMatch = body.match(/Price:\\s*₹[0-9.,]+(?:\\s*₹[0-9.,]+)?(?:\\s*-[0-9.]+%?)?/i);
                    const cashbackMatch = body.match(/You will get ₹[0-9.,]+ cashback/i);
                    return {
                        priceLine: priceMatch ? priceMatch[0].trim() : "",
                        cashbackLine: cashbackMatch ? cashbackMatch[0].trim() : ""
                    };
                }
            """)

            clean_details = normalize_text(selected_card_details) or f"₹{target_value}"
            summary_lines = [
                "✅ **Option Selected!**",
                f"📦 **Pack / Details:** `{clean_details}`",
            ]
            if live_summary.get("priceLine"):
                summary_lines.append(f"💰 **Pricing:** `{live_summary['priceLine']}`")
            if live_summary.get("cashbackLine"):
                summary_lines.append(f"🎁 **Offer:** `{live_summary['cashbackLine']}`")

            await page.screenshot(path="debug_buy_1_selected.png")
            await status_callback(
                "\n".join(summary_lines), photo_path="debug_buy_1_selected.png"
            )

            # STEP 3: Click main checkout button ('Pay via wallet' or 'Pay ₹...')
            await status_callback("💳 Opening Delivery / Checkout popup...")
            checkout_btn = page.locator(
                "button:has-text('Pay via wallet'), button:has-text('Pay ₹')"
            ).first
            await checkout_btn.click(timeout=10000)
            await page.wait_for_timeout(3000)

            # STEP 4: Check if Delivery Details popup asks for Game ID / UID / Address
            uid_input_locator = page.locator(
                "input[placeholder*='gaming ID' i], input[placeholder*='UID' i], input[placeholder*='Game ID' i], input[placeholder*='Player' i], input[placeholder*='User ID' i]"
            ).first

            if await uid_input_locator.is_visible(timeout=3000):
                # Loop up to 3 times in case user enters an invalid UID
                for attempt in range(3):
                    prompt_text = (
                        "🎮 **Game ID / UID Required!**\nPlease send your BGMI / Gaming UID in chat right now:"
                        if attempt == 0
                        else "❌ **Invalid Game ID / UID!**\nRooter rejected that ID. Please send a valid Game ID / UID in chat:"
                    )
                    if uid_input_callback:
                        user_uid = await uid_input_callback(prompt_text)
                    else:
                        raise RuntimeError("UID input required but no callback available.")

                    await status_callback(f"✍️ Entering Game ID / UID: `{user_uid}` and clicking Verify...")
                    await uid_input_locator.click()
                    await uid_input_locator.fill("")
                    await uid_input_locator.press_sequentially(str(user_uid).strip(), delay=40)
                    await page.wait_for_timeout(500)

                    verify_btn = page.locator("button:has-text('Verify')").first
                    if await verify_btn.is_visible(timeout=2000):
                        await verify_btn.click(force=True)
                        await page.wait_for_timeout(3000)

                    # Check if "ID is invalid" error appeared
                    invalid_err = await page.locator("text=/ID is invalid|invalid ID|not found/i").is_visible()
                    if not invalid_err:
                        await status_callback(f"✅ Game ID `{user_uid}` verified!")
                        break
                    else:
                        await page.screenshot(path="debug_uid_invalid.png")
                        await status_callback(
                            f"⚠️ Rooter says: ID `{user_uid}` is invalid!",
                            photo_path="debug_uid_invalid.png",
                        )

            await page.screenshot(path="debug_buy_2_popup.png")
            await status_callback(
                "📸 **Delivery Popup Ready!**\n"
                f"• **Selected:** `{clean_details}`\n"
                "Please review the screenshot and click **Confirm & Pay Now** to complete payment:",
                photo_path="debug_buy_2_popup.png",
                ask_confirmation=True,
            )

            try:
                is_confirmed = await asyncio.wait_for(confirm_future, timeout=300.0)
            except asyncio.TimeoutError:
                await status_callback("❌ Timeout waiting for purchase confirmation. Cancelled.")
                return {"success": False, "error": "Timeout"}

            if not is_confirmed:
                await status_callback("❌ Purchase cancelled by user.")
                return {"success": False, "error": "User Cancelled"}

            # STEP 5: Click final 'Pay via wallet' inside modal popup
            pay_btn_final = page.locator(
                "button:has-text('Pay via wallet'), button:has-text('Pay ₹')"
            ).last
            await pay_btn_final.click(timeout=10000)

            await status_callback("⏳ Waiting for Order Processing screen...")
            await page.wait_for_timeout(5000)
            await page.screenshot(path="debug_buy_3_processing.png")
            await status_callback(
                "📸 Processing Receipt:", photo_path="debug_buy_3_processing.png"
            )

            # STEP 6: Extract BOTH Code and Pin (handles 'Show Pin' popup modal + direct top-ups)
            await status_callback("🔄 Checking for voucher Code & Pin / Top-up status...")
            code_found = None
            pin_found = None

            for i in range(15):
                try:
                    recheck_btn = page.locator("text=/recheck/i").first
                    if await recheck_btn.is_visible(timeout=1000):
                        await recheck_btn.click(timeout=2000)
                except Exception:
                    pass

                # Click 'Show Pin' button if visible on the order page
                try:
                    show_pin_btn = page.locator(
                        "button:has-text('Show Pin'), div:has-text('Show Pin'), span:has-text('Show Pin')"
                    ).last
                    if await show_pin_btn.is_visible(timeout=1500):
                        await show_pin_btn.click(force=True)
                        await page.wait_for_timeout(2000)
                except Exception:
                    pass

                await page.wait_for_timeout(2500)

                extracted_data = await page.evaluate("""
                    () => {
                        let code = null;
                        let pin = null;

                        // Method 1: Parse line-by-line from visible text (matches 'Code #01' -> next line, 'Pin' -> next line)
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

                        // Method 2: Fallback regex if modal isn't structured by clean newlines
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
                    # If we found code, wait once more and click Show Pin if pin is still None
                    if not pin_found:
                        try:
                            sp_btn = page.locator("text=Show Pin").first
                            if await sp_btn.is_visible(timeout=800):
                                await sp_btn.click(force=True)
                                await page.wait_for_timeout(1500)
                                continue
                        except Exception:
                            pass
                    break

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
            try:
                await page.goto("https://shop.rooter.gg/", timeout=10000)
            except Exception:
                pass
            await browser.close()
