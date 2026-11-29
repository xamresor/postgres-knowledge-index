#!/usr/bin/env python3
"""Feedback from the /admin Feedback page to the Knowledge Index author.

The KI server sends one JSON POST: the message, an optional contact and the KI version. Nothing else:
no code, no queries, no project names, no host name. The person reads the exact text on the page before
pressing Send.

  KI_FEEDBACK_URL   the address (default https://admin.sereda.lv/ki/feedback); `off` hides the button
                    and the page.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import json
import os
import urllib.error
import urllib.request

DEFAULT_URL = "https://admin.sereda.lv/ki/feedback"
MAX_MESSAGE = 4000
MAX_CONTACT = 200


def url() -> str:
    return os.environ.get("KI_FEEDBACK_URL", "").strip() or DEFAULT_URL


def enabled() -> bool:
    return url().lower() != "off"


def send(message: str, contact: str = "", version: str = "", timeout: float = 10.0) -> tuple[bool, str]:
    """POST the feedback -> (sent, text for the person). Never raises for a network problem."""
    message = str(message or "").strip()
    contact = str(contact or "").strip()
    if not enabled():
        return False, "Feedback is switched off on this server (KI_FEEDBACK_URL=off)."
    if not message:
        return False, "Write a message first."
    if len(message) > MAX_MESSAGE:
        return False, f"The message is too long: {len(message)} characters, at most {MAX_MESSAGE}."
    if len(contact) > MAX_CONTACT:
        return False, f"The contact is too long: at most {MAX_CONTACT} characters."
    body = {"message": message}
    if contact:
        body["contact"] = contact
    if version:
        body["version"] = str(version)[:40]
    req = urllib.request.Request(url(), data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "knowledge-index"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(1024)
        return True, "Sent. Thank you."
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return False, "Not sent: too many messages from this address, try again in an hour."
        if e.code == 422:
            return False, "Not sent: the server did not accept the message (check its length)."
        return False, f"Not sent: the feedback server answered {e.code}."
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, f"Not sent: the feedback server cannot be reached ({type(e).__name__})."
