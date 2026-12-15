"""Bounded tools over a private, staged gameplay project. Paths in the API are POSIX-relative."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import itertools
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
import threading
import zipfile

from . import static_probes


TEXT_LIMIT = 2 * 1024 * 1024
OUTPUT_LIMIT = 16_000
SCAN_LIMIT = 20_000
IGNORED = {".git", ".svn", ".hg", ".godot", "__pycache__", "node_modules"}


class WorkspaceError(ValueError):
    pass


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise WorkspaceError(f"Expected an integer from {low} to {high}")
    return value


def _string(value, label, maximum=1024, *, empty=False):
    if not isinstance(value, str) or (not value and not empty) or len(value) > maximum:
        raise WorkspaceError(f"Invalid or oversized {label}")
    return value


def _valid_name(name):
    return (
        name not in {"", ".", ".."} and name.casefold() not in IGNORED
        and not name.endswith((" ", ".")) and not PureWindowsPath(name).is_reserved()
        and not any(ord(c) < 32 or c in ':*?"<>|/\\' for c in name)
    )


def _safe_kind(info):
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def _clip(text):
    if len(text) <= OUTPUT_LIMIT:
        return text
    return text[:OUTPUT_LIMIT] + "\n[Output truncated; narrow the query.]"


class Workspace:
    def __init__(self, root: Path, *, can_write=None):
        root = Path(root)
        if not _safe_kind(root.lstat()) or not root.is_dir():
            raise WorkspaceError("Workspace root must be a real directory")
        self.root = root.resolve(strict=True)
        self.can_write = can_write
        self._lock = threading.RLock()

    def path(self, relative, *, writing=False):
        relative = _string(relative, "relative path", 4096)
        if relative == "." and not writing:
            return self.root
        parts = relative.replace("\\", "/").split("/")
        if not all(_valid_name(part) for part in parts):
            raise WorkspaceError("Expected a safe, workspace-relative path")
        p = self.root
        for part in parts:
            p = p / part
            try:
                info = p.lstat()
            except FileNotFoundError:
                continue
            if not _safe_kind(info):
                raise WorkspaceError("Links, reparse points and special files are excluded")
        canonical = p.resolve(strict=False)
        if not canonical.is_relative_to(self.root):
            raise WorkspaceError("Path escapes candidate workspace")
        resolved = canonical.relative_to(self.root)
        if not all(_valid_name(part) for part in resolved.parts):
            raise WorkspaceError("Path resolves to an excluded folder")
        if writing and self.can_write and not self.can_write(resolved.as_posix()):
            raise WorkspaceError("Destination is outside the task's writable paths")
        return canonical

    @staticmethod
    def describe(*, writable, disabled=()):
        desc = [
            'list(path=".", pattern="*", offset=0, limit=100) lists relative files recursively; pattern matches filename or path.',
            'read(path, start=1, limit=100) returns UTF-8 text with line numbers (max 250 lines).',
            'search(query, path=".", pattern="*", offset=0, limit=40) finds case-insensitive literal text, one result per line.',
            'inspect(path, start=1, limit=100) shows static owner, binding, resource or source declarations with line numbers.',
            'check(path) parses one supported file and checks local references where supported. Static only.',
        ]
        if writable:
            desc += [
                'create(path, text) creates a new UTF-8 text file with parent directories.',
                'edit(path, old, new, start=null) replaces one exact snippet; optionally anchor its first line by number. Send actual newlines.',
                'copy(source, path) copies one visible file to a new destination, including binary assets.',
                'archive(source, path) packages a visible directory into a new .zip with entries relative to source.',
            ]
        return "\n".join(line for line in desc if line.partition("(")[0] not in disabled)

    def run(self, name, args, *, writable):
        queries = {"list": self._list, "read": self._read, "search": self._search,
                   "inspect": self._inspect, "check": self._check}
        writes = {"create": self._create, "edit": self._edit, "copy": self._copy, "archive": self._archive}
        if not isinstance(name, str) or name not in queries and name not in writes:
            raise WorkspaceError("Unknown workspace tool")
        if not isinstance(args, dict):
            raise WorkspaceError("Tool arguments must be an object")
        if name in writes and not writable:
            raise WorkspaceError("This role has read-only access")
        try:
            with self._lock:
                fn = queries[name] if name in queries else writes[name]
                return _clip(fn(**args))
        except (FileNotFoundError, NotADirectoryError):
            raise WorkspaceError("Workspace path does not exist") from None
        except OSError as exc:
            raise WorkspaceError(f"Workspace I/O failed ({exc.strerror})") from None
        except (TypeError, UnicodeError, RecursionError) as exc:
            raise WorkspaceError(f"Invalid tool input or file content ({type(exc).__name__})") from None

    def _files(self, root):
        if root.is_file():
            yield root
            return
        # Count every entry, including ignored/binary files. Fail visibly on oversized trees.
        seen = 0
        todo = [root]
        while todo:
            folder = todo.pop()
            with os.scandir(folder) as stream:
                entries = list(itertools.islice(stream, SCAN_LIMIT - seen + 1))
            seen += len(entries)
            if seen > SCAN_LIMIT:
                raise WorkspaceError("Directory scan limit reached; supply a narrower path")
            dirs = []
            for entry in sorted(entries, key=lambda e: (e.name.casefold(), e.name)):
                if not _valid_name(entry.name):
                    continue
                # Windows DirEntry.stat returns st_nlink=0 even on ordinary
                # files. Query lstat for the real NTFS hard-link count.
                info = Path(entry.path).lstat()
                if not _safe_kind(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    dirs.append(Path(entry.path))
                else:
                    yield Path(entry.path)
            todo.extend(reversed(dirs))

    def _matching(self, path, pattern):
        pattern = _string(pattern, "glob")
        for file in self._files(self.path(path)):
            name = file.relative_to(self.root).as_posix()
            if fnmatch.fnmatchcase(file.name, pattern) or fnmatch.fnmatchcase(name, pattern):
                yield file, name

    def _list(self, path=".", pattern="*", offset=0, limit=100):
        offset = _integer(offset, 0, SCAN_LIMIT)
        limit = _integer(limit, 1, 250)
        files = itertools.islice(self._matching(path, pattern), offset, offset + limit + 1)
        hits = [name for _, name in files]
        if len(hits) > limit:
            hits[limit:] = [f"[Continue at offset={offset + limit}]"]
        return "\n".join(hits) or "[No files]"

    def _bytes(self, file):
        if not file.is_file():
            raise WorkspaceError("Expected a file")
        if file.stat().st_size > TEXT_LIMIT:
            raise WorkspaceError("File exceeds 2 MiB text limit")
        return file.read_bytes()

    def _text(self, file):
        raw = self._bytes(file)
        if b"\x00" in raw:
            raise WorkspaceError("Binary file; use its native adapter")
        return raw.decode("utf-8-sig")

    def _read(self, path, start=1, limit=100):
        start = _integer(start, 1, TEXT_LIMIT + 1)
        limit = _integer(limit, 1, 250)
        lines = self._text(self.path(path)).splitlines()
        prefix = f"[{len(lines)} lines]"
        selected = enumerate(lines[start - 1:start - 1 + limit], start)
        # Preserve source coordinates and indentation without spending context on blank padding.
        return "\n".join([prefix, *(f"{number}: {line if line.strip() else ''}" for number, line in selected)])

    def _search(self, query, path=".", pattern="*", offset=0, limit=40):
        needle = _string(query, "search query").casefold()
        limit = _integer(limit, 1, 100)
        offset = _integer(offset, 0, SCAN_LIMIT)
        hits = []
        count = 0
        scanned = 0
        for file, name in self._matching(path, pattern):
            size = file.stat().st_size
            if size > TEXT_LIMIT:
                continue
            scanned += size
            if scanned > 64 * 1024 * 1024:
                hits.append("[Search byte limit reached; narrow path or pattern.]")
                break
            try:
                lines = self._text(file).splitlines()
            except (UnicodeError, WorkspaceError):
                continue
            for i, line in enumerate(lines, 1):
                pos = line.casefold().find(needle)
                if pos == -1:
                    continue
                count += 1
                if count <= offset:
                    continue
                if len(hits) == limit:
                    return "\n".join(hits + [f"[Continue at offset={offset + limit}]"])
                hits.append(f"{name}:{i}: {line[max(0, pos - 120):pos + len(needle) + 180]}")
        return "\n".join(hits) or "[No matches in scanned UTF-8 text]"

    def _inspect(self, path, start=1, limit=100):
        start = _integer(start, 1, TEXT_LIMIT + 1)
        limit = _integer(limit, 1, 250)
        file = self.path(path)
        rows = static_probes.inspect(file, self._text(file))
        hits = itertools.islice((f"{i}: {text}" for i, text in rows if i >= start), limit)
        return "\n".join(hits) or "[No static declarations found in range]"

    def _check(self, path):
        file = self.path(path)
        return static_probes.check(self, file, self._text(file))

    def _save(self, dest, emit, *, replace=False):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not replace and dest.exists():
            raise WorkspaceError("Destination already exists; use a context edit for existing text")
        # A failed write or rejected archive never leaves a partial candidate.
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            emit(tmp_path)
            if replace:
                shutil.copymode(dest, tmp_path)
            os.replace(tmp_path, dest)
        finally:
            tmp_path.unlink(missing_ok=True)
        return f"Saved {dest.relative_to(self.root).as_posix()} ({dest.stat().st_size} bytes)"

    def _create(self, path, text):
        dest = self.path(path, writing=True)
        data = _string(text, "text", TEXT_LIMIT, empty=True).encode("utf-8")
        if b"\0" in data or len(data) > TEXT_LIMIT:
            raise WorkspaceError("Expected UTF-8 text up to 2 MiB")
        return self._save(dest, lambda tmp: tmp.write_bytes(data))

    def _edit(self, path, old, new, start=None):
        dest = self.path(path, writing=True)
        raw = self._bytes(dest)
        if b"\0" in raw:
            raise WorkspaceError("Cannot edit a binary as text")
        # Locate a unique context in LF-normalized text; splice into the original
        # using line-ending-aware matching so unrelated mixed endings survive.
        content = raw.decode("utf-8-sig")
        old = _string(old, "old", TEXT_LIMIT).replace("\r\n", "\n")
        new = _string(new, "new", TEXT_LIMIT, empty=True).replace("\r\n", "\n")
        if "\0" in new:
            raise WorkspaceError("Expected text replacement")
        pattern = re.compile(r"\r?\n".join(re.escape(part) for part in old.split("\n")))
        begin = 0
        if start is not None:
            start = _integer(start, 1, TEXT_LIMIT + 1)
            for _ in range(start - 1):
                begin = content.find("\n", begin) + 1
                if not begin:
                    raise WorkspaceError("Start exceeds file length")
        matches = pattern.finditer(content, begin)
        match = next(matches, None)
        if match is None or (start is not None and "\n" in content[begin:match.start()]):
            raise WorkspaceError("Stale edit: old snippet not found at expected location")
        other = next(matches, None)
        if other and (start is None or "\n" not in content[begin:other.start()]):
            raise WorkspaceError("Ambiguous edit: include more context or specify start")
        newline = "\r\n" if "\r\n" in match[0] or ("\n" not in match[0] and "\r\n" in content) else "\n"
        updated = content[:match.start()] + new.replace("\n", newline) + content[match.end():]
        enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        data = updated.encode(enc)
        if len(data) > TEXT_LIMIT:
            raise WorkspaceError("Edited file exceeds text limit")
        return self._save(dest, lambda tmp: tmp.write_bytes(data), replace=True)

    def _copy(self, source, path):
        src, dest = self.path(source), self.path(path, writing=True)
        if not src.is_file() or src.stat().st_size > 512 * 1024 * 1024:
            raise WorkspaceError("Copy expects a file up to 512 MiB")
        return self._save(dest, lambda tmp: shutil.copyfile(src, tmp))

    def _archive(self, source, path):
        src, dest = self.path(source), self.path(path, writing=True)
        if not src.is_dir() or dest.suffix.lower() != ".zip" or dest.is_relative_to(src):
            raise WorkspaceError("Supply a source directory and a .zip destination outside it")

        def write_archive(tmp):
            total = 0
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                for file in self._files(src):
                    total += file.stat().st_size
                    if total > 512 * 1024 * 1024:
                        raise WorkspaceError("Archive exceeds 512 MiB source limit")
                    archive.write(file, file.relative_to(src).as_posix())

        return self._save(dest, write_archive)


class WriteJournal:
    """Preserve the inputs of single-destination writes in one repair attempt."""

    def __init__(self, workspace, backups):
        self.workspace = workspace
        self.backups = backups
        self.files = {}
        self.original_digests = {}
        self.created_parents = set()
        self.can_restore = backups is not None

    @property
    def paths(self):
        return [path.relative_to(self.workspace.root).as_posix() for path in self.files]

    @staticmethod
    def _digest(path):
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()

    @property
    def changed_paths(self):
        return [path.relative_to(self.workspace.root).as_posix()
                for path, initial in self.original_digests.items() if self._digest(path) != initial]

    def record(self, path, *, single_destination):
        dest = self.workspace.path(path, writing=True)
        if dest.is_dir():
            raise WorkspaceError("A write destination must be a file")
        # The destination is declared by the tool. If an extension can write
        # elsewhere, a partial restore would leave an unverified candidate.
        self.can_restore = self.can_restore and single_destination
        if dest in self.files:
            return
        self.original_digests[dest] = self._digest(dest)
        saved = None
        if self.can_restore:
            if dest.is_file():
                saved = self.backups / str(len(self.files))
                shutil.copy2(dest, saved)
            for parent in dest.parents:
                if parent.exists():
                    break
                self.created_parents.add(parent)
        self.files[dest] = saved

    def restore(self):
        if not self.can_restore:
            raise WorkspaceError("The write journal cannot restore this attempt")
        # Recheck all destinations before touching the workspace. A staged
        # workspace and its durable experiment log may be on different mounts.
        for path in self.paths:
            self.workspace.path(path, writing=True)
        for dest, saved in self.files.items():
            if saved is not None and self._digest(saved) != self.original_digests[dest]:
                raise WorkspaceError("Cannot restore from a missing or changed journal backup")
        for dest, saved in self.files.items():
            if saved is None:
                dest.unlink(missing_ok=True)
            else:
                try:
                    saved.replace(dest)
                except OSError as exc:
                    if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                        raise
                    # Never copy over a live asset. Publish only the complete
                    # copy, with the original permissions, by a local rename.
                    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                        staged = Path(tmp.name)
                    try:
                        shutil.copy2(saved, staged)
                        if self._digest(staged) != self.original_digests[dest]:
                            raise WorkspaceError("Journal restore copy does not match the original")
                        os.replace(staged, dest)
                    finally:
                        staged.unlink(missing_ok=True)
        for parent in sorted(self.created_parents, key=lambda path: len(path.parts), reverse=True):
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
