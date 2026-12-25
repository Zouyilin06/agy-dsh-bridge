"""Cordis patch overlay helpers for the agy-dsh bridge.

Provides small, dependency-free helpers to safely quote YAML scalars, read the
default model provider from an existing Cordis patch, and materialise a
temporary overlay that changes the ``agent-default-model`` block without losing
the user's configured provider.

Cordis patches perform a *full-config replacement* on ``agent-default-model``,
so an overlay that only sets ``model`` would silently drop the user's
``provider``. ``create_model_patch_overlay`` therefore resolves the effective
provider from the base patch before writing.

Uses only the Python standard library (Python >= 3.10).
"""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path

# Allow both `python src/agy_dsh_bridge/overlays.py` and
# `python -m agy_dsh_bridge.overlays`.
if __package__ in (None, ""):
    _SRC_DIR = Path(__file__).resolve().parent.parent
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))


AGENT_DEFAULT_MODEL_ID = "agent-default-model"
AGENT_DEFAULT_MODEL_NAME = "@deepseek-ai/dsh-agent-default-model"

# A top-level array entry such as `- id: agent-default-model` (indentation is
# tolerated so nested `- insert:` blocks are handled too).
_ENTRY_ID_RE = re.compile(r"^(?P<indent>[ \t]*)-[ \t]+id:[ \t]*(?P<value>.*)$")
# Any new list item line (`- ` optionally prefixed by indentation).
_DASH_RE = re.compile(r"^(?P<indent>[ \t]*)-[ \t]")
# A provider key (must not match e.g. `providerName:`).
_PROVIDER_RE = re.compile(r"^[ \t]*provider[ \t]*:[ \t]*(?P<value>.*)$")


def yaml_quote(value: str) -> str:
    """Single-quote a string safely for YAML.

    Single quotes inside the value are escaped by doubling them, so Windows
    backslashes and other characters are preserved verbatim.
    """
    return "'" + str(value).replace("'", "''") + "'"


def _clean_scalar(raw: str) -> str:
    """Normalise a raw YAML scalar: strip quotes and inline comments."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text[0] in ("'", '"'):
        quote = text[0]
        out: list[str] = []
        i = 1
        while i < len(text):
            ch = text[i]
            if quote == "'" and ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                break
            if quote == '"' and ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out)
    # Unquoted scalar: drop an inline comment introduced by whitespace + '#'.
    for marker in (" #", "\t#"):
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx]
    return text.strip()


def _find_block(lines: list[str], target_id: str) -> list[str] | None:
    """Return the lines of the `- id: <target_id>` block, or None.

    Lines after the next sibling list entry (a `- ` line at the same or lower
    indentation) are ignored.
    """
    for start, line in enumerate(lines):
        match = _ENTRY_ID_RE.match(line)
        if not match:
            continue
        if _clean_scalar(match.group("value")) != target_id:
            continue
        dash_indent = len(match.group("indent"))
        block: list[str] = []
        for follower in lines[start + 1 :]:
            dash = _DASH_RE.match(follower)
            if dash and len(dash.group("indent")) <= dash_indent:
                break
            block.append(follower)
        return block
    return None


def read_default_provider(patch_path: Path) -> str | None:
    """Return the ``provider`` configured for ``agent-default-model``, if any.

    Reads ``patch_path`` when it exists, locates the ``- id:
    agent-default-model`` block (ignoring lines after the next sibling entry),
    and extracts the ``provider:`` value with quotes and inline comments
    stripped.
    """
    try:
        path = Path(patch_path)
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None

    block = _find_block(text.splitlines(), AGENT_DEFAULT_MODEL_ID)
    if not block:
        return None
    for line in block:
        match = _PROVIDER_RE.match(line)
        if match:
            value = _clean_scalar(match.group("value"))
            return value or None
    return None


def create_model_patch_overlay(
    model: str | None,
    provider: str | None,
    base_patch_path: Path,
    target_dir: Path,
) -> Path | None:
    """Create a temporary YAML overlay overriding ``agent-default-model``.

    Returns ``None`` when neither ``model`` nor ``provider`` is non-empty.
    Otherwise writes ``overlay-<uuid>.yml`` into ``target_dir`` and returns its
    path. The effective provider is ``provider`` or, when omitted, the provider
    read from ``base_patch_path`` — Cordis replaces the whole block, so the
    provider must be preserved to avoid dropping the user's configuration.
    """
    model_value = str(model).strip() if model is not None else ""
    provider_value = str(provider).strip() if provider is not None else ""

    if not model_value and not provider_value:
        return None

    effective_provider = provider_value or read_default_provider(base_patch_path)
    if effective_provider is not None:
        effective_provider = str(effective_provider).strip()

    lines = [
        f"- id: {AGENT_DEFAULT_MODEL_ID}",
        f"  name: '{AGENT_DEFAULT_MODEL_NAME}'",
        "  config:",
    ]
    if effective_provider:
        lines.append(f"    provider: {yaml_quote(effective_provider)}")
    if model_value:
        lines.append(f"    model: {yaml_quote(model_value)}")
    content = "\n".join(lines) + "\n"

    directory = Path(target_dir)
    directory.mkdir(parents=True, exist_ok=True)
    overlay_path = directory / f"overlay-{uuid.uuid4().hex}.yml"
    overlay_path.write_text(content, encoding="utf-8")
    return overlay_path


def cleanup_overlay(path: Path | None) -> None:
    """Delete ``path`` if it exists. Never raises."""
    if path is None:
        return
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass
