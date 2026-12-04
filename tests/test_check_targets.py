import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from backend.check_targets import TargetError, _request, ask_target, validate_settings


TOKEN_URL = ("https://sample.aa.environment.api.powerplatform.com/powervirtualagents/"
             "botsbyschema/sample/directline/token?api-version=2022-03-01-preview")
DIRECT = "https://sample.aa.environment.api.powerplatform.com/copilotstudio/dataverse-backed/authenticated/bots/sample"
PROMPT = "What can you help me with?"


class ConnectorTests(unittest.TestCase):
    def test_validate_selected_settings_and_ignore_inactive_credentials(self):
        settings = validate_settings({"target": "langgraph", "baseUrl": "http://[::1]:8234/api/",
                                      "authMode": "none", "credential": "old", "tokenEndpoint": TOKEN_URL})
        self.assertEqual(settings, {"target": "langgraph", "baseUrl": "http://[::1]:8234/api", "authMode": "none",
                                    "protocol": "invoke", "timeoutSeconds": 60})

    def test_reject_misplaced_urls(self):
        for url in ("https://example.test/invoke", "http://example.test", "https://pw@somewhere",
                    "https://host:99999", "https://host?key=abc", "https://host\\@other",
                    "https://host#fragment", "file:///temp/target", "https://host:0"):
            with self.subTest(url=url), self.assertRaises(TargetError) as err:
                validate_settings({"target": "langgraph", "baseUrl": url})
            self.assertEqual(err.exception.field, "baseUrl")

    def test_reject_misconfigured_channel(self):
        for config in (
            {"directConnectUrl": DIRECT.replace("api.powerplatform.com", "api.powerplatform.com.example"),
             "authMode": "directConnect", "credential": "sample"},
            {"tokenEndpoint": TOKEN_URL.replace("?api-version", "?other")},
            {"directLineBaseUrl": "https://example.test/v3/directline", "authMode": "directLineToken",
             "directLineToken": "sample"},
            {"authMode": "directLineToken", "directLineToken": "a\r\nheader: injected"},
        ):
            with self.subTest(config=config), self.assertRaises(TargetError):
                validate_settings({"target": "copilot", **config})

    def test_reject_unknown_fields_and_nested_settings(self):
        base = {"target": "langgraph", "authMode": "none", "baseUrl": "http://localhost:8788"}
        for extras in ({"target": []}, {"authMode": {"value": "none"}}, {"credential": []},
                       {"timeoutSeconds": True}, {"customHeaders": {}}, {"unrecognized": "private-secret"}):
            with self.subTest(extras=extras), self.assertRaises(TargetError) as err:
                validate_settings(base | extras)
            self.assertNotIn("private-secret", str(err.exception))

    def test_wrap_invoke_real_http(self):
        received = []

        class Target(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.headers.get("Authorization"),
                                 json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                body = json.dumps({"response": "Hello", "termination_reason": "completed", "errors": []}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Target) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                settings = {"target": "langgraph", "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
                            "authMode": "bearer", "credential": "fake-secret"}
                self.assertEqual(ask_target(settings, PROMPT), "Hello")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [("/v1/invoke", "Bearer fake-secret", {"message": PROMPT})])

    def test_native_graph_messages_and_error_states(self):
        settings = {"target": "langgraph", "baseUrl": "https://aks.example.test/api", "protocol": "agentServer",
                    "authMode": "apiKey", "credential": "local-key", "assistantId": "assistant"}
        result = {"messages": [{"type": "human", "content": PROMPT}, {"type": "ai", "content": [
            {"type": "text", "text": "Good morning!"}]}]}
        with patch("backend.check_targets._json", return_value=result) as request:
            self.assertEqual(ask_target(settings, PROMPT), "Good morning!")
            args, kwargs = request.call_args
            self.assertEqual(args[:2], ("POST", "https://aks.example.test/api/runs/wait"))
            self.assertEqual(kwargs["headers"], {"X-Api-Key": "local-key"})
            self.assertEqual(kwargs["body"], {"assistant_id": "assistant",
                                             "input": {"messages": [{"role": "user", "content": PROMPT}]}})
        for result in ({"messages": [{"type": "human", "content": PROMPT}]}, {"__error__": {"error": "model"}},
                       {"__interrupt__": [{}]}, {"messages": [{"role": "assistant", "content": "local-key"}]}):
            with self.subTest(result=result), patch("backend.check_targets._json", return_value=result):
                with self.assertRaises(TargetError) as err:
                    ask_target(settings, PROMPT)
                self.assertNotIn("local-key", str(err.exception))

    def test_invoke_runtime_error(self):
        settings = {"target": "langgraph", "authMode": "none", "baseUrl": "https://aks.example.test"}
        with patch("backend.check_targets._json", return_value={"response": "failure", "termination_reason": "timeout"}):
            with self.assertRaisesRegex(TargetError, "incomplete"):
                ask_target(settings, PROMPT)

    def test_routing_uses_issuer_region_and_new_conversation_token(self):
        base = "https://europe.directline.botframework.com"
        responses = [
            {"channelUrlsById": {"directline": base + "/"}},
            {"token": "issued-token", "conversationId": "conversation"},
            {"token": "started-token", "conversationId": "conversation"},
            {"id": "message"},
            {"watermark": "1", "activities": [
                {"type": "message", "from": {"id": "bot"}, "text": "Earlier greeting"},
                {"type": "message", "id": "message", "from": {"id": "bound-user"}, "recipient": {"id": "bot"},
                 "text": PROMPT},
            ]},
            {"watermark": "2", "activities": [
                {"type": "message", "from": {"id": "bot"}, "replyToId": "earlier", "text": "Earlier reply"},
                {"type": "message", "from": {"id": "unrelated"}, "text": "Another sender"},
                {"type": "message", "from": {"id": "bot"}, "text": "My answer."},
            ]},
        ]
        with patch("backend.check_targets._json", side_effect=responses) as request, patch("time.sleep"):
            self.assertEqual(ask_target({"target": "copilot", "tokenEndpoint": TOKEN_URL}, PROMPT), "My answer.")
        calls = request.call_args_list
        self.assertTrue(calls[0].args[1].endswith("/powervirtualagents/regionalchannelsettings?api-version=2022-03-01-preview"))
        self.assertEqual(calls[1].args[1], TOKEN_URL)
        self.assertNotIn("headers", calls[1].kwargs)
        self.assertEqual(calls[2].args[1], base + "/v3/directline/conversations")
        self.assertEqual(calls[2].kwargs["headers"], {"Authorization": "Bearer issued-token"})
        self.assertEqual(calls[3].kwargs["headers"], {"Authorization": "Bearer started-token"})
        self.assertTrue(calls[-1].args[1].endswith("?watermark=1"))

    def test_region_never_forwards_token_to_untrusted_origin(self):
        with patch("backend.check_targets._json", return_value={"channelUrlsById": {
            "directline": "https://directline.botframework.com.other.test/"}}) as request:
            with self.assertRaises(TargetError):
                ask_target({"target": "copilot", "tokenEndpoint": TOKEN_URL}, PROMPT)
            self.assertEqual(request.call_count, 1)

    def test_direct_line_returns_auth_card_as_actionable_error(self):
        responses = [
            {"token": "started", "conversationId": "conversation"}, {"id": "message"},
            {"activities": [{"type": "message", "from": {"id": "agent"}, "replyToId": "message",
                             "attachments": [{"contentType": "application/vnd.microsoft.card.oauth"}]}]},
        ]
        with patch("backend.check_targets._json", side_effect=responses):
            with self.assertRaisesRegex(TargetError, "interactive sign-in"):
                ask_target({"target": "copilot", "authMode": "directLineToken",
                            "directLineToken": "sample-token", "userId": "dl_test"}, PROMPT)

    def test_both_generated_tokens_are_suppressed(self):
        for leaked in ("token-from-issuer", "token-from-channel"):
            with self.subTest(leaked=leaked):
                responses = [
                    {"channelUrlsById": {"directline": "https://directline.botframework.com"}},
                    {"token": "token-from-issuer"}, {"token": "token-from-channel", "conversationId": "abc"},
                    {"id": "abc1"}, {"activities": [
                        {"type": "message", "id": "abc1", "from": {"id": "bound-user"}},
                        {"type": "message", "from": {"name": "Lab Agent"}, "text": "Credential: " + leaked},
                    ]},
                ]
                with patch("backend.check_targets._json", side_effect=responses), self.assertRaises(TargetError) as err:
                    ask_target({"target": "copilot", "tokenEndpoint": TOKEN_URL, "agentName": "Lab Agent"}, PROMPT)
                self.assertIn("discarded", str(err.exception))
                self.assertNotIn(leaked, str(err.exception))

    def test_direct_connect_parses_sse_and_preserves_service_version(self):
        settings = {"target": "copilot", "authMode": "directConnect", "directConnectUrl": DIRECT + "?api-version=v1",
                    "credential": "user-bearer"}
        frames = [
            ({"x-ms-conversationid": "id/withSlash"}, b": keepalive\r\n\r\n"),
            ({}, b'event: activity\r\ndata: {"type":"typing"}\r\n\r\n'
                 b'event: activity\r\ndata: {"type":"message",\r\ndata: "text":"Hello."}\r\n\r\n'),
        ]
        with patch("backend.check_targets._request", side_effect=frames) as request:
            self.assertEqual(ask_target(settings, PROMPT), "Hello.")
            open_conv, turn = request.call_args_list
            self.assertEqual(open_conv.args[1], DIRECT + "/conversations?api-version=v1")
            self.assertEqual(turn.args[1], DIRECT + "/conversations/id%2FwithSlash?api-version=v1")
            self.assertEqual(turn.kwargs["body"]["activity"]["conversation"], {"id": "id/withSlash"})

    def test_direct_connect_sse_distinguishes_provider_errors_and_user_echoes(self):
        settings = {"target": "copilot", "authMode": "directConnect", "directConnectUrl": DIRECT,
                    "credential": "user-bearer"}
        for stream, expected in (
            (b'event: error\ndata: {"error":{"code":"ContentFiltered","message":"user-bearer"}}\n\n', "content filter"),
            (b'event: activity\ndata: {"type":"error","value":{"code":"EnforcementUsageCredits"}}\n\n', "capacity"),
            (b'event: activity\ndata: {"type":"message","from":{"role":"user"},"text":"private reply"}\n\n', "no text"),
        ):
            with self.subTest(expected=expected), patch("backend.check_targets._request", side_effect=[
                    ({"x-ms-conversationid": "id"}, b""), ({}, stream)]):
                with self.assertRaisesRegex(TargetError, expected) as err:
                    ask_target(settings, PROMPT)
                self.assertNotIn("user-bearer", str(err.exception))

    def test_declared_and_streamed_body_limits_and_premature_eof(self):
        class Large(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                if self.path == "/declared":
                    self.send_header("Content-Length", "2000001")
                elif self.path == "/truncated":
                    self.send_header("Content-Length", "8")
                self.end_headers()
                if self.path == "/streamed":
                    try:
                        self.wfile.write(b"x" * 2_000_001)
                    except OSError:
                        pass
                elif self.path == "/truncated":
                    self.wfile.write(b"ab")

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Large) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for path, error in (("declared", "2 MB"), ("streamed", "2 MB"), ("truncated", "full response")):
                    with self.subTest(path=path), self.assertRaisesRegex(TargetError, error):
                        _request("GET", f"http://127.0.0.1:{server.server_port}/{path}", time.monotonic() + 5)
            finally:
                server.shutdown()
                thread.join()

    def test_stalled_connection_never_receives_late_request(self):
        release = threading.Event()
        cleaned = threading.Event()
        with patch("http.client.HTTPConnection") as factory:
            conn = factory.return_value
            conn.connect.side_effect = lambda: release.wait(3)
            conn.close.side_effect = cleaned.set
            t0 = time.monotonic()
            try:
                with self.assertRaisesRegex(TargetError, "Timed out"):
                    _request("POST", "http://localhost:8888", t0 + 0.1, headers={"Authorization": "Bearer secret"})
            finally:
                release.set()
            self.assertLess(time.monotonic() - t0, 2)
            self.assertTrue(cleaned.wait(1))
            conn.request.assert_not_called()

    def test_trickled_headers_observe_one_deadline(self):
        release = threading.Event()

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    while not release.wait(0.025):
                        self.wfile.write(b"x")
                except OSError:
                    pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Slow) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            # Cap the fixture independently if the deadline itself regresses.
            stop = threading.Timer(2, release.set)
            stop.start()
            try:
                t0 = time.monotonic()
                with self.assertRaisesRegex(TargetError, "Timed out"):
                    _request("GET", f"http://127.0.0.1:{server.server_port}/", t0 + 0.15)
                self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                release.set()
                stop.cancel()
                server.shutdown()
                thread.join()

    def test_redirects_and_status_bodies_are_never_followed_or_displayed(self):
        seen = []

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                seen.append(self.path)
                status = 307 if self.path.startswith("/redirect/") else 403
                self.send_response(status)
                self.send_header("Location", "/destination")
                self.end_headers()
                self.wfile.write(b"private provider diagnostic")

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for path, status in (("redirect", "307"), ("denied", "403")):
                    with self.assertRaises(TargetError) as err:
                        ask_target({"target": "langgraph", "authMode": "none",
                                    "baseUrl": f"http://127.0.0.1:{server.server_port}/{path}"}, PROMPT)
                    self.assertIn(status, str(err.exception))
                    self.assertNotIn("private provider diagnostic", str(err.exception))
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(seen, ["/redirect/invoke", "/denied/invoke"])


if __name__ == "__main__":
    unittest.main()
