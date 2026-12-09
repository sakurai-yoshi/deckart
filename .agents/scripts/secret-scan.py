#!/usr/bin/env python3
"""Scan Git content for likely secrets without echoing matched values."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import NamedTuple


MAX_BYTES = 50 * 1024 * 1024
EXAMPLE_ENV_NAMES = {
    ".env.defaults",
    ".env.dist",
    ".env.example",
    ".env.sample",
    ".env.template",
}
PLACEHOLDER = re.compile(
    rb"(?:YOUR|EXAMPLE|SAMPLE|PLACEHOLDER|DUMMY|REDACTED)(?:[_-][A-Z0-9]+)*|"
    rb"CHANGE_?ME(?:[_-][A-Z0-9]+)*|X{4,}|<[^>]+>|\$\{[^}]+\}",
    re.IGNORECASE,
)


class Pattern(NamedTuple):
    name: str
    expression: re.Pattern[bytes]
    value_group: int = 0


PATTERNS = (
    Pattern("private-key", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    Pattern("aws-access-key", re.compile(rb"(?:AKIA|ASIA)[0-9A-Z]{16}")),
    Pattern("github-token", re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    Pattern("slack-token", re.compile(rb"xox[baprs]-[A-Za-z0-9-]{10,}")),
    Pattern("api-token", re.compile(rb"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{30,}")),
    Pattern("google-api-key", re.compile(rb"AIza[0-9A-Za-z_-]{35}")),
    Pattern(
        "signed-jwt",
        re.compile(rb"eyJhbGciOi[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    Pattern(
        "credential-assignment",
        re.compile(
            rb"(?:api[_-]?key|apikey|secret|token|passwd|password)['\"]?\s*[:=]\s*['\"]?"
            rb"([A-Za-z0-9+/_=.-]{20,})['\"]?",
            re.IGNORECASE,
        ),
        1,
    ),
)


class ScanError(RuntimeError):
    pass


class Finding(NamedTuple):
    path: str
    line: int
    rule: str
    fingerprint: str
    source: str


def run_git(repo: Path, *arguments: str, allow_failure: bool = False) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0 and not allow_failure:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ScanError(detail or f"git {' '.join(arguments)} failed")
    return result.stdout


def git_root(requested: Path) -> Path:
    requested = requested.expanduser().resolve()
    output = run_git(requested, "rev-parse", "--show-toplevel")
    root = Path(output.decode().strip()).resolve()
    if root != requested:
        raise ScanError("--repo must name the exact Git repository root")
    return root


def nul_paths(raw: bytes) -> list[str]:
    return [item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item]


def changed_paths(repo: Path, staged: bool) -> list[str]:
    arguments = ["diff", "--name-only", "-z", "--diff-filter=ACMR"]
    if staged:
        arguments.append("--cached")
    return nul_paths(run_git(repo, *arguments))


def untracked_paths(repo: Path) -> list[str]:
    return nul_paths(run_git(repo, "ls-files", "--others", "--exclude-standard", "-z"))


def tracked_paths(repo: Path) -> list[str]:
    return nul_paths(run_git(repo, "ls-files", "-z"))


def head_paths(repo: Path) -> list[str]:
    return nul_paths(run_git(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD", allow_failure=True))


def ignored_sensitive_paths(repo: Path) -> list[str]:
    ignored = nul_paths(
        run_git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    )
    return [path for path in ignored if sensitive_name(path)]


def staged_bytes(repo: Path, relative: str) -> bytes:
    return run_git(repo, "show", f":{relative}")


def head_bytes(repo: Path, relative: str) -> bytes:
    return run_git(repo, "show", f"HEAD:{relative}")


def working_bytes(repo: Path, relative: str) -> bytes:
    target = repo / relative
    try:
        metadata = target.lstat()
    except FileNotFoundError as exc:
        raise ScanError(f"working-tree path disappeared during scan: {relative}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        return os.readlink(target).encode("utf-8", errors="surrogateescape")
    if not stat.S_ISREG(metadata.st_mode):
        return b""
    return target.read_bytes()


def sensitive_name(relative: str) -> bool:
    name = Path(relative).name.lower()
    if name in EXAMPLE_ENV_NAMES:
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    return name in {"id_ed25519", "id_rsa"} or Path(name).suffix in {
        ".key",
        ".p8",
        ".p12",
        ".pem",
    }


def fingerprint(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()[:16]


def is_placeholder(value: bytes) -> bool:
    return PLACEHOLDER.fullmatch(value.strip()) is not None


def display_path(relative: str) -> str:
    raw = relative.encode("utf-8", errors="surrogateescape")
    if any(pattern.expression.search(raw) for pattern in PATTERNS):
        return json.dumps(f"[redacted-path:{fingerprint(raw)}]")
    return json.dumps(relative, ensure_ascii=True)


def scan_blob(relative: str, content: bytes, source: str) -> list[Finding]:
    findings: list[Finding] = []
    if sensitive_name(relative):
        findings.append(Finding(relative, 0, "sensitive-filename", "redacted", source))
    is_binary = b"\0" in content
    if len(content) > MAX_BYTES and not is_binary:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            is_binary = True
    if len(content) > MAX_BYTES and is_binary:
        findings.append(Finding(relative, 0, "oversized-file", f"bytes:{len(content)}", source))
        return findings
    lines = [(0, content)] if is_binary else enumerate(content.splitlines(), start=1)
    for line_number, line in lines:
        for pattern in PATTERNS:
            for match in pattern.expression.finditer(line):
                value = match.group(pattern.value_group)
                if is_placeholder(value):
                    continue
                findings.append(
                    Finding(relative, line_number, pattern.name, fingerprint(value), source)
                )
    return findings


def scan(repo: Path, mode: str) -> list[Finding]:
    surfaces: list[tuple[str, str]] = []
    if mode in {"staged", "all"}:
        surfaces.extend(("staged", path) for path in changed_paths(repo, staged=True))
    if mode in {"working", "all"}:
        surfaces.extend(("working", path) for path in changed_paths(repo, staged=False))
    if mode == "all":
        surfaces.extend(("tracked", path) for path in tracked_paths(repo))
        surfaces.extend(("head", path) for path in head_paths(repo))
        surfaces.extend(("untracked", path) for path in untracked_paths(repo))
        surfaces.extend(("ignored", path) for path in ignored_sensitive_paths(repo))

    findings: set[Finding] = set()
    for source, relative in surfaces:
        if source in {"staged", "tracked"}:
            content = staged_bytes(repo, relative)
        elif source == "head":
            content = head_bytes(repo, relative)
        else:
            content = working_bytes(repo, relative)
        findings.update(scan_blob(relative, content, source))
    return sorted(findings)


def _scan_rev_list_objects(
    repo: Path, objects: list[str], scanned: set[tuple[str, str]]
) -> set[Finding]:
    findings: set[Finding] = set()
    for entry in objects:
        oid, _, relative = entry.partition(" ")
        if not oid:
            continue
        if relative.startswith('"'):
            relative = ast.literal_eval(relative)
        relative = relative or "[commit-or-tag]"
        key = (oid, relative)
        if key in scanned:
            continue
        scanned.add(key)
        kind = run_git(repo, "cat-file", "-t", oid).strip()
        if kind not in {b"blob", b"commit", b"tag"}:
            continue
        content = run_git(repo, "cat-file", "-p", oid)
        findings.update(scan_blob(relative, content, "outgoing"))
    return findings


def scan_push(repo: Path, updates: str) -> list[Finding]:
    """Read Git's pre-push records; inspect only objects introduced by each update."""
    findings: set[Finding] = set()
    scanned: set[tuple[str, str]] = set()
    for line in updates.splitlines():
        fields = line.split()
        if len(fields) != 4:
            raise ScanError("invalid pre-push update record")
        _, local_oid, _, remote_oid = fields
        if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (local_oid, remote_oid)):
            raise ScanError("invalid pre-push object identifier")
        if set(local_oid) == {"0"}:
            continue  # A ref deletion transmits no content.
        arguments = ["rev-list", "--objects", local_oid]
        if set(remote_oid) != {"0"}:
            result = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", remote_oid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            if result.returncode == 0:
                arguments.extend(("--not", remote_oid))
        objects = run_git(repo, *arguments).decode("utf-8", errors="surrogateescape").splitlines()
        # Include annotated tag content as well as the reachable commits and blobs.
        objects.append(local_oid)
        findings.update(_scan_rev_list_objects(repo, objects, scanned))
    return sorted(findings)


def scan_outgoing(repo: Path) -> list[Finding]:
    """Inspect commits, trees, and blobs on HEAD not yet present on upstream or remotes."""
    head_result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if head_result.returncode != 0:
        return []
    head_oid = head_result.stdout.decode("utf-8", errors="replace").strip()

    upstream_result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "@{upstream}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if upstream_result.returncode == 0:
        upstream_oid = upstream_result.stdout.decode("utf-8", errors="replace").strip()
        arguments = ["rev-list", "--objects", head_oid, "--not", upstream_oid]
    else:
        remotes = run_git(repo, "for-each-ref", "--format=%(objectname)", "refs/remotes").strip()
        arguments = (
            ["rev-list", "--objects", head_oid, "--not", "--remotes"]
            if remotes
            else ["rev-list", "--objects", head_oid]
        )

    objects = run_git(repo, *arguments).decode("utf-8", errors="surrogateescape").splitlines()
    objects.append(head_oid)
    return sorted(_scan_rev_list_objects(repo, objects, set()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, help="Exact Git repository root")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--staged", action="store_true")
    modes.add_argument("--working", action="store_true")
    modes.add_argument("--all", action="store_true")
    modes.add_argument("--outgoing", action="store_true", help="Scan unpushed commits on HEAD")
    modes.add_argument("--pre-push", action="store_true", help="Read native Git pre-push records from stdin")
    args = parser.parse_args(argv)
    mode = (
        "pre-push"
        if args.pre_push
        else "outgoing"
        if args.outgoing
        else "staged"
        if args.staged
        else "working"
        if args.working
        else "all"
    )

    try:
        repo = git_root(Path(args.repo))
        if args.outgoing:
            findings = scan_outgoing(repo)
        elif args.pre_push:
            if sys.stdin.isatty():
                findings = scan_outgoing(repo)
            else:
                raw_updates = sys.stdin.read()
                if not raw_updates.strip() and "GIT_DIR" not in os.environ:
                    findings = scan_outgoing(repo)
                else:
                    findings = scan_push(repo, raw_updates)
        else:
            findings = scan(repo, mode)
    except (OSError, ScanError, SyntaxError, ValueError) as exc:
        print(f"secret-scan: unavailable: {exc}", file=sys.stderr)
        return 2

    if findings:
        print(f"secret-scan: {len(findings)} redacted finding(s) ({mode})")
        for item in findings:
            print(
                f"{display_path(item.path)}:{item.line}:{item.rule}:"
                f"{item.fingerprint}:{item.source}"
            )
        return 1
    print(f"secret-scan: clean ({mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
