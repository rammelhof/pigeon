"""Nextcloud Talk bot API: post chat messages (signed).

The bot API can only post, never edit or delete — every message is final.
Configured secrets (github token, STT key) are redacted from the text on
the way out: the model may echo them, the room may not.
"""

import json

from . import net

from .config import NEXTCLOUD_URL, TALK_BOT_SECRET
from .github import redact
from .security import sign_request


def post_message(room, message, silent=False):
    """Post a chat message via the signed Talk bot API
    (https://nextcloud-talk.readthedocs.io/en/latest/bots/).
    room must be the conversation token. silent=True suppresses chat
    notifications (the bot API's own 'silent' flag, Talk 17.1+).
    Configured secrets (github token, STT key) are redacted from the
    text — the model may echo them, the room may not."""
    message = redact(str(message))
    url = (f"{NEXTCLOUD_URL}/ocs/v2.php/apps/spreed/api/v1"
           f"/bot/{room}/message")
    headers = sign_request(TALK_BOT_SECRET, message)  # sign raw message
    # sign_request signs random+MESSAGE (the message text, NOT the JSON
    # envelope) — that is exactly the scheme the official docs' example
    # uses (MESSAGE_TO_SIGN="${RANDOM_HEADER}${MESSAGE}"); verified
    # against nextcloud-talk.readthedocs.io/en/latest/bots/ on 2026-12
    # (TODO item 1: no bug, do not "fix" the signed bytes)
    body = {"message": message}
    if silent:
        body["silent"] = True
    r = net.request("POST", url, data=json.dumps(body).encode(),
                      headers=headers, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"post to chat failed: {r.status_code} {r.text[:200]}")
