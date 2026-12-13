from __future__ import annotations

import fnmatch
import re
from pathlib import Path, PurePosixPath
from typing import Iterable


DEFAULT_EXCLUDE = [
    ".git/**",
    "vendor/**",
    "node_modules/**",
    "storage/**",
    "cache/**",
    "tmp/**",
    "logs/**",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/*secret*",
    "**/*token*",
    "**/*password*",
    "**/*.key",
    "**/*.pem",
    "**/*.p12",
    "**/*.pfx",
    "**/*cookie*",
    "**/*session*",
    "**/*credential*",
    "**/*dump*",
]

SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    (
        "assignment_secret",
        re.compile(
            # A path separator or a comparison is not an assignment
            # (`Session::new(url)`, `token == other`); `:=` is one.
            # Code is not a value: a call (`password: z.string().min(8)`), or a
            # digit-free identifier, member path, or type that a delimiter or
            # the line end closes (`api_key=api_key)`, `password: password,`,
            # `password: credentials.password`, `password: Option<AccessToken>,`,
            # `_ password: String?,`, `session: URLSession) -> Void`).
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|credential|cookie|session)\b\s*(?::=|[:=])(?![:=])\s*"
            r"(?![A-Za-z_$][\w$.]*\("
            r"|[A-Za-z_$][A-Za-z_$.:]*(?:<[^'\"\d]*>)?[?!]?(?:[,;)\]}]|\s*$|\s+->|\s*\{))"
            r"['\"]?[^\s'\"]{8,}"
        ),
    ),
    (
        "assignment_secret",
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|credential|cookie|session)\b[\"']\s*(?::=|[:=])(?![:=])\s*"
            r"(?![A-Za-z_$][\w$.]*\("
            r"|[A-Za-z_$][A-Za-z_$.:]*(?:<[^'\"\d]*>)?[?!]?(?:[,;)\]}]|\s*$|\s+->|\s*\{))"
            r"['\"]?[^\s'\"]{8,}"
        ),
    ),
    ("bearer_header", re.compile(r"(?i)\bauthorization[\"']?\s*:\s*[\"']?bearer\s+[A-Za-z0-9._~+/-]{16,}={0,2}(?=$|[\s\"',;])")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("dsn_credential", re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?)://[^:/@\s]+:[^/@\s<>{}]+@")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b")),
]


def normalize_rel(path: str | Path) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    rel = normalize_rel(path)
    rel_lower = rel.lower()
    name_lower = PurePosixPath(rel_lower).name
    for pattern in patterns:
        pat = normalize_rel(pattern).lower()
        variants = {pat}
        if "**/" in pat:
            variants.add(pat.replace("**/", ""))
        for variant in variants:
            if fnmatch.fnmatchcase(rel_lower, variant):
                return True
            if fnmatch.fnmatchcase(name_lower, variant):
                return True
            try:
                if PurePosixPath(rel_lower).match(variant):
                    return True
            except ValueError:
                continue
    return False


def is_excluded(path: str, patterns: Iterable[str]) -> bool:
    return matches_any(path, list(patterns) + DEFAULT_EXCLUDE)


def is_included(path: str, patterns: Iterable[str]) -> bool:
    return matches_any(path, patterns)


def scan_text_for_secrets(text: str) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append({"line": line_number, "kind": kind})
    return findings


def safe_resolve(root: Path, rel_path: str) -> Path:
    root_resolved = root.resolve()
    candidate = (root_resolved / rel_path).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Path escapes project root: {rel_path}") from exc
    return candidate
