# services/form_output.py
"""Dispatch completed forms to their configured message-output renderer.

Forms without an ``output`` section retain the original OPXFORM transport.
Text formatters are registered explicitly; form JSON cannot execute code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from services.form_definition_loader import FormDefinition
from services.form_transport import render_form_body


@dataclass(frozen=True)
class FormOutput:
    to_call: str
    subject: str
    body: str
    message_type: str = "private"


class FormOutputError(ValueError):
    """The form requests an unsupported or invalid output format."""


Formatter = Callable[[FormDefinition, dict[str, object]], FormOutput]
_TEXT_FORMATTERS: dict[str, Formatter] = {}


def register_text_formatter(name: str, formatter: Formatter) -> None:
    """Register a trusted Python formatter, not code supplied by form JSON."""
    if not name or not callable(formatter):
        raise ValueError("A formatter needs a name and callable implementation.")
    _TEXT_FORMATTERS[name] = formatter


def render_form_output(
    form: FormDefinition,
    values: dict[str, object],
    *,
    default_subject: str = "",
) -> FormOutput:
    """Produce a message envelope/body without opening a message editor.

    Step 7A deliberately leaves NTS-specific formatting to Step 7B.
    """
    output = form.raw.get("output")
    if output is None:
        return FormOutput(
            to_call="",
            subject=default_subject,
            body=render_form_body(form, values),
        )

    if not isinstance(output, dict):
        raise FormOutputError("Form 'output' must be an object.")

    output_type = str(output.get("type") or "").strip().lower()
    if output_type != "text":
        raise FormOutputError(f"Unsupported form output type: {output_type!r}")

    name = str(output.get("formatter") or "").strip()
    formatter = _TEXT_FORMATTERS.get(name)
    if formatter is None:
        raise FormOutputError(f"Text formatter is not registered: {name!r}")

    result = formatter(form, values)
    if not isinstance(result, FormOutput):
        raise FormOutputError(f"Formatter {name!r} did not return FormOutput.")
    if result.message_type not in {"private", "bulletin", "nts"}:
        raise FormOutputError(f"Unsupported message type: {result.message_type!r}")
    return result


# Built-in trusted formatter registration.
from services.form_formatters.nts_radiogram import format_nts_radiogram
register_text_formatter("nts_radiogram", format_nts_radiogram)
