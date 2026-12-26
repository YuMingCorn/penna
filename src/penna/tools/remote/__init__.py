"""Remote SSH single-pipe worker, NDJSON transport, and typed workspace backend."""

from __future__ import annotations

from penna.tools.remote.backend import (
    BashChunkCallback,
    RemoteBashResult,
    RemoteDirEntry,
    RemoteEditResult,
    RemoteGlobResult,
    RemoteGrepResult,
    RemoteReadResult,
    RemoteStatResult,
    RemoteWorkspace,
    RemoteWriteResult,
)
from penna.tools.remote.transport import (
    CommandFactory,
    ConnectionState,
    DiagnosticCallback,
    RemoteConnectionError,
    RemoteError,
    RemoteRpcError,
    SshPipeTransport,
    StreamCallback,
    build_ssh_argv,
)
from penna.tools.remote.worker_src import (
    LOCAL_LOOPBACK_ARGS,
    REMOTE_BOOTSTRAP_CMD,
    WORKER_BOOTSTRAP_LINE,
    WORKER_SOURCE,
)
from penna.tools.remote.worktree import RemoteWorktree, RemoteWorktreeManager

__all__ = [
    "LOCAL_LOOPBACK_ARGS",
    "REMOTE_BOOTSTRAP_CMD",
    "WORKER_BOOTSTRAP_LINE",
    "WORKER_SOURCE",
    "BashChunkCallback",
    "CommandFactory",
    "ConnectionState",
    "DiagnosticCallback",
    "RemoteBashResult",
    "RemoteConnectionError",
    "RemoteDirEntry",
    "RemoteEditResult",
    "RemoteError",
    "RemoteGlobResult",
    "RemoteGrepResult",
    "RemoteReadResult",
    "RemoteRpcError",
    "RemoteStatResult",
    "RemoteWorkspace",
    "RemoteWorktree",
    "RemoteWorktreeManager",
    "RemoteWriteResult",
    "SshPipeTransport",
    "StreamCallback",
    "build_ssh_argv",
]
