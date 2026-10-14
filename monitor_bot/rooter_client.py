import os
import re
import asyncio
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright


ALLOWED_HOST = "shop.rooter.gg"


def calculate_selling_price(base_price, margin_percent=0):
    try:
        price = float(base_price)
        margin = float(margin_percent)
        selling_price = price + (price * margin / 100.0)
        return round(selling_price, 2)
    except:
        return base_price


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

            await status_callback("✅ **Login Successful!** Session saved.")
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


async def purchase_product(product_url, target_value, storage_path, status_callback, confirm_future, gaming_uid="1234567890"):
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

            # 1. Check for "+ Top up" button (Gaming products)
            try:
                top_up_btn = page.locator("button:has-text('Top up'), div:has-text('Top up')").first
                if await top_up_btn.is_visible(timeout=2000):
                    await status_callback("➕ Clicking '+ Top up' button...")
                    await top_up_btn.click()
                    await page.wait_for_timeout(1500)
            except Exception:
                pass

            # 2. Check for "Enter Custom Value" input field (e.g., Flipkart Gift Cards)
            custom_input_handled = False
            try:
                custom_input = page.locator("input[placeholder*='Enter a value'], input[placeholder*='Custom'], input[type='number']").first
                if await custom_input.is_visible(timeout=2000):
                    await status_callback(f"✍️ Entering custom amount: ₹{target_value}...")
                    await custom_input.click()
                    await custom_input.fill("")
                    await custom_input.press_sequentially(str(target_value), delay=50)
                    custom_input_handled = True
                    await page.wait_for_timeout(1500)
            except Exception:
                pass

            # 3. If not custom value, select standard denomination button/label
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

            # 4. Handle Delivery Details Popup (Game ID / UID / Phone Number input)
            try:
                uid_input = page.locator("input[placeholder*='gaming ID'], input[placeholder*='UID'], input[placeholder*='ID']").first
                if await uid_input.is_visible(timeout=3000):
                    await status_callback(f"🎮 Entering Gaming ID / UID: {gaming_uid}...")
                    await uid_input.fill(str(gaming_uid))
                    
                    verify_btn = page.locator("button:has-text('Verify')").first
                    if await verify_btn.is_visible(timeout=2000):
                        await verify_btn.click()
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

            # 5. Recheck Loop for Code & Pin Extraction (Including 'Show Pin' handler)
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
                        await page.wait_for_timeout(1000)
                except Exception:
                    pass
                
                await page.wait_for_timeout(2500)
                
                body_text = await page.evaluate("document.body.innerText")
                
                matches = re.findall(r"\b([A-Z0-9]{10,25})\b", body_text)
                valid_codes = [m for m in matches if m not in ["PROCESSING", "DELIVERED", "SUCCESSFUL", "ROOTERSHOP", "FLIPKART", "SUPPORT"]]
                
                if valid_codes:
                    code_found = valid_codes[0]
                    if len(valid_codes) > 1:
                        pin_found = valid_codes[1]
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
