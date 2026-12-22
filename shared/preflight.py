"""Checks the outside services the API needs and logs the result. Runs before each API deploy and never blocks one.

    python -m shared.preflight
"""
import logging
import re

import httpx

from shared import config, storage

log = logging.getLogger("preflight")


def bucket() -> str:
    """A signed link must work and a plain one must not."""
    key = storage.put_photo(b"preflight")
    try:
        signed = storage.signed_url(key)
        if httpx.get(signed, timeout=20).content != b"preflight":
            raise RuntimeError("the signed link did not return the photo")
        plain = httpx.get(signed.split("?")[0], timeout=20).status_code
        if plain < 400:
            raise RuntimeError(f"photos are PUBLIC: a plain link returned {plain}")
    finally:
        storage.delete(key)
    return f"signed link works, plain link refused ({plain})"


def email() -> str:
    domain = re.search(r"@([\w.-]+)", config.require("MAIL_FROM")).group(1)
    resp = httpx.get("https://api.resend.com/domains", timeout=20,
                     headers={"Authorization": f"Bearer {config.require('RESEND_API_KEY')}"})
    if resp.status_code == 401 and "restricted" in resp.text:
        return f"key can only send, so {domain} could not be checked"
    resp.raise_for_status()
    status = {d["name"]: d["status"] for d in resp.json()["data"]}.get(domain, "not added")
    if status != "verified":
        raise RuntimeError(f"{domain} is {status} in Resend")
    return f"{domain} is verified"


def google() -> str:
    config.require("GOOGLE_CLIENT_SECRET")
    if not config.require("GOOGLE_CLIENT_ID").endswith(".apps.googleusercontent.com"):
        raise RuntimeError("GOOGLE_CLIENT_ID does not look like a client ID")
    return f"returns to {config.public_url()}/auth/callback"


def contact() -> str:
    config.require("CONTACT_EMAIL")
    return "set"


def admins() -> str:
    return f"{len([e for e in config.require('ADMIN_EMAILS').split(',') if '@' in e])} admin email(s)"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines would print signed links
    for check in (bucket, email, google, contact, admins):
        try:
            log.info("%s: ok, %s", check.__name__, check())
        except httpx.HTTPStatusError as e:
            log.error("%s: FAILED, status %s", check.__name__, e.response.status_code)
        except Exception as e:
            log.error("%s: FAILED, %s: %s", check.__name__, type(e).__name__, e)


if __name__ == "__main__":
    main()
