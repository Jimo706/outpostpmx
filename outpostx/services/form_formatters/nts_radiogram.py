"""
# 80
ARRL NTS Radiogram plain-text output for the OutpostX forms engine.
"""
from __future__ import annotations

from datetime import datetime
import re

from services.form_output import FormOutput, FormOutputError

_PRECEDENCE = {
    "EMERGENCY": "E", "PRIORITY": "P", "WELFARE": "W", "ROUTINE": "R",
    "E": "E", "P": "P", "W": "W", "R": "R",
}


def _field(values: dict[str, object], name: str) -> str:
    return str(values.get(name) or "").strip()


def _lookup_codes(value: object) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise FormOutputError("Unexpected lookup field value.")
    codes = []
    for item in value:
        if isinstance(item, dict):
            code = str(item.get("code") or "").strip()
            parameters = item.get("parameters") or {}
            if parameters:
                # code += " " + " ".join(str(v) for v in parameters.values())   # #80; puts space between HXx and <tag>
                code += "".join(str(v).strip() for v in parameters.values())    # #80; no space bet HXx and <tag>
        else:
            code = str(item).strip()
        if code:
            codes.append(code)
    return codes


def _date_mmm_dd(raw: str) -> str:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m/%d", "%b %d %Y",
                "%B %d %Y", "%b %d", "%B %d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%b %d").upper()
        except ValueError:
            continue
    raise FormOutputError(f"Cannot format Radiogram date: {raw!r}")


def _phone(raw: str) -> tuple[str, str]:
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return "", ""
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{digits[:3]} {digits[3:6]}", f"{digits[:3]} {digits[3:6]} {digits[6:]}"
    # Do not invent an area code or exchange for incomplete numbers.
    return "", digits


def format_nts_radiogram(form: object, values: dict[str, object]) -> FormOutput:
    """Render an NTS message; existing ARL insertion and CHECK remain authoritative."""
    state = _field(values, "to_state").upper()
    zip_code = re.sub(r"\s+", "", _field(values, "to_postal_code")).upper()
    if not zip_code or not state:
        raise FormOutputError("NTS destination requires recipient ZIP and state.")
    destination = f"{zip_code}@NTS{state}".upper()  # Note: message form "fixes" internet address formats to lower case.  Will leave it as is.

    precedence_raw = _field(values, "precedence").upper()
    precedence = _PRECEDENCE.get(precedence_raw)
    if precedence is None:
        raise FormOutputError(f"Unrecognized NTS precedence: {precedence_raw!r}")

    phone_subject, phone_body = _phone(_field(values, "to_phone_no"))

    # NTS subject requires a placeholder when the telephone
    # area code or exchange is unavailable.
    if not phone_subject:
        phone_subject = "(-?-)" 

    subject = " ".join(part for part in (
        "QTC 1", precedence, _field(values, "to_city").upper(), state, phone_subject
    ) if part)

    message = _field(values, "message").upper()
    words = message.split()
    check = _field(values, "check")
    if not check:
        raise FormOutputError("Calculate CHECK before creating the NTS message.")
    if not check.isdigit() or int(check) != len(words):
        raise FormOutputError("CHECK does not match message word count; recalculate CHECK.")

    preamble = [
        _field(values, "msg_num"), precedence,
        *_lookup_codes(values.get("handling_instr")),
        _field(values, "sending_station").upper(),
    ]
    if _lookup_codes(values.get("arl_message")):
        preamble.append("ARL")
    preamble.extend((check, _field(values, "sending_location").upper(),
                     _date_mmm_dd(_field(values, "sending_date"))))

    name_line = " ".join(part for part in (
        _field(values, "to_name").upper(), _field(values, "to_callsign").upper()
    ) if part)
    city_line = " ".join(part for part in (
        _field(values, "to_city").upper(), state, _field(values, "to_postal_code").upper()
    ) if part)
    address_lines = [name_line, _field(values, "to_address").upper(), city_line,
                     phone_body, _field(values, "to_email")]
    wrapped_message = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
    lines = [" ".join(part for part in preamble if part),
             *(line for line in address_lines if line), "BT", *wrapped_message,
             "BT", _field(values, "signature").upper(), "AR"]

    # return all fields as upper case.
    return FormOutput(to_call=destination.upper(),
                  subject=subject.upper(),
                  body="\n".join(lines).upper(),
                  message_type="nts")
