"""Guardian station addresses and their representation in native modems."""

import re


MAX_CALLSIGN_LENGTH = 16
_ADDRESS = re.compile(r"[A-Z0-9]+(?:/[A-Z0-9]+)*(?:-[0-9]{1,2})?", re.ASCII | re.IGNORECASE)
_GROUP = re.compile(r"[A-Z0-9]+(?:-[A-Z][A-Z0-9]*)+", re.ASCII | re.IGNORECASE)
_MODEM_BASE = re.compile(r"[A-Z0-9]{3,7}")


def normalize_address(value: str, *, minimum: int = 1, allow_group: bool = False) -> str:
    """Return a canonical station or group address, or empty for invalid input."""
    value = value.strip()
    if (minimum <= len(value) <= MAX_CALLSIGN_LENGTH
            and (_ADDRESS.fullmatch(value) or (allow_group and _GROUP.fullmatch(value)))):
        return value.upper()
    return ""


def modem_address(value: str) -> str:
    """Translate a Guardian callsign only at the VARA/ARDOP station ID boundary.

    Both modems can use a base with a numeric SSID from 1 to 15. Other
    portable forms and SSIDs use the base for the native link; Guardian's
    control exchange, message destination and receipts keep the full address.
    """
    address = normalize_address(value, minimum=3)
    if not address:
        raise ValueError(f"Invalid callsign: {value!r}")
    base, _, suffix = address.partition("-")
    if _MODEM_BASE.fullmatch(base):
        if suffix and 1 <= int(suffix) <= 15:
            return f"{base}-{int(suffix)}"
        return base
    if "/" in base:
        # A country prefix or an operating suffix may surround the actual call.
        candidates = [
            part for part in base.split("/")
            if _MODEM_BASE.fullmatch(part)
            and any(c.isdigit() for c in part) and any(c.isalpha() for c in part)
        ]
        if candidates:
            return max(candidates, key=len)
    raise ValueError(f"{address} has no 3–7 character modem callsign; use Guardian SC-FTN")
