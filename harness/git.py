import hashlib
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "harny@local")
GIT_USER_NAME = os.getenv("GIT_USER_NAME", "Harny")

def _run(cmd: list[str], cwd: Path, timeout: int = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "TIMEOUT"
    except FileNotFoundError as e:
        return -2, "", str(e)


@dataclass
class CommitResult:
    committed: bool
    sha: str = ""
    branch: str = ""
    message: str = ""

def ensure_repo(sandbox: Path, base: str = "main") -> bool:
    """Init git in sandbox if needed and ensure a base branch exists.
    Returns True if anything had to be created."""
    sandbox = sandbox.resolve()
    changed = False

    sandbox.mkdir(parents=True, exist_ok=True)
    if not (sandbox / ".git").exists():
        rc, _, err = _run(["git", "init", "-b", base], sandbox)
        if rc != 0:
            raise RuntimeError(f"git init failed in {sandbox}: {err}")
        changed = True

    rc, _, _ = _run(["git", "config", "--get", "user.email"], sandbox)
    if rc != 0:
        _run(["git", "config", "user.email", GIT_USER_EMAIL], sandbox)
        _run(["git", "config", "user.name", GIT_USER_NAME], sandbox)

    _run(["git", "config", "core.autocrlf", "false"], sandbox)

    rc, _, _ = _run(["git", "rev-parse", "--verify", base], sandbox)
    if rc != 0:
        rc2, _, err2 = _run(
            ["git", "commit", "--allow-empty", "-m", "init: empty base"],
            sandbox,
        )
        if rc2 != 0:
            raise RuntimeError(f"could not create base commit: {err2}")
        current = current_branch(sandbox)
        if current != base:
            _run(["git", "branch", "-m", current, base], sandbox)
        changed = True

    _run(["git", "checkout", base], sandbox)

    return changed

def create_branch(sandbox: Path, name: str, base: str = "main") -> str:
    """Create and check out a new branch from base. Returns the branch name."""
    rc, _, err = _run(["git", "checkout", "-b", name, base], sandbox)
    if rc != 0:
        raise RuntimeError(f"git checkout -b {name} failed: {err}")
    return name

def commit_all(sandbox: Path, message: str) -> CommitResult:
    """Stage everything and commit. No-op if working tree is clean."""
    _run(["git", "add", "-A"], sandbox)

    rc, out, _ = _run(["git", "status", "--porcelain"], sandbox)
    if not out.strip():
        return CommitResult(committed=False, branch=current_branch(sandbox))

    rc, _, err = _run(["git", "commit", "-m", message], sandbox)
    if rc != 0:
        raise RuntimeError(f"git commit failed: {err}")

    _, sha_out, _ = _run(["git", "rev-parse", "HEAD"], sandbox)
    return CommitResult(
        committed=True,
        sha=sha_out.strip(),
        branch=current_branch(sandbox),
        message=message,
    )


def push_branch(sandbox: Path, branch: str, remote: str = "origin") -> tuple[bool, str]:
    rc, out, err = _run(["git", "push", "-u", remote, branch], sandbox, timeout=120)
    return rc == 0, (out + err).strip()


def open_pr(sandbox: Path, branch: str, title: str, body: str) -> tuple[int | None, str]:
    """Requires `gh` CLI authenticated. Returns (pr_number, url_or_error)."""
    rc, out, err = _run(
        ["gh", "pr", "create", "--head", branch, "--title", title, "--body", body],
        sandbox,
        timeout=60,
    )
    if rc != 0:
        return None, err.strip()
    # gh prints the PR URL on stdout
    url = out.strip()
    # Extract the number from the URL (…/pull/42)
    try:
        pr_number = int(url.rstrip("/").split("/")[-1])
    except (ValueError, IndexError):
        return None, url
    return pr_number, url

def post_pr_comment(sandbox: Path, pr_number: int, body: str) -> tuple[bool, str]:
    """Post a --comment review on the PR. Own PRs cannot be approved or
    change-requested, so the machine review is always a comment review.
    Returns (ok, message)."""
    tmp = Path(tempfile.mkstemp(suffix=".md")[1])
    try:
        tmp.write_text(body)
        rc, out, err = _run(
            ["gh", "pr", "review", str(pr_number), "--comment", "--body-file", str(tmp)],
            sandbox,
            timeout=60,
        )
    finally:
        tmp.unlink(missing_ok=True)
    if rc != 0:
        return False, (out + err).strip()[:500]
    return True, (out or "comment posted").strip()[:500]


def diff_against(sandbox: Path, base: str = "main", head: str = "HEAD") -> str:
    rc, out, err = _run(["git", "diff", f"{base}..{head}"], sandbox, timeout=60)
    return out if rc == 0 else f"git diff failed: {err}"


def changed_files(sandbox: Path, base: str = "main", head: str = "HEAD") -> list[str]:
    rc, out, _ = _run(["git", "diff", "--name-only", f"{base}..{head}"], sandbox)
    return [l for l in out.splitlines() if l.strip()]


def current_branch(sandbox: Path) -> str:
    _, out, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], sandbox)
    return out.strip()


def content_fingerprint(sandbox: Path, files: list[str]) -> str:
    """Hash the on-disk content of exactly `files` (sandbox-relative paths).
    Used to detect fix cycles that rewrote byte-identical content. Hashes only
    the given files, never the whole tree, so unrelated rewrites (e.g. a
    formatter touching other files) do not change the fingerprint."""
    sandbox = Path(sandbox).resolve()
    h = hashlib.sha256()
    for rel in sorted(files):
        p = sandbox / rel
        try:
            content = p.read_bytes()
        except OSError:
            content = b""
        h.update(rel.encode())
        h.update(b"\0")
        h.update(content)
        h.update(b"\0")
    return h.hexdigest()
