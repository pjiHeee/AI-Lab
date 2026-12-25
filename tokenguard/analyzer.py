"""Static facts about the caller's project. File totals are NOT what a model will
read; symlinks are never followed and excluded files are never opened."""
import fnmatch
import os
import stat
import subprocess
import time
from pathlib import Path

from . import tokens

LIMITS = {"files": 5000, "file_bytes": 512_000, "total_bytes": 40_000_000, "seconds": 10.0}
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", "target", "out", ".next",
             "vendor", "data", "datasets", "models", "checkpoints", "logs", ".cache", ".mypy_cache",
             ".pytest_cache", "coverage", "site-packages"}
SECRET = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "*credentials*",
          "auth.json", "*.secret", "secrets.*", ".npmrc", ".pypirc", ".netrc"]
LANGUAGES = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
             ".c": "c_cpp", ".h": "c_cpp", ".cpp": "c_cpp", ".hpp": "c_cpp", ".rs": "rust", ".go": "go",
             ".java": "java", ".sh": "shell", ".rb": "ruby", ".kt": "kotlin", ".swift": "swift", ".cs": "csharp",
             ".sql": "sql", ".html": "html", ".css": "css", ".md": "markdown", ".toml": "config",
             ".yaml": "config", ".yml": "config", ".json": "config"}
NOT_CODE = {"markdown", "config"}
BUILD_FILES = {"pyproject.toml": "python/pyproject", "requirements.txt": "pip", "uv.lock": "uv",
               "package.json": "npm", "Cargo.toml": "cargo", "go.mod": "go", "pom.xml": "maven",
               "build.gradle": "gradle", "Makefile": "make", "CMakeLists.txt": "cmake"}


def git(root, *args):
    try:
        proc = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def project_root(cwd):
    top = git(cwd, "rev-parse", "--show-toplevel") if os.path.isdir(cwd) else None
    return Path(top.strip() if top else cwd)


def numstat(root):
    """{path: (added, deleted)} for uncommitted tracked changes."""
    output = git(root, "diff", "--numstat", "--no-ext-diff", "--no-textconv", "HEAD")
    result = {}
    for line in (output or "").splitlines():
        added, deleted, path = line.split("\t", 2)
        result[path] = (int(added) if added.isdigit() else 0, int(deleted) if deleted.isdigit() else 0)
    return result


def git_state(root):
    head = git(root, "rev-parse", "HEAD")
    status = git(root, "status", "--porcelain")
    if status is None:
        return {"git": False}
    changes = numstat(root)
    return {"git": True, "branch": (git(root, "branch", "--show-current") or "").strip() or None,
            "commit": head.strip() if head else None, "dirty": bool(status.strip()),
            "changed_files": len(status.splitlines()),
            "diff_added": sum(a for a, _ in changes.values()), "diff_deleted": sum(d for _, d in changes.values())}


def _excluded(rel, patterns):
    parts = rel.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    if any(fnmatch.fnmatch(parts[-1].lower(), p) for p in SECRET):
        return True
    return any(fnmatch.fnmatch(rel, p) or rel == p or rel.startswith(p.rstrip("/") + "/") for p in patterns)


def _listing(root, is_git, deadline):
    if is_git:
        output = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        yield from filter(None, (output or "").split("\0"))
        return
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in names:
            yield os.path.relpath(os.path.join(current, name), root)
        if time.monotonic() > deadline:
            return


def analyze(cwd, con=None, exclude=(), limits=LIMITS):
    """Summary of the project containing `cwd`. `con` enables the per-file token cache."""
    from .ingest import project_id
    root = project_root(str(cwd))
    state = git_state(root)
    summary = {"root": str(root), "project_id": project_id(root), "source_files": 0, "analyzed_files": 0,
               "code_tokens_est": 0, "text_tokens_est": 0, "languages": {}, "test_files": 0, "build_systems": [],
               "agents_md": (root / "AGENTS.md").is_file(), "claude_md": (root / "CLAUDE.md").is_file(),
               "truncated": False, "tokenizer": tokens.method(), **state}
    resolved = root.resolve()
    windows = len(resolved.parts) > 1 and resolved.parts[1] == "mnt" and (
        len(resolved.parts) <= 3 or (len(resolved.parts) <= 5 and resolved.parts[3] == "Users"))
    if resolved in (Path.home(), Path("/")) or windows:
        summary["skipped"] = "home or filesystem root is not scanned"
        return summary
    start, total = time.monotonic(), 0
    deadline = start + limits["seconds"]
    cache = {}
    if con is not None:
        for row in con.execute("SELECT * FROM file_cache WHERE project_id=?", (summary["project_id"],)):
            cache[row["path"]] = row
    for rel in _listing(root, state["git"], deadline):
        if time.monotonic() > deadline or summary["analyzed_files"] >= limits["files"]:
            summary["truncated"] = True
            break
        if rel in BUILD_FILES:
            summary["build_systems"].append(BUILD_FILES[rel])
        language = LANGUAGES.get(Path(rel).suffix.lower())
        if not language or _excluded(rel, exclude):
            continue
        path = root / rel
        try:
            info = path.lstat()
            # Symlinked files or directories must not lead outside the project.
            if not stat.S_ISREG(info.st_mode) or not path.resolve().is_relative_to(root.resolve()):
                continue
        except OSError:
            continue
        summary["source_files"] += 1
        if info.st_size > limits["file_bytes"] or total + info.st_size > limits["total_bytes"]:
            summary["truncated"] = True
            continue
        hit = cache.get(rel)
        if hit and (hit["size"], hit["mtime_ns"], hit["method"]) == (info.st_size, info.st_mtime_ns,
                                                                       summary["tokenizer"]):
            count, lines_ = hit["tokens"], hit["lines"]
        else:
            data = path.read_bytes()
            if b"\0" in data[:4096]:
                continue
            text = data.decode("utf-8", errors="replace")
            count, lines_ = tokens.count(text), len(text.splitlines())
            if con is not None:
                con.execute("INSERT OR REPLACE INTO file_cache VALUES(?,?,?,?,?,?,?)",
                            (summary["project_id"], rel, info.st_size, info.st_mtime_ns, count, lines_,
                             summary["tokenizer"]))
        total += info.st_size
        summary["analyzed_files"] += 1
        summary["text_tokens_est"] += count
        if language not in NOT_CODE:
            summary["code_tokens_est"] += count
            summary["languages"][language] = summary["languages"].get(language, 0) + lines_
            name = Path(rel).name.lower()
            if name.startswith("test_") or "tests/" in rel or ".test." in name or ".spec." in name \
                    or name.rsplit(".", 1)[0].endswith("_test"):
                summary["test_files"] += 1
    if con is not None:
        con.commit()
    return summary
