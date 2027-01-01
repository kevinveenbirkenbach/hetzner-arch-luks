import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hetzner_arch_luks import cli, remote, ssh

RSA = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAAgQC7"
ED25519 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGPnBqXkGmTzT0eZbGc0sO6n1xq9d0b0v7m1Yw3Wm2aB"


class Recorder:
    """
    outputs : Maps a remote command to the bytes it prints.
    """

    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []
        self.inputs = []
        self.failing = None
        self.genuine = subprocess.run

    def __call__(self, cmd, **kwargs):
        if cmd[0] == "ssh-keygen":
            return self.genuine(cmd, **kwargs)
        self.calls.append(cmd)
        self.inputs.append(kwargs.get("input"))
        if cmd[-1] == self.failing:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=self.outputs.get(cmd[-1], b""), stderr=b"")

    def options(self, index):
        cmd = self.calls[index]
        pairs = [cmd[at + 1].split("=", 1) for at, word in enumerate(cmd) if word == "-o"]
        return dict(pairs)


class HostKeyCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.known = Path(folder.name) / "config" / "known_hosts"
        self.recorder = Recorder({"cat /etc/ssh/ssh_host_*_key.pub": f"{RSA} root@new\n{ED25519} root@new\n".encode()})
        for patch in (
            mock.patch.object(ssh, "KNOWN_HOSTS", self.known, create=True),
            mock.patch.object(subprocess, "run", self.recorder),
            mock.patch.object(remote, "_wait_rescue", lambda host: None),
            mock.patch.object(remote, "_prompt_passphrase", lambda host, **options: "correct horse"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_known(self, *lines):
        self.known.parent.mkdir(parents=True, exist_ok=True)
        self.known.write_text("".join(f"{line}\n" for line in lines))

    def names(self):
        return [line.split()[0] for line in self.known.read_text().splitlines()]


class UnlockTest(HostKeyCase):
    def test_unlock_asks_for_the_recorded_key_of_the_server(self):
        self.assertEqual(remote.unlock("host"), 0)
        options = self.recorder.options(0)
        self.assertEqual(options["StrictHostKeyChecking"], "yes")
        self.assertEqual(options["UserKnownHostsFile"], str(self.known))
        self.assertEqual(options["HostKeyAlias"], "server-host")
        self.assertEqual(options["VerifyHostKeyDNS"], "no")

    def test_unlock_opens_a_connection_of_its_own(self):
        remote.unlock("host")
        self.assertEqual(self.recorder.options(0)["ControlPath"], "none")

    def test_unlock_sends_the_passphrase_on_stdin_only(self):
        remote.unlock("host")
        self.assertEqual(self.recorder.inputs, [b"correct horse\n"])
        self.assertNotIn("correct horse", " ".join(self.recorder.calls[0]))


class SessionTest(HostKeyCase):
    def test_every_call_of_a_session_asks_for_the_key_of_its_stage(self):
        for connect, stage in ((remote.connect_rescue, "rescue"), (remote.connect_server, "server")):
            with self.subTest(stage=stage):
                self.recorder.calls.clear()
                connect("Host", command=["true"])
                self.assertGreaterEqual(len(self.recorder.calls), 2)
                for index in range(len(self.recorder.calls)):
                    options = self.recorder.options(index)
                    self.assertEqual(options["StrictHostKeyChecking"], "ask")
                    self.assertEqual(options["UserKnownHostsFile"], str(self.known))
                    self.assertEqual(options["HostKeyAlias"], f"{stage}-host")

    def test_only_a_rescue_session_drops_a_key_and_only_the_one_of_the_rescue_system(self):
        lines = (f"rescue-host {RSA}", f"server-host {RSA}", f"rescue-other {RSA}")
        self.write_known(*lines)
        remote.connect_server("host", command=["true"])
        self.assertEqual(self.names(), ["rescue-host", "server-host", "rescue-other"])
        remote.connect_rescue("host", command=["true"])
        self.assertEqual(self.names(), ["server-host", "rescue-other"])


class RecordTest(HostKeyCase):
    def test_setup_dropbear_records_the_new_keys_and_then_has_sshd_use_them(self):
        self.write_known(f"server-host {ED25519[:-4]}OLD=", f"server-other {RSA}")
        remote.setup_dropbear("host")
        self.assertEqual(
            self.known.read_text().splitlines(),
            [f"server-other {RSA}", f"server-host {RSA}", f"server-host {ED25519}"],
        )
        commands = [call[-1] for call in self.recorder.calls]
        self.assertEqual(
            commands[1:4],
            ["bash -s", "cat /etc/ssh/ssh_host_*_key.pub", "systemctl reload sshd"],
        )

    def test_a_failed_reload_keeps_the_old_key_beside_the_new_ones(self):
        old = f"server-host {ED25519[:-4]}OLD="
        self.write_known(old)
        self.recorder.failing = "systemctl reload sshd"
        with self.assertRaises(subprocess.CalledProcessError):
            remote.setup_dropbear("host")
        self.assertEqual(
            self.known.read_text().splitlines(),
            [old, f"server-host {RSA}", f"server-host {ED25519}"],
        )

    def test_record_key_reads_the_keys_and_changes_nothing_on_the_server(self):
        self.assertEqual(cli.main(["record-key", "host"]), 0)
        self.assertEqual(self.names(), ["server-host", "server-host"])
        self.assertEqual(
            [call[-1] for call in self.recorder.calls],
            ["true", "cat /etc/ssh/ssh_host_*_key.pub"],
        )

    def test_an_answer_without_a_key_keeps_the_recorded_keys(self):
        self.write_known(f"server-host {RSA}")
        for answer in ("\n", "Welcome\n", "Welcome to host\n"):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                ssh.record_host_keys("host", "server", answer)
        self.assertEqual(self.names(), ["server-host"])

    def test_only_the_keys_of_an_answer_are_recorded(self):
        self.assertEqual(ssh.record_host_keys("host", "server", f"Welcome\n{RSA} root@new\n"), 1)
        self.assertEqual(self.known.read_text(), f"server-host {RSA}\n")


if __name__ == "__main__":
    unittest.main()
