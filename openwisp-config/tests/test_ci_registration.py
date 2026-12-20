"""Test registration with real HTTP responses on loopback."""

import os
import re
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1] / "files/openwisp.agent"
SHELL_STUBS = """
logger() { :; }
uci() {
    if [ "$1" = set ]; then printf '%s\\n' "$2" >> "$UCI_WRITES"; fi
}
ifconfig() { :; }
get_model() { :; }
get_os() { :; }
get_system() { :; }
post_registration_hook() { :; }
env() { printf '%s\\n' "$2" >> "$EVENTS"; }
CONSISTENT_KEY=0
FETCH_COMMAND='curl -q -s --noproxy 127.0.0.1 --connect-timeout 2 --max-time 4'
"""


class RegistrationHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.wfile.write(self.server.reply)

    def log_message(self, format, *args):
        pass


class TestRegistration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        source = AGENT.read_text()
        functions = re.findall(
            r"(?ms)^(?:is_http_status|check_header|register)\(\) \{\n.*?^\}", source
        )
        self.script = "\n".join([SHELL_STUBS, *functions, "register"])

    def register(self, reply):
        with HTTPServer(("127.0.0.1", 0), RegistrationHandler) as server:
            server.reply = reply
            thread = threading.Thread(
                target=server.serve_forever,
                args=(0.02,),
            )
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/register/"
                env = {
                    "PATH": os.environ["PATH"],
                    "EVENTS": str(self.path / "events"),
                    "UCI_WRITES": str(self.path / "uci-writes"),
                    "REGISTRATION_PARAMETERS": str(self.path / "response"),
                    "REGISTRATION_HEADERS": str(self.path / "headers"),
                    "REGISTRATION_URL": url,
                }
                result = subprocess.run(
                    ["sh"],
                    input=self.script,
                    cwd=self.path,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=6,
                )
            finally:
                server.shutdown()
                thread.join(timeout=2)
        events = self.path / "events"
        return result.returncode, (
            events.read_text().splitlines() if events.exists() else []
        )

    def test_interim_response_then_proxy_503(self):
        result = self.register(
            b"HTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
        )
        self.assertEqual(result, (2, []))

    def test_interim_controller_header_is_ignored(self):
        result = self.register(
            b"HTTP/1.1 100 Continue\r\nX-Openwisp-Controller: true\r\n\r\n"
            b"HTTP/1.1 502\r\nContent-Length: 0\r\n\r\n"
        )
        self.assertEqual(result, (2, []))

    def test_controller_503_keeps_failure_event(self):
        result = self.register(
            b"HTTP/1.1 503 Service Unavailable\r\n"
            b"X-Openwisp-Controller: true\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        self.assertEqual(result, (2, ["ACTION=registration-failed"]))

    def test_interim_response_then_controller_201(self):
        body = b"uuid: example\nkey: test-value\n"
        body += b"hostname: test-router\nis-new: 1\n"
        result = self.register(
            b"HTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 201 Created\r\nx-openwisp-controller: true\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        self.assertEqual(result, (0, ["ACTION=post-registration"]))
        self.assertEqual(
            (self.path / "uci-writes").read_text().splitlines(),
            [
                "openwisp.http.uuid=example",
                "openwisp.http.key=test-value",
                "openwisp.http.shared_secret=",
            ],
        )

    def test_controller_403_keeps_terminal_exit_and_failure_event(self):
        result = self.register(
            b"HTTP/1.1 403 Forbidden\r\nX-Openwisp-Controller: true\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        self.assertEqual(result, (5, ["ACTION=registration-failed"]))

    def test_transport_failure_still_returns_retry(self):
        self.assertEqual(self.register(b""), (1, []))

    def test_proxy_200_still_fails_controller_validation(self):
        result = self.register(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(result, (4, []))


if __name__ == "__main__":
    unittest.main()
