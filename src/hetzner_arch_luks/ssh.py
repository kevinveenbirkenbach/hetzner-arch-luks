"""SSH helpers using OpenSSH ControlMaster for connection reuse.

The `SshSession` context manager opens a single SSH connection on enter
(interactive: password / host key accept happens here once) and then runs
follow-up commands over the same multiplexed channel without re-auth.

We deliberately wrap the OpenSSH client rather than using a library like
paramiko so the user's existing config (~/.ssh/config, agent, key files)
just works. Host keys live in a file of their own, `KNOWN_HOSTS`, under one
name for the rescue system and one for the installed server.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

KNOWN_HOSTS = Path.home() / ".config" / "hetzner-arch-luks" / "known_hosts"
PUBLIC_KEY = re.compile(r"^((?:ssh|ecdsa)-\S+ AAAA\S+)", re.MULTILINE)


def known_name(host: str, stage: str) -> str:
    """
    host  : Name or address as typed by the person.
    stage : `rescue` or `server`.
    """
    return f"{stage}-{host.lower()}"


def host_key_options(host: str, stage: str, checking: str) -> list[str]:
    """
    host     : Name or address as typed by the person.
    stage    : `rescue` or `server`.
    checking : Value of StrictHostKeyChecking, `ask` or `yes`.
    """
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return [
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", f"HostKeyAlias={known_name(host, stage)}",
        "-o", f"StrictHostKeyChecking={checking}",
        "-o", "VerifyHostKeyDNS=no",
    ]


def forget_host_keys(host: str, stage: str) -> None:
    """
    host  : Name or address as typed by the person.
    stage : `rescue` or `server`.
    """
    if not KNOWN_HOSTS.exists():
        return
    subprocess.run(
        ["ssh-keygen", "-f", str(KNOWN_HOSTS), "-R", known_name(host, stage)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )


def remove_stale_known_hosts(host: str) -> None:
    """Drop the recorded key of the rescue system of `host`.

    Each Hetzner rescue activation generates a fresh host key, so the entry
    of the last activation would otherwise block the connection.
    """
    forget_host_keys(host, "rescue")


def record_host_keys(host: str, stage: str, public_keys: str, *, keep: bool = False) -> int:
    """
    host        : Name or address as typed by the person.
    stage       : `rescue` or `server`.
    public_keys : Contents of the public key files, one key per line.
    keep        : Leave the keys recorded before in place.
    """
    keys = PUBLIC_KEY.findall(public_keys)
    if not keys:
        raise ValueError(f"no public host key given for {host}")
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not keep:
        forget_host_keys(host, stage)
    with KNOWN_HOSTS.open("a", encoding="utf-8") as handle:
        for key in keys:
            handle.write(f"{known_name(host, stage)} {key}\n")
    return len(keys)


def tcp_reachable(host: str, port: int, timeout: float = 3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def wait_for_port(host: str, port: int = 22, timeout: int = 300, interval: int = 2) -> bool:
    """Block until host:port accepts TCP or `timeout` elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if tcp_reachable(host, port, timeout=2):
            return True
        time.sleep(interval)
    return False


class SshSession:
    """Persistent SSH connection to one host via OpenSSH ControlMaster.

    Use as a context manager. The master is opened by running a no-op remote
    command during __enter__; this is where interactive prompts (password,
    host key acceptance) happen. Subsequent `run()` calls reuse the cached
    connection.

    Example:
        with SshSession("rescue.example.com", "rescue") as ssh:
            ssh.run("uname -a")
            ssh.run("cat", input_=b"hello")
            ssh.run("/bin/bash", tty=True)  # interactive shell
    """

    def __init__(self, host: str, stage: str, user: str = "root"):
        """
        host  : Name or address of the machine.
        stage : `rescue` or `server`; names the host key to expect.
        user  : Remote account.
        """
        self.host = host
        self.stage = stage
        self.user = user
        self._tmpdir: str | None = None
        self._sock: str | None = None

    def _ssh(self, *options: str) -> list[str]:
        return [
            "ssh",
            "-o", f"ControlPath={self._sock}",
            *host_key_options(self.host, self.stage, "ask"),
            *options,
        ]

    # ---- context management -------------------------------------------------

    def __enter__(self) -> "SshSession":
        self._tmpdir = tempfile.mkdtemp(prefix="hal-ssh-")
        self._sock = os.path.join(self._tmpdir, "ctl")
        if self.stage == "rescue":
            remove_stale_known_hosts(self.host)
        # Open the master with a quick no-op. Auth (and any TTY prompts) happen
        # right here. After this returns, the socket at self._sock is live and
        # follow-up ssh invocations reusing it skip auth entirely.
        cmd = self._ssh(
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=10m",
            "-o", "ServerAliveInterval=30",
            f"{self.user}@{self.host}",
            "true",
        )
        subprocess.run(cmd, check=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._sock and os.path.exists(self._sock):
            subprocess.run(
                self._ssh("-O", "exit", f"{self.user}@{self.host}"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if self._tmpdir and os.path.isdir(self._tmpdir):
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    # ---- remote execution ---------------------------------------------------

    def run(
        self,
        remote_cmd: str,
        *,
        tty: bool = False,
        input_: bytes | None = None,
        check: bool = True,
        capture: bool = False,
    ) -> subprocess.CompletedProcess:
        """Run `remote_cmd` on the remote host over the multiplexed channel.

        remote_cmd : Shell command(s) as a single string. Newlines OK — the
                     remote shell parses them as multiple statements.
        tty        : Allocate a remote pseudo-tty (needed for interactive
                     tools like `bash` or things using /dev/tty).
        input_     : Bytes to feed to the remote command's stdin. Mutually
                     exclusive with tty (no terminal if stdin is a pipe).
        check      : Raise CalledProcessError on non-zero exit.
        capture    : Capture stdout/stderr in the returned CompletedProcess
                     instead of inheriting the parent's.
        """
        if tty and input_ is not None:
            raise ValueError("tty=True is incompatible with feeding stdin via input_")
        cmd = self._ssh()
        if tty:
            cmd += ["-t"]
        cmd += [f"{self.user}@{self.host}", remote_cmd]
        kwargs: dict = {"check": check}
        if input_ is not None:
            kwargs["input"] = input_
        if capture:
            kwargs["capture_output"] = True
        return subprocess.run(cmd, **kwargs)
