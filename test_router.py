import concurrent.futures
import contextlib
import http.client
import io
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from router import ReviewRouterHandler


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        content_length = int(self.headers["Content-Length"])
        request_body = json.loads(self.rfile.read(content_length))
        self.server.requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": request_body,
            }
        )
        self.server.request_started.set()
        if request_body.get("wait_for_disconnect"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            self.server.response_started.set()
            try:
                while self.connection.recv(1):
                    pass
            except ConnectionResetError:
                pass
            self.server.disconnected.set()
            return
        if request_body.get("hold_response"):
            self.server.release_response.wait()
        review_text = '{"outcome":"allow","risk_level":"low"}'
        if request_body.get("stream"):
            body = (
                "event: response.output_text.done\n"
                f'data: {{"type":"response.output_text.done",'
                f'"text":{json.dumps(review_text)}}}\n\n'
            ).encode()
            content_type = "text/event-stream"
        else:
            body = json.dumps(
                {
                    "output": [
                        {
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": review_text,
                                }
                            ]
                        }
                    ]
                },
                separators=(",", ":"),
            ).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, message, *args):
        return


class ReviewRouterTest(unittest.TestCase):
    def setUp(self):
        self.local = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.local.requests = []
        self.local.request_started = threading.Event()
        self.local.response_started = threading.Event()
        self.local.disconnected = threading.Event()
        self.local.release_response = threading.Event()
        self.local.release_response.set()
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.upstream.requests = []
        self.upstream.request_started = threading.Event()
        self.upstream.response_started = threading.Event()
        self.upstream.disconnected = threading.Event()
        self.upstream.release_response = threading.Event()
        self.upstream.release_response.set()
        self.router = ThreadingHTTPServer(("127.0.0.1", 0), ReviewRouterHandler)
        self.router.timeout = 5
        self.router.incoming_prefix = "/v1"
        self.router.responses_path = "/v1/responses"
        self.router.review_model = "codex-auto-review"
        self.router.local_model = "ternary-bonsai-27b"
        self.router.local_review_lock = threading.Lock()
        self.router.local_url = urlsplit(
            f"http://127.0.0.1:{self.local.server_port}/v1"
        )
        self.router.upstream_url = urlsplit(
            f"http://127.0.0.1:{self.upstream.server_port}/backend-api/codex"
        )
        self.threads = []
        for server in (self.local, self.upstream, self.router):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.threads.append(thread)

    def tearDown(self):
        for server in (self.router, self.upstream, self.local):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join()

    def request(
        self,
        model,
        stream=False,
        hold_response=False,
        wait_for_disconnect=False,
        abandon=False,
    ):
        review_request = (
            "Review context that must not be logged.\n\n"
            ">>> APPROVAL REQUEST START\n\n"
            "Assess the exact planned action below.\n\n"
            "Planned action JSON:\n\n"
            '{\n  "command": ["/bin/bash", "-lc", "pwd"],\n'
            '  "tool": "exec_command"\n}'
            "\n\n>>> APPROVAL REQUEST END\n"
        )
        body = json.dumps(
            {
                "model": model,
                "stream": stream,
                "hold_response": hold_response,
                "wait_for_disconnect": wait_for_disconnect,
                "instructions": "Base reviewer instructions.",
                "input": [
                    {
                        "role": "developer",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "Session-specific reviewer instructions.",
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": review_request}],
                    },
                ],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "schema": {
                            "type": "object",
                            "properties": {"outcome": {"type": "string"}},
                            "required": ["outcome"],
                            "additionalProperties": False,
                        },
                    }
                },
            }
        ).encode()
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.router.server_port, timeout=5
        )
        connection.request(
            "POST",
            "/v1/responses",
            body=body,
            headers={
                "Authorization": "Bearer secret",
                "Cookie": "session=secret",
                "X-OpenAI-Account-ID": "account-secret",
                "Content-Type": "application/json",
            },
        )
        if abandon:
            self.assertTrue(self.local.response_started.wait(2))
            connection.close()
            return
        response = connection.getresponse()
        response.read()
        connection.close()
        self.assertEqual(response.status, 200)

    def test_auto_review_routes_locally_without_credentials(self):
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            self.request("codex-auto-review", stream=True)

        self.assertEqual(len(self.local.requests), 1)
        self.assertEqual(len(self.upstream.requests), 0)
        request = self.local.requests[0]
        self.assertEqual(request["path"], "/v1/responses")
        self.assertEqual(request["body"]["model"], "ternary-bonsai-27b")
        self.assertEqual(
            request["body"]["chat_template_kwargs"], {"enable_thinking": False}
        )
        self.assertEqual(
            request["body"]["json_schema"],
            request["body"]["text"]["format"]["schema"],
        )
        self.assertEqual(
            request["body"]["instructions"],
            "Base reviewer instructions.\n\nSession-specific reviewer instructions.",
        )
        self.assertEqual(
            [item["role"] for item in request["body"]["input"]],
            ["user"],
        )
        headers = {name.lower(): value for name, value in request["headers"].items()}
        self.assertNotIn("authorization", headers)
        self.assertNotIn("cookie", headers)
        self.assertNotIn("x-openai-account-id", headers)
        log_output = logs.getvalue()
        self.assertIn(
            "\nREQUEST: /bin/bash -lc pwd",
            log_output,
        )
        self.assertIn(
            'DECISION: {"outcome":"allow","risk_level":"low"}\n',
            log_output,
        )
        self.assertNotIn("Review context that must not be logged.", log_output)
        self.assertNotIn("Base reviewer instructions.", log_output)
        self.assertNotIn("Session-specific reviewer instructions.", log_output)

    def test_non_streaming_review_response_is_logged(self):
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            self.request("codex-auto-review")

        log_output = logs.getvalue()
        self.assertIn(
            "\nREQUEST: /bin/bash -lc pwd",
            log_output,
        )
        self.assertIn(
            'DECISION: {"outcome":"allow","risk_level":"low"}\n',
            log_output,
        )

    def test_main_model_routes_upstream_with_credentials(self):
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            self.request("gpt-5.6-sol")

        self.assertEqual(len(self.local.requests), 0)
        self.assertEqual(len(self.upstream.requests), 1)
        request = self.upstream.requests[0]
        self.assertEqual(request["path"], "/backend-api/codex/responses")
        self.assertEqual(request["body"]["model"], "gpt-5.6-sol")
        headers = {name.lower(): value for name, value in request["headers"].items()}
        self.assertEqual(headers["authorization"], "Bearer secret")
        self.assertEqual(headers["cookie"], "session=secret")
        self.assertEqual(headers["x-openai-account-id"], "account-secret")
        log_output = logs.getvalue()
        self.assertEqual(log_output, "")

    def test_local_reviews_run_one_at_a_time(self):
        self.local.request_started.clear()
        self.local.release_response.clear()
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(
                    self.request,
                    "codex-auto-review",
                    False,
                    True,
                )
                self.assertTrue(self.local.request_started.wait(2))
                second = executor.submit(
                    self.request,
                    "codex-auto-review",
                    False,
                    True,
                )
                time.sleep(0.2)
                self.assertEqual(len(self.local.requests), 1)
                self.local.release_response.set()
                first.result()
                second.result()

        self.assertEqual(len(self.local.requests), 2)

    def test_abandoned_review_closes_local_connection(self):
        self.local.request_started.clear()
        self.local.response_started.clear()
        self.local.disconnected.clear()
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            self.request(
                "codex-auto-review",
                wait_for_disconnect=True,
                abandon=True,
            )
            self.assertTrue(self.local.disconnected.wait(2))


if __name__ == "__main__":
    unittest.main()
