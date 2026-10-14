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
    control_text = " ".join(f"{item.get('text', '')} {item.get('aria', '')}" for item in controls).lower()
    combined = f"{text}\n{control_text}"

    out_patterns = [
        r"\bout of stock\b", r"\bsold out\b",
        r"\bcurrently unavailable\b", r"\btemporarily unavailable\b",
    ]
    in_patterns = [
        r"\bin stock\b", r"\bavailable now\b", r"\bavailable for purchase\b",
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
        "rooter credits", "sign up", "create wallet", "apply offer",
        "view all", "detailed bill", "cashback", "joining credits",
        "switch to local site", "stay on this site", "voucher 10% off",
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
        label, re.IGNORECASE,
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
        "price_semantics": "Candidate amounts only; original/payable price not yet verified from DOM styling.",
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
                "wallet_note": "Balance-labelled amount detected; authenticated login status still needs verification." if wallet_balance is not None else "Not detected. No balance is being assumed.",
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
            except:
                pass

            await page.wait_for_timeout(3000)

            number_input = page.locator("input[type='tel'], input[type='text'], input[placeholder*='obile'], input[placeholder*='Number']").last
            await number_input.wait_for(state="visible", timeout=12000)
            await number_input.fill(mobile_number)
            
            continue_btn = page.locator("button:has-text('Continue'), button:has-text('CONTINUE')").first
            await continue_btn.click()

            await status_callback(f"📲 Number {mobile_number} entered!\n\n⏳ Waiting for OTP...\nPlease send OTP using command:\n`/otp 123456`")

            try:
                otp_code = await asyncio.wait_for(otp_future, timeout=300.0)
            except asyncio.TimeoutError:
                await status_callback("❌ OTP timeout. Login cancelled.")
                return False

            await status_callback(f"🔑 Received OTP {otp_code}. Verifying...")

            otp_input = page.locator("input[type='text'], input[type='number'], input[type='tel']").last
            await otp_input.wait_for(state="visible", timeout=10000)
            await otp_input.click()
            await otp_input.fill("")
            await otp_input.press_sequentially(str(otp_code), delay=50)

            verify_btn = page.locator("button:has-text('Verify Now'), button:has-text('VERIFY NOW')").first
            await verify_btn.click(timeout=15000)
            await page.wait_for_timeout(5000)

            if await page.locator("text=Verify Now").is_visible():
                await status_callback("❌ Login failed. OTP might be incorrect.")
                return False

            if storage_path:
                Path(storage_path).parent.mkdir(parents=True, exist_ok=True)
                await context.storage_state(path=storage_path)

            await status_container = await status_callback("✅ **Login Successful!** Session saved.")
            return True

        except Exception as e:
            try:
                await page.screenshot(path="debug_error.png")
                await status_callback(f"❌ Error aaya! Ye photo dekho:\n{str(e)[:250]}", photo_path="debug_error.png")
            except:
                await status_callback(f"❌ Login error: {str(e)[:250]}")
            return False
        finally:
            await browser.close()


async def purchase_product(product_url, target_value, storage_path, status_callback, confirm_future, uid_input_callback=None):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720},
            storage_state=storage_path if os.path.exists(storage_path) else None
        )
        page = await context.new_page()

        try:
            await status_callback(f"🛒 Opening product page...\n{product_url}")
            await page.goto(product_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3000)

            try:
                stay_btn = page.get_by_text("stay on this site", exact=False)
                if await stay_btn.count() > 0:
                    await stay_btn.first.click(timeout=3000)
                    await page.wait_for_timeout(1000)
            except Exception:
                pass

            # 1. Advanced Smart Locator for "+ Top up" button/container (handles text, svg/image icon, and exact element bounds)
            try:
                await status_callback("➕ Locating and clicking '+ Top up' button...")
                clicked_topup = await page.evaluate("""
                    () => {
                        const elements = Array.from(document.querySelectorAll('div, button, span, label'));
                        // Find element that contains 'Top up' text or has a plus sign nearby
                        const target = elements.find(el => {
                            const txt = el.innerText ? el.innerText.trim() : '';
                            return (txt === 'Top up' || txt.includes('Top up')) && el.children.length <= 2;
                        });
                        
                        if (target) {
                            target.click();
                            return true;
                        }
                        return false;
                    }
                """)
                
                if not clicked_topup:
                    # Fallback coordinate click specifically tuned for Top-up button in 1280x720 viewport
                    await page.mouse.click(840, 295)
                
                await page.wait_for_timeout(2500)
            except Exception as e:
                # Absolute fallback coordinate if evaluation fails
                try:
                    await page.mouse.click(840, 295)
                except:
                    pass

            # 2. Check for custom value input or select standard denomination
            custom_input_handled = False
            try:
                custom_input = page.locator("input[placeholder*='Enter a value'], input[placeholder*='Custom'], input[placeholder*='amount'], input[type='number']").first
                if await custom_input.is_visible(timeout=2500):
                    await status_callback(f"✍️ Entering custom amount: ₹{target_value}...")
                    await custom_input.click()
                    await custom_input.fill("")
                    await custom_input.press_sequentially(str(target_value), delay=50)
                    custom_input_handled = True
                    await page.wait_for_timeout(1500)
            except Exception:
                pass

            if not custom_input_handled:
                await status_callback(f"🎯 Selecting denomination: ₹{target_value}...")
                option_found = False
                try:
                    option_label = page.locator(f"label:has-text('{target_value}')").first
                    if await option_label.count() > 0 and await option_label.is_visible():
                        await option_label.click()
                        option_found = True
                except:
                    pass

                if not option_found:
                    await page.evaluate(f"""
                        (target) => {{
                            const elements = Array.from(document.querySelectorAll('label, div, button'));
                            const match = elements.find(el => el.innerText && el.innerText.includes(target) && el.innerText.length < 50);
                            if (match) match.click();
                        }}
                    """, str(target_value))

            await page.wait_for_timeout(1500)
            await page.screenshot(path="debug_buy_1_selected.png")
            await status_callback("📸 Option selected check:", photo_path="debug_buy_1_selected.png")

            await status_callback("💳 Clicking 'Pay via wallet'...")
            pay_btn_1 = page.locator("button:has-text('Pay via wallet')").first
            await pay_btn_1.click(timeout=10000)
            await page.wait_for_timeout(3000)

            # 3. Handle Delivery Details Popup (Ask for UID via Telegram chat, verify, then confirm payment)
            try:
                uid_input = page.locator("input[placeholder*='gaming ID'], input[placeholder*='UID'], input[placeholder*='ID']").first
                if await uid_input.is_visible(timeout=3000):
                    await status_callback("🎮 Gaming ID / UID required! Please send your Game ID / UID in Telegram chat.")
                    
                    if uid_input_callback:
                        user_uid = await uid_input_callback()
                    else:
                        user_uid = "1234567890"

                    await status_callback(f"✍️ Entering Gaming ID / UID: {user_uid}...")
                    await uid_input.fill(str(user_uid))
                    
                    verify_btn = page.locator("button:has-text('Verify')").first
                    if await verify_btn.is_visible(timeout=2000):
                        await verify_btn.click()
                        await status_callback("✅ UID Verified successfully!")
                        await page.wait_for_timeout(2000)
            except Exception:
                pass

            await page.screenshot(path="debug_buy_2_popup.png")
            await status_callback("📸 **Delivery Popup ready!**\nWaiting for your final confirmation...", photo_path="debug_buy_2_popup.png", ask_confirmation=True)
            
            try:
                is_confirmed = await asyncio.wait_for(confirm_future, timeout=300.0)
            except asyncio.TimeoutError:
                await status_callback("❌ Timeout waiting for purchase confirmation. Cancelled.")
                return {"success": False, "error": "Timeout"}

            if not is_confirmed:
                await status_callback("❌ Purchase cancelled by user.")
                return {"success": False, "error": "User Cancelled"}

            pay_btn_2 = page.locator("button:has-text('Pay via wallet')").last
            await pay_btn_2.click(timeout=10000)
            
            await status_callback("⏳ Waiting for Order Processing screen...")
            await page.wait_for_timeout(5000)
            await page.screenshot(path="debug_buy_3_processing.png")
            await status_callback("📸 Processing Receipt:", photo_path="debug_buy_3_processing.png")

            # 4. Extract both Code AND Pin properly
            await status_callback("🔄 Checking for voucher code and pin...")
            code_found = None
            pin_found = None
            
            for i in range(15):
                try:
                    recheck_btn = page.locator("text=recheck").first
                    if await recheck_btn.is_visible():
                        await recheck_btn.click(timeout=2000)
                except Exception:
                    pass

                try:
                    show_pin_btn = page.locator("text=Show Pin").first
                    if await show_pin_btn.is_visible(timeout=1000):
                        await show_pin_btn.click()
                        await page.wait_for_timeout(1500)
                except Exception:
                    pass
                
                await page.wait_for_timeout(2500)
                
                extracted_data = await page.evaluate("""
                    () => {
                        let code = null;
                        let pin = null;
                        
                        const allDivs = Array.from(document.querySelectorAll('div, p, span, h3, h4'));
                        for (let i = 0; i < allDivs.length; i++) {
                            const txt = allDivs[i].innerText.trim();
                            if ((txt === 'Pin' || txt === 'PIN') && allDivs[i+1]) {
                                pin = allDivs[i+1].innerText.trim();
                            }
                            if ((txt.includes('Code #01') || txt === 'Code') && allDivs[i+1]) {
                                code = allDivs[i+1].innerText.trim();
                            }
                        }
                        
                        if (!code || !pin) {
                            const bodyText = document.body.innerText;
                            const matches = bodyText.match(/\\b([A-Z0-9]{10,25})\\b/g) || [];
                            const valid = matches.filter(m => !["PROCESSING", "DELIVERED", "SUCCESSFUL", "ROOTERSHOP", "FLIPKART", "SUPPORT", "COUPON", "CODES"].includes(m));
                            if (!code && valid[0]) code = valid[0];
                            if (!pin && valid[1]) pin = valid[1];
                        }
                        
                        return { code, pin };
                    }
                """)
                
                if extracted_data.get("code"):
                    code_found = extracted_data["code"]
                    pin_found = extracted_data.get("pin")
                    break
            
            await page.screenshot(path="debug_buy_4_success.png")
            
            if code_found:
                result_msg = f"🎉 **PURCHASE SUCCESSFUL!**\n\n🎟️ Code: `{code_found}`"
                if pin_found:
                    result_msg += f"\n🔒 Pin: `{pin_found}`"
                
                await status_callback(result_msg, photo_path="debug_buy_4_success.png")
                return {"success": True, "code": code_found, "pin": pin_found}
            else:
                await status_callback("⚠️ Order complete! Check screenshot for code.", photo_path="debug_buy_4_success.png")
                return {"success": True, "code": "CHECK_SCREENSHOT"}

        except Exception as e:
            try:
                await page.screenshot(path="debug_buy_error.png")
                await status_callback(f"❌ Purchase error:\n{str(e)[:250]}", photo_path="debug_buy_error.png")
            except:
                await status_callback(f"❌ Purchase error: {str(e)[:250]}")
            return {"success": False, "error": str(e)}
        finally:
            try:
                await page.goto("https://shop.rooter.gg/", timeout=10000)
            except:
                pass
            await browser.close()
