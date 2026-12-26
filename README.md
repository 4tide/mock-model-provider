# Mock Model Provider

An independent OpenAI-compatible mock model API for local application integration testing. The service is built with Python and Flask and includes a browser-based dashboard for inspecting requests and controlling responses.

中文说明：[README.zh-CN.md](README.zh-CN.md)

## Features

- OpenAI-compatible `GET /v1/models` and `POST /v1/chat/completions` endpoints.
- Non-streaming responses and simulated Server-Sent Events (`stream: true`).
- Automatic, manual, fixed-error, and tool-call response modes.
- Optional filler-text output (Lorem Ipsum or Chinese random filler) with configurable length and streaming output speed.
- Optional reasoning/thinking output (`reasoning_content` and `reasoning`), including streaming reasoning deltas before the answer.
- Standard OpenAI `tool_calls`, including streaming tool calls and follow-up responses after a tool result.
- Request queue with full message inspection and response controls.
- Light and dark dashboard themes.
- Configurable response delay, API key, failure status, tool name, and tool arguments.
- Efficient dashboard polling: cached `/api/state` responses with ETag/304 support and gzip compression.

## Quick Start

On Windows, double-click `run.bat`, or run the following commands in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Open the dashboard at `http://127.0.0.1:8000`.

The default server binding is the local loopback address, so the service is only reachable from the same computer.

## Client Configuration

| Setting | Default |
| --- | --- |
| Base URL | `http://127.0.0.1:8000/v1` |
| API key | `test-key` |
| Models | `mock-chat`, `mock-reasoner` |

The API supports:

- `GET /v1/models`
- `POST /v1/chat/completions`
- Non-streaming chat completions
- Streaming chat completions using SSE
- Function tool calls through the standard OpenAI `tools` request field

For an Android emulator, use `http://10.0.2.2:8000/v1` to reach the host machine. To test from a physical device, bind the service to a trusted local network interface:

```powershell
$env:MOCK_HOST = "0.0.0.0"
.\.venv\Scripts\python.exe app.py
```

Then use the computer's LAN IP address. Only expose the service on a network you trust.

## Dashboard Modes

- **Automatic response**: waits for the configured delay and returns a default response. When filler text is enabled, it instead returns generated Lorem Ipsum or Chinese random filler text.
- **Manual response**: keeps the API request open until a response, tool call, or error is dispatched from the dashboard. Requests time out after 180 seconds.
- **Fixed error**: returns the configured HTTP status code and error message for every new request.
- **Tool call**: returns a function call with the configured function name and JSON arguments. If the client sends a follow-up message with `role: "tool"`, the service returns the configured final text with the tool result inserted.

When a request declares `tools`, tool-call mode uses the first function name declared by the client and the arguments configured in the dashboard. If no tools are declared, it uses the configured function name.

## Filler Text and Output Speed

In the dashboard, enable **Placeholder text** and choose **Lorem Ipsum** or **Chinese random filler**. Set the approximate output length (characters). This affects responses in automatic mode; the default response text is unchanged while the option is off.

**Streaming output speed** controls SSE pacing in characters per second for text responses (automatic, manual, and tool follow-up text). `0` means unlimited and preserves the original immediate chunking. While a paced stream is in progress, the request card shows a streaming status, then switches to completed (or cancelled if the client disconnects).

The same settings are available through `POST /api/settings` using `filler_enabled` (boolean), `filler_type` (`lorem` or `chinese`), `filler_length` (1-20000), and `output_speed` (0-5000 characters per second).

## Thinking / Reasoning Output

Enable **Reasoning** in the dashboard and edit the thinking text to simulate a reasoning model such as `mock-reasoner`. When enabled:

- Non-streaming responses add `reasoning_content` and `reasoning` to the assistant message before the final `content`.
- Streaming responses send `delta.reasoning_content` / `delta.reasoning` chunks before the `delta.content` chunks, followed by the normal finish chunk.
- Tool-call responses include reasoning in the assistant turn, including streaming tool calls.
- `usage.completion_tokens_details.reasoning_tokens` reports the estimated reasoning tokens.
- The configured **Streaming output speed** also paces reasoning chunks, and the dashboard displays reasoning in the request card and detail view.

The corresponding `POST /api/settings` fields are `thinking_enabled` (boolean) and `thinking_text` (string, up to 8000 characters). Reasoning is off by default.

Performance notes: compact UTF-8 JSON is used for API responses, `/api/state` caches its serialized snapshot and supports `ETag`/`If-None-Match` (304 when unchanged), and large non-streaming responses are gzip-compressed when the client accepts it. Streaming generators pace chunks against a monotonic clock so total duration stays accurate even when individual writes are slow.

Each request in the queue can be opened to inspect the full conversation, model tool calls, arguments, and client-declared tools. The dashboard can also copy a `role: "tool"` message or simulate a tool result for the next turn. These actions only construct and send mock API messages; they do not operate Android devices or modify workspace files.

The theme button in the top-right corner switches between light and dark mode. The selection is stored in the current browser.

The settings panel only shows fields relevant to the selected response mode (delay and filler for automatic mode, tool parameters for tool-call mode, error settings for fixed-error mode), while output speed and reasoning stay visible in every mode. The request queue includes text search and an all/pending filter; press `Ctrl+S` (or `⌘S`) to save settings, and `Esc` to close the request inspector. The dashboard uses local system fonts and does not require external network requests to load.

## Configuration

The following environment variables override the defaults:

| Variable | Default | Description |
| --- | --- | --- |
| `MOCK_HOST` | `127.0.0.1` | Server bind address |
| `MOCK_PORT` | `8000` | Server port |
| `MOCK_API_KEY` | `test-key` | API key expected in the `Authorization: Bearer ...` header |

The service does not perform real model inference or persist data. Streaming responses are simulated SSE chunks. The request queue keeps the most recent 100 requests, and settings and request history reset when the process restarts.

## Tests

Run the test suite with:

```powershell
python -m unittest discover -s tests -v
```

## Releases

Pushing a `v*` tag (for example `v1.0.0`) runs the test suite and creates or updates a GitHub Release containing `.zip` and `.tar.gz` source archives plus `SHA256SUMS`. Tags with a hyphen such as `v1.0.0-beta.1` are published as pre-releases.

```powershell
git tag v1.0.0
git push origin v1.0.0
```

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
