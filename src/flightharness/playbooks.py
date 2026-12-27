"""Progressive playbook ingestion.

Level 1  the index: one line per playbook, always in the system prompt
Level 2  the playbook: loaded by the agent when the task needs it; unlocks that playbook's tools
Level 3  references: fare rules and policies, loaded only when a step calls for one

A playbook can only name tools that exist in code. Any frontmatter key outside ALLOWED is rejected,
so a playbook cannot change a tool's risk class, the approval policy or a limit.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

ALLOWED = {"name", "version", "description", "tools", "references"}
NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")


class PlaybookError(ValueError):
    pass


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise PlaybookError(f"{path.name}: path leaves the playbook folder")
    return resolved


def parse_playbook(folder: Path, known_tools: set[str], max_chars: int, max_ref_chars: int) -> dict[str, Any]:
    text = _inside(folder, folder / "PLAYBOOK.md").read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not match:
        raise PlaybookError("missing frontmatter")
    try:
        meta = yaml.safe_load(match[1])
    except yaml.YAMLError as e:
        raise PlaybookError(f"invalid frontmatter: {e}") from e
    if not isinstance(meta, dict):
        raise PlaybookError("frontmatter must be a mapping")
    if extra := set(meta) - ALLOWED:
        raise PlaybookError(f"frontmatter keys not allowed: {sorted(map(str, extra))}")
    name, body, tools = meta.get("name"), match[2].strip(), meta.get("tools") or []
    if not isinstance(name, str) or not NAME.match(name) or name != folder.name:
        raise PlaybookError("name must be lowercase and match the folder name")
    description = meta.get("description")
    if not isinstance(description, str) or not 0 < len(description) <= 200 or "\n" in description.strip():
        raise PlaybookError("description must be one line of 1 to 200 characters")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise PlaybookError("tools must be a list of names")
    if unknown := set(tools) - known_tools:
        raise PlaybookError(f"unknown tools: {sorted(unknown)}")
    if not body or len(body) > max_chars:
        raise PlaybookError(f"body must be 1 to {max_chars} characters")
    references: dict[str, dict[str, str]] = {}
    for ref in meta.get("references") or []:
        if not isinstance(ref, dict) or set(ref) != {"name", "when"}:
            raise PlaybookError("each reference needs exactly: name, when")
        if not NAME.match(str(ref["name"])):
            raise PlaybookError(f"bad reference name: {ref['name']}")
        path = _inside(folder, folder / "references" / f"{ref['name']}.md")
        if not path.is_file():
            raise PlaybookError(f"missing reference file: {ref['name']}.md")
        ref_text = path.read_text(encoding="utf-8").strip()
        if len(ref_text) > max_ref_chars:
            raise PlaybookError(f"reference {ref['name']} is over {max_ref_chars} characters")
        references[ref["name"]] = {"when": str(ref["when"]), "text": ref_text}
    digest = hashlib.sha256(text.encode())
    for key in sorted(references):
        digest.update(f"\0{key}\0{references[key]['text']}".encode())
    return {"name": name, "version": str(meta.get("version", "0")), "sha": digest.hexdigest()[:12],
            "description": description.strip(), "tools": tools, "body": body, "references": references}


def ingest(root: Path, known_tools: set[str], max_chars: int = 6000, max_ref_chars: int = 8000
           ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Read every playbook folder. Returns (valid playbooks, rejected folder -> reason).

    The result is stored in the run's state, which is what pins a run to the versions it started with.
    """
    good: dict[str, dict[str, Any]] = {}
    bad: dict[str, str] = {}
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        try:
            book = parse_playbook(folder, known_tools, max_chars, max_ref_chars)
            good[book["name"]] = book
        except (PlaybookError, OSError, UnicodeDecodeError) as e:
            bad[folder.name] = str(e)
    return good, bad


def index_text(books: dict[str, dict[str, Any]]) -> str:
    return "\n".join(f"- {b['name']}: {b['description']}" for b in books.values())


def playbook_text(book: dict[str, Any]) -> str:
    out = f"# Playbook: {book['name']} (v{book['version']})\n\n{book['body']}"
    if book["references"]:
        out += "\n\nReferences, load only when needed:\n" + "\n".join(
            f"- {name}: {ref['when']}" for name, ref in book["references"].items())
    return out + f"\n\nTools now unlocked: {', '.join(book['tools']) or 'none'}"
