import importlib
import io
import os
import socket
import threading
import unittest
from unittest.mock import patch

import paramiko

TEST_WEBHOOK_TOKEN = "test-only-webhook-token-value-not-a-secret"

ENV = {
    "WEBHOOK_TOKEN": TEST_WEBHOOK_TOKEN,
    "WEBHOOK_UUID": "test",
    "FORTIGATE_HOST": "fortigate.test",
    "FORTIGATE_USER": "shaper",
    "FORTIGATE_PASS": "secret",
    "FORTIGATE_HOSTKEY": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFIe/cPO+W4/3cve2Bad174XMQyOuz57wr+tks3AhQYd",
}

with patch.dict(os.environ, ENV, clear=True):
    with patch("threading.Thread.start"):
        webhook = importlib.import_module("app")

AUTH = {"X-Webhook-Token": TEST_WEBHOOK_TOKEN}


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.client = webhook.app.test_client()

    def tearDown(self):
        webhook.cancel_delayed_disable()

    def test_authenticated_and_rejected_responses_are_not_cached(self):
        for headers, status in [({}, 401), ({"X-Webhook-Token": "wrong"}, 401), (AUTH, 200)]:
            with self.subTest(status=status, headers=headers):
                response = self.client.post("/webhook/test", json={"event": "unknown"}, headers=headers)
                self.assertEqual(response.status_code, status)
                self.assertTrue(response.cache_control.private)
                self.assertTrue(response.cache_control.no_store)

    def test_oversized_webhook_is_rejected_before_ssh(self):
        with patch.object(webhook, 'ssh_execute_command') as ssh:
            response = self.client.post(
                '/webhook/test',
                json={'event': 'playback_start', 'padding': 'x' * (16 * 1024)},
                headers=AUTH,
            )
            self.assertEqual(response.status_code, 413)
            self.assertTrue(response.cache_control.no_store)
            ssh.assert_not_called()

    def test_playback_start_executes_ssh_command_with_pinned_host_key(self):
        with patch.object(webhook.paramiko, "SSHClient", autospec=True) as client:
            ssh = client.return_value
            ssh.get_host_keys.return_value = paramiko.HostKeys()
            ssh.exec_command.return_value = (None, io.BytesIO(b"ok"), io.BytesIO())
            response = self.client.post("/webhook/test", json={"event": "playback_start"}, headers=AUTH)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("output", response.json)
            policy = ssh.set_missing_host_key_policy.call_args.args[0]
            self.assertIsInstance(policy, paramiko.RejectPolicy)
            self.assertIn("fortigate.test", ssh.get_host_keys.return_value)
            ssh.connect.assert_called_once()
            ssh.exec_command.assert_called_once()
            ssh.close.assert_called_once()

    def test_ssh_failure_returns_generic_error(self):
        with patch.object(webhook.paramiko, "SSHClient", autospec=True) as client:
            client.return_value.get_host_keys.return_value = paramiko.HostKeys()
            client.return_value.connect.side_effect = paramiko.SSHException("host key mismatch details")
            response = self.client.post("/webhook/test", json={"event": "playback_start"}, headers=AUTH)
            self.assertEqual(response.status_code, 500)
            self.assertNotIn("mismatch", response.get_data(as_text=True))

    def test_invalid_event_payload_is_rejected(self):
        for payload in [None, [], {"event": 5}]:
            with self.subTest(payload=payload):
                response = self.client.post("/webhook/test", json=payload, headers=AUTH)
                self.assertEqual(response.status_code, 400)

    def test_pause_events_share_a_single_cancellable_timer(self):
        with patch.object(webhook.threading, "Timer", autospec=True) as timer:
            for _ in range(3):
                response = self.client.post("/webhook/test", json={"event": "playback_pause"}, headers=AUTH)
                self.assertEqual(response.status_code, 200)
            self.assertEqual(timer.call_count, 3)
            self.assertEqual(timer.return_value.cancel.call_count, 2)
            self.assertIs(webhook.disable_timer, timer.return_value)

            with patch.object(webhook, "ssh_execute_command", return_value={"success": True}):
                self.client.post("/webhook/test", json={"event": "playback_resume"}, headers=AUTH)
            self.assertEqual(timer.return_value.cancel.call_count, 3)
            self.assertIsNone(webhook.disable_timer)

    def test_only_handled_events_refresh_inactivity_watchdog(self):
        stale = webhook.datetime(2000, 1, 1)
        webhook.last_event_time = stale
        response = self.client.post("/webhook/test", json={"event": "ping"}, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(webhook.last_event_time, stale)

        with patch.object(webhook.threading, "Timer", autospec=True):
            self.client.post("/webhook/test", json={"event": "playback_stop", "wan_streams": 0}, headers=AUTH)
        self.assertGreater(webhook.last_event_time, stale)

    def test_device_output_is_not_logged_at_info(self):
        with patch.object(webhook.paramiko, "SSHClient", autospec=True) as client:
            ssh = client.return_value
            ssh.get_host_keys.return_value = paramiko.HostKeys()
            ssh.exec_command.return_value = (None, io.BytesIO(b"secret-config"), io.BytesIO(b"secret-err"))
            with self.assertLogs(webhook.logger, level="INFO") as logs:
                webhook.ssh_execute_command("get system status")
            self.assertNotIn("secret", " ".join(logs.output))

    def test_superseded_timer_does_not_disable(self):
        with patch.object(webhook, "ssh_execute_command") as ssh_execute:
            webhook.delayed_disable("playback_stop", 0)
            ssh_execute.assert_not_called()

    def test_enable_waits_for_running_delayed_disable(self):
        disable_started, release, both_done = threading.Event(), threading.Event(), threading.Event()
        completed = []

        def fake_ssh(command):
            kind = "disable" if "status disable" in command else "enable"
            if kind == "disable":
                disable_started.set()
                release.wait(5)
            completed.append(kind)
            if len(completed) == 2:
                both_done.set()
            return {"success": True}

        with patch.object(webhook, "ssh_execute_command", side_effect=fake_ssh), \
                patch.object(webhook, "DISABLE_DELAY_SECONDS", 0):
            self.client.post("/webhook/test", json={"event": "playback_pause"}, headers=AUTH)
            self.assertTrue(disable_started.wait(5))
            # The disable is on its way to the firewall when playback resumes
            resume = threading.Thread(
                target=webhook.app.test_client().post,
                args=("/webhook/test",),
                kwargs={"json": {"event": "playback_resume"}, "headers": AUTH},
            )
            resume.start()
            resume.join(0.5)
            release.set()
            resume.join(5)
            self.assertTrue(both_done.wait(5))
        self.assertEqual(completed, ["disable", "enable"])

    def test_hung_ssh_command_times_out_and_releases_the_command_lock(self):
        for hang in ["exec_command", "read"]:
            with self.subTest(hang=hang), patch.object(webhook.paramiko, "SSHClient", autospec=True) as client:
                ssh = client.return_value
                ssh.get_host_keys.return_value = paramiko.HostKeys()
                if hang == "exec_command":
                    ssh.exec_command.side_effect = socket.timeout("timed out")
                else:
                    stdout = unittest.mock.Mock()
                    stdout.read.side_effect = socket.timeout("timed out")
                    ssh.exec_command.return_value = (None, stdout, io.BytesIO())
                response = self.client.post("/webhook/test", json={"event": "playback_start"}, headers=AUTH)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(ssh.exec_command.call_args.kwargs["timeout"], webhook.SSH_COMMAND_TIMEOUT)
                ssh.close.assert_called_once()
                self.assertFalse(webhook.command_lock.locked())

    def test_inactivity_disable_is_skipped_after_a_concurrent_event(self):
        webhook.last_event_time = webhook.datetime(2000, 1, 1)

        def run():
            try:
                webhook.check_inactivity()
            except StopIteration:
                pass

        with patch.object(webhook, "ssh_execute_command", return_value={"success": True}) as ssh_execute, \
                patch.object(webhook.time, "sleep", side_effect=[None, StopIteration]):
            with webhook.command_lock:  # An enable event is being applied right now
                checker = threading.Thread(target=run)
                checker.start()
                checker.join(0.5)
                webhook.last_event_time = webhook.datetime.now()
            checker.join(5)
            ssh_execute.assert_not_called()


class ConfigTests(unittest.TestCase):
    def test_short_webhook_token_fails_startup_without_logging_the_value(self):
        token = 'test-short-credential'
        try:
            with patch.dict(os.environ, {**ENV, 'WEBHOOK_TOKEN': token}, clear=True):
                with self.assertRaisesRegex(ValueError, 'at least 32 characters') as raised:
                    importlib.reload(webhook)
                self.assertNotIn(token, str(raised.exception))
        finally:
            with patch.dict(os.environ, ENV, clear=True), patch('threading.Thread.start'):
                importlib.reload(webhook)

    def test_missing_fortigate_settings_fail_closed(self):
        for name in ["FORTIGATE_HOST", "FORTIGATE_USER", "FORTIGATE_PASS", "FORTIGATE_HOSTKEY"]:
            env = {k: v for k, v in ENV.items() if k != name}
            with self.subTest(missing=name), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    with patch("threading.Thread.start"):
                        importlib.reload(webhook)
        with patch.dict(os.environ, {**ENV, "FORTIGATE_HOSTKEY": "ssh-ed25519 not-a-key"}, clear=True):
            with self.assertRaises(ValueError), patch("threading.Thread.start"):
                importlib.reload(webhook)
        with patch.dict(os.environ, ENV, clear=True), patch("threading.Thread.start"):
            importlib.reload(webhook)

    def test_known_hosts_file_variable_is_used_as_a_path(self):
        env = {k: v for k, v in ENV.items() if k != "FORTIGATE_HOSTKEY"}
        env["FORTIGATE_KNOWN_HOSTS_FILE"] = os.path.join(os.path.dirname(__file__), "missing_known_hosts")
        try:
            with patch.dict(os.environ, env, clear=True), patch("threading.Thread.start"):
                importlib.reload(webhook)
                self.assertEqual(webhook.FORTIGATE_KNOWN_HOSTS, env["FORTIGATE_KNOWN_HOSTS_FILE"])
        finally:
            with patch.dict(os.environ, ENV, clear=True), patch("threading.Thread.start"):
                importlib.reload(webhook)


if __name__ == "__main__":
    unittest.main()
