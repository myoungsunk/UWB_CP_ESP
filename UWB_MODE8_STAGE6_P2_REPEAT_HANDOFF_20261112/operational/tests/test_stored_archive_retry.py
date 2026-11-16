"""Loopback reproductions of the G8 archive transfer interruptions."""

from contextlib import contextmanager
import hashlib
import hmac
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_archive import CUSTODY_KEY, KEY, VERSION, archive, parse
import ops_session
from ops_client import OperationalClient, RetryableTransportError, TransportError


def damage_body(payload):
    return payload[:100] + bytes([payload[100] ^ 1]) + payload[101:]


class ArchiveServer(threading.Thread):
    """Serve one authenticated connection per scripted transfer attempt."""

    def __init__(self, *attempts):
        super().__init__(daemon=True)
        self.attempts = attempts
        self.commands = []
        self.error = None
        self.archive = archive(count=32, version=VERSION)
        doc = parse(self.archive)
        self.status = {
            "phase": "STORED", "file": True, "boot": 12345,
            "session": doc["session"], "file_session": doc["session"],
            "file_boot": 12345, "file_count": doc["count"],
            "file_crc": doc["crc32"], "file_acked": False,
            "start_ack_session": doc["session"], "drained": True,
            "hw_ok": True, "fault_latched": False, "failure": "", "period_miss": 0,
        }
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(3)
        self.port = self.listener.getsockname()[1]

    def run(self):
        try:
            with self.listener:
                for nonce, action in enumerate(self.attempts, start=1):
                    connection, _ = self.listener.accept()
                    with connection, connection.makefile("rb") as stream:
                        connection.settimeout(3)
                        self.serve(connection, stream, nonce, action)
        except Exception as error:
            self.error = error

    def serve(self, connection, stream, nonce, action):
        nonce_hex, boot_hex = f"{nonce:08X}", f"{self.status['boot']:08X}"
        connection.sendall(f"CHALLENGE {nonce_hex} {boot_hex}\n".encode())
        mac = hmac.new(KEY, f"MODE8:{nonce_hex}:{boot_hex}".encode(), hashlib.sha256).hexdigest()
        if stream.readline() != f"AUTH {mac}\n".encode():
            raise AssertionError("Invalid archive connection authentication")
        connection.sendall(b"AUTH_OK\n")
        commands = []
        self.commands.append(commands)
        command = stream.readline().decode().strip()
        commands.append(command)
        if command != "STATUS":
            raise AssertionError(f"Expected STATUS, received {command!r}")
        status = dict(self.status)
        if action == "changed_session":
            status["file_session"] += 1
        connection.sendall((json.dumps(status) + "\n").encode())

        command = stream.readline().decode().strip()
        if not command:
            return
        commands.append(command)
        if command != "GET":
            raise AssertionError(f"Expected GET, received {command!r}")
        if action != "stall_before_data":
            payload = self.archive
            if action in ("stall_after_partial", "stall_after_changed_partial"):
                payload = payload[:32768]
            if action in ("corrupt_body", "stall_after_changed_partial"):
                payload = damage_body(payload)
            header = f"DATA {status['file_session']} {len(self.archive)} {status['file_crc']}\n"
            end = b"END\n" if len(payload) == len(self.archive) else b""
            connection.sendall(header.encode() + payload + end)

        # A stalled connection stays open until the client times out and closes it.
        for line in stream:
            commands.append(line.decode().strip())
            raise AssertionError("Archive retrieval sent an unexpected custody or RF command")


class StoredArchiveRetryTests(unittest.TestCase):
    @contextmanager
    def transfer(self, *attempts):
        server = ArchiveServer(*attempts)
        server.start()
        self.addCleanup(server.join, 4)
        self.assertEqual(len(server.archive), 54432)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "anchor_archive.bin"
            log = []

            def fast_client(*args, **kwargs):
                return OperationalClient(*args, **{**kwargs, "timeout": 0.35})

            with (patch.object(ops_session, "OperationalClient", side_effect=fast_client) as client,
                  patch.object(ops_session.time, "sleep")):
                transfer = ops_session.open_stored_archive(
                    "127.0.0.1", KEY, server.port, CUSTODY_KEY, destination, server.status, log
                )
                yield server, destination, log, transfer
                self.assertEqual(client.call_count, len(attempts))
                self.assertTrue(all(call.kwargs["archive_mss"] == 536
                                    for call in client.call_args_list))
            server.join(4)
            self.assertFalse(server.is_alive())
            self.assertIsNone(server.error)

    def test_stop08_stall_before_data_uses_fresh_authenticated_connection(self):
        with self.transfer("stall_before_data", "complete") as (server, path, log, transfer):
            with transfer as (_, doc):
                self.assertEqual(doc, parse(server.archive))
                self.assertEqual(path.read_bytes(), server.archive)
                self.assertEqual(list(path.parent.glob("*.partial")), [])
            self.assertEqual([attempt["phase"] for attempt in log], ["data_header", "complete"])
            self.assertEqual(log[0]["partials"], [])
            self.assertEqual(log[1]["validated_partial_count"], 0)
            self.assertEqual(server.commands, [["STATUS", "GET"], ["STATUS", "GET"]])

    def test_stop07_32768_byte_stall_preserves_exact_prefix_of_recovered_archive(self):
        with self.transfer("stall_after_partial", "complete") as (server, path, log, transfer):
            with transfer as (_, doc):
                self.assertEqual(doc["count"], 32)
                self.assertEqual(path.read_bytes(), server.archive)
                partial, = path.parent.glob("*.partial")
                self.assertEqual(partial.read_bytes(), server.archive[:32768])
            self.assertEqual([attempt["phase"] for attempt in log], ["data_body", "complete"])
            self.assertEqual(log[0]["received_bytes"], 32768)
            self.assertEqual(log[0]["partials"], [{
                "name": partial.name, "bytes": 32768,
                "sha256": hashlib.sha256(partial.read_bytes()).hexdigest(),
            }])
            self.assertEqual(log[1]["validated_partial_count"], 1)
            self.assertEqual(server.commands, [["STATUS", "GET"], ["STATUS", "GET"]])

    def test_identity_change_blocks_get_on_retry(self):
        with self.transfer("stall_before_data", "changed_session") as (server, path, _, transfer):
            with self.assertRaises(TransportError), transfer:
                self.fail("A different stored session must never be returned")
            self.assertFalse(path.exists())
            self.assertEqual(server.commands, [["STATUS", "GET"], ["STATUS"]])

    def test_integrity_failure_stops_on_first_attempt(self):
        with self.transfer("corrupt_body") as (server, path, _, transfer):
            with self.assertRaises(TransportError), transfer:
                self.fail("A corrupt archive must never be returned")
            self.assertFalse(path.exists())
            self.assertEqual(server.commands, [["STATUS", "GET"]])

    def test_retry_mismatch_with_preserved_prefix_blocks_publish(self):
        with self.transfer("stall_after_changed_partial", "complete") as (server, path, _, transfer):
            with self.assertRaises(TransportError), transfer:
                self.fail("A retry must not replace bytes already received in the same session")
            self.assertFalse(path.exists())
            retained = [evidence.read_bytes() for evidence in path.parent.glob("*.partial")]
            self.assertIn(damage_body(server.archive[:32768]), retained)
            self.assertEqual(server.commands, [["STATUS", "GET"], ["STATUS", "GET"]])

    def test_exhausted_transfer_stops_after_six_connections(self):
        with self.transfer(*(["stall_before_data"] * 6)) as (server, path, log, transfer):
            with self.assertRaises(TransportError), transfer:
                self.fail("An exhausted retrieval must never return an archive")
            self.assertFalse(path.exists())
            self.assertEqual([row["retry_wait_s"] for row in log], [0, 1, 3, 8, 15, 30])
            self.assertEqual(server.commands, [["STATUS", "GET"]] * 6)

    def test_retryable_error_after_handoff_does_not_restart_get(self):
        with self.transfer("complete") as (server, path, log, transfer):
            with self.assertRaisesRegex(RetryableTransportError, "ACKFILE reply timeout"):
                with transfer:
                    raise RetryableTransportError("Injected ACKFILE reply timeout")
            self.assertEqual(path.read_bytes(), server.archive)
            self.assertEqual([attempt["phase"] for attempt in log], ["complete"])
            self.assertEqual(server.commands, [["STATUS", "GET"]])


if __name__ == "__main__":
    unittest.main()
