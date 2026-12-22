"""Behavioral tests for ADR 0011 remote SSH target parsing, POSIX path helpers, and sandbox status."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.sandbox.sandbox import (
    IsolationTier,
    SandboxBackend,
    remote_ssh_sandbox_status,
)
from penna.utils.remote import (
    SSH_URI_SCHEME,
    RemoteTarget,
    RemoteWorkerInfo,
    canonicalize_remote_uri,
    is_remote_secret_env_name,
    is_remote_uri,
    normalize_remote_posix,
    parse_ssh_target,
    remote_is_relative_to,
    remote_rel_path,
    validate_remote_posix_input,
)


class TestParseSshTargetValid:
    def test_bare_host(self) -> None:
        target = parse_ssh_target("devbox")
        assert target == RemoteTarget(host="devbox")
        assert target.ssh_destination() == "devbox"
        assert target.authority() == "devbox"
        assert target.display_label() == "devbox:~"
        assert target.status_badge() == "ssh:devbox"

    def test_user_at_host(self) -> None:
        target = parse_ssh_target("alice@devbox.internal")
        assert target == RemoteTarget(host="devbox.internal", user="alice")
        assert target.ssh_destination() == "alice@devbox.internal"
        assert target.authority() == "alice@devbox.internal"
        assert target.display_label() == "alice@devbox.internal:~"
        assert target.status_badge() == "ssh:devbox.internal"

    def test_host_with_absolute_tilde_and_relative_paths(self) -> None:
        abs_t = parse_ssh_target("devbox:/srv/app")
        assert abs_t == RemoteTarget(host="devbox", requested_path="/srv/app")
        assert abs_t.canonical_uri() == "ssh://devbox/srv/app"

        user_abs = parse_ssh_target("alice@devbox:/srv/app")
        assert user_abs == RemoteTarget(host="devbox", user="alice", requested_path="/srv/app")
        assert user_abs.canonical_uri() == "ssh://alice@devbox/srv/app"

        tilde_t = parse_ssh_target("devbox:~/work/repo")
        assert tilde_t == RemoteTarget(host="devbox", requested_path="~/work/repo")
        assert tilde_t.display_label() == "devbox:~/work/repo"

        rel_t = parse_ssh_target("devbox:rel/path")
        assert rel_t == RemoteTarget(host="devbox", requested_path="rel/path")
        assert rel_t.display_label() == "devbox:rel/path"

    def test_path_containing_at_sign_and_colon(self) -> None:
        t1 = parse_ssh_target("devbox:/opt/@scope/pkg:v1")
        assert t1 == RemoteTarget(host="devbox", requested_path="/opt/@scope/pkg:v1")

        t2 = parse_ssh_target("alice@devbox:/opt/@scope/pkg")
        assert t2 == RemoteTarget(host="devbox", user="alice", requested_path="/opt/@scope/pkg")

    def test_ipv6_scp_forms(self) -> None:
        t1 = parse_ssh_target("[::1]:/srv/app")
        assert t1 == RemoteTarget(host="::1", requested_path="/srv/app")
        assert t1.ssh_destination() == "::1"
        assert t1.authority() == "[::1]"
        assert t1.canonical_uri() == "ssh://[::1]/srv/app"
        assert t1.display_label() == "[::1]:/srv/app"

        t2 = parse_ssh_target("alice@[2001:db8::1]:/var/repo")
        assert t2 == RemoteTarget(host="2001:db8::1", user="alice", requested_path="/var/repo")
        assert t2.ssh_destination() == "alice@2001:db8::1"
        assert t2.authority() == "alice@[2001:db8::1]"
        assert t2.canonical_uri() == "ssh://alice@[2001:db8::1]/var/repo"

        t3 = parse_ssh_target("[::1]")
        assert t3 == RemoteTarget(host="::1")

    def test_ssh_uri_forms(self) -> None:
        t_no_path = parse_ssh_target("ssh://devbox")
        assert t_no_path == RemoteTarget(host="devbox", requested_path=None)

        t_abs = parse_ssh_target("ssh://alice@devbox:2222/srv/app")
        assert t_abs == RemoteTarget(host="devbox", user="alice", port=2222, requested_path="/srv/app")
        assert t_abs.authority() == "alice@devbox:2222"
        assert t_abs.status_badge() == "ssh:devbox:2222"
        assert t_abs.canonical_uri() == "ssh://alice@devbox:2222/srv/app"

        t_tilde = parse_ssh_target("ssh://devbox/~/sub")
        assert t_tilde == RemoteTarget(host="devbox", requested_path="~/sub")

        t_tilde_root = parse_ssh_target("ssh://devbox/~")
        assert t_tilde_root == RemoteTarget(host="devbox", requested_path="~")

        t_ipv6 = parse_ssh_target("ssh://alice@[::1]:2200/home/alice/proj")
        assert t_ipv6 == RemoteTarget(host="::1", user="alice", port=2200, requested_path="/home/alice/proj")
        assert t_ipv6.canonical_uri() == "ssh://alice@[::1]:2200/home/alice/proj"

    def test_ssh_uri_preserves_host_case(self) -> None:
        target = parse_ssh_target("ssh://Alice@MyDevBox:2222/Home/Alice/Repo")
        assert target.host == "MyDevBox"
        assert target.user == "Alice"
        assert target.canonical_uri() == "ssh://Alice@MyDevBox:2222/Home/Alice/Repo"

    def test_workdir_override_applies_and_checks_conflicts(self) -> None:
        applied = parse_ssh_target("devbox", workdir_override="/srv/app")
        assert applied.requested_path == "/srv/app"

        same = parse_ssh_target("devbox:/srv/app/", workdir_override="/srv/app")
        assert same.requested_path == "/srv/app"

        same_tilde = parse_ssh_target("devbox:~/app", workdir_override="~/app")
        assert same_tilde.requested_path == "~/app"

        with pytest.raises(ValueError):
            parse_ssh_target("devbox:/srv/a", workdir_override="/srv/b")

        with pytest.raises(ValueError):
            parse_ssh_target("devbox:~/a", workdir_override="/srv/a")

        with pytest.raises(ValueError):
            parse_ssh_target("devbox", workdir_override="/bad\x00path")

        with pytest.raises(ValueError):
            parse_ssh_target("devbox", workdir_override="")


class TestParseSshTargetSecurityRejections:
    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            " devbox",
            "devbox ",
            "dev box",
            "alice bob@devbox",
            "devbox -oProxyCommand=id",
            "-oProxyCommand=id",
            "-badhost:/srv/app",
            "-alice@devbox",
            "alice@-devbox",
            "ssh://-devbox/srv/app",
            "ssh://-alice@devbox/srv/app",
            "ssh://[-::1]/srv/app",
            "devbox\tfoo",
            "devbox\nfoo",
            "devbox\rfoo",
            "devbox:/srv/\x00app",
            "devbox:/srv/\x1b[31mapp",
            "devbox:/srv/\x7fapp",
            "ssh://devbox:0/srv/app",
            "ssh://devbox:65536/srv/app",
            "ssh://devbox:-22/srv/app",
            "ssh://devbox:abc/srv/app",
            "ssh://devbox:/srv/app",
            "ssh:///srv/app",
            "ssh://alice@/srv/app",
            "ssh://@devbox/srv/app",
            "ssh://::1/srv/app",
            "ssh://[::1/srv/app",
            "ssh://[notipv6]/srv/app",
            "ssh://devbox?foo=1/srv",
            "http://devbox/srv/app",
            "alice@",
            "@devbox",
            ":/srv/app",
            "devbox:",
            "[::1]:",
            "[::1",
            "[::1]extra",
            "devbox/sub",
        ],
    )
    def test_rejects_malformed_and_unsafe_targets(self, raw: str) -> None:
        with pytest.raises(ValueError):
            parse_ssh_target(raw)


class TestCanonicalUriAndResolvedPath:
    def test_with_resolved_path_normalizes_and_collapses_double_slash(self) -> None:
        base = parse_ssh_target("ssh://alice@DevBox:2222/~/repo")
        resolved = base.with_resolved_path("//Home/Alice/./Work/../Repo/")
        assert resolved.resolved_path == "/Home/Alice/Repo"
        assert resolved.requested_path == "~/repo"
        assert resolved.canonical_uri() == "ssh://alice@DevBox:2222/Home/Alice/Repo"
        assert resolved.display_label() == "alice@DevBox:2222:/Home/Alice/Repo"

        root_resolved = base.with_resolved_path("//")
        assert root_resolved.resolved_path == "/"
        assert root_resolved.canonical_uri() == "ssh://alice@DevBox:2222/"

    @pytest.mark.parametrize("bad_path", ["", "rel/path", "~/sub", "/has\x00nul"])
    def test_with_resolved_path_rejects_invalid_paths(self, bad_path: str) -> None:
        target = parse_ssh_target("devbox")
        with pytest.raises(ValueError):
            target.with_resolved_path(bad_path)

    def test_canonical_uri_requires_absolute_path(self) -> None:
        with pytest.raises(ValueError):
            parse_ssh_target("devbox").canonical_uri()
        with pytest.raises(ValueError):
            parse_ssh_target("devbox:~/repo").canonical_uri()
        with pytest.raises(ValueError):
            parse_ssh_target("devbox:rel/repo").canonical_uri()

    def test_is_remote_uri(self) -> None:
        assert SSH_URI_SCHEME == "ssh://"
        assert is_remote_uri("ssh://devbox/srv/app") is True
        assert is_remote_uri("devbox:/srv/app") is False
        assert is_remote_uri("/srv/app") is False
        assert is_remote_uri(Path("ssh://devbox/srv/app")) is False

    def test_canonicalize_remote_uri_preserves_case_and_posix_slashes(self) -> None:
        assert (
            canonicalize_remote_uri("ssh://Alice@DevBox:2222//Home/Alice/./Proj/../MyRepo/")
            == "ssh://Alice@DevBox:2222/Home/Alice/MyRepo"
        )
        assert canonicalize_remote_uri("ssh://devbox///") == "ssh://devbox/"
        assert canonicalize_remote_uri("ssh://[::1]:2222/Var//Log/") == "ssh://[::1]:2222/Var/Log"

        # Case-distinct remote paths must never collapse on case-insensitive local hosts (Windows).
        lower = canonicalize_remote_uri("ssh://devbox/home/alice/repo")
        upper = canonicalize_remote_uri("ssh://devbox/Home/Alice/Repo")
        assert lower != upper
        assert "\\" not in upper

        with pytest.raises(ValueError):
            canonicalize_remote_uri("devbox:/srv/app")
        with pytest.raises(ValueError):
            canonicalize_remote_uri("ssh://devbox")
        with pytest.raises(ValueError):
            canonicalize_remote_uri("ssh://devbox/~/sub")


class TestRemotePosixPathHelpers:
    def test_validate_remote_posix_input_allows_windows_disallowed_names(self) -> None:
        assert validate_remote_posix_input("/srv/con") is None
        assert validate_remote_posix_input("/srv/nul") is None
        assert validate_remote_posix_input("/srv/a:b") is None
        assert validate_remote_posix_input("/srv/trailing.") is None
        assert validate_remote_posix_input("/srv/trailing ") is None
        assert validate_remote_posix_input("/srv/bad\x00name") is not None

    def test_normalize_remote_posix(self) -> None:
        assert normalize_remote_posix("/home/alice/repo", "src/main.py") == "/home/alice/repo/src/main.py"
        assert normalize_remote_posix("/home/alice/repo", "../other/file.py") == "/home/alice/other/file.py"
        assert normalize_remote_posix("/home/alice/repo", "/etc//hosts/") == "/etc/hosts"
        assert normalize_remote_posix("/home/alice/repo", "//var//log") == "/var/log"
        assert normalize_remote_posix("/home/alice/repo", "//") == "/"
        assert normalize_remote_posix("/home/alice/repo", "~", home="/home/alice") == "/home/alice"
        assert normalize_remote_posix("/home/alice/repo", "~/code/app", home="/home/alice") == "/home/alice/code/app"
        assert normalize_remote_posix("/home/alice/repo", "~//code", home="/home/alice") == "/home/alice/code"
        assert normalize_remote_posix("/home/alice/repo", "~draft.txt") == "/home/alice/repo/~draft.txt"

        with pytest.raises(ValueError):
            normalize_remote_posix("/home/alice/repo", "~/code")
        with pytest.raises(ValueError):
            normalize_remote_posix("/home/alice/repo", "~")
        with pytest.raises(ValueError):
            normalize_remote_posix("relative/cwd", "file.py")
        with pytest.raises(ValueError):
            normalize_remote_posix("/home/alice/repo", "bad\x00file")

    def test_remote_is_relative_to(self) -> None:
        assert remote_is_relative_to("/srv/app/src/a.py", "/srv/app") is True
        assert remote_is_relative_to("/srv/app", "/srv/app") is True
        assert remote_is_relative_to("//srv/app/src", "/srv/app/") is True
        assert remote_is_relative_to("/srv/app2/src", "/srv/app") is False
        assert remote_is_relative_to("/srv/App/src", "/srv/app") is False
        assert remote_is_relative_to("/srv/app/../other", "/srv/app") is False
        assert remote_is_relative_to("/etc/hosts", "/") is True
        assert remote_is_relative_to("/", "/") is True
        assert remote_is_relative_to("rel/file", "/srv/app") is False
        assert remote_is_relative_to("/srv/app/file\x00", "/srv/app") is False

    def test_remote_rel_path(self) -> None:
        assert remote_rel_path("/srv/app", "/srv/app/src/main.py") == "src/main.py"
        assert remote_rel_path("/srv/app", "/srv/app") == "."
        assert remote_rel_path("/srv/app/", "//srv/app/src//main.py") == "src/main.py"
        assert remote_rel_path("/srv/app", "/etc/hosts") == "/etc/hosts"
        assert remote_rel_path("/srv/app", "/srv/app2/file.py") == "/srv/app2/file.py"
        assert remote_rel_path("/", "/var/log/app.log") == "var/log/app.log"
        assert remote_rel_path("/", "/") == "."

    def test_is_remote_secret_env_name(self) -> None:
        assert is_remote_secret_env_name(".env") is True
        assert is_remote_secret_env_name("/srv/app/.env") is True
        assert is_remote_secret_env_name(".env.local") is True
        assert is_remote_secret_env_name("/srv/app/.env.production") is True
        assert is_remote_secret_env_name(".env.example") is False
        assert is_remote_secret_env_name(".env.sample") is False
        assert is_remote_secret_env_name(".env.template") is False
        assert is_remote_secret_env_name("/srv/app/.env.example") is False
        assert is_remote_secret_env_name(".ENV") is False
        assert is_remote_secret_env_name(".Env.local") is False
        assert is_remote_secret_env_name(".env:stream") is False
        assert is_remote_secret_env_name(".env ") is False
        assert is_remote_secret_env_name(".envrc") is False
        assert is_remote_secret_env_name("app.env") is False

    def test_remote_worker_info_defaults(self) -> None:
        info = RemoteWorkerInfo(
            cwd="/srv/app",
            home="/home/alice",
            platform="linux",
            shell="/bin/bash",
            python_version="3.12.3",
            has_rg=True,
            has_git=True,
            is_git_repo=True,
        )
        assert info.git_root is None
        assert info.pid == 0


class TestRemoteSshSandboxStatus:
    def test_remote_ssh_sandbox_status_without_and_with_label(self) -> None:
        unnamed = remote_ssh_sandbox_status()
        assert unnamed.tier == IsolationTier.NONE
        assert unnamed.backend == SandboxBackend.REMOTE_SSH
        assert unnamed.backend.value == "remote-ssh"
        assert unnamed.network_isolated is False
        assert unnamed.protected_paths == ()
        assert unnamed.label() == "none (remote-ssh)"
        assert "remote SSH" in unnamed.reason

        named = remote_ssh_sandbox_status("alice@devbox:/srv/app")
        assert named.tier == IsolationTier.NONE
        assert named.backend == SandboxBackend.REMOTE_SSH
        assert named.network_isolated is False
        assert named.protected_paths == ()
        assert "alice@devbox:/srv/app" in named.reason
        assert named.to_dict()["backend"] == "remote-ssh"
