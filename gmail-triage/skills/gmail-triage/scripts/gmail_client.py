"""Thin wrapper around the Antigravity `gmail` CLI (zero external dependencies)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


class GmailCliError(RuntimeError):
    """Raised when a `gmail` CLI command fails."""


class GmailClient:
    """Executes read-only and label/send mutations via the `gmail` CLI."""

    def __init__(self, account: str | None = None):
        self.account = account

    def _run(self, args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        exe = shutil.which("gmail")
        if not exe:
            raise GmailCliError(
                "The `gmail` CLI is not on PATH. Activate the `gmail` skill and run its setup script once."
            )
        env = os.environ.copy()
        if self.account:
            env["AGY_ACCOUNT"] = self.account
        proc = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        return proc

    def _run_json(self, args: list[str], *, timeout: int = 60) -> Any:
        proc = self._run(args, timeout=timeout)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(f"gmail {' '.join(args)} failed (rc={proc.returncode}): {err}")
        out = proc.stdout.strip()
        if not out:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise GmailCliError(
                f"Failed to parse JSON from `gmail {' '.join(args)}`: {exc}\nOutput: {out[:400]}"
            ) from exc

    def list_labels(self) -> list[dict[str, Any]]:
        data = self._run_json(["readonly", "labels", "--json"])
        return data if isinstance(data, list) else []

    def get_label_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return (name_lower -> id, id -> name)."""
        labels = self.list_labels()
        name_to_id: dict[str, str] = {}
        id_to_name: dict[str, str] = {}
        for item in labels:
            if not isinstance(item, dict):
                continue
            lid = str(item.get("id") or "")
            name = str(item.get("name") or "")
            if lid and name:
                name_to_id[name.lower()] = lid
                id_to_name[lid] = name
        return name_to_id, id_to_name

    def ensure_label(self, name: str) -> str:
        """Find or create a Gmail label by name and return its label ID."""
        name_to_id, _ = self.get_label_maps()
        existing = name_to_id.get(name.lower())
        if existing:
            return existing

        proc = self._run(["mutate", "create-label", name])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(f"Failed to create Gmail label {name!r}: {err}")

        name_to_id, _ = self.get_label_maps()
        created = name_to_id.get(name.lower())
        if not created:
            raise GmailCliError(f"Created Gmail label {name!r} but could not resolve its ID")
        return created

    def search_messages(self, query: str, max_results: int = 30) -> list[dict[str, Any]]:
        # Always pass `--` before query strings so leading `-` operators (e.g. `-in:trash`)
        # are never parsed as CLI flags.
        data = self._run_json(
            ["readonly", "search", "--max", str(max_results), "--json", "--", query]
        )
        return data if isinstance(data, list) else []

    def get_message(self, message_id: str) -> dict[str, Any]:
        data = self._run_json(["readonly", "get", message_id, "--json"])
        if not isinstance(data, dict):
            raise GmailCliError(f"Unexpected payload from `gmail readonly get {message_id}`")
        return data

    def add_label(self, message_id: str, label_id: str) -> None:
        proc = self._run(["mutate", "add-label", message_id, label_id])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(
                f"Failed to add label {label_id} to message {message_id}: {err}"
            )

    def remove_label(self, message_id: str, label_id: str) -> None:
        proc = self._run(["mutate", "remove-label", message_id, label_id])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(
                f"Failed to remove label {label_id} from message {message_id}: {err}"
            )

    def mark_read(self, message_id: str) -> None:
        proc = self._run(["mutate", "mark-read", message_id])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(f"Failed to mark message {message_id} read: {err}")

    def archive_message(self, message_id: str) -> None:
        proc = self._run(["mutate", "archive", message_id])
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GmailCliError(f"Failed to archive message {message_id}: {err}")

    def get_primary_email(self) -> str | None:
        data = self._run_json(["readonly", "sendas", "--json"])
        if not isinstance(data, list):
            return None
        for entry in data:
            if isinstance(entry, dict) and entry.get("isPrimary") and entry.get("sendAsEmail"):
                return str(entry["sendAsEmail"])
        for entry in data:
            if isinstance(entry, dict) and entry.get("isDefault") and entry.get("sendAsEmail"):
                return str(entry["sendAsEmail"])
        for entry in data:
            if isinstance(entry, dict) and entry.get("sendAsEmail"):
                return str(entry["sendAsEmail"])
        return None

    def send_markdown_email(
        self, to: str, subject: str, body_file: Path
    ) -> tuple[str, str]:
        """Send a Markdown email via Gmail CLI; falls back to draft if AGY_UNATTENDED blocks send.

        Returns (mode, output_text) where mode is 'sent' or 'draft'.
        """
        target = to.strip()
        if target.lower() == "self":
            primary = self.get_primary_email()
            if not primary:
                raise GmailCliError(
                    "Could not resolve 'self' email address from `gmail readonly sendas --json`"
                )
            target = primary

        send_args = [
            "mutate",
            "send",
            "--to",
            target,
            "--subject",
            subject,
            "--md",
            "--body-file",
            str(body_file),
        ]
        proc = self._run(send_args)
        if proc.returncode == 0:
            return "sent", (proc.stdout or "").strip()

        err = (proc.stderr or proc.stdout).strip()
        if "AGY_UNATTENDED" in err or "unattended" in err.lower():
            draft_args = [
                "mutate",
                "create-draft",
                "--to",
                target,
                "--subject",
                subject,
                "--md",
                "--body-file",
                str(body_file),
            ]
            dproc = self._run(draft_args)
            if dproc.returncode == 0:
                return "draft", (dproc.stdout or "").strip()
            derr = (dproc.stderr or dproc.stdout).strip()
            raise GmailCliError(
                f"gmail mutate send blocked by AGY_UNATTENDED and create-draft failed: {derr}"
            )

        raise GmailCliError(f"gmail mutate send failed (rc={proc.returncode}): {err}")
