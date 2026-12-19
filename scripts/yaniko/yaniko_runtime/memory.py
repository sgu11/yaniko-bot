"""Persistent curated memory (`MEMORY.md` / `USER.md`) with bounded character limits."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

ENTRY_DELIMITER = "\n§\n"
MEMORY_BLOCK_HEADERS = {
    "memory": "MEMORY (your personal notes)",
    "user": "USER PROFILE (who the user is)",
}

_FILES = {"memory": "MEMORY.md", "user": "USER.md"}

MEMORY_SCHEMA = {
    "name": "memory",
    "description": (
        "Save or update durable notes about the user or shared channel facts. "
        "Use add to append a new entry, replace to rewrite one matching entry, "
        "patch to edit part of an entry, and remove to delete an entry."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "replace", "patch", "remove"]},
            "target": {"type": "string", "enum": ["memory", "user"]},
            "content": {
                "type": "string",
                "description": "New entry text (add/replace) or replacement fragment (patch).",
            },
            "old_text": {
                "type": "string",
                "description": "Unique text identifying the existing entry to replace, patch, or remove.",
            },
        },
        "required": ["action", "target"],
        "additionalProperties": False,
    },
}


class MemoryStore:
    def __init__(
        self,
        memory_dir: Path,
        *,
        memory_char_limit: int = 2200,
        user_char_limit: int = 1375,
        memory_enabled: bool = True,
        user_profile_enabled: bool = True,
    ) -> None:
        self.memory_dir = Path(memory_dir)
        self.memory_char_limit = memory_char_limit
        self.user_char_limit = user_char_limit
        self.memory_enabled = bool(memory_enabled)
        self.user_profile_enabled = bool(user_profile_enabled)
        self.memory_entries: list[str] = []
        self.user_entries: list[str] = []

    # --- persistence -------------------------------------------------------
    def _entries(self, target: str) -> list[str]:
        if target == "memory":
            return self.memory_entries
        if target == "user":
            return self.user_entries
        raise ValueError("invalid target")

    def _limit(self, target: str) -> int:
        return self.memory_char_limit if target == "memory" else self.user_char_limit

    def _enabled(self, target: str) -> bool:
        if target == "memory":
            return self.memory_enabled
        if target == "user":
            return self.user_profile_enabled
        raise ValueError("invalid target")

    def load_from_disk(self) -> None:
        for target, filename in _FILES.items():
            path = self.memory_dir / filename
            entries: list[str] = []
            try:
                text = path.read_text(encoding="utf-8")
            except (FileNotFoundError, IsADirectoryError):
                text = ""
            if text:
                entries = [part.strip() for part in text.split(ENTRY_DELIMITER) if part.strip()]
            if target == "memory":
                self.memory_entries = entries
            else:
                self.user_entries = entries

    def _write(self, target: str) -> None:
        self.memory_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.memory_dir, 0o700)
        except OSError:
            pass
        path = self.memory_dir / _FILES[target]
        content = ENTRY_DELIMITER.join(self._entries(target))
        fd, tmp_name = tempfile.mkstemp(prefix=".memory-", dir=str(self.memory_dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _check_limit(self, target: str, entries: list[str]) -> dict[str, Any] | None:
        limit = self._limit(target)
        used = len(ENTRY_DELIMITER.join(entries))
        if used > limit:
            return {
                "success": False,
                "error": (
                    f"{MEMORY_BLOCK_HEADERS[target]} is limited to {limit} chars "
                    f"(would use {used}). Remove or shorten entries first."
                ),
                "char_count": used,
                "limit": limit,
            }
        return None

    @staticmethod
    def _result(target: str, entries: list[str], message: str) -> dict[str, Any]:
        return {
            "success": True,
            "target": target,
            "message": message,
            "entries": list(entries),
            "entry_count": len(entries),
        }

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return {"success": False, "error": message}

    def _validate_content(self, content: Any) -> str | None:
        if not isinstance(content, str) or not content.strip():
            return None
        if ENTRY_DELIMITER in content:
            return None
        return content.strip()

    def _find_matches(self, entries: list[str], old_text: Any) -> tuple[list[int], str | None]:
        if not isinstance(old_text, str) or not old_text:
            return [], "old_text is required"
        matches = [i for i, entry in enumerate(entries) if old_text in entry]
        if not matches:
            return [], "no matching entry found"
        if len(matches) > 1:
            exact = [i for i in matches if entries[i] == old_text]
            if len(exact) == 1:
                return exact, None
            return [], "old_text is ambiguous; provide a unique fragment"
        return matches, None

    # --- operations --------------------------------------------------------
    def add(self, target: str, content: str) -> dict[str, Any]:
        if target not in _FILES:
            return self._error("invalid target")
        if not self._enabled(target):
            return self._error(f"{target} memory is disabled")
        text = self._validate_content(content)
        if text is None:
            return self._error("content is required and must not contain the entry delimiter")
        entries = list(self._entries(target))
        if text in entries:
            return self._error("entry already exists")
        entries.append(text)
        error = self._check_limit(target, entries)
        if error:
            return error
        self._entries(target).append(text)
        self._write(target)
        return self._result(target, self._entries(target), "entry added")

    def replace(self, target: str, old_text: str, content: str) -> dict[str, Any]:
        if target not in _FILES:
            return self._error("invalid target")
        if not self._enabled(target):
            return self._error(f"{target} memory is disabled")
        text = self._validate_content(content)
        if text is None:
            return self._error("content is required and must not contain the entry delimiter")
        entries = self._entries(target)
        matches, error_message = self._find_matches(entries, old_text)
        if error_message:
            return self._error(error_message)
        updated = list(entries)
        updated[matches[0]] = text
        error = self._check_limit(target, updated)
        if error:
            return error
        entries[matches[0]] = text
        self._write(target)
        return self._result(target, entries, "entry replaced")

    def patch(self, target: str, old_text: str, content: str) -> dict[str, Any]:
        if target not in _FILES:
            return self._error("invalid target")
        if not self._enabled(target):
            return self._error(f"{target} memory is disabled")
        if not isinstance(content, str) or not content:
            return self._error("content is required")
        if ENTRY_DELIMITER in content:
            return self._error("content must not contain the entry delimiter")
        entries = self._entries(target)
        matches, error_message = self._find_matches(entries, old_text)
        if error_message:
            return self._error(error_message)
        index = matches[0]
        updated = list(entries)
        updated[index] = entries[index].replace(old_text, content)
        error = self._check_limit(target, updated)
        if error:
            return error
        entries[index] = updated[index]
        self._write(target)
        return self._result(target, entries, "entry patched")

    def remove(self, target: str, old_text: str) -> dict[str, Any]:
        if target not in _FILES:
            return self._error("invalid target")
        if not self._enabled(target):
            return self._error(f"{target} memory is disabled")
        entries = self._entries(target)
        matches, error_message = self._find_matches(entries, old_text)
        if error_message:
            return self._error(error_message)
        del entries[matches[0]]
        self._write(target)
        return self._result(target, entries, "entry removed")

    def handle_tool(self, args: dict) -> str:
        if not isinstance(args, dict):
            return json.dumps(self._error("arguments must be an object"), ensure_ascii=False)
        action = args.get("action")
        target = args.get("target")
        if action == "add":
            result = self.add(target, args.get("content"))
        elif action == "replace":
            result = self.replace(target, args.get("old_text"), args.get("content"))
        elif action == "patch":
            result = self.patch(target, args.get("old_text"), args.get("content"))
        elif action == "remove":
            result = self.remove(target, args.get("old_text"))
        else:
            result = self._error("invalid action")
        return json.dumps(result, ensure_ascii=False)

    def render_prompt_section(self) -> str:
        blocks: list[str] = []
        for target in ("memory", "user"):
            if not self._enabled(target):
                continue
            entries = self._entries(target)
            if not entries:
                continue
            used = len(ENTRY_DELIMITER.join(entries))
            header = MEMORY_BLOCK_HEADERS[target]
            blocks.append(f"{header} [{used}/{self._limit(target)} chars]\n" + ENTRY_DELIMITER.join(entries))
        return "\n\n".join(blocks)
