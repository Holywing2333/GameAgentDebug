"""File-tree staging shared by user projects and task adapters."""

import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil


def relative_path(value, *, allow_root=False):
    raw = str(value).replace("\\", "/")
    path = PurePosixPath(raw)
    if (not raw or path.is_absolute() or PureWindowsPath(raw).drive or ".." in path.parts
            or ":" in raw or (not path.parts and not allow_root)):
        raise ValueError(f"Expected a relative project path: {value!r}")
    return path.as_posix()


def _link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_reparse_tag", 0))


def tree(root, *, omit=(), omit_names=()):
    """Reject links instead of following them and preserve empty directories."""
    if not root.is_dir() or _link(root):
        raise ValueError(f"Missing or linked input directory: {root}")

    def omitted(path):
        return path.name in omit_names or path.relative_to(root).as_posix() in omit

    def raise_error(error):
        raise error

    for parent, dirs, files in os.walk(root, onerror=raise_error):
        parent = Path(parent)
        dirs[:] = sorted(name for name in dirs if not omitted(parent / name))
        for name in [*dirs, *sorted(files)]:
            entry = parent / name
            if omitted(entry):
                continue
            rel = entry.relative_to(root)
            if _link(entry) or not (entry.is_dir() or entry.is_file()):
                raise ValueError(f"Unsupported link or special file in candidate material: {rel}")
            yield rel, entry


def copy_tree(source, dest, omit=(), *, omit_names=()):
    if dest.resolve().is_relative_to(source.resolve()):
        raise ValueError("Output must be outside the source tree")
    dest.mkdir(parents=True, exist_ok=False)
    for rel, entry in tree(source, omit=omit, omit_names=omit_names):
        target = dest / rel
        if entry.is_dir():
            target.mkdir()
        else:
            shutil.copy2(entry, target)
