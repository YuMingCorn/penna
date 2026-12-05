from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path


def touch(path: str | None) -> None:
    if path:
        tmp = Path(path + ".tmp")
        tmp.write_text(str(os.getpid()), encoding="utf-8")
        tmp.replace(path)


def wait_for(path: Path, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"gate timeout: {path}")
        time.sleep(0.002)


class NodeThatPausesWhenCopied(dict):
    def __init__(self, signal: str, release: str, **items):
        super().__init__(**items)
        self.signal, self.release = signal, release

    def keys(self):
        touch(self.signal)
        wait_for(Path(self.release))
        return super().keys()

    def __iter__(self):
        return iter(self.keys())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["save-node-paused", "trust-paused", "allow", "trust"])
    ap.add_argument("target")
    ap.add_argument("--value", default="")
    ap.add_argument("--signal")
    ap.add_argument("--release")
    ap.add_argument("--started")
    ap.add_argument("--done")
    args = ap.parse_args()

    from penna.context.settings import add_local_allow, save_local_node
    from penna.permission.trust import TrustStore

    class StorePausingAfterRead(TrustStore):
        def _read(self):
            current = super()._read()
            touch(args.signal)
            wait_for(Path(args.release))
            return current

    touch(args.started)
    target = Path(args.target)
    if args.mode == "save-node-paused":
        node = NodeThatPausesWhenCopied(args.signal, args.release, base_url="http://x/v1")
        ok = save_local_node(target, args.value, node)
    elif args.mode == "allow":
        ok = add_local_allow(target, [args.value])
    elif args.mode == "trust-paused":
        ok = StorePausingAfterRead(target).trust(args.value)
    else:
        ok = TrustStore(target).trust(args.value)
    touch(args.done)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
