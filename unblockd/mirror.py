"""Docs and architecture notes of a database board, stored in its database (CORE-94, part of CORE-36).

Owner decision 2026-11-08: docs, the architecture map and the other knowledge features are real features on every board,
not tied to a git repo. A folder board reads them from its project repo, as always. A database board keeps them in its
database (SQL ub_repo, MongoDB ub_repo: {board, path, data, ver}), written by write_doc (REST PUT docs/<path>, CLI
put-doc) and the Map's writes (arch_*).

knowledge.py works on files (sections, outlines, links, suggestions, the Map's note editor and its byte-exact rewrites), so
a database board's project_root() is a MIRROR: a folder of this process (in the temp folder, removed at exit) holding the
board's stored docs. Every root() compares the stored docs' stamp (count, newest ver: one query) with the mirror's and
copies only the changed files, so a write from another process shows on the next read. A knowledge write edits the mirror
inside the board lock (whose root() always re-checks), then push() saves what changed into the database in the same
transaction and logs; a write that fails forgets the mirror, which is rebuilt from the database on the next read.
"""
from __future__ import annotations

import atexit
import hashlib
import os
import shutil
import tempfile
import threading
from pathlib import Path

_MIRRORS: dict[str, "_Mirror"] = {}  # backend.key -> its mirror in this process
_LOCK = threading.Lock()


class _Mirror:
	def __init__(self):
		self.dir = Path(tempfile.mkdtemp(prefix="unblockd-docs-")).resolve()
		self.stamp = None  # the stored docs' stamp the files match
		self.have: dict[str, tuple[int, str]] = {}  # path -> (ver, sha256 of the bytes) as written to the mirror
		self.lock = threading.RLock()


def _sha(data: bytes) -> str:
	return hashlib.sha256(data).hexdigest()


def _put(p: Path, data: bytes) -> None:
	p.parent.mkdir(parents=True, exist_ok=True)
	tmp = p.with_name(f".{p.name}.mirror-tmp")
	tmp.write_bytes(data)
	os.replace(tmp, p)  # a new inode + mtime: knowledge's stamp caches see the change


def _safe(rel: str) -> bool:
	parts = rel.split("/")
	return bool(rel) and not rel.startswith("/") and ".." not in parts and "" not in parts and ":" not in parts[0]


def root(backend) -> Path:
	"""The mirror folder of this database board, matching what its database holds now."""
	with _LOCK:
		m = _MIRRORS.get(backend.key)
		if m is None:
			m = _MIRRORS[backend.key] = _Mirror()
	with m.lock:
		stamp = backend.repo_stamp()
		if stamp != m.stamp:
			stored = backend.repo_list()
			need = [p for p, v in stored.items() if _safe(p) and (m.have.get(p, (None,))[0] != v or not (m.dir / p).is_file())]
			for p, data in backend.repo_read(need).items():
				_put(m.dir / p, data)
				m.have[p] = (stored[p], _sha(data))
			for p in [p for p in m.have if p not in stored]:
				(m.dir / p).unlink(missing_ok=True)
				del m.have[p]
			m.stamp = stamp
		return m.dir


def push(backend) -> list[str]:
	"""Save into the database what a knowledge write changed in the mirror (new, edited, deleted files). The caller holds the
	board lock (one transaction on SQL). Returns the paths saved or deleted."""
	m = _MIRRORS.get(backend.key)
	if m is None:
		return []
	with m.lock:
		now = {}
		for dirpath, dirs, files in os.walk(m.dir):
			for f in files:
				if f.startswith(".") and f.endswith(("-tmp", ".tmp")):
					continue
				p = Path(dirpath) / f
				now[p.relative_to(m.dir).as_posix()] = p
		changed = []
		for rel, p in sorted(now.items()):
			data = p.read_bytes()
			if m.have.get(rel, (None, None))[1] != _sha(data):
				backend.repo_write(rel, data)
				changed.append(rel)
				m.have[rel] = (None, _sha(data))  # its ver is read back below
		for rel in [r for r in m.have if r not in now]:
			backend.repo_delete(rel)
			changed.append(rel)
			del m.have[rel]
		if changed:
			stored = backend.repo_list()
			m.have = {r: (stored[r], sha) for r, (_, sha) in m.have.items() if r in stored}
			m.stamp = backend.repo_stamp()
		return changed


def forget(backend) -> None:
	"""Drop this board's mirror (a write that failed may have left it ahead of the database): rebuilt on the next root()."""
	with _LOCK:
		m = _MIRRORS.pop(getattr(backend, "key", None), None)
	if m is not None:
		shutil.rmtree(m.dir, ignore_errors=True)


@atexit.register
def _cleanup() -> None:
	for m in list(_MIRRORS.values()):
		shutil.rmtree(m.dir, ignore_errors=True)
