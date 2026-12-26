import gzip
import json
import threading
import time
import unittest

import app as service
from filler import generate_filler


class MockProviderTests(unittest.TestCase):
    def setUp(self):
        service.app.config.update(TESTING=True)
        with service.lock:
            service.state["mode"] = "auto"
            service.state["delay_ms"] = 0
            service.state["failure_status"] = 503
            service.state["failure_message"] = "Simulated provider error"
            service.state["tool_name"] = "get_weather"
            service.state["tool_arguments"] = {"city": "Shanghai", "unit": "celsius"}
            service.state["tool_final_text"] = "Mock final response after tool result: {tool_result}"
            service.state["filler_enabled"] = False
            service.state["filler_type"] = "lorem"
            service.state["filler_length"] = 240
            service.state["output_speed"] = 0
            service.state["thinking_enabled"] = False
            service.state["thinking_text"] = service.DEFAULT_THINKING_TEXT
            service.state["requests"].clear()
            service.state["pending"].clear()
        self.client = service.app.test_client()
        self.headers = {"Authorization": "Bearer test-key"}

    def test_models_requires_api_key(self):
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        response = self.client.get("/v1/models", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["object"], "list")
        self.assertIn("mock-chat", [model["id"] for model in response.json["data"]])

    def test_auto_completion_returns_openai_shape(self):
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["object"], "chat.completion")
        self.assertEqual(response.json["choices"][0]["message"]["role"], "assistant")
        self.assertEqual(len(service.state["requests"]), 1)
        self.assertEqual(service.state["requests"][0]["status"], "completed")

    def test_stream_completion_returns_sse_chunks(self):
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "stream": True, "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.content_type)
        body = response.get_data(as_text=True)
        self.assertIn('"object": "chat.completion.chunk"', body)
        self.assertIn("data: [DONE]", body)

    def test_tool_call_mode_returns_declared_function_and_arguments(self):
        with service.lock:
            service.state["mode"] = "tool_call"
        payload = {
            "model": "mock-chat",
            "tools": [{"type": "function", "function": {"name": "lookup_order", "parameters": {"type": "object"}}}],
            "messages": [{"role": "user", "content": "查询订单"}],
        }
        response = self.client.post("/v1/chat/completions", headers=self.headers, json=payload)
        self.assertEqual(response.status_code, 200)
        choice = response.json["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        call = choice["message"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "lookup_order")
        self.assertEqual(json.loads(call["function"]["arguments"])["city"], "Shanghai")

    def test_stream_tool_call_returns_function_chunks(self):
        with service.lock:
            service.state["mode"] = "tool_call"
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "stream": True, "messages": [{"role": "user", "content": "查询天气"}], "tools": [{"type": "function", "function": {"name": "get_weather"}}]})
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('"name": "get_weather"', body)
        self.assertIn('"finish_reason": "tool_calls"', body)
        self.assertIn("data: [DONE]", body)

    def test_tool_result_gets_final_text_on_next_turn(self):
        with service.lock:
            service.state["mode"] = "tool_call"
        first = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "查询天气"}], "tools": [{"type": "function", "function": {"name": "get_weather"}}]})
        call = first.json["choices"][0]["message"]["tool_calls"][0]
        second = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "查询天气"}, {"role": "assistant", "content": None, "tool_calls": [call]}, {"role": "tool", "tool_call_id": call["id"], "content": "晴，25°C"}]})
        self.assertEqual(second.status_code, 200)
        self.assertIn("晴，25°C", second.json["choices"][0]["message"]["content"])

    def test_dashboard_can_inspect_messages_and_simulate_tool_result(self):
        with service.lock:
            service.state["mode"] = "tool_call"
        payload = {"model": "mock-chat", "messages": [{"role": "user", "content": "查天气"}], "tools": [{"type": "function", "function": {"name": "get_weather"}}]}
        first = self.client.post("/v1/chat/completions", headers=self.headers, json=payload)
        call = first.json["choices"][0]["message"]["tool_calls"][0]
        state = self.client.get("/api/state").json
        self.assertEqual(state["requests"][0]["payload"]["messages"][0]["content"], "查天气")
        simulated = self.client.post("/api/simulate-tool-result", json={"request": payload, "tool_call": call, "tool_result": "晴天"})
        self.assertEqual(simulated.status_code, 200)
        self.assertIn("晴天", simulated.json["choices"][0]["message"]["content"])

    def test_simulate_tool_result_validates_input(self):
        response = self.client.post("/api/simulate-tool-result", json={"request": {}, "tool_call": {}, "tool_result": "x"})
        self.assertEqual(response.status_code, 400)

    def test_manual_tool_call_can_be_dispatched(self):
        with service.lock:
            service.state["mode"] = "manual"
        result = {}

        def send_request():
            with service.app.test_client() as client:
                response = client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "请调用工具"}]})
                result["response"] = response

        worker = threading.Thread(target=send_request)
        worker.start()
        request_id = None
        deadline = time.time() + 2
        while time.time() < deadline and request_id is None:
            with service.lock:
                if service.state["requests"]:
                    request_id = service.state["requests"][0]["id"]
            time.sleep(0.01)
        self.assertIsNotNone(request_id)
        dispatch = self.client.post(f"/api/requests/{request_id}/tool-call", json={"name": "lookup_order", "arguments": {"order_id": "A-1"}})
        self.assertEqual(dispatch.status_code, 200)
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["response"].json["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(result["response"].json["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "lookup_order")

    def test_manual_response_is_dispatched_from_control_api(self):
        with service.lock:
            service.state["mode"] = "manual"
        result = {}

        def send_request():
            with service.app.test_client() as client:
                response = client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "question"}]})
                result["status"] = response.status_code
                result["body"] = response.get_json()

        worker = threading.Thread(target=send_request)
        worker.start()
        request_id = None
        deadline = time.time() + 2
        while time.time() < deadline and request_id is None:
            with service.lock:
                if service.state["requests"]:
                    request_id = service.state["requests"][0]["id"]
            time.sleep(0.01)
        self.assertIsNotNone(request_id)
        dispatch = self.client.post(f"/api/requests/{request_id}/respond", json={"text": "manual answer"})
        self.assertEqual(dispatch.status_code, 200)
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"]["choices"][0]["message"]["content"], "manual answer")

    def test_error_mode_returns_configured_status(self):
        with service.lock:
            service.state["mode"] = "error"
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["error"]["code"], "mock_failure")

    def test_invalid_messages_are_rejected(self):
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": []})
        self.assertEqual(response.status_code, 400)

    def test_filler_generators_and_settings_validation(self):
        lorem = generate_filler("lorem", 160)
        chinese = generate_filler("chinese", 120)
        self.assertTrue(0 < len(lorem) <= 160)
        self.assertGreater(len(lorem), 100)
        self.assertEqual(len(chinese), 120)
        self.assertTrue(all("\u4e00" <= char <= "\u9fff" or char in "，。！？" for char in chinese))
        with self.assertRaises(ValueError):
            generate_filler("unknown", 20)
        for payload in (
            {"filler_type": "unknown"},
            {"filler_length": 0},
            {"filler_length": 20001},
            {"output_speed": -1},
            {"output_speed": 5001},
            {"filler_enabled": "maybe"},
        ):
            self.assertEqual(self.client.post("/api/settings", json=payload).status_code, 400, payload)

    def test_filler_text_is_returned_in_auto_mode(self):
        saved = self.client.post("/api/settings", json={
            "mode": "auto",
            "delay_ms": 0,
            "filler_enabled": True,
            "filler_type": "chinese",
            "filler_length": 80,
            "output_speed": 0,
        })
        self.assertEqual(saved.status_code, 200)
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 200)
        content = response.json["choices"][0]["message"]["content"]
        self.assertEqual(len(content), 80)
        state = self.client.get("/api/state").json
        self.assertTrue(state["filler_enabled"])
        self.assertEqual(state["filler_type"], "chinese")
        self.assertEqual(state["filler_length"], 80)
        self.assertEqual(state["output_speed"], 0)

    def test_paced_filler_stream_reconstructs_text_and_tracks_status(self):
        self.client.post("/api/settings", json={
            "mode": "auto",
            "delay_ms": 0,
            "filler_enabled": True,
            "filler_type": "lorem",
            "filler_length": 40,
            "output_speed": 120,
        })
        start = time.monotonic()
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-chat", "stream": True, "messages": [{"role": "user", "content": "hello"}]}, buffered=False)
        iterator = iter(response.response)
        first_frame = next(iterator)
        self.assertIn(b"chat.completion.chunk", first_frame)
        with service.app.test_client() as other_client:
            self.assertEqual(other_client.get("/api/state").json["requests"][0]["status"], "streaming")
        body = first_frame.decode("utf-8") + b"".join(iterator).decode("utf-8")
        response.close()
        elapsed = time.monotonic() - start
        text = ""
        frame_count = 0
        for line in body.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                payload = json.loads(line[6:])
                text += payload["choices"][0]["delta"].get("content", "")
                frame_count += 1
        self.assertGreater(frame_count, 3)
        self.assertTrue(text.startswith("Lorem ipsum"))
        self.assertGreaterEqual(elapsed, 0.15)
        state = self.client.get("/api/state").json
        self.assertEqual(state["requests"][0]["status"], "completed")

    def test_state_endpoint_cache_etag_and_gzip(self):
        first = self.client.get("/api/state")
        self.assertEqual(first.status_code, 200)
        etag = first.headers["ETag"]
        cached = self.client.get("/api/state", headers={"If-None-Match": etag})
        self.assertEqual(cached.status_code, 304)
        self.client.post("/api/settings", json={"delay_ms": 10})
        changed = self.client.get("/api/state", headers={"If-None-Match": etag})
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.headers["ETag"], etag)
        compressed = self.client.get("/api/state", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(compressed.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(json.loads(gzip.decompress(compressed.data))["delay_ms"], 10)

    def test_thinking_content_in_non_stream_and_state(self):
        thinking = "第一步：理解问题。\n第二步：给出回复。"
        saved = self.client.post("/api/settings", json={
            "mode": "auto",
            "delay_ms": 0,
            "thinking_enabled": True,
            "thinking_text": thinking,
        })
        self.assertEqual(saved.status_code, 200)
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-reasoner", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 200)
        message = response.json["choices"][0]["message"]
        self.assertEqual(message["content"], service.AUTO_DEFAULT_TEXT)
        self.assertEqual(message["reasoning_content"], thinking)
        self.assertEqual(message["reasoning"], thinking)
        self.assertGreater(response.json["usage"]["completion_tokens_details"]["reasoning_tokens"], 0)
        state = self.client.get("/api/state").json
        self.assertTrue(state["thinking_enabled"])
        self.assertEqual(state["thinking_text"], thinking)
        self.assertEqual(state["requests"][0]["thinking"], thinking)
        self.assertEqual(self.client.post("/api/settings", json={"thinking_enabled": "maybe"}).status_code, 400)
        self.assertEqual(self.client.post("/api/settings", json={"thinking_text": 123}).status_code, 400)

    def test_thinking_stream_deltas_precede_content(self):
        thinking = "先思考，再回答。"
        self.client.post("/api/settings", json={
            "mode": "auto",
            "delay_ms": 0,
            "filler_enabled": False,
            "thinking_enabled": True,
            "thinking_text": thinking,
            "output_speed": 0,
        })
        response = self.client.post("/v1/chat/completions", headers=self.headers, json={"model": "mock-reasoner", "stream": True, "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(response.status_code, 200)
        reasoning = ""
        content = ""
        seen_content = False
        for line in response.get_data(as_text=True).splitlines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            delta = json.loads(line[6:])["choices"][0]["delta"]
            if "reasoning_content" in delta:
                self.assertFalse(seen_content)
                self.assertEqual(delta["reasoning_content"], delta["reasoning"])
                reasoning += delta["reasoning_content"]
            if "content" in delta:
                seen_content = True
                content += delta["content"]
        self.assertEqual(reasoning, thinking)
        self.assertEqual(content, service.AUTO_DEFAULT_TEXT)

    def test_thinking_with_tool_calls_and_simulated_followup(self):
        thinking = "需要先调用工具。"
        self.client.post("/api/settings", json={
            "mode": "tool_call",
            "delay_ms": 0,
            "thinking_enabled": True,
            "thinking_text": thinking,
            "tool_final_text": "工具结果：{tool_result}",
        })
        payload = {
            "model": "mock-reasoner",
            "messages": [{"role": "user", "content": "查询天气"}],
            "tools": [{"type": "function", "function": {"name": "get_weather"}}],
        }
        first = self.client.post("/v1/chat/completions", headers=self.headers, json=payload)
        message = first.json["choices"][0]["message"]
        self.assertEqual(first.json["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(message["reasoning_content"], thinking)
        call = message["tool_calls"][0]
        streamed = self.client.post("/v1/chat/completions", headers=self.headers, json={**payload, "stream": True})
        body = streamed.get_data(as_text=True)
        self.assertIn('"reasoning_content": "需要先调用工具。"', body)
        self.assertIn('"name": "get_weather"', body)
        self.assertIn('"finish_reason": "tool_calls"', body)
        second = self.client.post("/v1/chat/completions", headers=self.headers, json={
            "model": "mock-reasoner",
            "messages": [
                {"role": "user", "content": "查询天气"},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": "晴，25°C"},
            ],
        })
        self.assertIn("晴，25°C", second.json["choices"][0]["message"]["content"])
        self.assertEqual(second.json["choices"][0]["message"]["reasoning_content"], thinking)
        simulated = self.client.post("/api/simulate-tool-result", json={"request": payload, "tool_call": call, "tool_result": "晴天"})
        self.assertEqual(simulated.json["choices"][0]["message"]["reasoning_content"], thinking)


if __name__ == "__main__":
    unittest.main()
