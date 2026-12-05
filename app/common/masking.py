"""PII masking for view-only roles (interviewers never see raw candidate email / phone)."""

from typing import Any

_EMAIL_KEYS = {"email", "candidate_email", "user_email"}
_EMAIL_LIST_KEYS = {"restricted_emails"}
_PHONE_KEYS = {"phone", "candidate_phone", "mobile", "phone_number"}


def mask_email(value: str) -> str:
    local, sep, domain = value.partition("@")
    if not sep:
        return "***"
    host, dot, tld = domain.rpartition(".")
    masked_domain = f"{host[:1]}***{dot}{tld}" if dot else f"{domain[:1]}***"
    return f"{local[:1]}***@{masked_domain}"


def mask_phone(value: str) -> str:
    digits = "".join(c for c in value if c.isdigit())
    return f"{'*' * 6}{digits[-2:]}" if digits else "***"


def mask_pii(data: Any) -> Any:
    """Return a copy of ``data`` with email / phone values masked, recursively."""
    if isinstance(data, list):
        return [mask_pii(i) for i in data]
    if not isinstance(data, dict):
        return data
    out: dict = {}
    for key, val in data.items():
        k = str(key).lower()
        if k in _EMAIL_KEYS and isinstance(val, str) and val:
            out[key] = mask_email(val)
        elif k in _PHONE_KEYS and isinstance(val, str) and val:
            out[key] = mask_phone(val)
        elif k in _EMAIL_LIST_KEYS and isinstance(val, list):
            out[key] = [mask_email(v) if isinstance(v, str) else v for v in val]
        else:
            out[key] = mask_pii(val)
    return out
