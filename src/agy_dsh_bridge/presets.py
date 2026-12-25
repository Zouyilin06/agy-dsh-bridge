#!/usr/bin/env python3
"""Curated Antigravity plugin presets for agy-dsh-bridge.

Standard library only (Python >= 3.10). Presets let callers trade startup
token cost against breadth of discovered plugins.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Allow both `python src/agy_dsh_bridge/presets.py` and `python -m agy_dsh_bridge.presets`.
if __package__ in (None, ""):
    _SRC_DIR = Path(__file__).resolve().parent.parent
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))


PRESETS: dict[str, dict[str, Any]] = {
    "full": {
        "description": "Include all discovered Antigravity plugins.",
        "include": None,
        "exclude": (),
    },
    "minimal": {
        "description": (
            "Lean coding preset excluding heavy domain packs "
            "(~60-80% fewer startup tokens)."
        ),
        "include": None,
        "exclude": (
            "animation-skills",
            "chemistry",
            "genomics",
            "scientific-literature",
            "structural-biology",
            "science-overview",
            "mumo",
            "android-cli-plugin",
        ),
    },
    "coding": {
        "description": (
            "Developer, infra, browser, and docs plugins "
            "(excludes media/science packs)."
        ),
        "include": None,
        "exclude": (
            "animation-skills",
            "chemistry",
            "genomics",
            "scientific-literature",
            "structural-biology",
            "science-overview",
        ),
    },
    "science": {
        "description": "Scientific research plugins plus Gemini API docs.",
        "include": (
            "chemistry",
            "genomics",
            "scientific-literature",
            "structural-biology",
            "science-overview",
            "gemini-api",
        ),
        "exclude": (),
    },
}


def resolve_preset_filters(
    preset: str,
    include: set[str] | None = None,
    exclude: set[str] | None = None,
) -> tuple[set[str] | None, set[str] | None]:
    """Merge a named preset with explicit user include/exclude overrides.

    * ``preset`` must exist in :data:`PRESETS`; an unknown name raises
      :class:`ValueError`.
    * An explicit ``include`` set overrides the preset's include list (pass a
      non-``None`` value to restrict to exactly those plugins).
    * ``exclude`` is the union of the preset's exclusions and the user's
      exclusions.

    Returns ``(include_set_or_None, exclude_set_or_None)`` where ``None`` for
    include means "all discovered plugins" and ``None`` for exclude means
    "exclude nothing".
    """
    key = str(preset).strip().lower() if preset is not None else ""
    if key not in PRESETS:
        available = ", ".join(PRESETS.keys())
        raise ValueError(
            f"Unknown preset {preset!r}. Available presets: {available}"
        )

    spec = PRESETS[key]
    preset_include = spec.get("include")
    preset_exclude = spec.get("exclude") or ()

    if include is not None:
        resolved_include: set[str] | None = set(include)
    elif preset_include is not None:
        resolved_include = set(preset_include)
    else:
        resolved_include = None

    merged_exclude = set(preset_exclude)
    if exclude:
        merged_exclude |= set(exclude)
    resolved_exclude: set[str] | None = merged_exclude if merged_exclude else None

    return resolved_include, resolved_exclude


def format_presets_table() -> str:
    """Return a clean, human-readable table of the available presets."""
    name_width = max(len("PRESET"), *(len(name) for name in PRESETS))
    lines = [
        f"{'PRESET':<{name_width}}  {'INCLUDE':<28}  {'EXCLUDE':<48}  DESCRIPTION",
        f"{'-' * name_width}  {'-' * 28}  {'-' * 48}  {'-' * 11}",
    ]
    for name, spec in PRESETS.items():
        inc = spec.get("include")
        exc = spec.get("exclude") or ()
        inc_txt = "*" if inc is None else ", ".join(str(x) for x in inc)
        exc_txt = "-" if not exc else ", ".join(str(x) for x in exc)
        lines.append(
            f"{name:<{name_width}}  {inc_txt:<28}  {exc_txt:<48}  "
            f"{spec.get('description', '')}"
        )
    lines.append("")
    lines.append("Notes: INCLUDE '*' means all discovered plugins; EXCLUDE '-' means none.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--json", "-j"):
        print(json.dumps(PRESETS, indent=2, ensure_ascii=False))
        return 0
    if len(args) >= 2 and args[0] in ("--resolve", "-r"):
        inc, exc = resolve_preset_filters(
            args[1],
            exclude=set(args[2].split(",")) if len(args) >= 3 and args[2] else None,
        )
        print(
            json.dumps(
                {
                    "preset": args[1],
                    "include": sorted(inc) if inc is not None else None,
                    "exclude": sorted(exc) if exc is not None else None,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    print(format_presets_table())
    return 0


if __name__ == "__main__":
    sys.exit(main())
