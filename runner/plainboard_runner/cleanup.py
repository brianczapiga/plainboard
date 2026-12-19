"""Frees room on the workspaces' volume with what can be made again, without any model.

Two uses. The manager lists candidates (``candidates``: build outputs, removed agents' folders, extra
work folders in an agent's folder (worktrees, more clones; kept while they hold work that is nowhere else), caches
and folders in the shared home, each with its size and how safe it is to delete) and deletes chosen
ones (``delete``). And only in an emergency (the volume nearly full) the app has the runner clean up by
itself (``run``, level soft).

For ``run`` the app decides when (``app/plainboard/orchestration/cleanup.py``) and which agent folders are safe:
their agent runs no turn and has no open assignment. Here, once more right before a folder is touched,
nothing may work in it (no process has its working directory there). What goes, in this order, until
``need`` bytes are free:

1. job logs past their retention;
2. files in the package caches of the shared home that were not used for a month (hard: a week);
   leftovers in the temp folder nothing changed in for ``tmp_days`` (regular cleanup only, see ``tmp_leftovers``);
3. folders no agent has any more, entirely, but only if everything in them is a git clone without
   changes, stash or unpushed commits (else only their build outputs, as below);
4. build outputs in the folders of idle agents, the longest idle first: only folders git ignores
   (never anything tracked or merely untracked), or outside a clone with the marker the tool leaves
   (``CACHEDIR.TAG`` of cargo, ``pyvenv.cfg``). Soft: build output and tool caches; hard: also
   installed dependencies (``node_modules``, virtualenvs) and ``dist``/``build``.

Never: uploads, the database, secrets, the runner's own clones, anything of a project with a folder
of its own (the app does not send those), git history. ``git gc`` is not run on purpose: git runs
``gc --auto`` itself, and a forced one rewrites the packs, which is a lot of writing for little room.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from plainboard_protocol import QUICK_CHECK_FOLDER, SCRATCH, CandidatesSpec, CleanedItem, CleanupCandidate, CleanupFolder, CleanupResult, CleanupSpec, DeleteSpec, TrimSpec, UnpushedSpec, UnpushedWork

from . import config, disk, jobs
from .usage import folder_of

log = logging.getLogger(__name__)

SOFT_BUILD = frozenset({"target", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".next", ".nuxt", ".turbo", ".parcel-cache", ".svelte-kit"})
HARD_BUILD = SOFT_BUILD | {"node_modules", ".venv", "venv", "dist", "build", ".tox", ".gradle"}
# Outside a clone git can't say what is generated: only folders the tool marked as its own.
MARKERS = {"target": "CACHEDIR.TAG", ".venv": "pyvenv.cfg", "venv": "pyvenv.cfg"}
UNMARKED_OK = frozenset({"node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
# An agent that finished its last turn later than this keeps its build outputs (it may go on soon).
MIN_IDLE_SECONDS = {"soft": 24 * 3600, "hard": 3600}
CACHES = (".cargo/registry/cache", ".npm/_cacache", ".cache/pip", ".cache/yarn")
CACHE_UNUSED_DAYS = {"soft": 30, "hard": 7}
SEARCH_DEPTH = 3  # clones are searched this deep below an agent's folder
GIT_TIMEOUT = 300


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        timeout=GIT_TIMEOUT,
        check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},  # status writes no index
    )
    return out.stdout.decode(errors="replace")


def _size(paths: list[Path]) -> dict[Path, int]:
    """Bytes on disk of each path, at the lowest priority (disk.py)."""
    return {Path(p): n for p, (n, _) in disk.sizes([str(p) for p in paths]).items()}


def _cwds(proc: Path = Path("/proc")) -> set[str]:
    """The working directories of the processes here."""
    found: set[str] = set()
    try:
        entries = [e for e in proc.iterdir() if e.name.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            found.add(os.readlink(entry / "cwd").removesuffix(" (deleted)"))
        except OSError:
            continue
    return found


def _opened(proc: Path = Path("/proc")) -> list[str]:
    """What the processes here use: their working directories, programs and open files."""
    found: list[str] = []
    try:
        entries = [e for e in proc.iterdir() if e.name.isdigit()]
    except OSError:
        return found
    for entry in entries:
        links = [entry / "cwd", entry / "exe"]
        try:
            links += [entry / "fd" / fd for fd in os.listdir(entry / "fd")]
        except OSError:
            pass
        for link in links:
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if target.startswith("/"):
                found.append(target.removesuffix(" (deleted)"))
    return found


def _unused(path: Path, cwds: set[str], opened: list[str]) -> bool:
    """No process works in a build output or in the folder it is in (a build there, a server it runs), runs a program
    from it or has a file in it open (cargo's lock while it builds, a test binary): it may go even while its agent works."""
    inside, parent = str(path), str(path.parent)
    return not any(_within(c, parent) for c in cwds) and not any(_within(o, inside) for o in opened)


def busy_folders(proc: Path = Path("/proc")) -> set[str]:
    """The agent folders some process works in right now."""
    return {folder for cwd in _cwds(proc) if (folder := folder_of(cwd))}


def _is_repo(path: Path) -> bool:
    return (path / ".git").exists()


def repos(folder: Path, depth: int = SEARCH_DEPTH) -> list[Path]:
    """Clones (and worktrees) in a folder, not below one another."""
    if _is_repo(folder):
        return [folder]
    if depth == 0:
        return []
    found = []
    try:
        children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    for child in children:
        if child.name not in HARD_BUILD:
            found += repos(child, depth - 1)
    return found


def _marked(path: Path) -> bool:
    marker = MARKERS.get(path.name)
    return (path / marker).exists() if marker else path.name in UNMARKED_OK


def _tagged(path: Path) -> bool:
    """A cache or build folder by the standard tag its tool leaves (cargo's ``target``, whatever it is called)."""
    return (path / "CACHEDIR.TAG").is_file()


def build_outputs(folder: Path, level: str) -> list[Path]:
    """What can be built again in an agent's folder: in a clone what git ignores, elsewhere what its tool marked."""
    names = HARD_BUILD if level == "hard" else SOFT_BUILD
    found: list[Path] = []
    clones = repos(folder)
    for repo in clones:
        try:
            listed = _git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
        except (subprocess.SubprocessError, OSError):
            continue
        for rel in listed.split("\0"):
            if rel.endswith("/"):
                path = repo / rel.rstrip("/")
                if (path.name in names or _tagged(path)) and path.is_dir() and not path.is_symlink():
                    found.append(path)

    def outside(path: Path, depth: int) -> None:
        if depth < 0 or path in clones:
            return
        try:
            children = sorted(p for p in path.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return
        for child in children:
            if child in clones:
                continue
            if (child.name in names and _marked(child)) or _tagged(child):
                found.append(child)
            elif not child.name.startswith(".") or child.name == SCRATCH:
                outside(child, depth - 1)

    outside(folder, SEARCH_DEPTH)
    return found


def unpushed(folder: Path) -> str | None:
    """Why a folder must stay: work in a clone that is nowhere else, or anything that is not a clone. None: it may go."""
    try:
        entries = sorted(folder.iterdir())
    except OSError as exc:
        return str(exc)
    for entry in entries:
        if entry.is_symlink() or entry.name == QUICK_CHECK_FOLDER:
            continue  # the link goes, never what it points at; the quick check's worktrees hold pushed commits only
        if not entry.is_dir():
            return f"{entry.name} is not in a clone"
        if not _is_repo(entry):
            if (entry.name in HARD_BUILD and _marked(entry)) or _tagged(entry):
                continue
            return f"{entry.name} is not a clone"
        try:
            if _git(entry, "status", "--porcelain").strip():
                return f"{entry.name} has changes"
            if _git(entry, "stash", "list").strip():
                return f"{entry.name} has a stash"
            if _git(entry, "rev-list", "-n1", "HEAD", "--branches", "--not", "--remotes").strip():
                return f"{entry.name} has unpushed commits"
        except (subprocess.SubprocessError, OSError) as exc:
            return f"{entry.name}: git could not tell ({type(exc).__name__})"
    return None


MAX_BRANCHES = 200  # a clone with more: only these are looked at


def _many(n: int, one: str, more: str = "") -> str:
    return f"{n} {one if n == 1 else more or one + 's'}"


def own_work(repo: Path) -> list[str]:
    """All of a clone's work that is on no remote: uncommitted changes, stashes, commits on no remote
    branch, local branches without an upstream (and none of that name on a remote)."""
    found = []
    if changes := len(_git(repo, "status", "--porcelain").splitlines()):
        found.append(_many(changes, "uncommitted change"))
    if stashes := len(_git(repo, "stash", "list").splitlines()):
        found.append(_many(stashes, "stash", "stashes"))
    on_remote = set(_git(repo, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes").split())
    ahead, alone = [], []
    for line in _git(repo, "for-each-ref", f"--count={MAX_BRANCHES}", "--format=%(refname:short)\t%(upstream)", "refs/heads").splitlines():
        name, _, upstream = line.partition("\t")
        if n := int(_git(repo, "rev-list", "--count", f"refs/heads/{name}", "--not", "--remotes").strip() or 0):
            ahead.append(f"{name} ({n})")
        elif not upstream and name not in on_remote:
            alone.append(name)
    try:
        detached = _git(repo, "rev-parse", "--symbolic-full-name", "HEAD").strip() == "HEAD"
    except subprocess.CalledProcessError:
        detached = False  # no commit yet
    if detached and (n := int(_git(repo, "rev-list", "--count", "HEAD", "--not", "--remotes").strip() or 0)):
        ahead.append(f"detached HEAD ({n})")
    if ahead:
        found.append("commits on no remote branch: " + ", ".join(ahead))
    if alone:
        found.append("branches without upstream: " + ", ".join(alone))
    return found


def unpushed_work(spec: UnpushedSpec) -> list[UnpushedWork]:
    """The clones in these folders with work that is on no remote (a project moves to another runner)."""
    root = config.WORKSPACES_ROOT.resolve()
    out = []
    for raw in spec.folders:
        folder = Path(raw)
        if folder.is_symlink() or not folder.is_dir():
            continue
        folder = folder.resolve()
        if folder == root or not folder.is_relative_to(root):
            continue
        for repo in repos(folder):
            try:
                problems = own_work(repo)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                problems = [f"git could not tell ({type(exc).__name__})"]
            if problems:
                out.append(UnpushedWork(folder=raw, repo=repo.relative_to(folder).as_posix(), problems=problems))
    return out


def _remove(paths: list[Path], what: str, result: CleanupResult) -> None:
    sizes = _size(paths)
    for path in paths:
        shutil.rmtree(path, ignore_errors=True)
        left = _size([path]).get(path, 0) if path.exists() else 0
        freed = max(0, sizes.get(path, 0) - left)
        result.items.append(CleanedItem(path=str(path), what=what, bytes=freed))  # type: ignore[arg-type]
        result.freed += freed


def trim_cache(root: Path, older_than: float) -> int:
    """Delete the files of a cache not used since then; the tools fetch them again when needed."""
    freed = 0
    for dirpath, dirnames, files in os.walk(root, topdown=False):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
                if max(st.st_atime, st.st_mtime) < older_than:
                    os.unlink(path)
                    freed += st.st_blocks * 512 or st.st_size  # blocks can lag behind on some file systems
            except OSError:
                pass
        if dirpath != str(root):
            try:
                os.rmdir(dirpath)  # only if empty now
            except OSError:
                pass
    return freed


TMP_OWN = ("plainboard-", "systemd-private-", "tmux-", "ssh-", "snap-private")  # the runner's own (sign-ins), the system's, live sessions


def _newest(path: Path) -> float:
    """The newest change of the path or of anything in it."""
    newest = path.lstat().st_mtime
    for dirpath, dirnames, files in os.walk(path):
        for name in dirnames + files:
            try:
                newest = max(newest, os.lstat(os.path.join(dirpath, name)).st_mtime)
            except OSError:
                pass
    return newest


def tmp_leftovers(older_than: float, root: Path | None = None) -> list[Path]:
    """Entries at the top of the temp folder left behind: the runner's user's (the agents'), files or folders, nothing
    in them changed since ``older_than`` and no process works in them. Never hidden ones (sockets, locks), links,
    sockets or pipes, nor the runner's own (sign-ins) and the system's."""
    root = root or Path(tempfile.gettempdir())
    cwds = _cwds()
    uid = os.getuid()
    found = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for path in entries:
        try:
            st = path.lstat()
            if path.name.startswith((".", *TMP_OWN)) or st.st_uid != uid or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                continue
            if any(_within(c, str(path)) for c in cwds) or _newest(path) >= older_than:
                continue
        except OSError:
            continue
        found.append(path)
    return found


def _unlink(path: Path, result: CleanupResult) -> None:
    try:
        n = _file_bytes(path.lstat())
        path.unlink()
    except OSError:
        return
    result.items.append(CleanedItem(path=str(path), what="tmp", bytes=n))
    result.freed += n


def _valid(entry: CleanupFolder) -> Path | None:
    """An agent's folder: exactly two levels below the workspaces root, no link."""
    root = config.WORKSPACES_ROOT.resolve()
    path = Path(entry.path)
    if path.is_symlink() or not path.is_dir():
        return None
    path = path.resolve()
    if not path.is_relative_to(root) or len(path.relative_to(root).parts) != 2:
        return None
    return path


def run(spec: CleanupSpec, now: float | None = None) -> CleanupResult:
    now = now or time.time()
    result = CleanupResult()

    logs = jobs.prune()
    if logs:
        result.items.append(CleanedItem(path=str(config.JOBS_ROOT), what="logs", bytes=logs))
        result.freed += logs

    older_than = now - CACHE_UNUSED_DAYS[spec.level] * 86400
    for rel in CACHES:
        root = Path.home() / rel
        if root.is_dir() and not root.is_symlink():
            freed = trim_cache(root, older_than)
            if freed:
                result.items.append(CleanedItem(path=str(root), what="cache", bytes=freed))
                result.freed += freed

    if spec.tmp_days > 0:
        for path in tmp_leftovers(now - spec.tmp_days * 86400):
            if path.is_dir():
                _remove([path], "tmp", result)
            else:
                _unlink(path, result)

    min_idle = MIN_IDLE_SECONDS[spec.level]
    for entry in sorted(spec.folders, key=lambda f: (not f.orphan, f.idle_since)):
        if result.freed >= spec.need:
            break
        folder = _valid(entry)
        if folder is None:
            result.skipped.append(f"{entry.path}: not an agent's folder")
            continue
        if not entry.orphan and now - entry.idle_since < min_idle:
            continue
        if entry.locked or str(folder) in busy_folders():
            result.skipped.append(f"{folder}: in use")
            continue
        if entry.orphan:
            reason = unpushed(folder)
            if reason is None:
                _remove([folder], "folder", result)
                continue
            result.skipped.append(f"{folder}: kept, {reason}")
        _remove(build_outputs(folder, spec.level), "build", result)
    forget_sizes([i.path for i in result.items])
    log.info("Cleaned up %d bytes (%s, %d items)", result.freed, spec.level, len(result.items))
    return result


# --- candidates for the manager ---------------------------------------------------------------

NEEDED_CACHES = {"ms-playwright": "holds the installed browsers", "puppeteer": "holds the installed browsers"}
OTHER_CACHES = (".cargo/registry/cache", ".npm/_cacache")
# Shared tool caches (below the home): nobody's, trimmed by PlainBoard itself. A project uses one when a
# clone of it has one of these files at its top.
TOOL_CACHES = {
    ".cache/sccache": ("sccache", ("Cargo.toml",)),
    ".cache/ccache": ("ccache", ("CMakeLists.txt", "Makefile", "meson.build", "configure.ac")),
    ".cargo/registry/cache": ("cargo", ("Cargo.toml",)),
    ".npm/_cacache": ("npm", ("package.json",)),
    ".cache/yarn": ("yarn", ("package.json",)),
    ".cache/pnpm": ("pnpm", ("package.json",)),
    ".cache/pip": ("pip", ("pyproject.toml", "requirements.txt", "setup.py")),
    ".cache/uv": ("uv", ("pyproject.toml", "requirements.txt", "setup.py")),
    ".cache/go-build": ("go", ("go.mod",)),
}
SIZES_TTL = 3600  # sizes of candidates are measured again after this; what a cleanup touched at once
_sizes: dict[str, tuple[int, float]] = {}  # path → bytes, newest change in it
_measured: dict[str, float] = {}  # path → when its size was measured
_greps: dict[str, tuple[float, list[str]]] = {}  # clone → when it was searched, the home paths its files name
_forgot_at = 0.0  # what was measured or searched before this is measured again
_lock = threading.Lock()  # the caches above, filled by background threads
_work: dict[str, threading.Thread] = {}  # what is measured or searched in the background now


def _survey(paths: list[Path]) -> dict[Path, tuple[int, float]]:
    """Bytes on disk and the newest change of each path and of each entry right in it, at the lowest priority (disk.py)."""
    return {Path(p): v for p, v in disk.sizes([str(p) for p in paths], children=True).items()}
WORKING = "a turn or job runs there"
_RANK = {"safe": 0, "busy": 1, "unsure": 2, "keep": 3}


def _layers(paths: list[Path]) -> list[list[Path]]:
    """The paths in batches in which none is inside another: du counts what it walked once per call, so a folder
    and one in it measured together would leave one of them short."""
    left = list(dict.fromkeys(paths))
    batches = []
    while left:
        names = {str(p) for p in left}
        outer = [p for p in left if not any(str(a) in names for a in p.parents)]
        batches.append(outer)
        taken = {str(p) for p in outer}
        left = [p for p in left if str(p) not in taken]
    return batches


def _due(at: float | None, now: float) -> bool:
    return at is None or now - at > SIZES_TTL or at < _forgot_at


def _in_background(name: str, work, wait: float | None) -> bool:
    """Run ``work`` in a thread of its own, unless one of that name runs already, and wait for it up to ``wait``
    seconds (None: until it is done). True when it is done. A list_cleanup must answer in time while du and git
    over millions of files take many minutes: what is not done goes on and counts for the next call."""
    with _lock:
        thread = _work.get(name)
        if thread is None or not thread.is_alive():
            thread = threading.Thread(target=work, name=f"cleanup-{name}", daemon=True)
            _work[name] = thread
            thread.start()
    thread.join(wait)
    return not thread.is_alive()


def _until(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _measure(paths: list[Path], wait: float | None = None) -> dict[str, tuple[int, float]]:
    """Sizes of the paths, measured again where due. ``wait``: seconds to wait for that; what is not measured by then
    keeps its earlier size (``_measured`` says when) or has none yet."""
    deadline = None if wait is None else time.monotonic() + wait

    def due() -> list[Path]:
        now = time.time()
        return [p for p in dict.fromkeys(paths) if str(p) not in _sizes or _due(_measured.get(str(p)), now)]

    for _ in range(2):  # a measurement for other paths may run already: then once more for these
        missing = due()
        if not missing or not _in_background("sizes", lambda m=missing: _refresh(m), _until(deadline)):
            break
    with _lock:
        return dict(_sizes)


def _refresh(paths: list[Path]) -> None:
    for batch in _layers(paths):
        found = _survey(batch)
        now = time.time()
        with _lock:
            for p, n in found.items():
                if p in batch or str(p) not in _sizes or _due(_measured.get(str(p)), now):
                    _sizes[str(p)], _measured[str(p)] = n, now


_ERE_SPECIAL = set(".[]()*+?{}|^$\\")
_NAME = "[[:alnum:]_.-]"  # what a folder's name is made of


def mention_pattern(home: str) -> str:
    """How a script names a folder of the home, for ``git grep -E``: ~/x, $HOME/x, ${HOME}/x or the full path, with all of the path after it."""
    prefix = "|".join("".join("\\" + ch if ch in _ERE_SPECIAL else ch for ch in p) for p in ("~", "$HOME", "${HOME}", home.rstrip("/")))
    return f"({prefix})/{_NAME}+(/{_NAME}+)*"


def _named(mention: str, rels: dict[str, str], home: str) -> list[str]:
    """The targets (relative to the home) a found path names: itself and each folder it is in, never a longer name."""
    prefix = next((p for p in ("~/", "$HOME/", "${HOME}/", home.rstrip("/") + "/") if mention.startswith(p)), None)
    parts = mention[len(prefix) :].split("/") if prefix else []
    return [rel for i in range(1, len(parts) + 1) if (rel := "/".join(parts[:i])) in rels]


def _grep(repo: Path, home: Path) -> list[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "grep", "-I", "-h", "-o", "--untracked", "-E", "-e", mention_pattern(str(home))],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        ).stdout.decode(errors="replace")
    except (subprocess.SubprocessError, OSError):
        return []
    return sorted(set(out.splitlines()))


def _search(clones: list[Path], home: Path) -> None:
    for repo in clones:
        if _due(_greps.get(str(repo), (None, []))[0], time.time()):
            found = _grep(repo, home)
            with _lock:
                _greps[str(repo)] = (time.time(), found)


def mentions(folders: list[Path], targets: list[Path], home: Path, wait: float | None = None) -> dict[str, list[str]]:
    """Path of each target → the agent folders whose clones' files (tracked or untracked, never ignored) name it.
    Each clone is searched again after ``SIZES_TTL``; ``wait``: seconds to wait for that, else its last search counts.

    git prints only the paths it finds (-o), not the lines: clones hold bundles and lock files with lines of megabytes,
    and matching those here holds the interpreter's lock, and with it the runner's event loop, for seconds."""
    if not targets or not folders:
        return {}
    deadline = None if wait is None else time.monotonic() + wait
    clones = {folder: repos(folder) for folder in folders}
    for _ in range(2):
        now = time.time()
        due = [r for rs in clones.values() for r in rs if _due(_greps.get(str(r), (None, []))[0], now)]
        if not due or not _in_background("mentions", lambda d=due: _search(d, home), _until(deadline)):
            break
    rels = {t.relative_to(home).as_posix(): str(t) for t in targets}
    found: dict[str, list[str]] = {}
    for folder, rs in clones.items():
        for repo in rs:
            for mention in _greps.get(str(repo), (0.0, []))[1]:
                for rel in _named(mention, rels, str(home)):
                    if str(folder) not in found.setdefault(rels[rel], []):
                        found[rels[rel]].append(str(folder))
    return found


def users(folders: list[Path], markers: tuple[str, ...]) -> list[str]:
    """The agent folders with a clone that has one of these files at its top: they use that tool."""
    return [str(f) for f in folders if any((r / m).is_file() for r in repos(f) for m in markers)]


def forget_sizes(paths: list[str] | None = None) -> None:
    """Measure again: all, or what is in these paths or holds them."""
    global _forgot_at
    if paths is None:
        _forgot_at = time.time()
        return
    with _lock:
        for key in [k for k in _sizes if any(_within(k, p) or _within(p, k) for p in paths)]:
            _sizes.pop(key, None)
            _measured.pop(key, None)


def home_folders(home: Path | None = None) -> list[tuple[Path, str]]:
    """What of the shared home may be offered: folders not hidden at its top (the agents' own build and
    scratch folders), the parts of ``~/.cache`` and the package caches. Never other hidden folders
    (toolchains, sign-ins, keys), nor what holds the workspaces, the uploads or the job logs."""
    home = home or Path.home()
    keep = [p.resolve() for p in (config.WORKSPACES_ROOT, config.UPLOADS_DIR, config.JOBS_ROOT)]

    def dirs(folder: Path) -> list[Path]:
        try:
            return sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return []

    found = [(p, "home") for p in dirs(home) if not p.name.startswith(".") and not any(k.is_relative_to(p.resolve()) for k in keep)]
    cache = home / ".cache"
    if cache.is_dir() and not cache.is_symlink():
        found += [(p, "cache") for p in dirs(cache)]
    found += [(home / rel, "cache") for rel in OTHER_CACHES if (home / rel).is_dir() and not (home / rel).is_symlink()]
    return found


def _on_path(folder: Path, home: Path) -> bool:
    """Tools are installed in it: PATH, or a shell profile of the home, names it."""
    text = os.environ.get("PATH", "").replace(":", "\n")
    for name in (".profile", ".bashrc", ".bash_profile", ".zshrc"):
        try:
            text += "\n" + (home / name).read_text(errors="replace")
        except OSError:
            pass
    prefix = "|".join(re.escape(p) for p in ("$HOME", "${HOME}", "~", str(home)))
    return re.search(rf"(?:{prefix})/{re.escape(folder.name)}(?=[/:\s\"']|$)", text, re.M) is not None


def _clone_state(repo: Path, name: str) -> tuple[str, str]:
    """keep: work that would be lost with the folder. A worktree (``.git`` is a file) shares branches and
    stashes with its main clone, which keeps them: only its uncommitted changes and commits on no branch
    (detached HEAD) are its own."""
    worktree = (repo / ".git").is_file()
    try:
        if _git(repo, "status", "--porcelain").strip():
            return "keep", f"{name} has changes"
        if worktree:
            if _git(repo, "rev-list", "-n1", "HEAD", "--not", "--branches", "--remotes").strip():
                return "keep", f"{name} has commits on no branch"
            return "safe", ""
        if _git(repo, "stash", "list").strip():
            return "keep", f"{name} has a stash"
        if _git(repo, "rev-list", "-n1", "HEAD", "--branches", "--not", "--remotes").strip():
            return "keep", f"{name} has unpushed commits"
    except (subprocess.SubprocessError, OSError) as exc:
        return "unsure", f"{name}: git could not tell ({type(exc).__name__})"
    return "safe", ""


def extra_folders(folder: Path, clones: list[str]) -> list[Path]:
    """Folders at the top of an agent's folder besides its clones of the project's repositories: worktrees,
    more clones, scratch folders, and the folders in its ``SCRATCH`` (that one itself stays, the runner made it). Never
    other hidden ones (tool settings) nor build outputs (listed as such)."""
    try:
        children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    found = []
    for p in children:
        if p.name in clones or (p.name.startswith(".") and p.name != SCRATCH) or (p.name in HARD_BUILD and _marked(p)) or _tagged(p):
            continue
        if p.name == SCRATCH:
            found += extra_folders(p, [])
        else:
            found.append(p)
    return found


def _work_state(folder: Path, busy: bool, cwds: set[str]) -> tuple[str, str]:
    """How safe an extra work folder is to delete: kept with work that is nowhere else; busy while its agent
    works or a process works in it; unsure if something in it is not in a clone."""
    safety, why = assess(folder)
    if safety == "keep":
        return safety, why
    if any(_within(c, str(folder)) for c in cwds):
        return "busy", "a process works in it"
    if busy:
        return "busy", why
    return safety, why


def _remove_workdir(path: Path, result: CleanupResult) -> None:
    """Delete an extra work folder; a worktree is also taken off its main clone's list (else its branch stays checked out there)."""
    common = None
    if (path / ".git").is_file():
        try:
            common = (path / _git(path, "rev-parse", "--git-common-dir").strip()).resolve()
        except (subprocess.SubprocessError, OSError):
            common = None
    _remove([path], "workdir", result)
    if common is not None and common.is_dir():
        try:
            _git(common, "worktree", "prune")
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("git worktree prune in %s failed: %s", common, exc)


def assess(folder: Path, top: Path | None = None, depth: int = SEARCH_DEPTH) -> tuple[str, str]:
    """How safe a folder outside the workspaces is to delete: safe if it holds only clones without own
    work and build outputs; keep if a clone in it has work that is nowhere else; else unsure."""
    top = top or folder
    name = folder.relative_to(top).as_posix() if folder != top else folder.name
    if _is_repo(folder):
        return _clone_state(folder, name)
    if (folder / "CACHEDIR.TAG").exists() or (folder.name in MARKERS and _marked(folder)):
        return "safe", ""
    try:
        entries = sorted(folder.iterdir())
    except OSError as exc:
        return "unsure", str(exc)
    worst = ("safe", "")
    for entry in entries:
        if entry.is_symlink():
            continue
        if not entry.is_dir():
            state = ("unsure", f"{entry.relative_to(top.parent).as_posix()} is not in a clone")
        elif entry.name in HARD_BUILD and _marked(entry):
            continue
        elif depth == 0:
            state = ("unsure", f"{entry.relative_to(top.parent).as_posix()} was not looked into")
        else:
            state = assess(entry, top, depth - 1)
        if _RANK[state[0]] > _RANK[worst[0]]:
            worst = state
        if worst[0] == "keep":
            break
    return worst


MAX_CHILDREN = 500  # a folder of the home with more folders in it: only these are offered one by one


def _children(folder: Path) -> list[Path]:
    """The folders in a folder of the home, each offered on its own (``~/scratch/<ticket>``): such a folder
    often holds the work of several agents and projects."""
    try:
        found = sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith("."))
    except OSError:
        return []
    return found[:MAX_CHILDREN]


def _home_agents(home: Path, proc: Path = Path("/proc")) -> list[tuple[str, int]]:
    """(working directory, agent id) of the processes working in the home that carry an agent's mark (PLAINBOARD_AGENT)."""
    found = []
    try:
        entries = [e for e in proc.iterdir() if e.name.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            cwd = os.readlink(entry / "cwd").removesuffix(" (deleted)")
            if not _within(cwd, str(home)) or cwd == str(home):
                continue
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        for item in environ.split(b"\0"):
            if item.startswith(b"PLAINBOARD_AGENT=") and item[17:].isdigit():
                found.append((cwd, int(item[17:])))
    return found


def _home_state(path: Path, home: Path, cwds: set[str]) -> tuple[str, str]:
    if _on_path(path, home):
        return "keep", "holds tools on PATH"
    if any(_within(c, str(path)) for c in cwds):
        return "busy", "a process works in it"
    return assess(path)


def _remotes(folder: Path) -> list[str]:
    found = []
    for repo in repos(folder):
        try:
            found.append(_git(repo, "config", "--get", "remote.origin.url").strip())
        except (subprocess.SubprocessError, OSError):
            continue
    return sorted({r for r in found if r})


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def candidates(spec: CandidatesSpec, only: set[str] | None = None, sizes: bool = True) -> list[CleanupCandidate]:
    """What the manager may delete, with its size and how safe that is. ``only``: just what these paths are in.
    ``spec.wait``: answer within about that many seconds, with sizes measured earlier where new ones take longer."""
    deadline = None if spec.wait is None else time.monotonic() + spec.wait
    found: list[CleanupCandidate] = []
    cwds = _cwds()
    in_use = {folder_of(c) for c in cwds}
    opened = _opened()

    def wanted(path: Path) -> bool:
        return only is None or any(_within(p, str(path)) or _within(str(path), p) for p in only)

    for entry in spec.folders:
        folder = _valid(entry)
        if folder is None or not wanted(folder):
            continue
        busy = entry.busy or entry.locked or str(folder) in in_use
        if entry.orphan:
            reason = unpushed(folder)
            if reason is None:
                found.append(CleanupCandidate(path=str(folder), what="folder", safety="busy" if busy else "safe", why="in use" if busy else "", locked=busy))
                continue
            found.append(CleanupCandidate(path=str(folder), what="folder", safety="keep", why=reason))
        elif entry.clones is not None:
            for extra in extra_folders(folder, entry.clones):
                if wanted(extra):
                    safety, why = _work_state(extra, entry.busy or entry.locked, cwds)
                    locked = entry.locked or any(_within(c, str(extra)) for c in cwds)
                    found.append(CleanupCandidate(path=str(extra), what="workdir", safety=safety, why=why, locked=locked))  # type: ignore[arg-type]
        for path in build_outputs(folder, "hard"):
            unused = _unused(path, cwds, opened)
            found.append(
                CleanupCandidate(
                    path=str(path), what="build", safety="busy" if busy else "safe", why=WORKING if entry.locked else "", unused=unused, locked=entry.locked or not unused
                )
            )

    home = Path.home()
    tools = {str(home / rel): tool for rel, (tool, _) in TOOL_CACHES.items()}
    def exact(path: Path) -> bool:
        return only is None or any(_within(str(path), p) for p in only)

    marks = _home_agents(home) if spec.home else []

    def agents_in(path: Path) -> list[int]:
        return sorted({a for cwd, a in marks if _within(cwd, str(path))})

    for path, what in home_folders(home) if spec.home else []:
        if not wanted(path):
            continue
        if what == "cache":
            why = NEEDED_CACHES.get(path.name, "")
            found.append(CleanupCandidate(path=str(path), what="cache", safety="unsure" if why else "safe", why=why, tool=tools.get(str(path), "")))
            continue
        if exact(path):
            safety, why = _home_state(path, home, cwds)
            locked = any(_within(c, str(path)) for c in cwds)
            found.append(CleanupCandidate(path=str(path), what="home", safety=safety, why=why, remotes=_remotes(path), agents=agents_in(path), locked=locked))  # type: ignore[arg-type]
        if _on_path(path, home) or _tagged(path):
            continue
        # Its parts on their own: the folders in it (whose each may be), and what in them is built again when needed.
        units = [path] if _is_repo(path) else [c for c in _children(path) if wanted(c)]
        for unit in units:
            if unit != path and exact(unit):
                safety, why = _home_state(unit, home, cwds)
                locked = any(_within(c, str(unit)) for c in cwds)
                found.append(CleanupCandidate(path=str(unit), what="home", safety=safety, why=why, remotes=_remotes(unit), parent=str(path), agents=agents_in(unit), locked=locked))  # type: ignore[arg-type]
            if unit != path and _tagged(unit):
                continue  # the unit itself is the build output
            busy = any(_within(c, str(unit)) for c in cwds)
            for out in build_outputs(unit, "hard"):
                if exact(out):
                    unused = _unused(out, cwds, opened)
                    found.append(
                        CleanupCandidate(
                            path=str(out),
                            what="build",
                            safety="busy" if busy else "safe",
                            why="a process works in it" if busy else "",
                            parent=str(path),
                            unused=unused,
                            locked=busy or not unused,
                        )
                    )

    if sizes:
        measured = _measure([Path(c.path) for c in found], _until(deadline))
        for c in found:
            c.bytes, c.modified = measured.get(c.path, (0, 0.0))
            c.measured = _measured.get(c.path, 0.0) if c.path in measured else 0.0
            if c.what in ("home", "cache"):
                inside = sorted(((Path(p).name, n) for p, (n, _) in measured.items() if os.path.dirname(p) == c.path), key=lambda e: -e[1])
                c.entries = dict(inside[:6])
        agent_folders = [f for e in spec.folders if (f := _valid(e)) is not None]
        named = mentions(agent_folders, [Path(c.path) for c in found if c.what in ("home", "cache") and not c.tool], home, _until(deadline))
        for c in found:
            c.mentioned = named.get(c.path, [])
    return found


def _file_bytes(st: os.stat_result) -> int:
    return st.st_blocks * 512 or st.st_size  # on disk, as du counts


def trim_oldest(root: Path, amount: int) -> int:
    """Delete the files of a cache used longest ago until ``amount`` bytes are gone; the tool fetches or builds them again."""
    files = []
    for dirpath, _, names in os.walk(root):
        for name in names:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            files.append((max(st.st_atime, st.st_mtime), path, _file_bytes(st)))
    freed = 0
    for _, path, n in sorted(files):
        if freed >= amount:
            break
        try:
            os.unlink(path)
            freed += n
        except OSError:
            pass
    for dirpath, _, _ in sorted(os.walk(root), key=lambda w: -len(w[0])):
        if dirpath != str(root):
            try:
                os.rmdir(dirpath)  # only if empty now
            except OSError:
                pass
    return freed


def trim(spec: TrimSpec) -> CleanupResult:
    """Shrink the big shared tool caches, the biggest first and in each the oldest files first, never below
    ``keep`` nor below half, until ``need`` bytes are gone. Each item says which agent folders use that tool."""
    home = Path.home()
    roots = [(home / rel, tool, markers) for rel, (tool, markers) in TOOL_CACHES.items() if (home / rel).is_dir() and not (home / rel).is_symlink()]
    sizes = _size([r for r, _, _ in roots])
    folders = [f for e in spec.folders if (f := _valid(e)) is not None]
    result = CleanupResult()
    for root, tool, markers in sorted(roots, key=lambda r: -sizes.get(r[0], 0)):
        size = sizes.get(root, 0)
        if result.freed >= spec.need or size < spec.large:
            continue
        amount = min(size - max(spec.keep, size // 2), spec.need - result.freed)
        freed = trim_oldest(root, amount) if amount > 0 else 0
        if freed:
            result.items.append(CleanedItem(path=str(root), what="cache", bytes=freed, users=users(folders, markers)))
            result.freed += freed
            log.info("Trimmed the %s cache %s by %d bytes", tool, root, freed)
    forget_sizes([i.path for i in result.items])
    return result


def delete(spec: DeleteSpec) -> CleanupResult:
    """Delete chosen candidates: each is looked at again first. Busy and unsure ones only with ``force``,
    never what holds unpushed work, nor what is in use (``locked``: a turn or job runs in its folder, a process works in
    it or uses it), not even with ``force``. ``unused``: only build outputs no process uses now."""
    paths = [os.path.normpath(os.path.expanduser(p)) for p in spec.paths]
    found = {c.path: c for c in candidates(CandidatesSpec(folders=spec.folders), only=set(paths), sizes=False)}
    result = CleanupResult()
    for path in paths:
        c = found.get(path)
        if c is None:
            result.skipped.append(f"{path}: gone already" if not os.path.lexists(path) else f"{path}: not a cleanup candidate (list_cleanup shows what can go)")
        elif c.safety == "keep":
            result.skipped.append(f"{path}: kept, {c.why}")
        elif c.locked:
            result.skipped.append(f"{path}: in use" + (f" ({c.why})" if c.why else ""))  # not even with force
        elif spec.unused and (c.what != "build" or not c.unused):
            result.skipped.append(f"{path}: in use" if c.what == "build" else f"{path}: no build output")
        elif spec.unused:
            _remove([Path(path)], c.what, result)
        elif c.safety != "safe" and not spec.force:
            result.skipped.append(f"{path}: {c.safety}{', ' + c.why if c.why else ''}; force=true deletes it anyway")
        elif c.what == "workdir":
            _remove_workdir(Path(path), result)
        else:
            _remove([Path(path)], c.what, result)
    forget_sizes([i.path for i in result.items])
    log.info("Deleted %d bytes on request (%d items)", result.freed, len(result.items))
    return result
