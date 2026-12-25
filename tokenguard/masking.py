"""Best-effort secret masking. It cannot guarantee that every secret is found."""
import hashlib
import re

_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "[PRIVATE_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{5,}"), "[JWT]"),
    (re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_-]{12,}"), "[API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]|github_pat|glpat|xox[abprs]|hf)[_-][A-Za-z0-9_-]{16,}"), "[TOKEN]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[AWS_KEY]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [TOKEN]"),
    (re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"), "[CREDENTIALS]"),
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|비밀번호|암호)"
                r"[\w-]*[\"']?\s*(?:[:=]|은|는|\bis\b)\s*)([\"']?)(?!\[)[^\s\"',;]{4,}\2"), r"\1[SECRET]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
]


def mask(text):
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def normalize(text):
    return " ".join(text.split())


def prompt_hash(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()
