"""Thin HTTP helpers shared by the scraping models.

They wrap the project's GLOBAL_SESSION so every site model fetches pages with
the same browser-like headers and DoH resolver, and adds an opt-in captcha
check that raises a readable error instead of silently parsing a challenge
page.
"""

import os
import re
from urllib.parse import urljoin, urlsplit

try:
    from ...config import GLOBAL_SESSION
except ImportError:
    from aniworld.config import GLOBAL_SESSION

_CAPTCHA_HINTS = (
    "cf-challenge",
    "captcha",
    "just a moment",
    "verifizierung",
    "verification required",
    "attention required",
)


class CaptchaRequired(RuntimeError):
    """Raised when a page looks like a Cloudflare / captcha challenge."""


PLAYER_ACCOUNT_SETTINGS = {
    "aniworld.to": "ANIWORLD_ANIWORLD_REMEMBER_TOKEN",
    "serienstream.to": "ANIWORLD_SERIENSTREAM_REMEMBER_TOKEN",
}


class PlayerLinkGone(RuntimeError):
    """The site's own player endpoint returned HTTP 410."""


def get_saved_login_player(redirect_url, *, host, site_hosts, hoster_timeout=15):
    """Resolve a player /r link with the site's remember_token cookie.

    The cookie is sent only to the exact first-party /r endpoint; redirects are
    disabled for that request so the account token can never leak to a hoster.
    Returns the fetched hoster response, or None when no token is configured.
    """
    setting = PLAYER_ACCOUNT_SETTINGS[host]
    token = os.getenv(setting, "").strip()
    if not token:
        return None

    parsed = urlsplit(redirect_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != host
        or parsed.path != "/r"
    ):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._~+/%=\\-]+", token):
        raise ValueError(f"{setting} must contain only the cookie value")

    response = GLOBAL_SESSION.get(
        redirect_url,
        headers={"Cookie": f"remember_token={token}"},
        timeout=15,
        allow_redirects=False,
    )
    if getattr(response, "status_code", None) == 410:
        raise PlayerLinkGone("The site's player link is no longer available (HTTP 410)")
    response.raise_for_status()

    location = response.headers.get("Location") if getattr(response, "is_redirect", False) else None
    if location:
        hoster_url = urljoin(redirect_url, location)
        target = urlsplit(hoster_url)
        if (
            target.scheme in {"http", "https"}
            and target.hostname
            and target.hostname.removeprefix("www.") not in site_hosts
        ):
            hoster_response = GLOBAL_SESSION.get(hoster_url, timeout=hoster_timeout)
            hoster_response.raise_for_status()
            return hoster_response

    raise CaptchaRequired(
        f"{host} did not return a hoster for the saved login. "
        f"Sign in again and update {setting}."
    )


def get_session():
    """Return the shared HTTP session."""
    return GLOBAL_SESSION


def is_captcha_page(html, status_code=200):
    if status_code in (403, 429, 503):
        return True
    lowered = (html or "")[:4000].lower()
    return any(hint in lowered for hint in _CAPTCHA_HINTS)


def get_html(url, headers=None, timeout=20, check_captcha=True):
    """GET a URL and return its text, raising CaptchaRequired on a challenge.

    Forces gzip/deflate so responses are always decodable: several of the
    German mirror sites serve Brotli, which niquests can only decode when the
    optional brotli package is present. Without it the body comes back as
    undecoded bytes and every parser silently finds nothing.
    """
    request_headers = {"Accept-Encoding": "gzip, deflate"}
    if headers:
        request_headers.update(headers)
    resp = GLOBAL_SESSION.get(url, headers=request_headers, timeout=timeout)
    resp.raise_for_status()
    text = resp.text
    if check_captcha and is_captcha_page(text, resp.status_code):
        raise CaptchaRequired(f"captcha / challenge page for {url}")
    return text
