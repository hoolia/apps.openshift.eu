"""Behaviour of charts/opencode-agent/files/serve.sh: the workspace lock and its handover.

Two "pods" are two serve.sh processes on one lock file, each serving a stand-in OpenCode
(python3 -m http.server). Needs flock (util-linux) and a POSIX sh.
"""
import os
import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVE = ROOT / "charts/opencode-agent/files/serve.sh"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def until(check, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


class ServeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            proc.stderr.close()
        self.tmp.cleanup()

    def pod(self, name, port):
        env = {**os.environ, "OPENCODE_POD": name, "OPENCODE_LOCK": str(self.dir / "lock"),
               "OPENCODE_HANDOVER": str(self.dir / "handover"), "OPENCODE_BACKUP_DB": "/dev/null",
               "HANDOVER_FRESH_SECONDS": "4", "HANDOVER_ASK_SECONDS": "1", "HANDOVER_CHECK_SECONDS": "1",
               "HANDOVER_WAIT_SECONDS": "2", "OPENCODE_UNANSWERED": str(self.dir / f"unanswered-{name}")}
        proc = subprocess.Popen(["sh", str(SERVE), sys.executable, "-m", "http.server", "--bind", "127.0.0.1",
                                 str(port)], cwd=self.dir, env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True)
        self.procs.append(proc)
        return proc

    def test_a_single_pod_serves_at_once(self):
        port = free_port()
        self.pod("a", port)
        self.assertTrue(until(lambda: listening(port)))
        self.assertFalse((self.dir / "handover").exists())

    def test_the_new_pod_takes_over_and_the_old_one_idles(self):
        old_port, new_port = free_port(), free_port()
        old = self.pod("old", old_port)
        self.assertTrue(until(lambda: listening(old_port)))
        new = self.pod("new", new_port)
        # the new pod serves while the old pod still runs, without its OpenCode
        self.assertTrue(until(lambda: listening(new_port)))
        self.assertFalse(listening(old_port))
        self.assertIsNone(old.poll())
        self.assertIsNone(new.poll())
        self.assertFalse((self.dir / "handover").exists())
        # the rollout stops the old pod; the new one keeps serving
        old.send_signal(signal.SIGTERM)
        self.assertEqual(old.wait(timeout=5), 0)
        time.sleep(1.5)
        self.assertTrue(listening(new_port))
        self.assertIn(b"handing the workspace to new", old.stderr.read())

    def test_a_pod_that_handed_over_restarts_when_nobody_took_the_lock(self):
        old_port, new_port = free_port(), free_port()
        old = self.pod("old", old_port)
        self.assertTrue(until(lambda: listening(old_port)))
        new = self.pod("new", new_port)
        self.assertTrue(until(lambda: listening(new_port)))
        # the new pod is gone (a rollout undone): the lock stays free
        os.killpg(new.pid, signal.SIGKILL)
        new.wait()
        self.assertTrue(until(lambda: old.poll() is not None, timeout=15))
        self.assertEqual(old.returncode, 1)

    def test_a_pod_whose_takeover_failed_is_not_handed_the_workspace_again(self):
        old_port, new_port = free_port(), free_port()
        old = self.pod("old", old_port)
        self.assertTrue(until(lambda: listening(old_port)))
        new = self.pod("new", new_port)
        self.assertTrue(until(lambda: listening(new_port)))
        # the new revision dies; the old pod takes the workspace back after its restart
        os.killpg(new.pid, signal.SIGKILL)
        new.wait()
        self.assertTrue(until(lambda: old.poll() is not None, timeout=15))
        old = self.pod("old", old_port)
        self.assertTrue(until(lambda: listening(old_port)))
        # the same pod asks again (its container restarted): the old pod keeps serving
        again = self.pod("new", new_port)
        self.assertTrue(until(lambda: (self.dir / "unanswered-new").exists(), timeout=6))
        self.assertTrue(listening(old_port))
        self.assertFalse(listening(new_port))
        self.assertIsNone(old.poll())
        self.assertIsNone(again.poll())

    def test_a_stop_while_waiting_ends_the_request(self):
        old_port, new_port = free_port(), free_port()
        old = self.pod("old", old_port)
        self.assertTrue(until(lambda: listening(old_port)))
        lock = self.dir / "lock"
        # hold the lock outside serve.sh, so that the new pod keeps waiting
        os.killpg(old.pid, signal.SIGTERM)
        old.wait()
        holder = subprocess.Popen(["flock", "-x", str(lock), "sleep", "60"], start_new_session=True,
                                  stderr=subprocess.PIPE)
        self.procs.append(holder)
        time.sleep(0.3)
        new = self.pod("new", new_port)
        self.assertTrue(until(lambda: (self.dir / "handover").exists()))
        new.send_signal(signal.SIGTERM)
        self.assertEqual(new.wait(timeout=5), 0)
        # no more requests once the pod is stopped
        before = (self.dir / "handover").stat().st_mtime
        time.sleep(2.5)
        self.assertEqual((self.dir / "handover").stat().st_mtime, before)

    def test_a_holder_that_never_hands_over_does_not_block_the_rollout(self):
        # a pod of chart 0.13 holds the lock with plain flock and ignores the request
        lock = self.dir / "lock"
        legacy = subprocess.Popen(["flock", "-x", str(lock), "sleep", "60"], start_new_session=True,
                                  stderr=subprocess.PIPE)
        self.procs.append(legacy)
        self.assertTrue(until(lambda: lock.exists()))
        time.sleep(0.3)
        port = free_port()
        new = self.pod("new", port)
        marker = self.dir / "unanswered-new"
        # after the wait the probe passes while the pod waits, so the rollout stops the holder
        self.assertTrue(until(lambda: marker.exists(), timeout=6))
        self.assertFalse(listening(port))
        os.killpg(legacy.pid, signal.SIGTERM)
        self.assertTrue(until(lambda: listening(port)))
        self.assertFalse(marker.exists())
        self.assertIsNone(new.poll())

    def test_a_stale_request_is_not_followed(self):
        port = free_port()
        handover = self.dir / "handover"
        handover.write_text("gone\n")
        past = time.time() - 60
        os.utime(handover, (past, past))
        pod = self.pod("a", port)
        self.assertTrue(until(lambda: listening(port)))
        time.sleep(3)
        self.assertTrue(listening(port))
        self.assertIsNone(pod.poll())

    def test_opencode_stops_with_the_pod(self):
        port = free_port()
        pod = self.pod("a", port)
        self.assertTrue(until(lambda: listening(port)))
        pod.send_signal(signal.SIGTERM)
        self.assertEqual(pod.wait(timeout=5), 0)
        self.assertTrue(until(lambda: not listening(port)))


if __name__ == "__main__":
    unittest.main()
