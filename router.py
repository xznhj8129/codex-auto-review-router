"""
Usage:
    python3 router.py router.ini
"""

import argparse
import concurrent.futures
import configparser
import http.client
import json
import select
import shlex
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


BUFFER_SIZE = 64 * 1024
CLIENT_POLL_SECONDS = 0.25
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
LOCAL_SECRET_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
}


class ReviewRouterHandler(BaseHTTPRequestHandler):
    server_version = "CodexAutoReviewRouter/1"

    def log_message(self, message, *args):
        return

    def _client_disconnected(self):
        readable, _, _ = select.select([self.connection], [], [], 0)
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except ConnectionResetError:
            return True

    def do_GET(self):
        if self.path == "/health":
            body = json.dumps(
                {
                    "status": "ok",
                    "local_model": self.server.local_model,
                    "local_base_url": self.server.local_url.geturl(),
                    "upstream_base_url": self.server.upstream_url.geturl(),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_error(
                426,
                f"websocket upgrade is unsupported for path={self.path}; "
                "configure supports_websockets=false",
            )
            return
        self._proxy()

    def do_POST(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_PATCH(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()

    def do_OPTIONS(self):
        self._proxy()

    def do_HEAD(self):
        self._proxy()

    def _proxy(self):
        content_length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(content_length)
        route_local = False

        request_path = urlsplit(self.path).path
        if self.command == "POST" and request_path == self.server.responses_path:
            payload = json.loads(body)
            route_local = payload["model"] == self.server.review_model
            if route_local:
                payload["model"] = self.server.local_model
                instruction_parts = [payload.get("instructions", "")]
                normalized_input = []
                review_request_parts = []
                for item in payload["input"]:
                    if item.get("role") in {"developer", "system"}:
                        for content in item["content"]:
                            instruction_parts.append(content["text"])
                    else:
                        normalized_input.append(item)
                        if item.get("role") == "user":
                            for content in item["content"]:
                                review_request_parts.append(content["text"])
                payload["instructions"] = "\n\n".join(
                    part for part in instruction_parts if part
                )
                payload["input"] = normalized_input
                output_format = payload.get("text", {}).get("format")
                if output_format and output_format["type"] == "json_schema":
                    payload["json_schema"] = output_format["schema"]
                    payload["chat_template_kwargs"] = {"enable_thinking": False}
                body = json.dumps(payload, separators=(",", ":")).encode()
                review_request = "\n".join(review_request_parts)
                planned_action_start = review_request.rindex(
                    "Planned action JSON:\n\n"
                ) + len("Planned action JSON:\n\n")
                planned_action_end = review_request.index(
                    "\n\n>>> APPROVAL REQUEST END", planned_action_start
                )
                planned_action = json.loads(
                    review_request[planned_action_start:planned_action_end]
                )
                approval_command = shlex.join(planned_action["command"])

        target = self.server.local_url if route_local else self.server.upstream_url
        incoming = urlsplit(self.path)
        if not incoming.path.startswith(self.server.incoming_prefix):
            raise ValueError(
                f"request path {incoming.path!r} does not start with "
                f"incoming_prefix {self.server.incoming_prefix!r}"
            )
        suffix = incoming.path[len(self.server.incoming_prefix) :]
        target_path = f"{target.path.rstrip('/')}/{suffix.lstrip('/')}"
        if incoming.query:
            target_path = f"{target_path}?{incoming.query}"

        headers = {}
        for name, value in self.headers.items():
            lower_name = name.lower()
            if lower_name in HOP_BY_HOP_HEADERS or lower_name in {"host", "content-length"}:
                continue
            if route_local and (
                lower_name in LOCAL_SECRET_HEADERS or lower_name.startswith("x-openai-")
            ):
                continue
            headers[name] = value
        if body:
            headers["Content-Length"] = str(len(body))

        connection_class = (
            http.client.HTTPSConnection
            if target.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_class(target.hostname, target.port, timeout=self.server.timeout)
        local_review_locked = False
        local_response_reader = None
        outbound_socket = None

        try:
            if route_local:
                while not local_review_locked:
                    local_review_locked = self.server.local_review_lock.acquire(
                        timeout=CLIENT_POLL_SECONDS
                    )
                    if not local_review_locked and self._client_disconnected():
                        return
                print(f"\nREQUEST: {approval_command}", file=sys.stderr)

            connection.request(self.command, target_path, body=body or None, headers=headers)
            outbound_socket = connection.sock
            if route_local:
                while True:
                    readable, _, _ = select.select(
                        [self.connection, connection.sock],
                        [],
                        [],
                        CLIENT_POLL_SECONDS,
                    )
                    if self.connection in readable and self._client_disconnected():
                        return
                    if connection.sock in readable:
                        break
            response = connection.getresponse()
            response_content_type = response.getheader("Content-Type", "")
            try:
                self.send_response(response.status, response.reason)
                for name, value in response.getheaders():
                    if name.lower() not in HOP_BY_HOP_HEADERS:
                        self.send_header(name, value)
                self.end_headers()
            except BrokenPipeError:
                return

            if self.command != "HEAD":
                review_response_body = bytearray()
                if route_local:
                    local_response_reader = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1
                    )
                    response_read = local_response_reader.submit(response.read)
                    while not response_read.done():
                        if self._client_disconnected():
                            outbound_socket.shutdown(socket.SHUT_RDWR)
                            return
                        concurrent.futures.wait(
                            [response_read], timeout=CLIENT_POLL_SECONDS
                        )
                    review_response_body.extend(response_read.result())
                    try:
                        self.wfile.write(review_response_body)
                        self.wfile.flush()
                    except BrokenPipeError:
                        return
                else:
                    while chunk := response.read(BUFFER_SIZE):
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except BrokenPipeError:
                            return
                if route_local:
                    if response_content_type.startswith("text/event-stream"):
                        review_events = [
                            json.loads(line[6:])
                            for line in review_response_body.decode().splitlines()
                            if line.startswith("data: ")
                        ]
                        review_text = [
                            event["text"]
                            for event in review_events
                            if event["type"] == "response.output_text.done"
                        ][0]
                    else:
                        review_response = json.loads(review_response_body)
                        review_text = review_response["output"][0]["content"][0]["text"]
                    print(
                        f"DECISION: "
                        f"{json.dumps(json.loads(review_text), separators=(',', ':'))}\n",
                        file=sys.stderr,
                    )
        finally:
            connection.close()
            if outbound_socket:
                outbound_socket.close()
            if local_response_reader:
                local_response_reader.shutdown(wait=False, cancel_futures=True)
            if local_review_locked:
                self.server.local_review_lock.release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Route Codex approval auto-review calls to a local llama-server."
    )
    parser.add_argument("config", help="INI configuration file")
    args = parser.parse_args()

    config = configparser.ConfigParser()
    with open(args.config, encoding="utf-8") as config_file:
        config.read_file(config_file)

    listen_host = config["server"]["listen_host"]
    listen_port = config["server"].getint("listen_port")
    timeout = config["server"].getfloat("timeout_seconds")
    incoming_prefix = config["router"]["incoming_prefix"]
    responses_path = config["router"]["responses_path"]
    review_model = config["router"]["review_model"]
    local_model = config["local"]["model"]
    local_url = urlsplit(config["local"]["base_url"])
    upstream_url = urlsplit(config["upstream"]["base_url"])

    server = ThreadingHTTPServer((listen_host, listen_port), ReviewRouterHandler)
    server.timeout = timeout
    server.incoming_prefix = incoming_prefix
    server.responses_path = responses_path
    server.review_model = review_model
    server.local_model = local_model
    server.local_url = local_url
    server.upstream_url = upstream_url
    server.local_review_lock = threading.Lock()

    print(
        f"listen=http://{listen_host}:{listen_port} review_model={review_model} "
        f"local_model={local_model} local_base_url={local_url.geturl()} "
        f"upstream_base_url={upstream_url.geturl()}",
        file=sys.stderr,
    )
    server.serve_forever()
