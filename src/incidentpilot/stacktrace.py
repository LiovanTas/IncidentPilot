"""From a stack trace to the commits that touched it.

A stack trace is the most specific evidence there is: it names the file and the line. This reads
frames out of Python, Java/Kotlin, JavaScript, Go, Ruby, .NET and Rust traces, drops the ones that
belong to libraries, and matches the rest to files in the repository, whose paths rarely agree
with the ones inside a container ("/app/src/cart/store.py" is "services/cart/src/cart/store.py").
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .gitctx import GitError, GitRepo


@dataclass(frozen=True)
class Frame:
    path: str
    line: int
    function: str = ""


# Most languages print the failing frame first; Python prints it last.
_PYTHON = re.compile(r'File "([^"]+)", line (\d+)(?:, in (\S+))?')
_JAVA = re.compile(r"\bat ([\w$.]+)\.([\w$<>]+)\((\w+\.(?:java|kt|scala|groovy)):(\d+)\)")
_NODE = re.compile(r"\bat (?:async )?(?:([\w$.<>\[\] ]+?) )?\(?(?:file://)?((?:/|[A-Za-z]:\\|\.{0,2}/)?[^\s():]+\.[cm]?[jt]sx?):(\d+):\d+\)?")
_DOTNET = re.compile(r"\bat ([\w.<>`\[\], ]+)\([^)]*\) in ([^:\n]*(?::[\\/][^:\n]*)?\.(?:cs|fs|vb)):line (\d+)")
_GO = re.compile(r"(?:^|[\s(])((?:/|[A-Za-z]:/)?[\w./@~+-]+\.go):(\d+)")
_RUBY = re.compile(r"([\w./-]+\.rb):(\d+):in [`']([^'`]+)'")
_RUST = re.compile(r"(?:^|\s)((?:/|\./)?[\w./-]+\.rs):(\d+)(?::\d+)?")

_LIBRARY = re.compile(
    r"site-packages|dist-packages|node_modules|/lib/python\d|^<|\(internal/|^node:|/go/pkg/mod/|/usr/local/go/"
    r"|/usr/lib/|/gems/|/rustc/|\.cargo/|^(?:java|javax|jdk|sun|com\.sun|jakarta|kotlin|scala|groovy|org\.springframework"
    r"|org\.apache|org\.hibernate|io\.netty|io\.grpc|com\.google|com\.fasterxml|com\.zaxxer|com\.mysql|org\.postgresql"
    r"|reactor|net\.sf|okhttp3|ch\.qos|org\.slf4j|org\.junit)\.|^System\.|^Microsoft\.")


def frames(text: str) -> list[Frame]:
    """The application's own frames, the one that failed first. Empty when there is no trace."""
    found: list[Frame] = []
    python = [Frame(p, int(n), f or "") for p, n, f in _PYTHON.findall(text)]
    found += reversed(python)
    for cls, method, filename, line in _JAVA.findall(text):
        if not _LIBRARY.search(cls + "."):
            package = cls.split("$")[0].rsplit(".", 1)[0].replace(".", "/")
            found.append(Frame(f"{package}/{filename}", int(line), f"{cls}.{method}"))
    found += [Frame(p.replace("\\", "/"), int(n), f.strip()) for f, p, n in _DOTNET.findall(text)]
    found += [Frame(p.replace("\\", "/"), int(n), (f or "").strip()) for f, p, n in _NODE.findall(text)]
    found += [Frame(p, int(n), f) for p, n, f in _RUBY.findall(text)]
    found += [Frame(p, int(n)) for p, n in _GO.findall(text)]
    found += [Frame(p, int(n)) for p, n in _RUST.findall(text)]
    out, seen = [], set()
    for f in found:
        if (f.path, f.line) not in seen and not _LIBRARY.search(f.path):
            seen.add((f.path, f.line))
            out.append(f)
    return out[:20]


def locate(path: str, files: list[str], by_name: dict[str, list[str]] | None = None) -> str | None:
    """The repository file a runtime path refers to: the one sharing the longest tail with it.
    None when nothing matches or two files match equally well."""
    wanted = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    if not wanted:
        return None
    pool = by_name.get(wanted[-1], []) if by_name is not None else files
    best, score, tied = None, 0, False
    for file in pool:
        parts = file.split("/")
        same = 0
        for a, b in zip(reversed(wanted), reversed(parts)):
            if a != b:
                break
            same += 1
        if same > score:
            best, score, tied = file, same, False
        elif same == score and same:
            tied = True
    return None if tied else best


@dataclass(frozen=True)
class CodeSite:
    """A frame, found in the repository, and who last changed that exact line."""

    path: str
    line: int
    function: str
    sha: str | None         # the commit that last changed the line, as of this view
    depth: int              # 0 is where it failed


def sites(repo: GitRepo, text: str, limit: int = 6) -> list[CodeSite]:
    """Where in this repository a stack trace points. Never raises: a trace that matches nothing,
    or a line that no longer exists, is an empty or partial answer."""
    found = frames(text)
    if not found:
        return []
    try:
        listing = repo._run("ls-tree", "-r", "--name-only", repo.ref).splitlines()
    except GitError:
        return []
    by_name: dict[str, list[str]] = {}
    for file in listing:
        by_name.setdefault(file.rsplit("/", 1)[-1], []).append(file)
    out = []
    for depth, frame in enumerate(found):
        path = locate(frame.path, listing, by_name)
        if path is None:
            continue
        sha = None
        try:
            blamed = repo._run("blame", "--porcelain", "-L", f"{frame.line},{frame.line}",
                               repo.ref, "--", path)
            sha = blamed.split(" ", 1)[0].lstrip("^") or None
        except GitError:
            pass                    # deployed code can be a few lines off the repository's
        out.append(CodeSite(path, frame.line, frame.function, sha, depth))
        if len(out) >= limit:
            break
    return out
