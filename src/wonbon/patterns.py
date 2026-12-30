"""Ignore rules in .gitignore form, and the names and contents that look like secrets."""

from __future__ import annotations

import functools
import os
import re
import sys
import unicodedata

FOLD = re.IGNORECASE if sys.platform in ("darwin", "win32") else 0

# Folders and files that tools rebuild, and wonbon's own temporary files.
BUILT_IN = [".git", ".hg", ".svn", "node_modules/", "__pycache__/", ".venv/", "venv/", ".tox/", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/", ".gradle/", ".DS_Store", ".wonbon-tmp-*"]

SECRET_NAMES = [
    ".env", ".env.*", "*.env", "!.env.example", "!.env.sample", "!.env.template", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.ppk",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "!*.pub", ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd", ".git-credentials",
    "credentials", "credentials.*", "secrets", "secrets.*", "secret.*", "*.secret", "client_secret*.json", "service-account*.json", "service_account*.json", "token.json",
    ".ssh/", ".aws/", ".gnupg/",
]  # fmt: skip

_SECRET_TEXT = (
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}|\bgithub_pat_[A-Za-z0-9_]{50}"
    rb"|\bsk-ant-[A-Za-z0-9_-]{30}|\bsk-proj-[A-Za-z0-9_-]{30}|\bxox[abprs]-[A-Za-z0-9-]{20}"
)
# "x_token=VALUE", "password: VALUE" and "--password VALUE". No open-ended repeat before the word, so that a very long line stays cheap.
_ASSIGNED = re.compile(
    r"(?i)((?:password|passwd|secret|token|api[_-]?key)[\w-]{0,40}[\"']?\s{0,3}[=:]\s{0,3}"
    r"|--?[\w-]{0,40}(?:password|passwd|secret|token|api-?key)\s{1,3})(\"[^\"]*\"|'[^']*'|[^\s\"']+)"
)
_URL_LOGIN = re.compile(r"(://[^/\s:@]{1,100}:)[^@\s/]{1,200}@")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")


@functools.cache
def secret_text() -> re.Pattern[bytes]:
    return re.compile(_SECRET_TEXT)


@functools.cache
def secret_names() -> Rules:
    return Rules(SECRET_NAMES)


def nfc(s: str) -> str:
    return s if s.isascii() else unicodedata.normalize("NFC", s)


def mask(command: str) -> str:
    """Take values that look like secrets out of a command before it goes into the log."""
    out = secret_text().sub(b"[masked]", command.encode("utf-8", "replace")).decode("utf-8")
    return _URL_LOGIN.sub(r"\1[masked]@", _BEARER.sub(r"\1 [masked]", _ASSIGNED.sub(r"\1[masked]", out)))


def _translate(p: str) -> str:
    out, i = "", 0
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i) and (i == 0 or p[i - 1] == "/"):
            out, i = out + "(?:.*/)?", i + 3
            continue
        if p[i:] == "**" and (i == 0 or p[i - 1] == "/"):
            return out + ".+"
        if c == "*":
            out += "[^/]*"
            while i + 1 < len(p) and p[i + 1] == "*":
                i += 1
        elif c == "?":
            out += "[^/]"
        elif c == "\\" and i + 1 < len(p):
            i += 1
            out += re.escape(p[i])
        elif c == "[" and (end := p.find("]", i + 2)) > 0:
            body = p[i + 1 : end].replace("\\", "\\\\").replace("[", "\\[")
            if body[0] in "!^":
                body = "^/" + body[1:]
            out, i = out + f"[{body}]", end
        else:
            out += re.escape(c)
        i += 1
    return out


class Rules:
    """A list of patterns. The last one that matches decides, as in .gitignore."""

    def __init__(self, lines: list[str]):
        self.rules: list[tuple[re.Pattern[str], bool, bool]] = []
        self.prefixes: list[str] = []
        for line in lines:
            p = nfc(line.rstrip("\r\n"))
            while p.endswith(" ") and not p.endswith("\\ "):
                p = p[:-1]
            if not p or p.startswith("#"):
                continue
            negated = p.startswith("!")
            p = p[negated:]
            only_dir = p.endswith("/")
            p = p.rstrip("/") if only_dir else p
            anchored = "/" in p
            p = p.removeprefix("/")
            if not p:
                continue
            try:
                self.rules.append((re.compile(("" if anchored else "(?:.*/)?") + _translate(p), FOLD | re.DOTALL), negated, only_dir))
            except re.error:
                continue
            fixed = []
            for part in p.split("/") if anchored or only_dir or not re.search(r"[*?\[]", p) else []:
                if re.search(r"[*?\[]", part):
                    break
                fixed.append(part)
            if fixed:
                self.prefixes.append("/".join(fixed))

    def match(self, path: str, is_dir: bool = False) -> bool | None:
        path = nfc(path)
        for rx, negated, only_dir in reversed(self.rules):
            if (is_dir or not only_dir) and rx.fullmatch(path):
                return not negated
        return None

    def covers(self, path: str) -> bool:
        """True when the file or a folder above it matches."""
        if not self.rules:
            return False
        if self.match(path):
            return True
        parts = path.split("/")
        return any(self.match("/".join(parts[:i]), True) for i in range(1, len(parts)))

    def may_hold(self, folder: str) -> bool:
        """True when a pattern names something in this folder, so that it is worth looking inside although it is ignored."""
        f = os.path.normcase(nfc(folder))
        return any(f == p or f.startswith(p + "/") or p.startswith(f + "/") or f.endswith("/" + p) for p in map(os.path.normcase, self.prefixes))


BUILT_IN_RULES = Rules(BUILT_IN)
