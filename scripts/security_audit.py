"""
scripts/security_audit.py

Security hardening support:
1) Secret scanning (simple regex-based) across the repository.
2) Dependency vulnerability scanning:
   - `safety check` against requirements.txt
   - `pip-audit` against requirements.txt

This script is intended to be run locally / in CI.
It does NOT modify files.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS_FILE = PROJECT_ROOT / "requirements.txt"


IGNORE_DIRS = {
    "venv",
    ".venv",
    ".git",
    ".cursor",
    ".pytest_cache",
    "__pycache__",
}

IGNORE_FILES = {
    "kalshi_private_key.pem",
}


TEXT_SUFFIXES = {
    ".py",
    ".sh",
    ".md",
    ".txt",
    ".json",
    ".yml",
    ".yaml",
    ".ini",
    ".toml",
}


def _iter_files(root: Path) -> Iterable[Path]:
    for p in root.rglob("*"):
        try:
            if p.is_dir():
                continue
        except Exception:
            continue

        if any(part in IGNORE_DIRS for part in p.parts):
            continue
        # Never scan local secret env files.
        if p.name.startswith(".env") and p.name != ".env.example":
            continue
        if p.name in IGNORE_FILES:
            continue
        if p.suffix.lower() == ".pem":
            continue
        if p.suffix.lower() not in TEXT_SUFFIXES:
            continue

        # Skip huge files (avoid memory/time blowups).
        try:
            if p.stat().st_size > 700_000:
                continue
        except Exception:
            continue

        yield p


SECRET_REGEXES: list[tuple[str, re.Pattern[str]]] = [
    # PEM blocks
    ("private_key_pem_block", re.compile(r"-----BEGIN (?:RSA |EC |)?(?:PRIVATE KEY|ENCRYPTED PRIVATE KEY)-----")),
    # Generic "password=" / "passwd=" patterns (narrowed to reduce false positives)
    ("password_like_assignment", re.compile(r"(?im)^\s*(password|passwd|pwd|secret)\b\s*[:=]\s*['\"][^'\"]+['\"]")),
    # Generic "api_key=" patterns (narrowed)
    ("api_key_like_assignment", re.compile(r"(?im)^\s*api[_-]?key\b\s*[:=]\s*['\"][^'\"]+['\"]")),
    # OpenAI/LLM key shapes
    ("openai_api_key_hint", re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b")),
    ("google_api_key_hint", re.compile(r"\bAIza[0-9A-Za-z\-_]{8,}\b")),
    ("aws_access_key_id_hint", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # Discord webhook URL
    ("discord_webhook_url", re.compile(r"https?://discord\.com/api/webhooks/\d+/[A-Za-z0-9\-_]{6,}")),
    # IPv4 addresses (often non-secret, but required for audit reporting)
    ("ipv4_address", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
]


def scan_secrets(root: Path) -> list[dict]:
    findings: list[dict] = []
    loopback_ips = {"127.0.0.1", "0.0.0.0"}
    for path in _iter_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue

        for name, rx in SECRET_REGEXES:
            for m in rx.finditer(text):
                excerpt = m.group(0)
                if name == "ipv4_address" and excerpt in loopback_ips:
                    continue
                # Attempt to compute line number (best-effort).
                line_no = text.count("\n", 0, m.start()) + 1
                findings.append(
                    {
                        "type": name,
                        "file": str(path.relative_to(root)),
                        "line": line_no,
                        "match": excerpt[:80],
                    }
                )
                # Limit per file/type to keep output readable.
                if len([f for f in findings if f["file"] == str(path.relative_to(root)) and f["type"] == name]) >= 5:
                    break
    return findings


def _ensure_command(cmd: str, pip_pkg: str) -> None:
    if shutil.which(cmd):
        return
    print(f"[security_audit] Installing missing tool: {pip_pkg} (for `{cmd}`)...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", pip_pkg])


def run_dependency_audit(requirements_path: Path) -> int:
    """
    Returns process exit code. Non-zero generally indicates vulnerabilities or tool failures.
    """
    if not requirements_path.exists():
        raise SystemExit(f"requirements.txt not found: {requirements_path}")

    # safety
    _ensure_command("safety", "safety")
    safety_cmd = ["safety", "check", "-r", str(requirements_path)]

    # pip-audit
    _ensure_command("pip-audit", "pip-audit")
    pip_audit_cmd = ["pip-audit", "-r", str(requirements_path)]

    print("\n[security_audit] Running: safety check")
    safety = subprocess.run(safety_cmd, text=True)
    print("\n[security_audit] Running: pip-audit")
    pip_audit = subprocess.run(pip_audit_cmd, text=True)

    # If either failed, return non-zero.
    return int(bool(safety.returncode) or bool(pip_audit.returncode))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan-only", action="store_true", help="Only run secret scanning.")
    ap.add_argument("--no-fail-on-findings", action="store_true", help="Do not exit non-zero if findings exist.")
    args = ap.parse_args()

    print(f"[security_audit] Project root: {PROJECT_ROOT}")

    findings = scan_secrets(PROJECT_ROOT)
    # Deduplicate findings by (type,file,line,match)
    seen = set()
    deduped: list[dict] = []
    for f in findings:
        key = (f["type"], f["file"], f["line"], f["match"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)

    print("\n[security_audit] Secret scan results")
    if not deduped:
        print("  No findings.")
    else:
        # Keep output short but actionable.
        for f in deduped[:120]:
            print(f"  - {f['type']} @ {f['file']}:{f['line']} -> {f['match']}")
        if len(deduped) > 120:
            print(f"  ... {len(deduped) - 120} more findings not shown ...")

    if args.scan_only:
        sys.exit(0)

    dep_rc = run_dependency_audit(REQUIREMENTS_FILE)

    if deduped and not args.no_fail_on_findings:
        # Hard fail if secrets/ip appear in code.
        # (The follow-up action is to move them to .env / parameterize them.)
        sys.exit(1 if dep_rc == 0 else 2)

    sys.exit(dep_rc)


if __name__ == "__main__":
    main()

