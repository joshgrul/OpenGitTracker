"""Authenticate GitHub's request bytes and format a push notification."""

import hmac
import re
import unicodedata


REPOSITORY = re.compile(r"[A-Za-z0-9-]{1,100}/[A-Za-z0-9_.-]{1,100}")
DELIVERY_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}")
COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MAX_COMMIT_LINES = 8


def valid_repository(name):
    return (
        isinstance(name, str)
        and REPOSITORY.fullmatch(name) is not None
        and name.split("/", 1)[1] not in {".", ".."}
    )


def verify_signature(secret, body, signature):
    if not isinstance(signature, str) or SIGNATURE.fullmatch(signature) is None:
        return False
    received = bytes.fromhex(signature.removeprefix("sha256="))
    return hmac.compare_digest(hmac.digest(secret, body, "sha256"), received)


def _plain_line(value, limit):
    lines = value.splitlines()
    line = lines[0] if lines else ""
    line = "".join(char for char in line if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    line = line.strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _valid_commit(value):
    return isinstance(value, str) and COMMIT_ID.fullmatch(value) is not None


def format_push(payload, repositories):
    """Build an alert from a supported push, or return None outside the allowlist."""
    repository = payload.get("repository")
    name = repository.get("full_name") if isinstance(repository, dict) else None
    if not valid_repository(name):
        raise ValueError("Invalid repository name")
    if repositories and name.casefold() not in repositories:
        return None

    ref = payload.get("ref")
    if not isinstance(ref, str) or not ref.startswith(("refs/heads/", "refs/tags/")):
        raise ValueError("Invalid Git ref")
    _, kind, ref_name = ref.split("/", 2)
    if not ref_name or any(char.isspace() or ord(char) < 32 for char in ref_name):
        raise ValueError("Invalid Git ref")
    before = payload.get("before")
    after = payload.get("after")
    if not _valid_commit(before) or not _valid_commit(after) or len(before) != len(after):
        raise ValueError("Invalid commit identifier")

    created = set(before) == {"0"}
    deleted = set(after) == {"0"}
    if created and deleted:
        raise ValueError("Invalid ref change")
    action = "Updated"
    if created:
        action = "Created"
    elif deleted:
        action = "Deleted"
    elif payload.get("forced") is True:
        action = "Force-pushed"

    commits = payload.get("commits")
    if not isinstance(commits, list):
        raise ValueError("Invalid push commits")
    lines = []
    for commit in commits[:MAX_COMMIT_LINES]:
        if not isinstance(commit, dict):
            raise ValueError("Invalid commit")
        commit_id = commit.get("id")
        message = commit.get("message")
        if not _valid_commit(commit_id) or not isinstance(message, str):
            raise ValueError("Invalid commit")
        lines.append(f"{commit_id[:7]}  {_plain_line(message, 130) or '(no subject)'}")
    if len(commits) > MAX_COMMIT_LINES:
        remaining = len(commits) - MAX_COMMIT_LINES
        lines.append(f"{remaining} more in the GitHub payload. See the link for details.")

    base_url = f"https://github.com/{name}"
    if deleted:
        url = base_url
    elif created or before == after:
        url = f"{base_url}/commit/{after}"
    else:
        url = f"{base_url}/compare/{before}...{after}"
    ref_type = "branch" if kind == "heads" else "tag"
    return {
        "title": f"{name}: {action} {ref_type} {_plain_line(ref_name, 100)}",
        "lines": lines,
        "url": url,
    }
