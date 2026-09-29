"""
core/sandbox_guard.py — the in-process wall around model-written code.

Installed with sys.addaudithook() inside the sandbox child AFTER the trusted
libraries (numpy, pandas, matplotlib, openpyxl) have been imported and BEFORE
the model's code runs. An audit hook sees what a monkey-patched builtins.open
cannot: every file opened by any library through io.open / os.open /
zipfile, every os.* path operation, and every socket or process creation.
Audit hooks cannot be removed once added.

Policy
  * write / create / delete / rename  -> only inside the task workspace
  * read                              -> the workspace, or the Python
                                         installation (library code, fonts,
                                         locale data it ships with)
  * sockets, subprocesses, os.system, exec*, spawn*, startfile, fork,
    ctypes                            -> always refused

Deliberately stdlib-only and free of any import from the app, so the child
can load it from a path and nothing else of the project comes with it.
"""

from __future__ import annotations

import os
import sys

_BLOCKED_PREFIXES = ("socket.", "subprocess.", "_winapi.CreateProcess",
                     "os.system", "os.exec", "os.spawn", "os.posix_spawn",
                     "os.startfile", "os.fork", "os.forkpty", "os.kill",
                     "pty.", "ctypes.", "winreg.", "_winreg.", "webbrowser.",
                     "urllib.Request", "http.client.connect", "ftplib.",
                     "smtplib.", "imaplib.", "poplib.", "nntplib.",
                     "telnetlib.", "sys.addaudithook", "sys.settrace",
                     "sys.setprofile", "code.__new__")

# Path-taking events that change the filesystem: every path must be inside
# the workspace.
_WRITE_EVENTS = {"os.remove", "os.rename", "os.replace", "os.rmdir",
                 "os.mkdir", "os.makedirs", "os.chmod", "os.chown",
                 "os.link", "os.symlink", "os.truncate", "os.utime",
                 "os.chflags", "os.lchflags", "os.setxattr",
                 "os.removexattr", "shutil.copyfile", "shutil.copymode",
                 "shutil.copystat", "shutil.copytree", "shutil.move",
                 "shutil.rmtree", "shutil.make_archive",
                 "shutil.unpack_archive", "tempfile.mkstemp",
                 "tempfile.mkdtemp"}
# Path-taking events that only look: allowed in the workspace or read roots.
_READ_EVENTS = {"os.listdir", "os.scandir", "os.chdir", "os.listxattr",
                "os.getxattr", "glob.glob", "glob.glob/2", "os.walk",
                "os.fwalk"}

_WRITE_FLAGS = (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND
                | os.O_TRUNC)


class SandboxViolation(PermissionError):
    pass


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(os.fsdecode(os.fspath(path))))


def _inside(path, bases: list[str]) -> bool:
    p = _norm(path)
    return any(p == b or p.startswith(b.rstrip(os.sep) + os.sep)
               for b in bases)


def _is_path(x) -> bool:
    return isinstance(x, (str, bytes, os.PathLike))


def make_hook(workspace: str, read_roots: list[str]):
    """Build (but do not install) the audit hook. Exposed for tests."""
    ws = [_norm(workspace)]
    readable = ws + [_norm(r) for r in read_roots if r]

    def deny(what: str):
        raise SandboxViolation(f"Sandbox: {what} is not permitted.")

    def hook(event: str, args: tuple) -> None:
        if event.startswith(_BLOCKED_PREFIXES):
            deny(f"'{event}'")
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            if path is None or isinstance(path, int) or not _is_path(path):
                return                              # already-open fd
            writing = (any(c in (mode or "") for c in "wax+")
                       or bool((flags or 0) & _WRITE_FLAGS))
            if _inside(path, ws):
                return
            if not writing and _inside(path, readable):
                return
            deny(f"{'writing' if writing else 'reading'} "
                 f"'{os.fsdecode(os.fspath(path))}' outside the task "
                 f"workspace")
        if event in _WRITE_EVENTS:
            for a in args:
                if _is_path(a) and not _inside(a, ws):
                    deny(f"'{event}' on '{os.fsdecode(os.fspath(a))}' "
                         f"outside the task workspace")
        elif event in _READ_EVENTS:
            for a in args:
                if _is_path(a) and a not in ("", b"") \
                        and not _inside(a, readable):
                    deny(f"'{event}' on '{os.fsdecode(os.fspath(a))}'")

    return hook


def default_read_roots() -> list[str]:
    """The Python installation this interpreter runs from: stdlib and
    site-packages (library code and the data files libraries ship)."""
    roots = {sys.prefix, sys.base_prefix, sys.exec_prefix,
             sys.base_exec_prefix, os.path.dirname(os.__file__)}
    roots.update(p for p in sys.path if p and os.path.isdir(p)
                 and "site-packages" in p)
    return sorted(roots)


def install(workspace: str, extra_read_roots: list[str] | None = None):
    hook = make_hook(workspace, default_read_roots()
                     + list(extra_read_roots or []))
    sys.addaudithook(hook)
    return hook
