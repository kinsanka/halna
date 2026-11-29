"""Validate an A7670 proactive queue claim at the voice worker, before real dialing."""
import json
import os

from .scheduler import HOME, PHONE_ENV, PHONE_QUEUE, owner_number, reservation_allowed
from .state import PHONE_MARKER, PROACTIVE_SOURCE, Store, read_json


def proactive_phone_claim(args, *, home=HOME, queue=PHONE_QUEUE, store=None, env_path=PHONE_ENV):
    if args.answer or PHONE_MARKER not in (args.call_reason or ""):
        return None
    store = store or Store()
    identifier = store.read().get("last_dispatch", {}).get("id", "")
    if not identifier or not all(c in "0123456789-abcdef" for c in identifier):
        raise PermissionError("invalid proactive phone claim")
    record = read_json(queue / (identifier + ".json"))
    card = json.loads(args.call_reason)
    if (not isinstance(card, dict) or PHONE_MARKER not in card.get("constraints", []) or
            record.get("id") != identifier or record.get("status") != "dialing" or
            record.get("source") != PROACTIVE_SOURCE or record.get("no_background") is not True or
            record.get("task") != card or record.get("reason") != args.call_reason or
            record.get("number") != args.call or args.call != owner_number(env_path)):
        raise PermissionError("invalid proactive phone claim")
    return identifier


def proactive_phone_allowed(identifier):
    try:
        return reservation_allowed(HOME, PHONE_QUEUE, Store(), identifier, "call", ignore_pid=os.getpid())
    except (OSError, ValueError, TypeError, KeyError):
        return False
