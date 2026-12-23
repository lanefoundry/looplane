"""Policy-bound traversal and reads with explicit byte and output limits."""

from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from looplane.execution.capture import bounded_text
from looplane.policy import PathPolicyError, SafePathPolicy
from looplane.tooling.read_versions import ReadVersionStore
from looplane.tooling.types import ToolExecutionError


@dataclass
class OutputLimits:
    max_output_chars: int = 200_000


@dataclass
class ReadLimits:
    max_read_bytes: int = 100_000
    max_list_files: int = 500


_READ_CACHE_MAX_ENTRIES = 100
_ReadKey = tuple[str, int | None, int | None]
_FileStamp = tuple[int, int, int, int, int]


def _stamp(info: os.stat_result) -> _FileStamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _ReadCache:
    """Remember only which file ranges have already been shown to the model."""

    def __init__(self) -> None:
        self._entries: OrderedDict[_ReadKey, _FileStamp] = OrderedDict()
        self._lock = Lock()

    def seen(self, key: _ReadKey, stamp: _FileStamp) -> bool:
        with self._lock:
            if self._entries.get(key) != stamp:
                return False
            self._entries.move_to_end(key)
            return True

    def put(self, key: _ReadKey, stamp: _FileStamp) -> None:
        with self._lock:
            self._entries[key] = stamp
            self._entries.move_to_end(key)
            if len(self._entries) > _READ_CACHE_MAX_ENTRIES:
                self._entries.popitem(last=False)


class WorkspaceFiles:
    def __init__(
        self,
        *,
        policy: SafePathPolicy,
        versions: ReadVersionStore,
        read_limits: ReadLimits,
        output_limits: OutputLimits,
        bound: Callable[[str, int], str] = bounded_text,
    ) -> None:
        self.policy = policy
        self.workspace = policy.workspace_root
        self.versions = versions
        self.read_limits = read_limits
        self.output_limits = output_limits
        self.bound = bound
        self._read_cache = _ReadCache()

    def reset_read_cache(self) -> None:
        # A read in flight can finish against its old cache without repopulating this one.
        self._read_cache = _ReadCache()

    def walk(self, root: Path) -> Iterator[Path]:
        if root.is_file():
            yield root
            return
        for current, directories, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            directories[:] = sorted(
                directory
                for directory in directories
                if directory != ".git" and not (current_path / directory).is_symlink()
            )
            for filename in sorted(filenames):
                path = current_path / filename
                try:
                    relative = path.relative_to(self.workspace).as_posix()
                    self.policy.resolve(relative)
                except (PathPolicyError, ValueError):
                    continue
                yield path

    def list_files(self, path: str = ".") -> str:
        root = self.policy.resolve(path, allow_workspace_root=True)
        if not root.exists():
            raise ToolExecutionError(f"path does not exist: {path}")
        files: list[str] = []
        for file_path in self.walk(root):
            files.append(file_path.relative_to(self.workspace).as_posix())
            if len(files) >= self.read_limits.max_list_files:
                files.append(
                    f"... file list truncated at {self.read_limits.max_list_files} entries ..."
                )
                break
        return self.bound("\n".join(files), self.output_limits.max_output_chars)

    def read_file(
        self,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> str:
        target = self.policy.resolve(path)
        if not target.is_file():
            raise ToolExecutionError(f"not a regular file: {path}")
        relative = target.relative_to(self.workspace).as_posix()
        cache = self._read_cache
        key = (relative, offset, limit)
        stamp = _stamp(target.stat())
        if cache.seen(key, stamp):
            return f"(file unchanged since last read)\n{relative}"

        with target.open("rb") as handle:
            data = handle.read(self.read_limits.max_read_bytes + 1)
            stable = stamp == _stamp(os.fstat(handle.fileno()))
        byte_truncated = len(data) > self.read_limits.max_read_bytes
        visible = data[: self.read_limits.max_read_bytes]
        text = visible.decode("utf-8", errors="replace")

        if offset is not None or limit is not None:
            all_lines = text.splitlines(keepends=True)
            total = len(all_lines)
            start = offset or 0
            end = (start + limit) if limit is not None else total
            selected = all_lines[start:end]
            numbered = [f"{start + i + 1}\t{line}" for i, line in enumerate(selected)]
            result = "".join(numbered)
            if end < total or byte_truncated:
                remaining = total - end if not byte_truncated else "?"
                result += f"\n... {remaining} more lines below ..."
        else:
            numbered = [f"{i + 1}\t{line}" for i, line in enumerate(text.splitlines(keepends=True))]
            result = "".join(numbered)
            if not byte_truncated:
                self.versions.record(relative, visible)
            if byte_truncated:
                result += f"\n... file truncated at {self.read_limits.max_read_bytes} bytes ..."
        output = self.bound(result, self.output_limits.max_output_chars)
        if stable:
            cache.put(key, stamp)
        return output
