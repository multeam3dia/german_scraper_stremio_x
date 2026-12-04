"""Optional AniWorld account login using container environment variables.

The login is performed in the same Patchright browser profile used by the
CAPTCHA handler. Successful cookies are copied into the shared NIQUESTS
session, which is also injected into later browser contexts.
"""

import os
import re
import time
from threading import Lock
from urllib.parse import urlparse

from ...config import BROWSER_AUTH_LOCK, GLOBAL_SESSION, logger

_LOGIN_URL = "https://aniworld.to/login"
_REFRESH_AFTER = 75 * 60  # Refresh before the site's usual ~2-hour session expiry.
_RETRY_AFTER_FAILURE = 5 * 60

_login_lock = Lock()
_last_success = 0.0
_last_attempt = 0.0


def ensure_aniworld_login() -> bool:
    """Ensure a recent AniWorld login exists; never log credentials."""
    global _last_success, _last_attempt

    email = os.getenv("ANIWORLD_EMAIL") or os.getenv("ANIWORLD_USERNAME")
    password = os.getenv("ANIWORLD_PASSWORD")
    if not email and not password:
        return False
    if not email or not password:
        logger.warning(
            "AniWorld login is not configured completely; set "
            "ANIWORLD_EMAIL and ANIWORLD_PASSWORD."
        )
        return False

    with _login_lock, BROWSER_AUTH_LOCK:
        now = time.monotonic()
        if _last_success and now - _last_success < _REFRESH_AFTER:
            return True
        if _last_attempt and now - _last_attempt < _RETRY_AFTER_FAILURE:
            return False
        _last_attempt = now
        print("ANIWORLD-AUTH: automatic login attempt started", flush=True)

        handle = None
        try:
            from patchright.sync_api import sync_playwright
            from ...autodeps import _ensure_xvfb
            from ...playwright.captcha import (
                _inject_session_cookies,
                _launch_browser_context,
                _sync_session_user_agent,
            )

            _ensure_xvfb()
            with sync_playwright() as playwright:
                handle = _launch_browser_context(playwright, offscreen=True)
                context = handle.context
                _inject_session_cookies(context, _LOGIN_URL)
                page = context.new_page()
                login_responses = []

                def record_login_response(response):
                    try:
                        request = response.request
                        if (
                            request.method.upper() == "POST"
                            and urlparse(response.url).path.rstrip("/") == "/login"
                        ):
                            location = response.headers.get("location", "")
                            try:
                                location_path = urlparse(
                                    __import__("urllib.parse", fromlist=["urljoin"]).urljoin(
                                        response.url, location
                                    )
                                ).path
                            except Exception:
                                location_path = "unavailable"
                            login_responses.append(
                                {
                                    "status": response.status,
                                    "method": request.method.upper(),
                                    "redirect_path": location_path or None,
                                }
                            )
                    except Exception:
                        pass

                page.on("response", record_login_response)
                page.goto(
                    _LOGIN_URL,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )

                # Keep the same form discovery and submission strategy as the
                # proven SerienStream login. AniWorld's current page labels the
                # account field as an e-mail address.
                login_form = page.locator('form:has(input[type="password"])').first
                email_field = login_form.locator(
                    'input[type="email"], input[name*="mail" i], '
                    'input[autocomplete="username"], '
                    'input:not([type="hidden"]):not([type="password"])'
                ).first
                password_field = login_form.locator('input[type="password"]').first
                if email_field.count() == 0 or password_field.count() == 0:
                    logger.warning("AniWorld login form was not available; the site may require verification.")
                    return False

                email_field.fill(email)
                password_field.fill(password)
                login_form.evaluate(
                    "(form) => { const button = form.querySelector('button[type=submit], input[type=submit]'); if (form.requestSubmit) form.requestSubmit(button || undefined); else form.submit(); }"
                )

                try:
                    page.wait_for_function(
                        "() => !/\\/login\\/?$/.test(location.pathname)",
                        timeout=12000,
                    )
                except Exception:
                    pass
                page.wait_for_timeout(500)

                current_path = urlparse(page.url).path.rstrip("/")
                # Match SerienStream's success gate exactly: the login route
                # must have changed and the password field must be gone.
                password_field_remaining = (
                    page.locator('input[type="password"]').count() > 0
                )
                browser_cookies = context.cookies()
                aniworld_cookies = [
                    cookie
                    for cookie in browser_cookies
                    if (cookie.get("domain") or "").lstrip(".").lower()
                    == "aniworld.to"
                ]
                if current_path == "/login" or password_field_remaining:
                    # Log only non-sensitive form structure and HTTP status.
                    # Never log field values, full URLs, credentials or cookies.
                    form_diagnostics = {}
                    try:
                        form_diagnostics = login_form.evaluate(
                            """form => ({
                                action_path: (() => {
                                    try { return new URL(form.action, location.href).pathname; }
                                    catch (_) { return "unknown"; }
                                })(),
                                method: (form.method || "get").toUpperCase(),
                                inputs: Array.from(form.querySelectorAll("input")).map(input => ({
                                    type: (input.type || "text").toLowerCase(),
                                    name: input.name || "",
                                    required: Boolean(input.required),
                                    autocomplete: input.autocomplete || ""
                                })),
                                submit_controls: form.querySelectorAll(
                                    'button[type="submit"], input[type="submit"], button:not([type])'
                                ).length
                            })"""
                        )
                    except Exception:
                        form_diagnostics = {"inspection": "unavailable"}
                    alert_count = 0
                    try:
                        alert_count = page.locator(
                            '[role="alert"], .alert-danger, .error, .help-block'
                        ).count()
                    except Exception:
                        pass
                    cookie_names = sorted(
                        {
                            str(cookie.get("name") or "")
                            for cookie in aniworld_cookies
                            if cookie.get("name")
                        }
                    )
                    logger.warning(
                        "AniWorld login not confirmed (path=%s, password_field_remaining=%s, "
                        "alerts=%d, form=%s, post_responses=%s, cookie_names=%s).",
                        current_path or "/",
                        password_field_remaining,
                        alert_count,
                        form_diagnostics,
                        login_responses,
                        cookie_names,
                    )
                    return False

                _sync_session_user_agent(page)
                copied = 0
                for cookie in aniworld_cookies:
                    domain = (cookie.get("domain") or "").lstrip(".").lower()
                    GLOBAL_SESSION.cookies.set(
                        cookie["name"],
                        cookie["value"],
                        domain=domain,
                        path=cookie.get("path") or "/",
                    )
                    copied += 1

                if copied == 0:
                    logger.warning(
                        "AniWorld login page changed, but no session cookies "
                        "could be transferred to the HTTP session."
                    )
                    return False

                _last_success = time.monotonic()
                logger.info(
                    "AniWorld account login successful; %d session cookie(s) transferred.",
                    copied,
                )
                return True

        except Exception as exc:
            logger.warning(
                "AniWorld automatic login failed (%s); continuing with the existing access path.",
                type(exc).__name__,
            )
            return False
        finally:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
