"""
Generic, NTS-independent reference-data support for OPXFORM lookup fields.
  This service handles loading and validating the JSON reference files, 
  identifying <placeholder> parameters, and resolving lookup-file paths
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


class FormLookupError(ValueError):
    """Invalid or unreadable lookup reference data."""


_PLACEHOLDER = re.compile(r"<([^<>]+)>")


def placeholders(description: str) -> list[str]:
    """Return distinct placeholder labels in first-occurrence order."""
    return list(dict.fromkeys(m.strip() for m in _PLACEHOLDER.findall(description)))


def load_lookup(source: str | Path) -> list[dict[str, str]]:
    """Read a lookup JSON file with entries containing code/category/description."""
    path = Path(source)
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            document = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FormLookupError(f"Unable to load lookup file '{path}': {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("entries"), list):
        raise FormLookupError(f"Lookup file '{path}' must contain an 'entries' array.")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(document["entries"], 1):
        if not isinstance(item, dict):
            raise FormLookupError(f"Entry #{index} in '{path}' must be an object.")
        code = item.get("code")
        description = item.get("description")
        category = item.get("category", "")
        if not isinstance(code, str) or not code.strip():
            raise FormLookupError(f"Entry #{index} in '{path}' needs a nonempty code.")
        if not isinstance(description, str) or not description.strip():
            raise FormLookupError(f"Entry #{index} in '{path}' needs a nonempty description.")
        if not isinstance(category, str):
            raise FormLookupError(f"Entry #{index} in '{path}' has an invalid category.")
        code = code.strip()
        if code in seen:
            raise FormLookupError(f"Duplicate lookup code '{code}' in '{path}'.")
        seen.add(code)
        result.append({"code": code, "category": category.strip(), "description": description.strip()})
    return result


def resolve_lookup_source(source: str, *, form_path: str | Path,
                          search_dirs: tuple[str | Path, ...] = ()) -> Path:
    """Resolve a filename beside its .opxform first, then in explicit fallback dirs.

    The caller controls fallback locations; this module does not assume a
    platform-specific application data directory.
    """
    name = Path(source)
    if name.is_absolute():
        if name.is_file():
            return name
        raise FormLookupError(f"Lookup file not found: {name}")
    if ".." in name.parts:
        raise FormLookupError("Lookup source cannot contain '..' path components.")
    candidates = [Path(form_path).parent / name]
    candidates.extend(Path(folder) / name for folder in search_dirs)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FormLookupError("Lookup file not found: " + source +
                          " (searched: " + ", ".join(str(p) for p in candidates) + ")")
