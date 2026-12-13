"""Secret detection, used before every commit and when capturing settings.

Deliberately simple: well-known token shapes plus "<name containing key/secret/token/password> = <long
mixed value>". A line containing `agent-sync: allow` is never flagged. Findings name the file, line and
kind of secret, never the secret itself.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Tuple

ALLOW = "agent-sync: allow"

_VALUE = r"[A-Za-z0-9/+_\-=.]"
PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI-style API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    (
        "assigned secret",
        re.compile(
            r"(?i)[A-Za-z0-9_]*(?:api[_-]?key|secret|token|passw(?:or)?d)[A-Za-z0-9_]*[\"']?\s*[:=]\s*[\"']?"
            r"(?!\$|\{\{|<)"
            rf"(?={_VALUE}*[0-9])(?={_VALUE}*[A-Za-z]){_VALUE}{{20,}}"
        ),
    ),
]

# Environment variable names that hold secrets even when the value has no recognizable shape
# (SECRET_KEY, DB_PASSWORD_PROD, githubToken). Names that only count or cap tokens are not secrets.
SECRET_NAME = re.compile(
    r"(?i)(token|secret|passw(or)?d|passphrase|api_?key|private_?key|credential"
    r"|(^|_)(pass|auth|access_?key)($|_))"
)
# ...except names that only count, cap or switch something (MAX_THINKING_TOKENS, CLAUDE_CODE_SKIP_BEDROCK_AUTH).
NOT_SECRET_NAME = re.compile(
    r"(?i)(tokens$|tokens?_(limit|budget|count)|(^|_)(max|skip|use|disable|enable)_"
    r"|_(count|limit|budget|ttl|ttl_ms|parallelism|helper)$)"
)
# Names that hold a key (ENCRYPTION_KEY), except public ones.
KEY_NAME = re.compile(r"(?i)(?:^|_)(?<!public_)key$")
# Environment variable values that carry a credential whatever the name. Too broad for the commit scan, where
# documentation is full of examples like these.
ENV_VALUES: List["re.Pattern[str]"] = [
    re.compile(r"(?i)\bhttps?://[^\s/@]+@|\b[a-z][a-z0-9+.-]*://[^\s/@:]*:[^\s/@]+@"),  # a login in a URL
    re.compile(r"(?i)\bauthorization\s*[:=]\s*\S|\bapi-key\s*[:=]\s*\S|\bbearer(?:\s|%20)+\S{8,}"),  # a header
    re.compile(r"(?i)(?:^|[?&;\s-])(?:password|passwd|pwd|(?:access_?|auth_?)?token|api_?key|secret|sig(?:nature)?)"
               r"=[^&;\s]"),  # a URL query or connection string
    re.compile(r"(?i)\bhttps?://(?:hooks\.\S+?/\S|\S*webhook[^\s/]*/\S)"),  # a webhook: the URL is the secret
]
# A .env file, but not the .env.example kind people share on purpose.
ENV_FILE = re.compile(r"(?:^|/)\.env(?!\.(?:example|sample|template|dist)$)(?:\.[^/]+)?$")
ENV_FILE_FOUND = ".env file (add it to the repo's .gitignore to keep it on this machine)"


def find(text: str) -> List[str]:
    """Kinds of secrets found in `text` (empty if none)."""
    if ALLOW in text:
        return []
    return [name for name, pattern in PATTERNS if pattern.search(text)]


def scan_added_lines(diff_text: str) -> List[str]:
    """Scan the added lines of a `git diff -U0` and return findings like 'skills/x/a.sh:12: GitHub token'.

    A new .env file is a finding by itself, unless one of its lines has the allow marker."""
    findings: List[str] = []
    path = "?"
    line_no = 0
    new_file, env_file = False, ""
    for line in diff_text.splitlines():
        if line.startswith(("diff --git ", "new file mode ")):
            new_file = line.startswith("new")
            continue
        if line.startswith("+++ "):
            target = line[4:].rstrip("\t")  # git ends a name that has spaces with a tab
            path = target[2:] if target.startswith("b/") else target
            env_file = f"{path}: {ENV_FILE_FOUND}" if new_file and ENV_FILE.search(path) else ""
            if env_file:
                findings.append(env_file)
            continue
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            line_no = int(m.group(1)) if m else 0
            continue
        if line.startswith("+"):
            if ALLOW in line and env_file in findings:
                findings.remove(env_file)
            for kind in find(line[1:]):
                findings.append(f"{path}:{line_no}: {kind}")
            line_no += 1
    return findings


def is_secret_setting(path: Iterable[str], value: object) -> bool:
    """Whether a settings.json leaf should stay local instead of being committed.

    Any value containing a known secret shape counts. A name ending in _TOKEN, _API_KEY etc. counts only
    inside "env", so keys such as "apiKeyHelper" (a command path) are not mistaken for secrets. Deleting a key
    is never secret: the deletion must reach an overlay that already has the value.
    """
    path = list(path)
    if value is None:
        return False
    # Same patterns as the commit-time scan, so anything that would hold a commit stays local instead.
    if any(find(s) for s in _strings(value)):
        return True
    if len(path) < 2 or path[-2] != "env":
        return False
    name = str(path[-1])
    if any(p.search(s) for s in _strings(value) for p in ENV_VALUES):
        return True
    return bool(SECRET_NAME.search(name) or KEY_NAME.search(name)) and not NOT_SECRET_NAME.search(name)


def _strings(value: object) -> Iterable[str]:
    """Every string inside a value, however deeply nested (hook commands live in lists of dicts)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
