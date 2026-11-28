"""Trusted, built-in OPXFORM action registry. Never import from form-supplied paths."""
from __future__ import annotations
from services.form_actions import nts_check

ACTIONS = {'nts_check': nts_check.run}


def run_action(name: str, values: dict) -> dict:
    action = ACTIONS.get(name)
    if action is None:
        raise ValueError(f'Unknown form action: {name}')
    result = action(dict(values))
    if not isinstance(result, dict) or not isinstance(result.get('updates'), dict):
        raise ValueError(f'Invalid result from form action: {name}')
    return result
