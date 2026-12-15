"""repo_context.py: what one repo owns inside a shared server (ADR-064).

A stdio server serves one folder, and `MCPServer` keeps that folder's index state in module
globals. A shared server serves many, so each registered repo gets a ``RepoContext`` holding
the same things (the loaded ``IndexState``, its generation counter, the three locks, the read
limiter, the watchdog's observers). ``bind`` makes one the current repo for the code that
runs inside it, and also binds its root for ``config.current_root()``, so config, scan policy
and the index directory resolve against that repo and never against the process's working
directory, which the shared server never changes.

Unbound (stdio, the CLI, the tests) nothing here is consulted and `MCPServer` runs on its
module globals, as it always did.

A leaf module: the standard library, ``config`` and ``index_location``.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import re
import threading

import config
import index_location

_KEY_SLUG_MAX = 24
_current: contextvars.ContextVar["RepoContext | None"] = contextvars.ContextVar(
    "repo_context", default=None)


def repo_key(root: str) -> str:
    """The URL segment for ``root``: ``<slug>-<8 hex>``, the same folder always the same key.

    The slug is the folder's name lower-cased, runs of other characters turned into ``-``; the
    hex is the start of the SHA-256 of its real path, case-folded, so two folders called ``app``
    do not collide and a folder reached two ways keeps one key.
    """
    real = os.path.normcase(os.path.realpath(root))
    name = os.path.basename(real.rstrip("\\/"))
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:_KEY_SLUG_MAX].strip("-") or "repo"
    return f"{slug}-{hashlib.sha256(real.encode('utf-8')).hexdigest()[:8]}"


KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*-[0-9a-f]{8}$")


class RepoContext:
    """One repo's server-side state. Plain attributes: ``MCPServer._slot()`` reads them by name,
    and the stdio server's ``_DefaultSlot`` offers the same names over its module globals."""

    def __init__(self, root: str, key: str | None = None) -> None:
        self.root = os.path.abspath(root)
        self.key = key or repo_key(self.root)
        self.state = None                       # the current IndexState (ADR-047)
        self.generation = 0
        self.load_lock = threading.Lock()       # one initial load, even if two calls race to it
        self.reload_lock = threading.Lock()     # guards the generation counter and the swap
        self.reindex_lock = threading.Lock()    # one reindex at a time in this repo (ADR-036)
        self.read_limiter = None                # one read tool at a time (ADR-047, #53)
        self.observers: list = []               # (observer or poller, watch lock), kept alive
        self.watchdog = None
        self._index_dir: str | None = None

    @property
    def index_dir(self) -> str:
        """This repo's index directory, absolute (ADR-042 §3 resolved against its own root)."""
        if self._index_dir is None:
            with config.bind_root(self.root):
                self._index_dir = os.path.abspath(index_location.index_dir())
        return self._index_dir

    def __repr__(self) -> str:
        return f"RepoContext({self.key!r}, {self.root!r})"


def current() -> RepoContext | None:
    """The repo the running code works for, or None (stdio: no repo is bound)."""
    return _current.get()


@contextlib.contextmanager
def bind(ctx: RepoContext):
    """Run the body as ``ctx``: it is the current repo and its root is the bound root.

    ContextVars reach the worker threads ``anyio.to_thread`` starts and the tasks started inside
    the body. A thread started any other way (a ``threading.Timer``, a watchdog's observer) does
    not inherit them, so it binds the context itself, from the one it was created with.
    """
    token = _current.set(ctx)
    try:
        with config.bind_root(ctx.root):
            yield ctx
    finally:
        _current.reset(token)
