import os
import re
import json
import time
import uuid
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional, Callable, Awaitable, Any
from urllib.parse import urlparse, unquote

from playwright.async_api import async_playwright, Browser, BrowserContext, Playwright

logger = logging.getLogger(__name__)

ALLOWED_HOST = "shop.rooter.gg"
WINDOW_WIDTH = 1366
WINDOW_HEIGHT = 768
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)
VIEWPORT = {"width": WINDOW_WIDTH, "height": WINDOW_HEIGHT}
SHOT_DIR = Path(os.getenv("SCREENSHOT_DIR", "/tmp/rooter_shots"))
SHOT_DIR.mkdir(parents=True, exist_ok=True)


def cleanup_old_screenshots(ttl_hours: int = 72) -> int:
    """Prevents VPS disk exhaustion by deleting debug screenshots older than TTL."""
    cutoff = time.time() - (max(1, ttl_hours) * 3600)
    removed = 0
    try:
        for f in SHOT_DIR.glob("*.png"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


def _build_proxy_config() -> Optional[dict]:
    raw = os.getenv("ROOTER_PROXY_URL", "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.hostname:
        return {"server": raw}
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    cfg: dict[str, Any] = {"server": server}
    if parsed.username:
        cfg["username"] = unquote(parsed.username)
    if parsed.password:
        cfg["password"] = unquote(parsed.password)
    return cfg


def _get_indian_region_cookies() -> list[dict]:
    exp = 1893456000
    return [
        {"name": "COUNTRY", "value": "IN", "domain": "shop.rooter.gg", "path": "/", "expires": exp, "httpOnly": False, "secure": False, "sameSite": "Lax"},
        {"name": "COUNTRY", "value": "IN", "domain": ".rooter.gg", "path": "/", "expires": exp, "httpOnly": False, "secure": True, "sameSite": "Lax"},
        {"name": "COUNTRY_LOCALE", "value": "en-IN", "domain": "shop.rooter.gg", "path": "/", "expires": exp, "httpOnly": True, "secure": False, "sameSite": "Lax"},
        {"name": "COUNTRY_LOCALE", "value": "en-IN", "domain": ".rooter.gg", "path": "/", "expires": exp, "httpOnly": False, "secure": True, "sameSite": "Lax"},
        {"name": "LANGUAGE", "value": "en", "domain": "shop.rooter.gg", "path": "/", "expires": exp, "httpOnly": False, "secure": False, "sameSite": "Lax"},
        {"name": "darkMode", "value": "true", "domain": ".rooter.gg", "path": "/", "expires": exp, "httpOnly": False, "secure": True, "sameSite": "Lax"},
    ]


class BrowserManager:
    """
    Production shared Chromium manager with Idle RAM Reaper:
    - Launches Chromium on demand with full India stealth + Delhi geolocation.
    - Tracks active BrowserContexts via leak-proof close hooks and automatically
      closes Chromium after BROWSER_IDLE_TIMEOUT_SECONDS of inactivity so idle
      VPS RAM drops from ~900MB down to ~80-120MB.
    """

    def __init__(self, idle_timeout_seconds: int = 120):
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._lock = asyncio.Lock()
        self._active_contexts: int = 0
        self._last_used_mono: float = time.monotonic()
        self._idle_timeout_seconds: int = max(30, idle_timeout_seconds)
        self._reaper_task: Optional[asyncio.Task] = None

    def configure_idle_timeout(self, seconds: int):
        self._idle_timeout_seconds = max(30, int(seconds))

    def _ensure_reaper_running(self):
        if self._reaper_task is None or self._reaper_task.done():
            try:
                self._reaper_task = asyncio.create_task(
                    self._idle_reaper_loop(), name="browser_ram_reaper"
                )
            except RuntimeError:
                pass

    async def _idle_reaper_loop(self):
        while True:
            await asyncio.sleep(20)
            async with self._lock:
                if (
                    self._browser is not None
                    and self._active_contexts <= 0
                    and (time.monotonic() - self._last_used_mono) >= self._idle_timeout_seconds
                ):
                    logger.info(
                        "Browser idle for %ds — closing Chromium to reclaim VPS RAM",
                        self._idle_timeout_seconds,
                    )
                    await self._cleanup_unlocked()
                    cleanup_old_screenshots(int(os.getenv("SCREENSHOT_TTL_HOURS", "72")))

    async def get_browser(self) -> Browser:
        async with self._lock:
            self._last_used_mono = time.monotonic()
            if self._browser is not None and self._browser.is_connected():
                return self._browser

            await self._cleanup_unlocked()
            self._playwright = await async_playwright().start()
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-accelerated-2d-canvas",
                    "--disable-gpu",
                    "--disable-infobars",
                    "--window-position=0,0",
                    "--ignore-certificate-errors",
                    "--ignore-certificate-errors-spki-list",
                    "--disable-blink-features=AutomationControlled",
                    f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}",
                    "--force-device-scale-factor=1",
                    "--disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--disable-default-apps",
                    "--metrics-recording-only",
                    "--mute-audio",
                    "--no-first-run",
                    "--lang=en-IN,en",
                ],
            }
            proxy_cfg = _build_proxy_config()
            if proxy_cfg:
                launch_kwargs["proxy"] = proxy_cfg
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            self._ensure_reaper_running()
            logger.info("Shared Playwright Chromium started (proxy=%s)", bool(proxy_cfg))
            return self._browser

    async def new_context(self, storage_path: Optional[str] = None) -> BrowserContext:
        browser = await self.get_browser()
        context_args: dict[str, Any] = {
            "viewport": VIEWPORT,
            "screen": VIEWPORT,
            "user_agent": USER_AGENT,
            "is_mobile": False,
            "has_touch": False,
            "locale": "en-IN",
            "timezone_id": "Asia/Kolkata",
            "geolocation": {"latitude": 28.6139, "longitude": 77.2090},
            "permissions": ["geolocation"],
        }
        if storage_path and Path(storage_path).is_file():
            context_args["storage_state"] = str(storage_path)

        context = await browser.new_context(**context_args)
        async with self._lock:
            self._active_contexts += 1
            self._last_used_mono = time.monotonic()

        released = {"done": False}

        def _mark_closed(*_args):
            if not released["done"]:
                released["done"] = True
                self._active_contexts = max(0, self._active_contexts - 1)
                self._last_used_mono = time.monotonic()

        try:
            context.on("close", _mark_closed)
        except Exception:
            pass
        setattr(context, "_bot_mark_closed", _mark_closed)

        try:
            await context.add_cookies(_get_indian_region_cookies())
        except Exception:
            pass

        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'languages', { get: () => ['en-IN', 'en', 'hi'] });
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
            window.chrome = { runtime: {} };
            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) => (
                parameters.name === 'notifications' ?
                    Promise.resolve({ state: Notification.permission }) :
                    originalQuery(parameters)
            );
            try {
                localStorage.setItem('COUNTRY', 'IN');
                localStorage.setItem('COUNTRY_LOCALE', 'en-IN');
                localStorage.setItem('LANGUAGE', 'en');
            } catch (e) {}
            const clickStayOnSite = () => {
                try {
                    const allEls = document.querySelectorAll('button, p, span, div, a');
                    for (const el of allEls) {
                        const directText = (el.innerText || el.textContent || '').trim().toLowerCase();
                        if (directText === 'no, stay on this site' || directText === 'stay on this site') {
                            const rect = el.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) {
                                ['mousedown', 'mouseup', 'click'].forEach(evtType => {
                                    el.dispatchEvent(new MouseEvent(evtType, {
                                        view: window, bubbles: true, cancelable: true, buttons: 1
                                    }));
                                });
                                if (typeof el.click === 'function') el.click();
                            }
                        }
                    }
                } catch (e) {}
            };
            setInterval(clickStayOnSite, 400);
        """)
        return context

    async def release_context(self, context: Optional[BrowserContext]):
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
            marker = getattr(context, "_bot_mark_closed", None)
            if callable(marker):
                marker()

    @asynccontextmanager
    async def managed_context(self, storage_path: Optional[str] = None):
        ctx = await self.new_context(storage_path)
        try:
            yield ctx
        finally:
            await self.release_context(ctx)

    async def shutdown(self):
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
        async with self._lock:
            await self._cleanup_unlocked()

    async def _cleanup_unlocked(self):
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


browser_manager = BrowserManager(
    idle_timeout_seconds=int(os.getenv("BROWSER_IDLE_TIMEOUT_SECONDS", "120"))
)


async def shutdown_browser():
    await browser_manager.shutdown()


async def _wait_visible(locator, timeout: int = 3000) -> bool:
    """Reliable visibility wait (Playwright ignores timeout on locator.is_visible())."""
    try:
        await locator.wait_for(state="visible", timeout=timeout)
        return True
    except Exception:
        return False


def _shot_path(prefix: str, run_id: Optional[str] = None) -> str:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    tag = re.sub(r"[^a-zA-Z0-9_-]", "", str(run_id or uuid.uuid4().hex[:10]))[:24]
    return str(SHOT_DIR / f"{tag}_{prefix}.png")


def validate_product_url(product_url: str) -> str:
    parsed = urlparse(product_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_HOST
        or parsed.username
        or parsed.password
        or not parsed.path.startswith("/product/")
    ):
        raise ValueError("Only HTTPS shop.rooter.gg/product/ URLs are allowed.")
    return f"https://{ALLOWED_HOST}{parsed.path}"


def normalize_text(value: Optional[str]) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def strip_unit_prices(text: Optional[str]) -> str:
    """Removes per-unit rate annotations like '(₹1.25/UC)' and cashback lines before price parsing."""
    cleaned = re.sub(
        r"you\s+will\s+get\s+(?:₹|Rs\.?\s*)?\s*[0-9,]+(?:\.[0-9]+)?\s*credits?",
        " ",
        text or "",
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\(?\s*(?:₹|Rs\.?\s*)\s*[0-9,]+(?:\.[0-9]+)?\s*/\s*[a-zA-Z0-9]+\s*\)?",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def parse_price(text: Optional[str]) -> list[str]:
    cleaned = strip_unit_prices(text)
    matches = re.findall(
        r"(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)",
        cleaned,
        flags=re.IGNORECASE,
    )
    return [value.replace(",", "") for value in matches]


def _to_float(val: Any) -> Optional[float]:
    try:
        return round(float(str(val).replace(",", "").strip()), 2)
    except (TypeError, ValueError):
        return None


def _clean_denomination_text(label: str) -> str:
    cleaned = strip_unit_prices(label)
    cleaned = re.sub(
        r"\b(?:out\s*of\s*stock|sold\s*out|currently\s*unavailable|temporarily\s*unavailable|unavailable|fast\s*selling|best\s*seller|popular|hot)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return normalize_text(cleaned) or normalize_text(label)


def classify_stock(body_text: str, controls: list[dict]) -> tuple[str, str]:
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


def is_product_option(label: str) -> bool:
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
        "unlock reward",
    )
    if any(word in lower for word in excluded):
        return False
    if re.search(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|pokecoins?|coins?|robux|months?|days?|weeks?|years?)\b",
        lower,
    ):
        return True
    if re.search(
        r"\b(gift card|gift voucher|membership|subscription|game pass|premium|super|annual|plan|wallet code)\b",
        lower,
    ):
        return True
    if re.search(r"(?:₹|Rs\.?\s*)\s*[\d,]+", strip_unit_prices(text), re.IGNORECASE):
        return True
    return False


def make_option(label: str, tag: str = "label", disabled: bool = False) -> dict:
    label = normalize_text(label)
    prices = parse_price(label)
    denomination_match = re.search(
        r"\b\d[\d,]*(?:\.\d+)?\s*(?:uc|diamonds?|pokecoins?|coins?|robux|days?|weeks?|months?|years?)\b",
        label,
        re.IGNORECASE,
    )
    denomination = (
        denomination_match.group(0)
        if denomination_match
        else _clean_denomination_text(label)
    )
    lower = label.lower()

    if re.search(r"\bout of stock\b|\bsold out\b|\bunavailable\b", lower):
        stock_status = "OUT OF STOCK"
    elif disabled:
        stock_status = "OUT OF STOCK"
    elif prices:
        stock_status = "IN STOCK"
    else:
        stock_status = "OUT OF STOCK"

    float_prices = [p for p in (_to_float(x) for x in prices) if p is not None and p > 0]
    p_float = min(float_prices) if float_prices else None
    o_float = max(float_prices) if float_prices else None

    payable_candidate = str(p_float) if p_float is not None else None
    original_candidate = str(o_float) if o_float is not None else None

    discount_percent = 0.0
    if p_float is not None and o_float is not None and o_float > p_float and o_float > 0:
        discount_percent = round(((o_float - p_float) / o_float) * 100.0, 2)

    return {
        "label": label,
        "denomination": denomination,
        "prices_found": prices,
        "payable_price_candidate": payable_candidate,
        "original_price_candidate": original_candidate,
        "discount_percent": discount_percent,
        "tag": tag,
        "disabled": disabled,
        "stock_status": stock_status,
    }


def _sanitize_payload_preview(raw_post: str, limit: int = 950) -> str:
    """Masks any sensitive token/auth field values while preserving checkout payload fields."""
    if not raw_post:
        return ""
    masked = re.sub(
        r'("(?:[^"]*(?:token|auth|secret|password)[^"]*)"\s*:\s*")[^"]*(")',
        r'\1***\2',
        raw_post,
        flags=re.IGNORECASE,
    )
    return masked[:limit]


def _deep_extract_voucher_fields(obj: Any) -> dict:
    """API-First self-healing extractor: pulls orderId, voucher code, and pin from Rooter JSON regardless of DOM redesign."""
    found: dict[str, Optional[str]] = {"order_id": None, "code": None, "pin": None}

    def _walk(node: Any):
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if isinstance(v, (str, int)) and str(v).strip():
                    sv = str(v).strip()
                    if not found["order_id"] and kl in ("uniqueorderid", "orderid", "order_id") and len(sv) >= 6:
                        found["order_id"] = sv
                    elif (
                        not found["code"]
                        and kl in ("vouchercode", "voucher_code", "cardnumber", "card_number", "redeemcode", "redeem_code", "code")
                        and 8 <= len(sv) <= 32
                        and not sv.startswith("MO_")
                    ):
                        if re.match(r"^[A-Za-z0-9-]+$", sv) and any(c.isdigit() for c in sv):
                            found["code"] = sv
                    elif (
                        not found["pin"]
                        and kl in ("voucherpin", "voucher_pin", "cardpin", "card_pin", "pin")
                        and 4 <= len(sv) <= 16
                    ):
                        if re.match(r"^[A-Za-z0-9-]+$", sv):
                            found["pin"] = sv
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return found


async def _extract_wallet_and_auth_state(page) -> dict:
    """Accurately inspects header & wallet indicators without mistaking product prices for wallet balance."""
    data = await page.evaluate(r"""
        () => {
            const bodyText = document.body ? (document.body.innerText || '') : '';
            const header = document.querySelector('header') || document.querySelector('nav');
            const headerText = header ? (header.innerText || '') : '';
            const headerBtns = header
                ? Array.from(header.querySelectorAll('button, a')).map(el => (el.innerText || '').trim().toLowerCase())
                : [];
            const hasLoginPrompt = headerBtns.some(t => t === 'login' || t === 'sign in' || t === 'log in');

            let headerBalance = null;
            if (header) {
                const headerMatches = headerText.match(/(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)/i);
                if (headerMatches) headerBalance = headerMatches[1].replace(/,/g, '');
            }

            let labeledBalance = null;
            const labeledMatch = bodyText.match(
                /(?:wallet balance|closing wallet balance|available balance|my balance|rooter wallet|wallet)\s*[:\-]?\s*(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)/i
            );
            if (labeledMatch) labeledBalance = labeledMatch[1].replace(/,/g, '');

            let hasUserAuth = false;
            try { hasUserAuth = Boolean(window.localStorage.getItem('user_auth')); } catch (e) {}
            return { hasLoginPrompt, headerBalance, labeledBalance, hasUserAuth };
        }
    """)
    balance_str = data.get("labeledBalance") or data.get("headerBalance")
    wallet_balance = _to_float(balance_str)
    logged_in = (not data.get("hasLoginPrompt")) and (
        wallet_balance is not None or bool(data.get("hasUserAuth"))
    )
    return {
        "logged_in": logged_in,
        "wallet_balance": wallet_balance,
        "has_login_prompt": bool(data.get("hasLoginPrompt")),
    }


async def click_top_up_tab_if_present(page, status_callback=None) -> bool:
    """Reliably locates the '+ Top up' / 'Top up' tab using TreeWalker and clicks it whenever present."""
    try:
        before_labels = await page.evaluate(r"""
            () => Array.from(document.querySelectorAll('label'))
                .map(el => (el.innerText || '').replace(/\s+/g, ' ').trim())
                .filter(Boolean).slice(0, 6).join('|')
        """)

        tab_info = await page.evaluate(r"""
            () => {
                document.querySelectorAll('[data-bot-topup-tab]').forEach(e => e.removeAttribute('data-bot-topup-tab'));
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
                let node;
                while ((node = walker.nextNode())) {
                    const txt = (node.nodeValue || '').replace(/\s+/g, ' ').trim().toLowerCase();
                    if (!/^(\+\s*)?(?:direct\s+)?top[\s-]*up$/.test(txt)) continue;
                    let el = node.parentElement;
                    let bestEl = null;
                    for (let depth = 0; depth < 6 && el; depth++) {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        const visible = (
                            style.display !== 'none' && style.visibility !== 'hidden' &&
                            Number(style.opacity) !== 0 && rect.width > 0 && rect.height > 0
                        );
                        if (visible && rect.top > 100 && rect.top < 550 && rect.height >= 26 && rect.height <= 90 && rect.width >= 75 && rect.width <= 380) {
                            bestEl = el;
                            if (el.tagName === 'BUTTON' || el.getAttribute('role') === 'tab' || el.getAttribute('role') === 'button') break;
                        }
                        el = el.parentElement;
                    }
                    if (!bestEl && node.parentElement) {
                        const r0 = node.parentElement.getBoundingClientRect();
                        if (r0.width > 10 && r0.height > 10 && r0.top > 100 && r0.top < 550) bestEl = node.parentElement;
                    }
                    if (bestEl) {
                        const rect = bestEl.getBoundingClientRect();
                        bestEl.setAttribute('data-bot-topup-tab', '1');
                        return { found: true, x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
                    }
                }
                return { found: false };
            }
        """)
        if not tab_info or not tab_info.get("found"):
            return False

        await page.mouse.move(tab_info["x"], tab_info["y"])
        await page.wait_for_timeout(150)
        await page.mouse.click(tab_info["x"], tab_info["y"])
        await page.wait_for_timeout(1800)

        after_labels = await page.evaluate(r"""
            () => Array.from(document.querySelectorAll('label'))
                .map(el => (el.innerText || '').replace(/\s+/g, ' ').trim())
                .filter(Boolean).slice(0, 6).join('|')
        """)
        if before_labels and after_labels == before_labels:
            try:
                tab_loc = page.locator("[data-bot-topup-tab='1']").first
                await tab_loc.click(force=True, timeout=3000)
                await page.wait_for_timeout(1800)
            except Exception:
                pass
        return True
    except Exception as e:
        logger.debug("Top-up tab click error: %s", e)
        return False


async def handle_popup_and_banners(page):
    for phrase in ("No, stay on this site", "stay on this site"):
        try:
            stay_btn = page.get_by_text(phrase, exact=False).first
            if await _wait_visible(stay_btn, timeout=1200):
                await stay_btn.click(timeout=2500)
                await page.wait_for_timeout(700)
                break
        except Exception:
            pass
    try:
        close_banner = page.locator(
            "header ~ div button, [class*='banner'] button, [class*='sale'] button, svg[class*='close']"
        ).first
        if await _wait_visible(close_banner, timeout=800):
            await close_banner.click()
            await page.wait_for_timeout(500)
    except Exception:
        pass


async def check_account_session(storage_path: str) -> dict:
    """Verifies whether a saved account session is active and fetches its real wallet balance."""
    if not storage_path or not Path(storage_path).is_file():
        return {"healthy": False, "logged_in": False, "wallet_balance": None, "reason": "Session file missing"}

    async with browser_manager.managed_context(storage_path) as context:
        page = await context.new_page()
        try:
            await page.goto("https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2800)
            await handle_popup_and_banners(page)
            auth_state = await _extract_wallet_and_auth_state(page)
            if not auth_state["logged_in"]:
                return {
                    "healthy": False,
                    "logged_in": False,
                    "wallet_balance": auth_state["wallet_balance"],
                    "reason": "Session expired or not logged in",
                }
            return {
                "healthy": True,
                "logged_in": True,
                "wallet_balance": auth_state["wallet_balance"],
                "reason": "Session active",
            }
        except Exception as e:
            return {
                "healthy": False,
                "logged_in": False,
                "wallet_balance": None,
                "reason": f"Verification error: {str(e)[:150]}",
            }


async def perform_login(
    mobile_number: str,
    otp_future: asyncio.Future,
    storage_path: str,
    status_callback: Optional[Callable[..., Awaitable[Any]]] = None,
) -> dict:
    """Logs in to Rooter via Mobile Number + OTP and saves Playwright storage_state."""
    run_id = f"login_{uuid.uuid4().hex[:8]}"

    async def _notify(msg: str, photo_path: Optional[str] = None):
        if status_callback:
            try:
                if photo_path:
                    await status_callback(msg, photo_path=photo_path)
                else:
                    await status_callback(msg)
            except TypeError:
                await status_callback(msg)

    clean_mobile = re.sub(r"[^\d+]", "", (mobile_number or "").strip())
    if len(re.sub(r"\D", "", clean_mobile)) < 10:
        await _notify("❌ Invalid mobile number. Please enter a valid 10-digit number.")
        return {"success": False, "error": "Invalid mobile number"}

    async with browser_manager.managed_context(storage_path=None) as context:
        page = await context.new_page()
        try:
            await _notify("🌐 Opening Rooter website...")
            await page.goto("https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3500)
            await handle_popup_and_banners(page)

            await _notify("🖱️ Opening Login popup...")
            opened_login = False
            for selector in (
                "header button:has-text('Login')",
                "header button:has-text('Sign In')",
                "header a:has-text('Login')",
                "header svg",
            ):
                try:
                    loc = page.locator(selector).last
                    if await _wait_visible(loc, timeout=1500):
                        await loc.click(force=True, timeout=2500)
                        await page.wait_for_timeout(1200)
                        opened_login = True
                        break
                except Exception:
                    pass
            if not opened_login:
                await page.mouse.click(1310, 40)
                await page.wait_for_timeout(900)
                await page.mouse.click(1250, 40)
                await page.wait_for_timeout(1200)

            number_input = page.locator(
                "input[type='tel'], input[placeholder*='obile' i], input[placeholder*='Number' i], input[type='text']"
            ).last
            await number_input.wait_for(state="visible", timeout=12000)
            await number_input.click()
            await number_input.fill("")
            await number_input.press_sequentially(clean_mobile, delay=40)

            continue_btn = page.locator(
                "button:has-text('Continue'), button:has-text('CONTINUE'), button:has-text('Send OTP'), button:has-text('Get OTP')"
            ).first
            await continue_btn.click(timeout=10000)
            await _notify(
                f"📱 Number `{clean_mobile}` entered!\n\n"
                "⏳ Waiting for OTP (5 min timeout)...\n"
                "Seedha OTP digits chat mein bhej do (e.g. `123456`) ya `/otp 123456`:"
            )

            try:
                otp_code = await asyncio.wait_for(otp_future, timeout=300.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                await _notify("❌ OTP timeout or login cancelled.")
                return {"success": False, "error": "OTP timeout or cancelled"}

            otp_str = re.sub(r"\D", "", str(otp_code or "").strip())
            if not otp_str:
                await _notify("❌ Invalid OTP format.")
                return {"success": False, "error": "Invalid OTP format"}

            await _notify("🔐 OTP received. Verifying...")
            otp_input = page.locator(
                "input[autocomplete='one-time-code'], input[placeholder*='OTP' i], input[type='tel'], input[type='number'], input[type='text']"
            ).last
            await otp_input.wait_for(state="visible", timeout=10000)
            await otp_input.click()
            await otp_input.fill("")
            await otp_input.press_sequentially(otp_str, delay=50)

            verify_btn = page.locator(
                "button:has-text('Verify Now'), button:has-text('VERIFY NOW'), button:has-text('Verify')"
            ).first
            await verify_btn.click(timeout=15000)
            await page.wait_for_timeout(4500)

            if await _wait_visible(page.locator("text=/Verify Now|Invalid OTP|Incorrect OTP/i").first, timeout=1500):
                err_shot = _shot_path("login_otp_fail", run_id)
                await page.screenshot(path=err_shot)
                await _notify("❌ Login failed. OTP incorrect or expired.", photo_path=err_shot)
                return {"success": False, "error": "OTP verification failed"}

            target_path = Path(storage_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(target_path))
            auth_state = await _extract_wallet_and_auth_state(page)
            bal = auth_state.get("wallet_balance")
            bal_line = f"\n💰 Wallet Balance: ₹{bal:.2f}" if bal is not None else ""
            await _notify(f"✅ *Login Successful! Session saved.*{bal_line}")
            return {
                "success": True,
                "wallet_balance": bal,
                "logged_in": auth_state.get("logged_in", True),
                "storage_path": str(target_path),
            }
        except Exception as e:
            err_shot = _shot_path("login_error", run_id)
            try:
                await page.screenshot(path=err_shot)
                await _notify(f"❌ Login error:\n{str(e)[:250]}", photo_path=err_shot)
            except Exception:
                await _notify(f"❌ Login error: {str(e)[:250]}")
            return {"success": False, "error": str(e)}


async def import_cookie_detailed(
    raw_input: str,
    caption: Optional[str] = None,
    storage_path: str = "session_state.json",
) -> dict:
    """Structured cookie/token importer for Website Admin Panel APIs (supports Playwright JSON, EditThisCookie array, or raw user_auth)."""
    try:
        text_data = (raw_input or "").strip() or (caption or "").strip()
        if not text_data:
            return {"ok": False, "message": "❌ Koi token ya cookie JSON nahi mila!", "wallet_balance": None, "logged_in": False}

        future_expiry = int(time.time()) + (365 * 24 * 3600)
        storage_data = None
        user_auth = ""
        device_id = f"dev_{uuid.uuid4().hex[:16]}"
        client_id = f"client_{uuid.uuid4().hex[:16]}"

        if text_data.startswith("{") or text_data.startswith("["):
            try:
                parsed_json = json.loads(text_data)
                if isinstance(parsed_json, dict) and isinstance(parsed_json.get("cookies"), list):
                    for ck in parsed_json["cookies"]:
                        if isinstance(ck, dict) and ck.get("expires", 0) and ck["expires"] < int(time.time()) + 86400:
                            ck["expires"] = future_expiry
                    storage_data = parsed_json
                elif isinstance(parsed_json, list):
                    norm_cookies = list(_get_indian_region_cookies())
                    for item in parsed_json:
                        if isinstance(item, dict) and "name" in item and "value" in item:
                            norm_cookies.append({
                                "name": str(item["name"]),
                                "value": str(item["value"]),
                                "domain": str(item.get("domain", ".rooter.gg")),
                                "path": str(item.get("path", "/")),
                                "expires": float(item.get("expirationDate") or item.get("expires") or future_expiry),
                                "httpOnly": bool(item.get("httpOnly", False)),
                                "secure": bool(item.get("secure", True)),
                                "sameSite": "Lax",
                            })
                    storage_data = {"cookies": norm_cookies, "origins": []}
                elif isinstance(parsed_json, dict):
                    user_auth = parsed_json.get("user_auth") or parsed_json.get("token") or parsed_json.get("cookie", "")
                    device_id = parsed_json.get("deviceId") or parsed_json.get("device_id") or device_id
                    client_id = parsed_json.get("client_id") or client_id
            except Exception:
                user_auth = text_data
        else:
            user_auth = text_data

        if storage_data is None:
            if not user_auth:
                return {"ok": False, "message": "❌ Token ya user_auth extract nahi ho paya!", "wallet_balance": None, "logged_in": False}
            storage_data = {
                "cookies": _get_indian_region_cookies() + [
                    {"name": "user_auth", "value": user_auth, "domain": ".rooter.gg", "path": "/", "expires": future_expiry, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                    {"name": "deviceId", "value": device_id, "domain": ".rooter.gg", "path": "/", "expires": future_expiry, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                    {"name": "client_id", "value": client_id, "domain": ".rooter.gg", "path": "/", "expires": future_expiry, "httpOnly": False, "secure": True, "sameSite": "Lax"},
                ],
                "origins": [{
                    "origin": "https://shop.rooter.gg",
                    "localStorage": [
                        {"name": "COUNTRY", "value": "IN"},
                        {"name": "COUNTRY_LOCALE", "value": "en-IN"},
                        {"name": "LANGUAGE", "value": "en"},
                        {"name": "user_auth", "value": user_auth},
                        {"name": "deviceId", "value": device_id},
                        {"name": "client_id", "value": client_id},
                    ],
                }],
            }

        target_path = Path(storage_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("w", encoding="utf-8") as f:
            json.dump(storage_data, f, indent=2)

        session_info = await check_account_session(str(target_path))
        bal = session_info.get("wallet_balance")
        logged_in = bool(session_info.get("logged_in"))
        if logged_in:
            wallet_info = f"💰 Wallet Balance: ₹{bal:.2f}" if bal is not None else "✅ Session Active!"
            return {
                "ok": True,
                "message": f"✅ *Cookie / Token Imported Successfully!*\n\n{wallet_info}",
                "wallet_balance": bal,
                "logged_in": True,
            }
        return {
            "ok": True,
            "message": f"⚠️ Cookie saved, lekin login verify nahi hua ({session_info.get('reason')}). Check via Screenshot.",
            "wallet_balance": bal,
            "logged_in": False,
        }
    except Exception as e:
        return {"ok": False, "message": f"❌ Cookie import failed: {str(e)[:250]}", "wallet_balance": None, "logged_in": False}


async def handle_cookie_import(
    raw_input: str,
    caption: Optional[str] = None,
    storage_path: str = "session_state.json",
) -> tuple[bool, str]:
    """Backward-compatible 2-tuple wrapper used by Telegram main.py."""
    res = await import_cookie_detailed(raw_input, caption, storage_path)
    return bool(res["ok"]), str(res["message"])


async def take_manual_screenshot(storage_path: Optional[str] = None, url: str = "https://shop.rooter.gg/"):
    screenshot_path = _shot_path("manual_debug")
    async with browser_manager.managed_context(storage_path) as context:
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
            await handle_popup_and_banners(page)
            await page.screenshot(path=screenshot_path)
            return True, screenshot_path, None
        except Exception as e:
            return False, None, str(e)


async def fetch_live_denominations(product_url: str, storage_path: Optional[str] = None) -> dict:
    """
    Fetches live denominations with multi-fallback pack detection and UI-Drift detection.
    Whenever a product has both Voucher and Top-Up tabs, switches to Top-Up tab first.
    """
    clean_url = validate_product_url(product_url)
    async with browser_manager.managed_context(storage_path) as context:
        page = await context.new_page()
        response = await page.goto(clean_url, wait_until="domcontentloaded", timeout=60000)
        http_status = response.status if response else 0
        await page.wait_for_timeout(3200)
        await handle_popup_and_banners(page)

        is_topup_mode = await click_top_up_tab_if_present(page, status_callback=None)

        allow_custom = False
        custom_input = page.locator(
            "input[placeholder*='Enter a value' i], input[placeholder*='Custom' i], input[placeholder*='value between' i]"
        ).first
        if await _wait_visible(custom_input, timeout=1800):
            try:
                if not await custom_input.is_disabled():
                    allow_custom = True
            except Exception:
                allow_custom = True

        # Multi-layer self-healing pack scanner: primary <label>, fallback [role=radio]/[role=option]
        raw_cards = await page.evaluate(r"""
            () => {
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 50 && rect.height > 32 && rect.top > 160;
                };
                let els = Array.from(document.querySelectorAll('label')).filter(visible);
                if (els.length === 0) {
                    els = Array.from(document.querySelectorAll('[role="radio"], [role="option"], [data-testid*="pack"]')).filter(visible);
                }
                const results = [];
                for (const el of els) {
                    const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
                    if (!txt || txt.length > 180) continue;
                    const disabled = Boolean(
                        el.disabled || el.getAttribute('aria-disabled') === 'true' ||
                        el.closest('[aria-disabled="true"], [data-disabled="true"]')
                    );
                    results.push({ text: txt, disabled });
                }
                return results;
            }
        """)

        in_stock_options, oos_options, all_options = [], [], []
        seen = set()

        for item in raw_cards:
            text = normalize_text(item.get("text", ""))
            if not text or not is_product_option(text):
                continue
            clean_lbl = normalize_text(
                re.sub(
                    r"(?:you\s+will\s+get\s+(?:₹|Rs\.?\s*)?\s*[0-9,]+(?:\.[0-9]+)?\s*credits?|\s*[-−]\s*\d+\s*\+\s*)",
                    " ",
                    text,
                    flags=re.IGNORECASE,
                )
            )
            key = clean_lbl.lower()
            if key in seen:
                continue
            seen.add(key)

            opt = make_option(clean_lbl, tag="label", disabled=bool(item.get("disabled")))
            all_options.append(opt)

            if opt["stock_status"] != "IN STOCK" or not opt["payable_price_candidate"]:
                oos_options.append(opt["denomination"])
                continue

            payable_price = opt["payable_price_candidate"]
            face_value = opt["original_price_candidate"] or payable_price
            clean_disp = (
                f"{opt['denomination']} — Pay ₹{payable_price}"
                if opt["discount_percent"] > 0
                else f"{opt['denomination']} (₹{payable_price})"
            )
            in_stock_options.append({
                "label": clean_lbl,
                "denomination": opt["denomination"],
                "value": payable_price,
                "payable_price": _to_float(payable_price),
                "face_value": _to_float(face_value),
                "discount_percent": opt["discount_percent"],
                "in_stock": True,
                "display": clean_disp,
            })

        ui_drift_suspected = (
            http_status == 200
            and len(all_options) == 0
            and not allow_custom
        )
        drift_shot = None
        if ui_drift_suspected:
            drift_shot = _shot_path("ui_drift_sync")
            try:
                await page.screenshot(path=drift_shot)
            except Exception:
                drift_shot = None

        return {
            "http_status": http_status,
            "options": in_stock_options,
            "oos_options": oos_options,
            "all_options": all_options,
            "out_of_stock_count": len(oos_options),
            "allow_custom": allow_custom,
            "is_topup_mode": is_topup_mode,
            "ui_drift_suspected": ui_drift_suspected,
            "drift_screenshot_path": drift_shot,
        }


async def inspect_product(product_url: str, storage_path: Optional[str] = None) -> dict:
    clean_url = validate_product_url(product_url)
    effective_storage = storage_path or os.getenv("ROOTER_STORAGE_STATE_PATH", "session_state.json").strip()
    async with browser_manager.managed_context(effective_storage) as context:
        page = await context.new_page()
        response = await page.goto(clean_url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        await handle_popup_and_banners(page)
        await click_top_up_tab_if_present(page)

        page_data = await page.evaluate(r"""
            () => {
                const visible = (el) => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity) !== 0 && rect.width > 0 && rect.height > 0;
                };
                const selectors = ["button", '[role="button"]', "input", "select", "option", "label", '[role="radio"]', '[role="option"]'];
                const controls = Array.from(document.querySelectorAll(selectors.join(","))).filter(visible).map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || el.textContent || el.value || "").trim(),
                    aria: (el.getAttribute("aria-label") || el.getAttribute("title") || ""),
                    disabled: Boolean(el.disabled || el.getAttribute("aria-disabled") === "true")
                }));
                const labels = Array.from(document.querySelectorAll("label")).filter(visible).map(el => ({
                    text: (el.innerText || el.textContent || "").trim(),
                    disabled: Boolean(el.closest('[aria-disabled="true"], [data-disabled="true"]'))
                }));
                return { bodyText: document.body ? document.body.innerText : "", controls, labels };
            }
        """)
        options, seen = [], set()
        for item in page_data["labels"]:
            label = normalize_text(item.get("text", ""))
            if not label or not is_product_option(label) or label.lower() in seen:
                continue
            seen.add(label.lower())
            options.append(make_option(label=label, tag="label", disabled=item.get("disabled", False)))
        stock_status, stock_reason = classify_stock(page_data["bodyText"], page_data["controls"])
        auth_state = await _extract_wallet_and_auth_state(page)
        return {
            "status": response.status if response else None,
            "title": await page.title(),
            "url": page.url,
            "body_text": page_data["bodyText"],
            "controls": page_data["controls"],
            "options": options,
            "stock_status": stock_status,
            "stock_reason": stock_reason,
            "wallet_balance": auth_state.get("wallet_balance"),
            "logged_in": auth_state.get("logged_in"),
        }


async def inspect_rooter() -> dict:
    base_url = os.getenv("ROOTER_BASE_URL", "https://shop.rooter.gg").rstrip("/")
    async with browser_manager.managed_context(storage_path=None) as context:
        page = await context.new_page()
        response = await page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        await handle_popup_and_banners(page)
        products = await page.locator("a:visible").evaluate_all(r"""
            links => links.map(a => ({
                name: (a.innerText || a.getAttribute("aria-label") || "").trim(),
                url: a.href
            })).filter(item => item.url.startsWith("https://shop.rooter.gg/product/"))
        """)
        unique, seen = [], set()
        for p in products:
            clean_u = p["url"].split("?")[0]
            if clean_u not in seen:
                seen.add(clean_u)
                unique.append({"name": p["name"], "url": clean_u})
        return {"status": response.status if response else None, "title": await page.title(), "url": page.url, "products": unique}


async def _find_checkout_button(page):
    selectors = (
        "button:has-text('Pay via wallet')",
        "button:has-text('Pay ₹')",
        "button:has-text('Pay Rs')",
        "button:has-text('Buy Now')",
        "button:has-text('Proceed to Pay')",
        "button:has-text('Checkout')",
    )
    for sel in selectors:
        loc = page.locator(sel).first
        if await _wait_visible(loc, timeout=1800):
            return loc
    return None


async def _find_foreground_pay_button_coords(page) -> Optional[dict]:
    """Uses document.elementFromPoint(cx, cy) to guarantee we click ONLY the topmost unoccluded modal Pay button."""
    return await page.evaluate(r"""
        () => {
            document.querySelectorAll('[data-bot-modal-pay]').forEach(e => e.removeAttribute('data-bot-modal-pay'));
            const btns = Array.from(document.querySelectorAll('button'));
            const candidates = [];
            for (const b of btns) {
                const style = window.getComputedStyle(b);
                const rect = b.getBoundingClientRect();
                if (style.display === 'none' || style.visibility === 'hidden' || rect.width < 40 || rect.height < 20) continue;
                const txt = (b.innerText || '').trim().toLowerCase();
                if (!(txt.includes('pay via wallet') || txt.includes('pay ₹') || txt.includes('pay rs') || txt.includes('confirm & pay'))) continue;
                const cx = rect.left + rect.width / 2;
                const cy = rect.top + rect.height / 2;
                if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) continue;
                const topEl = document.elementFromPoint(cx, cy);
                const isTopmost = Boolean(topEl && (topEl === b || b.contains(topEl)));
                candidates.push({
                    el: b, cx, cy, isTopmost,
                    centerDist: Math.abs(cx - window.innerWidth / 2),
                    disabled: Boolean(b.disabled || b.getAttribute('aria-disabled') === 'true'),
                    text: (b.innerText || '').trim(),
                });
            }
            if (candidates.length === 0) return null;
            candidates.sort((a, b) => (a.isTopmost !== b.isTopmost ? (a.isTopmost ? -1 : 1) : a.centerDist - b.centerDist));
            const chosen = candidates[0];
            chosen.el.setAttribute('data-bot-modal-pay', '1');
            return {
                x: chosen.cx,
                y: chosen.cy,
                isTopmost: chosen.isTopmost,
                disabled: chosen.disabled,
                text: chosen.text,
                totalPayButtons: candidates.length,
            };
        }
    """)


async def _read_checkout_payable_price(page) -> Optional[float]:
    try:
        summary_price = await page.evaluate(r"""
            () => {
                const bodyText = document.body ? (document.body.innerText || '') : '';
                const m = bodyText.match(/(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)\s*\(\s*Wallet\s*Balance/i);
                if (m) return m[1].replace(/,/g, '');
                const m2 = bodyText.match(/(?:Total\s*(?:Payable|Amount)|Payable\s*Amount|To\s*Pay)\s*[:\-]?\s*(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)/i);
                if (m2) return m2[1].replace(/,/g, '');
                return null;
            }
        """)
        if summary_price:
            val = _to_float(summary_price)
            if val is not None and val > 0:
                return val
    except Exception:
        pass
    try:
        pay_btn = page.locator("button:has-text('Pay via wallet'), button:has-text('Pay ₹'), button:has-text('Pay Rs')").last
        if await _wait_visible(pay_btn, timeout=1500):
            prices = parse_price(normalize_text(await pay_btn.inner_text()))
            if prices:
                return _to_float(prices[-1])
    except Exception:
        pass
    return None


async def _select_exact_pack_card(page, target_float: Optional[float], selected_label: Optional[str]) -> dict:
    match_info = await page.evaluate(
        r"""
        ({ targetFloat, targetLabel }) => {
            document.querySelectorAll('[data-bot-target]').forEach(e => e.removeAttribute('data-bot-target'));
            document.querySelectorAll('[data-bot-clear-minus]').forEach(e => e.removeAttribute('data-bot-clear-minus'));
            const visible = (el) => {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 40 && rect.height > 28 && rect.top > 120;
            };
            const cleanCardText = (raw) => (raw || '')
                .replace(/you\s+will\s+get\s+(?:₹|Rs\.?\s*)?\s*[0-9,]+(?:\.[0-9]+)?\s*credits?/gi, ' ')
                .replace(/\(?\s*(?:₹|Rs\.?\s*)\s*[0-9,]+(?:\.[0-9]+)?\s*\/\s*[a-zA-Z0-9]+\s*\)?/gi, ' ')
                .replace(/\s*[-−]\s*\d+\s*\+\s*/g, ' ')
                .replace(/\s+/g, ' ').trim();
            const extractPrices = (text) => (cleanCardText(text).match(/(?:₹|Rs\.?\s*)\s*([0-9,]+(?:\.[0-9]+)?)/gi) || [])
                .map(m => parseFloat(m.replace(/[^0-9.]/g, ''))).filter(n => !isNaN(n) && n > 0);
            const extractUnitToken = (text) => {
                const m = (text || '').match(/\b(\d[\d,]*(?:\.\d+)?)\s*(uc|diamonds?|pokecoins?|coins?|robux|months?|days?)\b/i);
                return m ? (m[1].replace(/,/g, '') + ' ' + m[2].toLowerCase()) : null;
            };

            let candidates = Array.from(document.querySelectorAll('label')).filter(visible);
            if (candidates.length === 0) {
                candidates = Array.from(document.querySelectorAll('[role="radio"], [role="option"], button')).filter(visible);
            }
            const cleanTarget = cleanCardText((targetLabel || '').replace(/\s*\(Pay[^)]*\)/i, '')).toLowerCase();
            const targetUnit = extractUnitToken(cleanTarget);
            let bestMatch = null;

            for (const el of candidates) {
                const rawTxt = (el.innerText || '').replace(/\s+/g, ' ').trim();
                const txt = cleanCardText(rawTxt);
                if (!txt || txt.length > 180) continue;
                const lower = txt.toLowerCase();
                if (lower.includes('select options') || lower.includes('pay via wallet') || lower.includes('unlock reward')) continue;

                const prices = extractPrices(rawTxt);
                const minPrice = prices.length > 0 ? Math.min(...prices) : null;
                const elUnit = extractUnitToken(txt);

                const exactLabel = Boolean(cleanTarget && lower === cleanTarget);
                const exactUnitAndPrice = Boolean(
                    targetUnit && elUnit && targetUnit === elUnit &&
                    (targetFloat === null || (minPrice !== null && Math.abs(minPrice - targetFloat) < 0.05))
                );
                const exactPriceOnly = Boolean(
                    targetFloat !== null && minPrice !== null && Math.abs(minPrice - targetFloat) < 0.05
                );

                let score = 0;
                if (exactLabel) score = 100;
                else if (exactUnitAndPrice) score = 90;
                else if (exactPriceOnly && !targetUnit) score = 75;
                else if (exactPriceOnly) score = 50;

                if (score > 0 && (!bestMatch || score > bestMatch.score)) {
                    const isOos = lower.includes('out of stock') || lower.includes('sold out') || lower.includes('unavailable') ||
                        Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.closest('[aria-disabled="true"], [data-disabled="true"]'));
                    bestMatch = { found: true, score, isOos, text: txt, minPrice, el };
                }
            }
            if (!bestMatch) return { found: false };
            bestMatch.el.setAttribute('data-bot-target', '1');

            let otherStepperCount = 0;
            for (const el of candidates) {
                if (el === bestMatch.el) continue;
                for (const b of Array.from(el.querySelectorAll('button'))) {
                    const bt = (b.innerText || '').trim();
                    if (bt === '-' || bt === '−') {
                        b.setAttribute('data-bot-clear-minus', '1');
                        otherStepperCount++;
                    }
                }
            }
            return { found: true, isOos: bestMatch.isOos, text: bestMatch.text, minPrice: bestMatch.minPrice, otherStepperCount };
        }
        """,
        {"targetFloat": target_float, "targetLabel": selected_label or ""},
    )

    if not match_info or not match_info.get("found") or match_info.get("isOos"):
        return match_info or {"found": False}

    if match_info.get("otherStepperCount", 0) > 0:
        minus_btns = page.locator("[data-bot-clear-minus='1']")
        for idx in range(await minus_btns.count()):
            btn = minus_btns.nth(idx)
            for _ in range(3):
                try:
                    if await _wait_visible(btn, timeout=500):
                        await btn.click(timeout=2000)
                        await page.wait_for_timeout(350)
                    else:
                        break
                except Exception:
                    break

    target_loc = page.locator("[data-bot-target='1']").first
    await target_loc.scroll_into_view_if_needed()
    await page.wait_for_timeout(300)
    await target_loc.click(timeout=5000)
    await page.wait_for_timeout(1200)

    try:
        plus_inside = target_loc.locator("button:has-text('+')").first
        minus_inside = target_loc.locator("button:has-text('-'), button:has-text('−')").first
        if await _wait_visible(plus_inside, timeout=400) and not await _wait_visible(minus_inside, timeout=300):
            await plus_inside.click(timeout=2000)
            await page.wait_for_timeout(800)
    except Exception:
        pass
    return match_info


async def _handle_uid_verification_if_visible(
    page,
    provided_uid: Optional[str],
    uid_input_callback: Optional[Callable[..., Awaitable[str]]],
    notify_fn,
    run_id: str,
) -> tuple[bool, Optional[dict]]:
    uid_input_locator = page.locator(
        "input[placeholder*='gaming ID' i], input[placeholder*='UID' i], "
        "input[placeholder*='Game ID' i], input[placeholder*='Character ID' i], "
        "input[placeholder*='Player' i], input[placeholder*='User ID' i]"
    ).first
    if not await _wait_visible(uid_input_locator, timeout=2200):
        return False, None

    max_attempts = 1 if provided_uid is not None else 3
    for attempt in range(max_attempts):
        if provided_uid is not None:
            user_uid = str(provided_uid).strip()
        elif uid_input_callback:
            prompt_text = (
                "🎮 *Game ID / UID Required!*\nPlease send your BGMI / Gaming UID in chat right now:"
                if attempt == 0
                else "❌ *Invalid Game ID / UID!*\nRooter rejected that ID. Please send a valid Game ID / UID:"
            )
            user_uid = (await uid_input_callback(prompt_text)).strip()
        else:
            return False, {"success": False, "status": "FAILED", "error_code": "UID_REQUIRED", "error": "Game UID required but not provided"}

        try:
            current_val = (await uid_input_locator.input_value()).strip()
        except Exception:
            current_val = ""

        already_linked = await _wait_visible(page.locator("text=/is linked with|linked with/i").first, timeout=900)
        if current_val == user_uid and already_linked:
            logger.info("UID %s already pre-filled & verified on Rooter", user_uid)
            return True, None

        await uid_input_locator.scroll_into_view_if_needed()
        await uid_input_locator.click()
        await uid_input_locator.fill("")
        await uid_input_locator.press_sequentially(user_uid, delay=35)
        await page.wait_for_timeout(600)

        verify_btn = page.locator("button:has-text('Verify')").first
        if await _wait_visible(verify_btn, timeout=1800):
            await verify_btn.click(force=True)
        await page.wait_for_timeout(2200)

        invalid_err = await _wait_visible(page.locator("text=/ID is invalid|invalid ID|not found|incorrect.*id/i").first, timeout=1000)
        if not invalid_err:
            return True, None

        err_shot = _shot_path(f"uid_invalid_{attempt + 1}", run_id)
        await page.screenshot(path=err_shot)
        await notify_fn(f"⚠️ Rooter says: ID `{user_uid}` is invalid!", photo_path=err_shot)

    return False, {"success": False, "status": "FAILED", "error_code": "INVALID_UID", "error": "Game UID verification failed on Rooter."}


async def purchase_product(
    product_url: str,
    target_value: Any,
    storage_path: str,
    status_callback: Optional[Callable[..., Awaitable[Any]]] = None,
    confirm_future: Optional[asyncio.Future] = None,
    uid_input_callback: Optional[Callable[..., Awaitable[str]]] = None,
    is_custom: bool = False,
    selected_label: Optional[str] = None,
    provided_uid: Optional[str] = None,
    expected_payable_price: Optional[float] = None,
    price_tolerance: float = 0.5,
    dry_run: bool = False,
    strict_topup_manual_review: bool = False,
    order_ref: Optional[str] = None,
) -> dict:
    """
    V3 Self-Healing Purchase Engine:
    - India warmup + region cookies + Idle RAM Reaper context management.
    - Hard wrong-pack & live pre-payment price-mismatch guard.
    - API-first JSON extraction (orderId, code, pin) with DOM fallback.
    - Full 4xx header diagnostics (x-s-country-code etc.) & safe fallback click guard.
    - Returns live closing wallet_after and ui_drift flag for automated self-healing.
    """
    clean_url = validate_product_url(product_url)
    run_id = order_ref or f"ord_{uuid.uuid4().hex[:10]}"
    started_at = time.monotonic()

    async def _notify(text: str, photo_path: Optional[str] = None, ask_confirmation: bool = False):
        if status_callback:
            await status_callback(text, photo_path=photo_path, ask_confirmation=ask_confirmation)

    if not storage_path or not Path(storage_path).is_file():
        err = "Account session file missing. Login or import cookie first."
        await _notify(f"❌ {err}")
        return {"success": False, "status": "FAILED", "error_code": "SESSION_MISSING", "error": err}

    async with browser_manager.managed_context(storage_path) as context:
        page = await context.new_page()
        response_tasks: set[asyncio.Task] = set()
        try:
            # Step 0: Homepage warmup (sets valid Indian session cookies & region)
            try:
                await page.goto("https://shop.rooter.gg/", wait_until="domcontentloaded", timeout=35000)
                await page.wait_for_timeout(1500)
                await handle_popup_and_banners(page)
            except Exception:
                pass

            await page.goto(clean_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2800)
            await handle_popup_and_banners(page)

            auth_state = await _extract_wallet_and_auth_state(page)
            if auth_state.get("has_login_prompt"):
                shot = _shot_path("session_expired", run_id)
                await page.screenshot(path=shot)
                err = "Rooter session expired. Re-login required."
                await _notify(f"🔐 {err}", photo_path=shot)
                return {"success": False, "status": "FAILED", "error_code": "SESSION_EXPIRED", "error": err, "screenshot_path": shot}

            wallet_before = auth_state.get("wallet_balance")
            is_topup_mode = await click_top_up_tab_if_present(page)

            target_str = str(target_value).strip()
            target_float = _to_float(target_str)
            effective_expected = expected_payable_price if expected_payable_price is not None else target_float

            custom_input_handled = False
            if is_custom:
                custom_input = page.locator(
                    "input[placeholder*='Enter a value' i], input[placeholder*='Custom' i], "
                    "input[placeholder*='value between' i], input[type='number']"
                ).first
                if await _wait_visible(custom_input, timeout=4500):
                    try:
                        await custom_input.scroll_into_view_if_needed()
                        await custom_input.click()
                        await custom_input.fill("")
                        await custom_input.press_sequentially(target_str, delay=45)
                        await custom_input.evaluate(
                            "el => { el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); el.blur(); }"
                        )
                        custom_input_handled = True
                        await page.wait_for_timeout(1600)
                    except Exception as e:
                        logger.warning("Custom input entry error: %s", e)

                if not custom_input_handled:
                    shot = _shot_path("custom_unavailable", run_id)
                    await page.screenshot(path=shot)
                    err = "Custom amount input box unavailable on Rooter page."
                    await _notify(f"❌ {err}", photo_path=shot)
                    return {"success": False, "status": "FAILED", "error_code": "CUSTOM_INPUT_UNAVAILABLE", "error": err, "screenshot_path": shot}

            selected_card_details = ""
            if not custom_input_handled:
                card_info = await _select_exact_pack_card(page=page, target_float=target_float, selected_label=selected_label)
                if not card_info or not card_info.get("found"):
                    shot = _shot_path("pack_not_found", run_id)
                    await page.screenshot(path=shot)
                    err = f"Pack not found on Rooter: {selected_label or target_str}"
                    await _notify(f"❌ {err}", photo_path=shot)
                    return {"success": False, "status": "FAILED", "error_code": "PACK_NOT_FOUND", "error": err, "ui_drift": True, "screenshot_path": shot}
                if card_info.get("isOos"):
                    shot = _shot_path("oos_blocked", run_id)
                    await page.screenshot(path=shot)
                    await _notify(f"❌ *PRODUCT IS OUT OF STOCK!* (`{card_info.get('text')}`)", photo_path=shot)
                    return {"success": False, "status": "FAILED", "error_code": "OUT_OF_STOCK", "error": "Pack is Out of Stock", "screenshot_path": shot}
                selected_card_details = card_info.get("text", "")

            await page.wait_for_timeout(1200)
            clean_details = normalize_text(selected_card_details) or f"₹{target_str}"

            # Secondary OOS text double-check on selected pack card
            if re.search(r"out of stock|sold out|unavailable", clean_details, re.IGNORECASE):
                await _notify(f"❌ *OUT OF STOCK DETECTED!*\n`{clean_details}`")
                return {"success": False, "status": "FAILED", "error_code": "OUT_OF_STOCK", "error": "Out of Stock"}

            # Hard pre-checkout wrong-pack / price-mismatch guard
            pre_checkout_payable = await _read_checkout_payable_price(page)
            if effective_expected is not None and pre_checkout_payable is not None:
                max_allowed = float(effective_expected) + float(price_tolerance)
                if pre_checkout_payable > max_allowed or pre_checkout_payable < (float(effective_expected) * 0.5):
                    shot = _shot_path("wrong_pack_blocked", run_id)
                    await page.screenshot(path=shot)
                    err = f"🛑 WRONG PACK / PRICE MISMATCH BLOCKED! Expected ₹{effective_expected:.2f}, saw ₹{pre_checkout_payable:.2f}."
                    await _notify(err, photo_path=shot)
                    return {
                        "success": False,
                        "status": "FAILED",
                        "error_code": "WRONG_PACK_OR_PRICE_MISMATCH",
                        "error": err,
                        "live_payable_price": pre_checkout_payable,
                        "screenshot_path": shot,
                    }

            uid_verified, uid_err = await _handle_uid_verification_if_visible(page, provided_uid, uid_input_callback, _notify, run_id)
            if uid_err:
                await _notify(f"❌ {uid_err['error']}")
                return uid_err

            checkout_btn = await _find_checkout_button(page)
            if checkout_btn is None:
                shot = _shot_path("checkout_missing", run_id)
                await page.screenshot(path=shot, full_page=True)
                err = "Checkout button missing (possible UI change or OOS)."
                await _notify(f"❌ {err}", photo_path=shot)
                return {"success": False, "status": "FAILED", "error_code": "CHECKOUT_NOT_FOUND", "error": err, "ui_drift": True, "screenshot_path": shot}

            await checkout_btn.scroll_into_view_if_needed()
            await page.wait_for_timeout(500)
            if await checkout_btn.is_disabled():
                btn_txt = normalize_text(await checkout_btn.inner_text())
                shot = _shot_path("checkout_disabled", run_id)
                await page.screenshot(path=shot)
                err = f"Checkout button (`{btn_txt}`) disabled — pack may be OOS or amount invalid."
                await _notify(f"❌ {err}", photo_path=shot)
                return {"success": False, "status": "FAILED", "error_code": "CHECKOUT_DISABLED", "error": err, "screenshot_path": shot}

            await checkout_btn.click(timeout=10000)
            await page.wait_for_timeout(2500)

            if not uid_verified:
                uid_verified, uid_err = await _handle_uid_verification_if_visible(page, provided_uid, uid_input_callback, _notify, run_id)
                if uid_err:
                    await _notify(f"❌ {uid_err['error']}")
                    return uid_err

            live_payable = await _read_checkout_payable_price(page) or pre_checkout_payable
            if effective_expected is not None and live_payable is not None:
                if live_payable > (float(effective_expected) + float(price_tolerance)):
                    shot = _shot_path("price_mismatch", run_id)
                    await page.screenshot(path=shot)
                    err = f"🛑 Live checkout total ₹{live_payable:.2f} > expected ₹{effective_expected:.2f}. Aborted safely."
                    await _notify(err, photo_path=shot)
                    return {"success": False, "status": "FAILED", "error_code": "PRICE_CHANGED", "error": err, "live_payable_price": live_payable, "screenshot_path": shot}

            popup_shot = _shot_path("popup", run_id)
            await page.screenshot(path=popup_shot)

            if confirm_future is not None:
                price_line = f"\n• *Verified Total:* `₹{live_payable:.2f}`" if live_payable is not None else ""
                mode_line = "\n• *Mode:* `Direct Top-Up`" if (is_topup_mode or uid_verified) else "\n• *Mode:* `Gift Voucher`"
                await _notify(
                    f"📸 *Delivery Popup Ready!*\n• *Selected Pack:* `{clean_details}`{price_line}{mode_line}\nClick *Confirm & Pay Now*:",
                    photo_path=popup_shot,
                    ask_confirmation=True,
                )
                try:
                    if not await asyncio.wait_for(confirm_future, timeout=300.0):
                        return {"success": False, "status": "CANCELLED", "error_code": "USER_CANCELLED", "error": "User Cancelled"}
                except asyncio.TimeoutError:
                    await _notify("❌ Confirmation timeout. Cancelled.")
                    return {"success": False, "status": "CANCELLED", "error_code": "CONFIRMATION_TIMEOUT", "error": "Confirmation timeout"}

            if dry_run:
                elapsed = round(time.monotonic() - started_at, 2)
                await _notify(
                    f"🧪 *DRY RUN COMPLETE* ({elapsed}s)\n• *Selected:* `{clean_details}`\n• *Verified Total:* `₹{live_payable}`",
                    photo_path=popup_shot,
                )
                return {
                    "success": True,
                    "status": "COMPLETED",
                    "delivery_type": "DRY_RUN",
                    "code": f"DRYRUN-{run_id.upper()}",
                    "pin": "000000",
                    "payable_price": live_payable or expected_payable_price or target_float,
                    "provider_order_id": f"DRY_{run_id}",
                    "duration_seconds": elapsed,
                    "wallet_after": wallet_before,
                    "screenshot_path": popup_shot,
                }

            # Step 7: API-First Network Interception + Topmost Foreground Pay Click
            api_errors: list[str] = []
            api_order_ids: list[str] = []
            api_codes: list[str] = []
            api_pins: list[str] = []
            order_request_fired = False

            def _track_request(req):
                nonlocal order_request_fired
                try:
                    u = req.url.lower()
                    if "rooter" in u and req.method == "POST" and any(k in u for k in ("order", "pay", "checkout", "purchase")):
                        order_request_fired = True
                except Exception:
                    pass

            async def _capture_response(resp):
                try:
                    url_l = resp.url.lower()
                    if "rooter" not in url_l:
                        return
                    if not any(k in url_l for k in ("order", "pay", "wallet", "checkout", "purchase", "voucher", "topup", "cart")):
                        return
                    status_code = resp.status
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "json" not in ctype and status_code < 400:
                        return
                    body_txt = (await resp.text())[:4000]
                    if status_code >= 400:
                        req_path = urlparse(resp.url).path
                        req_method = resp.request.method
                        raw_post = ""
                        hdr_summary = ""
                        try:
                            raw_post = resp.request.post_data or ""
                            hdrs = await resp.request.all_headers()
                            keep = ("country", "device", "app-version", "client", "origin")
                            picked = {
                                k: v for k, v in hdrs.items()
                                if any(t in k.lower() for t in keep)
                                and "auth" not in k.lower()
                                and "token" not in k.lower()
                            }
                            if picked:
                                hdr_summary = f" | hdr={json.dumps(picked)[:260]}"
                        except Exception:
                            pass
                        safe_post = _sanitize_payload_preview(raw_post, limit=950)
                        logger.error(
                            "Rooter API %s [%s %s] resp=%s%s | req=%s",
                            status_code,
                            req_method,
                            req_path,
                            body_txt[:600],
                            hdr_summary,
                            safe_post,
                        )
                        tail_preview = f" | tail={safe_post[-300:]}" if safe_post else ""
                        api_errors.append(
                            f"HTTP {status_code} [{req_method} {req_path}]: {body_txt[:100]}{hdr_summary}{tail_preview}"
                        )
                    else:
                        j = json.loads(body_txt)
                        if isinstance(j, dict):
                            if j.get("success") is False or j.get("error"):
                                api_errors.append(f"API: {j.get('message') or j.get('error') or body_txt[:140]}")
                            extracted_api = _deep_extract_voucher_fields(j)
                            if extracted_api["order_id"]:
                                api_order_ids.append(extracted_api["order_id"])
                            if extracted_api["code"]:
                                api_codes.append(extracted_api["code"])
                            if extracted_api["pin"]:
                                api_pins.append(extracted_api["pin"])
                except Exception:
                    pass

            def _on_response(resp):
                t = asyncio.create_task(_capture_response(resp))
                response_tasks.add(t)
                t.add_done_callback(response_tasks.discard)

            page.on("request", _track_request)
            page.on("response", _on_response)

            btn_info = await _find_foreground_pay_button_coords(page)
            if not btn_info or btn_info.get("disabled"):
                err = "Foreground modal Pay button disabled or missing (check wallet balance)."
                await _notify(f"❌ {err}", photo_path=popup_shot)
                return {"success": False, "status": "FAILED", "error_code": "INSUFFICIENT_OR_DISABLED", "error": err, "screenshot_path": popup_shot}

            logger.info(
                "Clicking foreground Pay button at (%.1f, %.1f) topmost=%s text=%s",
                btn_info["x"],
                btn_info["y"],
                btn_info["isTopmost"],
                btn_info["text"],
            )

            await page.mouse.move(btn_info["x"], btn_info["y"])
            await page.wait_for_timeout(150)
            await page.mouse.click(btn_info["x"], btn_info["y"])
            await page.wait_for_timeout(2800)

            if not order_request_fired and await _wait_visible(page.locator("text=Delivery Details").first, timeout=800):
                try:
                    modal_btn = page.locator("[data-bot-modal-pay='1']").first
                    if await _wait_visible(modal_btn, timeout=1000) and not await modal_btn.is_disabled():
                        await modal_btn.click(timeout=5000)
                        await page.wait_for_timeout(3000)
                except Exception as fallback_err:
                    logger.debug("Fallback modal click skipped/closed safely: %s", fallback_err)
            else:
                await page.wait_for_timeout(1500)

            # Step 8: Post-Payment Extraction (API-first + DOM fallback)
            code_found = api_codes[0] if api_codes else None
            pin_found = api_pins[0] if api_pins else None
            provider_order_id = api_order_ids[0] if api_order_ids else None
            explicit_failure = None
            topup_verified_signal = False
            page_status_snippet = ""
            wallet_after = None

            for loop_idx in range(15):
                if api_order_ids and not provider_order_id:
                    provider_order_id = api_order_ids[0]
                if api_codes and not code_found:
                    code_found = api_codes[0]
                if api_pins and not pin_found:
                    pin_found = api_pins[0]

                try:
                    recheck_btn = page.locator("text=/recheck/i").first
                    if await _wait_visible(recheck_btn, timeout=700):
                        await recheck_btn.click(timeout=1500)
                except Exception:
                    pass

                try:
                    show_pin_btn = page.locator("button:has-text('Show Pin'), div:has-text('Show Pin'), span:has-text('Show Pin')").last
                    if await _wait_visible(show_pin_btn, timeout=900):
                        await show_pin_btn.click(force=True)
                        await page.wait_for_timeout(1400)
                except Exception:
                    pass

                await page.wait_for_timeout(1800)

                extracted = await page.evaluate(r"""
                    () => {
                        let code = null, pin = null, orderId = null;
                        const bodyText = document.body ? (document.body.innerText || '') : '';
                        const lower = bodyText.toLowerCase();
                        const moMatch = bodyText.match(/#?(MO_[A-Z0-9_]{6,32})/i);
                        if (moMatch) orderId = moMatch[1].trim();
                        else {
                            const om = bodyText.match(/(?:Order\s*(?:ID|#)|Transaction\s*ID)\s*[:#\-]?\s*([A-Z0-9_-]{6,32})/i);
                            if (om) orderId = om[1].trim();
                        }
                        const lines = bodyText.split('\n').map(l => l.trim()).filter(Boolean);
                        for (let i = 0; i < lines.length; i++) {
                            if (/^Code(\s*#\d+)?$/i.test(lines[i]) && lines[i + 1]) {
                                const c = lines[i + 1].replace(/Copy/i, '').trim();
                                if (/^[A-Z0-9-]{8,25}$/i.test(c)) code = c;
                            }
                            if (/^Pin$/i.test(lines[i]) && lines[i + 1]) {
                                const p = lines[i + 1].replace(/Copy/i, '').trim();
                                if (/^[A-Z0-9]{4,12}$/i.test(p) && p.toLowerCase() !== 'copy') pin = p;
                            }
                        }
                        if (!code) {
                            const matches = bodyText.match(/\b([A-Z0-9]{12,22})\b/g) || [];
                            const blacklist = ["PROCESSING","DELIVERED","SUCCESSFUL","ROOTERSHOP","FLIPKART","SUPPORT","COUPON","CODES","TRANSACTION","COMPLETED","VERIFICATION","CONFIRMATION"];
                            const valid = matches.filter(m => {
                                const up = m.toUpperCase();
                                return !blacklist.includes(up) && !up.startsWith("MO_") && !up.startsWith("ORD_") && (!orderId || up !== orderId.toUpperCase()) && /[A-Z]/.test(up) && /[0-9]/.test(up);
                            });
                            if (valid.length > 0) code = valid[0];
                        }
                        const failPats = [
                            /insufficient\s*(?:wallet\s*)?balance/i,
                            /payment\s*failed/i,
                            /order\s*failed/i,
                            /transaction\s*failed/i,
                            /something\s*went\s*wrong/i,
                            /please\s*enter\s*(?:valid\s*)?phone/i
                        ];
                        let failureReason = null;
                        for (const fp of failPats) {
                            const m = bodyText.match(fp);
                            if (m) { failureReason = m[0]; break; }
                        }
                        const hasSuccessWords = /(?:items?\s*delivered\s*successfully|delivered\s*successfully|order\s*successful|order\s*completed|order\s*placed|successfully\s*delivered|top[\s-]*up\s*successful|delivered\s*to\s*your\s*account|credited\s*successfully)/i.test(bodyText);
                        const hasPendingWords = /(?:your\s*order\s*is\s*processing|still\s*processing|processing|pending|please\s*wait|recheck)/i.test(lower);
                        const statusSnippet = lines
                            .filter(l => /(?:order|success|deliver|process|fail|credit|top[\s-]*up|wallet|id|error)/i.test(l))
                            .slice(0, 4)
                            .join(' | ')
                            .slice(0, 220);
                        return { code, pin, orderId, failureReason, hasSuccessWords, hasPendingWords, statusSnippet, currentUrl: window.location.href };
                    }
                """)

                provider_order_id = extracted.get("orderId") or provider_order_id
                if extracted.get("statusSnippet"):
                    page_status_snippet = extracted["statusSnippet"]

                if extracted.get("failureReason"):
                    explicit_failure = extracted["failureReason"]
                    break
                if api_errors and loop_idx >= 1 and not extracted.get("hasPendingWords") and not provider_order_id:
                    explicit_failure = api_errors[-1]
                    break
                if extracted.get("code") or code_found:
                    code_found = code_found or extracted.get("code")
                    pin_found = pin_found or extracted.get("pin")
                    if not pin_found:
                        try:
                            sp_btn = page.locator("text=Show Pin").first
                            if await _wait_visible(sp_btn, timeout=700):
                                await sp_btn.click(force=True)
                                await page.wait_for_timeout(1400)
                                continue
                        except Exception:
                            pass
                    break
                if (is_topup_mode or uid_verified) and extracted.get("hasSuccessWords") and not extracted.get("hasPendingWords"):
                    topup_verified_signal = True
                    break

                if loop_idx == 3 and "/product/" in (extracted.get("currentUrl") or "") and not extracted.get("hasPendingWords") and not provider_order_id:
                    after_auth = await _extract_wallet_and_auth_state(page)
                    wallet_after = after_auth.get("wallet_balance")
                    if wallet_before is not None and wallet_after is not None and abs(wallet_before - wallet_after) < 0.05:
                        explicit_failure = api_errors[-1] if api_errors else "Checkout did not submit (wallet unchanged)."
                        break

            # Read live closing wallet balance for automatic ledger sync
            try:
                final_auth = await _extract_wallet_and_auth_state(page)
                if final_auth.get("wallet_balance") is not None:
                    wallet_after = final_auth["wallet_balance"]
            except Exception:
                pass

            final_shot = _shot_path("final_receipt", run_id)
            await page.screenshot(path=final_shot)
            elapsed = round(time.monotonic() - started_at, 2)

            if code_found:
                msg = f"🎉 *PURCHASE SUCCESSFUL!* ({elapsed}s)\n\n🎟️ *Code:* `{code_found}`"
                if pin_found:
                    msg += f"\n🔒 *Pin:* `{pin_found}`"
                await _notify(msg, photo_path=final_shot)
                return {
                    "success": True,
                    "status": "COMPLETED",
                    "delivery_type": "VOUCHER",
                    "code": code_found,
                    "pin": pin_found,
                    "payable_price": live_payable or expected_payable_price or target_float,
                    "provider_order_id": provider_order_id,
                    "wallet_after": wallet_after,
                    "duration_seconds": elapsed,
                    "screenshot_path": final_shot,
                }

            if explicit_failure:
                await _notify(f"❌ *Payment/Order Failed ({elapsed}s):*\n`{explicit_failure}`", photo_path=final_shot)
                return {
                    "success": False,
                    "status": "FAILED",
                    "error_code": "PAYMENT_FAILED",
                    "error": explicit_failure,
                    "provider_order_id": provider_order_id,
                    "wallet_after": wallet_after,
                    "duration_seconds": elapsed,
                    "screenshot_path": final_shot,
                }

            if topup_verified_signal and provider_order_id and not strict_topup_manual_review:
                await _notify(f"✅ *Direct Top-Up Verified!* ({elapsed}s)\n🧾 *Rooter Order ID:* `{provider_order_id}`", photo_path=final_shot)
                return {
                    "success": True,
                    "status": "COMPLETED",
                    "delivery_type": "DIRECT_TOPUP",
                    "code": None,
                    "pin": None,
                    "payable_price": live_payable or expected_payable_price or target_float,
                    "provider_order_id": provider_order_id,
                    "wallet_after": wallet_after,
                    "duration_seconds": elapsed,
                    "screenshot_path": final_shot,
                }

            review_reason = "Payment clicked but final voucher/top-up confirmation was ambiguous. Auto-retry disabled."
            extra_lines = []
            if provider_order_id:
                extra_lines.append(f"🧾 *Rooter Order ID:* `{provider_order_id}`")
            if api_errors:
                extra_lines.append(f"🌐 *API:* `{api_errors[-1][:180]}`")
            if page_status_snippet:
                extra_lines.append(f"📄 *Screen:* `{page_status_snippet}`")
            await _notify(
                f"⚠️ *MANUAL REVIEW REQUIRED* ({elapsed}s)\n{review_reason}"
                + ("\n" + "\n".join(extra_lines) if extra_lines else ""),
                photo_path=final_shot,
            )
            return {
                "success": False,
                "status": "MANUAL_REVIEW",
                "needs_manual_review": True,
                "delivery_type": "DIRECT_TOPUP" if (is_topup_mode or uid_verified) else "UNKNOWN",
                "code": None,
                "pin": None,
                "payable_price": live_payable or expected_payable_price or target_float,
                "provider_order_id": provider_order_id,
                "wallet_after": wallet_after,
                "duration_seconds": elapsed,
                "screenshot_path": final_shot,
                "error_code": "MANUAL_REVIEW_REQUIRED",
                "error": review_reason,
            }
        except Exception as e:
            err_shot = _shot_path("buy_error", run_id)
            try:
                await page.screenshot(path=err_shot)
                await _notify(f"❌ Purchase error:\n`{str(e)[:250]}`", photo_path=err_shot)
            except Exception:
                err_shot = None
                await _notify(f"❌ Purchase error: {str(e)[:250]}")
            return {"success": False, "status": "FAILED", "error_code": "AUTOMATION_EXCEPTION", "error": str(e), "screenshot_path": err_shot}
        finally:
            if response_tasks:
                await asyncio.gather(*response_tasks, return_exceptions=True)
