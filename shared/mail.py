"""Opt-out links by email, through Resend."""
import httpx

from shared import config


def send_opt_out_link(to: str, link: str, hours: int) -> None:
    resp = httpx.post("https://api.resend.com/emails", timeout=20,
                      headers={"Authorization": f"Bearer {config.require('RESEND_API_KEY')}"},
                      json={"from": config.require("MAIL_FROM"), "to": [to], "subject": "Confirm your Holiday Map opt-out",
                            "text": "Someone, hopefully you, asked Holiday Map to stop listing an address.\n\n"
                                    f"To confirm, open this link and press the button:\n{link}\n\n"
                                    f"The link works once and expires in {hours} hours. "
                                    "If you didn't ask for this, ignore this email and nothing changes."})
    resp.raise_for_status()
