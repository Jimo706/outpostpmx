"""NTS CHECK action: normalize message text and count transmitted groups."""
from __future__ import annotations
import re


def run(values: dict) -> dict:
    original = str(values.get('message') or '')
    # Periods are transmitted as standalone X groups. Preserve other punctuation
    # for now; final NTS formatting/validation is a separate step.

    # normalized = re.sub(r'\s+', ' ', original.upper().replace('.', ' X ')).strip()
    # words = normalized.split() if normalized else []

    # convert a frequency decimal to "R", so 145.750 becones 145R750.

    fix_decimal = re.sub(r'(\d+)\.(\d+)', r'\1R\2', original)

    # ensure 5 words per line
    # Convert to uppercase, replace periods, and normalize whitespace.
    normalized = re.sub(
        r'\s+', ' ', fix_decimal.upper().replace('.', ' X ')       # replace original with fix_decimal
    ).strip()

    # Split into transmitted word groups.
    words = normalized.split() if normalized else []

    # Format the message into five words per line.
    normalized = '\n'.join(
        ' '.join(words[i:i + 5])
        for i in range(0, len(words), 5)
    )

    return {'updates': {'message': normalized, 'check': str(len(words))},
            'message': f'CHECK = {len(words)}'}
