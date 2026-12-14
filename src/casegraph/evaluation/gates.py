"""Test-split freeze gate (G2)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from casegraph.config import ComponentModes
from casegraph.storage.sqlite import EvidenceStore


class FreezeGateError(RuntimeError):
    """Raised when `--split test` fails any pre-flight freeze requirement."""


TestGateError = FreezeGateError


@dataclass(frozen=True)
class GitState:
    sha: str | None
    dirty: bool


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def git_state(repo_root: str | Path = ".") -> GitState:
    root = Path(repo_root)
    head = _git(root, "rev-parse", "--short", "HEAD")
    if head.returncode != 0:
        return GitState(sha=None, dirty=False)
    status = _git(root, "status", "--porcelain")
    return GitState(sha=head.stdout.strip(), dirty=bool(status.stdout.strip()))


def verify_test_split_gate(
    *,
    modes: ComponentModes,
    allow_stub: bool,
    config_hash: str,
    store: EvidenceStore,
    rerun_reason: str | None = None,
    repo_root: str | Path = ".",
    tag_name: str = "freeze-v1",
    protocol_relpath: str = "benchmark/PROTOCOL.md",
) -> None:
    """Enforce G2 freeze preconditions before `--split test` may execute."""
    root = Path(repo_root)

    # 1. No stub/hashing/regex components allowed on test split.
    if allow_stub or modes.uses_stub:
        reasons = "; ".join(modes.non_default_reasons) or "--allow-stub passed"
        raise FreezeGateError(f"--split test refuses stub/hashing/regex components ({reasons}).")

    # 2. Clean git working tree.
    status = _git(root, "status", "--porcelain")
    if status.returncode != 0:
        raise FreezeGateError("git repository required for --split test.")
    if status.stdout.strip():
        raise FreezeGateError("--split test requires a clean git working tree (commit or stash changes).")

    # 3. Tag freeze-v1 exists on HEAD.
    head_full = _git(root, "rev-parse", "HEAD")
    tag_commit = _git(root, "rev-parse", "--verify", f"{tag_name}^{{commit}}")
    if tag_commit.returncode != 0:
        raise FreezeGateError(f"--split test requires git tag {tag_name!r} on HEAD.")
    if tag_commit.stdout.strip() != head_full.stdout.strip():
        raise FreezeGateError(
            f"--split test requires tag {tag_name!r} ({tag_commit.stdout.strip()[:8]}) "
            f"to point at HEAD ({head_full.stdout.strip()[:8]})."
        )

    # 4. benchmark/PROTOCOL.md was committed before that tag.
    proto_before = _git(root, "log", "-n", "1", "--format=%H", f"{tag_name}^{{commit}}~1", "--", protocol_relpath)
    if proto_before.returncode != 0 or not proto_before.stdout.strip():
        raise FreezeGateError(
            f"--split test requires {protocol_relpath} to be committed strictly before tag {tag_name!r}."
        )

    # 5. No existing completed test run for this config_hash unless --rerun-reason is given.
    # Incomplete/errored runs remain inspectable in eval_runs but must not count as completed.
    existing = store.execute(
        "SELECT run_id FROM eval_runs WHERE split = 'test' AND config_hash = ? "
        "AND COALESCE(status, 'completed') = 'completed'",
        (config_hash,),
    ).fetchall()
    if existing and not (rerun_reason and rerun_reason.strip()):
        prior_ids = ", ".join(r[0] for r in existing)
        raise FreezeGateError(
            f"A test run already exists for config_hash={config_hash} ({prior_ids}). "
            "Pass --rerun-reason '...' to override and record the reason."
        )
