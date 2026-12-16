"""Local HTTP contract tests for the model transports."""

import hashlib
import json
import os
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from gameplay_agent.providers import ProviderError, concise_provider, create_provider


@contextmanager
def gateway(status=200, body=None):
    captured = []
    if body is None:
        body = {"model": "backend-1", "usage": {"prompt_tokens": 8, "completion_tokens": 2},
                "choices": [{"message": {"content": "完成"}, "finish_reason": "stop"}]}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            captured.append((self.path, self.headers["Authorization"], json.loads(data)))
            self.send_response(status)
            self.send_header("Location", "/redirected")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", captured
        finally:
            server.shutdown()
            thread.join()


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GAMEPLAY_TEST_KEY": "dummy", "no_proxy": "127.0.0.1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_wire_protocol(self):
        rows = [("gpt", "max_completion_tokens"), ("qwen", "max_tokens"),
                ("deepseek", "max_tokens"), ("custom", "max_tokens")]
        with gateway() as (url, captured):
            for name, limit in rows:
                with self.subTest(provider=name):
                    client = create_provider(name, "model", url + "/chat/completions", "GAMEPLAY_TEST_KEY")
                    reply = client.complete([{"role": "user", "content": "测试"}], timeout=3, max_tokens=100)
                    self.assertEqual(reply.text, "完成")
                    self.assertEqual(reply.model, "backend-1")
                    self.assertEqual(reply.usage["prompt_tokens"], 8)
                    path, auth, data = captured[-1]
                    self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer dummy"))
                    self.assertEqual(data[limit], 100)
                    self.assertEqual(data["messages"][0]["content"], "测试")
                    self.assertNotIn("response_format", data)
                    self.assertNotIn("dummy", str(client.metadata))
                    self.assertEqual(reply.request_body_sha256,
                                     hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest())
                    self.assertIsNone(reply.response_id_sha256)

    def test_concise_provider_respects_the_transport_and_explicit_controls(self):
        original = create_provider("deepseek", "deepseek-flash", api_format="responses")
        self.assertEqual(concise_provider(original).options, {"reasoning": {"effort": "none"}})
        self.assertEqual(original.options, {})
        manual = create_provider("deepseek", "deepseek-flash", options={"reasoning_effort": "high"})
        self.assertIsNone(concise_provider(manual))
        self.assertIsNone(concise_provider(create_provider("qwen", "model")))

    def test_no_retries_redirects_or_error_body_disclosure(self):
        for status in (401, 307, 429, 503):
            with self.subTest(status=status), gateway(status, {"error": "secret"}) as (url, captured):
                client = create_provider("custom", "m", url, "GAMEPLAY_TEST_KEY")
                with self.assertRaisesRegex(ProviderError, str(status)) as exc:
                    client.complete([], timeout=3, max_tokens=10)
                self.assertNotIn("secret", str(exc.exception))
                self.assertEqual(len(captured), 1)

    def test_chat_response_format_can_be_enabled_or_omitted(self):
        with gateway() as (url, captured):
            for fmt in ({"type": "json_object"}, None):
                client = create_provider("deepseek", "m", url, "GAMEPLAY_TEST_KEY",
                                         options={"response_format": fmt, "temperature": 0.1})
                client.complete([], timeout=3, max_tokens=10)
                data = captured[-1][2]
                self.assertEqual(data["temperature"], 0.1)
                self.assertEqual(data.get("response_format"), fmt)
                self.assertEqual("response_format" in data, fmt is not None)
        for fmt in ("json", {"type": "json_object", "extra": "anything"}, {"type": "unsupported"}):
            with self.subTest(fmt=fmt), self.assertRaisesRegex(ValueError, "response_format"):
                create_provider("deepseek", "m", options={"response_format": fmt})

    def test_usage_missing_and_truncated_completion(self):
        body = {"model": "actual", "choices": [{"message": {"content": None}, "finish_reason": "length"}]}
        with gateway(body=body) as (url, _):
            client = create_provider("custom", "m", url, "GAMEPLAY_TEST_KEY")
            reply = client.complete([], timeout=3, max_tokens=1)
            self.assertEqual((reply.text, reply.usage, reply.finish_reason), ("", {}, "length"))

    def test_rejects_malformed_reply(self):
        with gateway(body={"error": "sk-private"}) as (url, _):
            with self.assertRaisesRegex(ProviderError, "invalid model response"):
                create_provider("custom", "m", url, "GAMEPLAY_TEST_KEY").complete([], timeout=3, max_tokens=4)

    def test_streamed_chat_and_usage(self):
        frames = [
            {"id": "test-stream", "model": "qwen-actual", "choices": [{"index": 0, "delta": {"reasoning_content": "internal"}}]},
            {"choices": [{"index": 0, "delta": {"content": "完成"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 5}},
        ]
        sse = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
        with gateway(body=sse.encode()) as (url, captured):
            client = create_provider("qwen", "m", url, "GAMEPLAY_TEST_KEY", api_format="chat-stream",
                                     options={"enable_thinking": True})
            reply = client.complete([], timeout=3, max_tokens=100)
            self.assertEqual((reply.text, reply.model, reply.usage["completion_tokens"]), ("完成", "qwen-actual", 5))
            self.assertEqual(reply.response_id_sha256, hashlib.sha256(b"test-stream").hexdigest())
            self.assertEqual(reply.response_body_sha256, hashlib.sha256(sse.encode()).hexdigest())
            self.assertNotIn("test-stream", repr(reply))
            data = captured[0][2]
            self.assertTrue(data["stream"] and data["enable_thinking"] and data["stream_options"]["include_usage"])

    def test_responses_protocol(self):
        response = {"id": "test-response", "status": "completed", "model": "gpt-actual",
                    "usage": {"input_tokens": 12, "output_tokens": 6},
                    "output": [{"type": "reasoning"}, {"type": "message", "content": [
                        {"type": "output_text", "text": "完成"}]}]}
        with gateway(body=response) as (url, captured):
            client = create_provider("gpt", "m", url, "GAMEPLAY_TEST_KEY", api_format="responses",
                                     options={"response_format": {"type": "json_object"}})
            reply = client.complete([{"role": "user", "content": "任务"}], timeout=3, max_tokens=100)
            self.assertEqual((reply.text, reply.usage["prompt_tokens"], reply.usage["completion_tokens"]), ("完成", 12, 6))
            self.assertEqual(reply.response_id_sha256, hashlib.sha256(b"test-response").hexdigest())
            path, _, data = captured[0]
            self.assertEqual(path, "/v1/responses")
            self.assertEqual(data["max_output_tokens"], 100)
            self.assertFalse(data["store"])
            self.assertEqual(data["text"]["format"], {"type": "json_object"})
            self.assertNotIn("response_format", data)

    def test_endpoint_validation(self):
        for url in ("", "ftp://localhost", "http://public.example", "https://host/?key=private",
                    "https://h/#secret", "https://user:password@domain", "https://host:zzz"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                create_provider("custom", "m", url)

    def test_lazy_key_for_preflight(self):
        client = create_provider("deepseek", "m", key_env="GAMEPLAY_MISSING_TEST_KEY")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(client.metadata["base_url"], "https://api.deepseek.com")
            with self.assertRaisesRegex(ProviderError, "GAMEPLAY_MISSING_TEST_KEY"):
                client.complete([], timeout=1, max_tokens=10)


if __name__ == "__main__":
    unittest.main()
