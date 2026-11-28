"""Cursor hook config and the always-apply brief rule.

Project hooks are ``.cursor/hooks.json`` (version 1, a ``hooks`` object
whose values are arrays of ``{"command": ...}``). See
``docs/cursor-integration.md``. Merges are byte-stable: a second install
of the same commands rewrites the same JSON. An unparseable file, a
non-object root, a non-object ``hooks`` value, or a non-list event we
would edit is left untouched.

The brief rule is the documented fallback for surfaces that do not run
``sessionStart`` (cloud agents). ``alwaysApply: true`` puts the rule body
in every chat. The body is the brief text. No clock is read here.
"""

from __future__ import annotations

import json
import os
from typing import Optional

CURSOR_HOOK_EVENTS = ("sessionStart", "sessionEnd", "preCompact", "stop")

BRIEF_RULE_REL = os.path.join(".cursor", "rules", "ctxpack-brief.mdc")
GITIGNORE_LINE = ".cursor/rules/ctxpack-brief.mdc"
GITIGNORE_NOTE = (
    "# ctxpack session brief (rewritten by Cursor hooks; may contain "
    "ledger text)"
)

_BRIEF_START = "<!-- ctxpack:cursor-brief:start -->"
_BRIEF_END = "<!-- ctxpack:cursor-brief:end -->"
_OWN_FRONTMATTER = "---\nalwaysApply: true\n---"

_CTXPACK_HOOK_MARKERS = ("ctxpack hook", "ctxpack.cli.main hook")


def is_ctxpack_command(command: str) -> bool:
    return any(marker in command for marker in _CTXPACK_HOOK_MARKERS)


def _hooks_path(project_dir: str) -> str:
    return os.path.join(project_dir, ".cursor", "hooks.json")


def _read_json_object(path: str) -> Optional[dict]:
    """Return the object, or None if the file is missing. Raise ValueError
    if it exists and is not a JSON object."""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8-sig") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as exc:
            raise ValueError("unparseable") from exc
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def install_cursor_hooks(project_dir: str,
                         commands: dict[str, str]) -> Optional[str]:
    """Merge ctxpack commands into ``.cursor/hooks.json``.

    ``commands`` maps a Cursor event name to the shell command. Returns
    the settings path, or None when the existing file must not be
    overwritten.
    """
    path = _hooks_path(project_dir)
    try:
        data = _read_json_object(path)
    except ValueError:
        return None
    if data is None:
        data = {}
    if "version" not in data:
        data = {"version": 1, **data}
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return None
    for event in CURSOR_HOOK_EVENTS:
        command = commands.get(event)
        if not command:
            continue
        existing = hooks.get(event, [])
        if event in hooks and not isinstance(existing, list):
            return None
        kept = []
        for item in existing:
            if (isinstance(item, dict)
                    and is_ctxpack_command(str(item.get("command", "")))):
                continue
            kept.append(item)
        hooks[event] = kept + [{"command": command}]
    data["hooks"] = hooks
    _write_json(path, data)
    return path


def uninstall_cursor_hooks(project_dir: str) -> Optional[str]:
    """Remove ctxpack commands. Returns the path when the file exists,
    ``""`` when there is no file, or None when the file must not be
    overwritten. Bytes are unchanged when no ctxpack command is present.
    """
    path = _hooks_path(project_dir)
    try:
        data = _read_json_object(path)
    except ValueError:
        return None
    if data is None:
        return ""
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return None
    changed = False
    for event in list(hooks):
        existing = hooks.get(event)
        if not isinstance(existing, list):
            continue
        kept = []
        removed = False
        for item in existing:
            if (isinstance(item, dict)
                    and is_ctxpack_command(str(item.get("command", "")))):
                removed = True
                continue
            kept.append(item)
        if not removed:
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if changed:
        data["hooks"] = hooks
        _write_json(path, data)
    return path


def render_brief_rule(gist: str) -> str:
    """Always-apply rule whose body is the brief. No clock, no extra prose."""
    body = gist.strip("\n")
    return (
        f"{_OWN_FRONTMATTER}\n"
        f"{_BRIEF_START}\n"
        f"{body}\n"
        f"{_BRIEF_END}\n"
    )


def _splice_brief(text: str, gist: str) -> str:
    body = gist.strip("\n")
    block = f"{_BRIEF_START}\n{body}\n{_BRIEF_END}"
    start = text.find(_BRIEF_START)
    end = text.find(_BRIEF_END)
    if start != -1 and end >= start:
        return text[:start] + block + text[end + len(_BRIEF_END):]
    if text and not text.endswith("\n"):
        text += "\n"
    return text + block + "\n"


def write_brief_rule(project_dir: str, gist: str) -> Optional[str]:
    """Write or update the marked brief block. Empty gist leaves the
    file alone. Returns the path when a write happened."""
    if not gist or not gist.strip():
        return None
    path = os.path.join(project_dir, BRIEF_RULE_REL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            current = f.read()
        updated = _splice_brief(current, gist)
    else:
        current = None
        updated = render_brief_rule(gist)
    if updated == current:
        return path
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(updated)
    return path


def remove_brief_rule(project_dir: str) -> bool:
    """Drop the marked block. Delete the file when only our frontmatter
    remains. Returns True when the file changed."""
    path = os.path.join(project_dir, BRIEF_RULE_REL)
    if not os.path.isfile(path):
        return False
    with open(path, encoding="utf-8") as f:
        text = f.read()
    start = text.find(_BRIEF_START)
    end = text.find(_BRIEF_END)
    if start == -1 or end < start:
        return False
    end_inclusive = end + len(_BRIEF_END)
    if end_inclusive < len(text) and text[end_inclusive] == "\n":
        end_inclusive += 1
    updated = text[:start] + text[end_inclusive:]
    if updated.strip() in ("", _OWN_FRONTMATTER):
        os.remove(path)
    else:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(updated)
    return True


def ensure_brief_gitignored(project_dir: str) -> str:
    """Append the brief path to ``.gitignore`` if it is not already a line.
    The brief is ledger text inside a directory Cursor treats as
    version-controlled."""
    path = os.path.join(project_dir, ".gitignore")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if any(line.strip() == GITIGNORE_LINE for line in text.splitlines()):
            return path
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"{GITIGNORE_NOTE}\n{GITIGNORE_LINE}\n"
    else:
        text = f"{GITIGNORE_NOTE}\n{GITIGNORE_LINE}\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path
