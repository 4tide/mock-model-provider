# Mock Model Provider

一个独立的 OpenAI 兼容模型 API 模拟服务，供本机软件联调。服务端使用 Python + Flask，管理界面通过浏览器访问。

## 启动

Windows 上双击 `run.bat`，或在 PowerShell 中运行：

```powershell
cd mock-model-provider
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

浏览器打开 `http://127.0.0.1:8000`。默认只监听本机回环地址。

## 客户端配置

- Base URL：`http://127.0.0.1:8000/v1`
- API Key：`test-key`
- 模型：`mock-chat` 或 `mock-reasoner`
- 支持：`GET /v1/models`、`POST /v1/chat/completions`（非流式和 `stream: true` SSE）
- 支持标准 OpenAI `tool_calls`：自动工具调用、流式工具调用、工具结果回传后的最终回复
- 支持输出无意义假文（Lorem Ipsum 拉丁假文或中文乱数假文），可配置长度和流式输出速度
- 支持输出思考过程（`reasoning_content` / `reasoning`），流式响应会先发送思考增量再发送正文
- 状态接口带快照缓存、ETag/304 与大响应 gzip 压缩

Android 模拟器访问宿主机服务时，通常使用 `http://10.0.2.2:8000/v1`。真机可让服务监听局域网地址：PowerShell 设置 `$env:MOCK_HOST = "0.0.0.0"` 后再启动，并使用电脑的局域网 IP。只在可信测试网络中开放。

## 控制台行为

- **自动回复**：等待配置的延迟后返回默认文本；开启假文输出后改为返回生成的 Lorem Ipsum 或中文乱数假文。
- **手动下发**：API 请求保持等待，控制台出现请求后可输入自定义回复或返回错误。等待上限为 180 秒。
- **固定错误**：每个新请求都返回设置的 HTTP 状态码和错误消息。
- **工具调用**：返回 `finish_reason: "tool_calls"` 和函数名/JSON 参数；客户端把工具执行结果作为 `role: "tool"` 消息再次提交后，服务返回最终文本。

工具调用模式下，如果请求带有 `tools`，服务优先使用请求声明的第一个函数名；控制台中设置的工具参数作为调用参数。请求没有声明工具时使用控制台配置的函数名。

## 假文输出与输出速度

在控制台开启 **无意义假文**，选择 **Lorem Ipsum** 或 **中文乱数假文**，并设置大致输出长度（字符）。该选项只影响自动回复模式；关闭时保持原来的默认回复文本。

**流式输出速度** 按字符/秒控制文本类流式响应（自动回复、手动下发、工具结果后的最终回复）的 SSE 发送节奏。设置为 `0` 表示不限速，与原来的即时分片行为一致。限速流式输出期间，请求卡片会显示“流式输出中”，发送完成后变为“已完成”；客户端中途断开则标记为“已中断”。

同样的配置也可通过 `POST /api/settings` 传入：`filler_enabled`（布尔值）、`filler_type`（`lorem` 或 `chinese`）、`filler_length`（1-20000）、`output_speed`（0-5000 字符/秒）。

## 思考过程输出

在控制台开启 **思考过程** 并编辑思考文本，可以模拟 `mock-reasoner` 等推理模型的回复。开启后：

- 非流式响应会在 assistant 消息中添加 `reasoning_content` 和 `reasoning`，然后返回正文 `content`。
- 流式响应会先发送 `delta.reasoning_content` / `delta.reasoning` 增量，再发送 `delta.content` 正文增量。
- 工具调用模式也会在 assistant 消息中返回思考内容，包括流式工具调用。
- `usage.completion_tokens_details.reasoning_tokens` 会估算思考内容的 token 数。
- **流式输出速度** 同样作用于思考内容的发送节奏；控制台的请求卡片和详情页会展示思考内容。

对应的 `POST /api/settings` 字段为 `thinking_enabled`（布尔值）和 `thinking_text`（字符串，最长 8000 字符）。思考输出默认关闭。

性能优化：API 响应使用紧凑的 UTF-8 JSON；`/api/state` 缓存序列化快照并通过 `ETag`/`If-None-Match` 在状态未变化时返回 304；较大的非流式响应在客户端支持时使用 gzip 压缩；流式分片按单调时钟调度，写入变慢时不会累积额外延迟。

请求队列中的每一项都可以点击打开完整对话详情。详情会显示模型返回的工具调用、参数和客户端声明的工具；可以复制 `role: tool` 结果消息，或用“模拟执行并继续”验证下一轮回复。快捷示例参考 DSH Pocket 的 `pocket_screen_control`（读屏、截图、申请无障碍权限、点击、输入）、工作区 `glob`/`read`/`write`、`fetch` 和待办工具。示例只构造并下发模拟的 API 工具调用，不会直接操作 Android 设备或修改其文件。

控制台右上角的月亮/太阳按钮切换浅色和深色模式，选择保存在当前浏览器。

设置面板只显示当前响应模式相关的选项（自动回复显示延迟和假文设置，工具调用显示工具参数，固定错误显示错误设置），流式输出速度和思考过程在所有模式下保持可见。请求队列支持文本搜索和“全部 / 待处理”筛选；按 `Ctrl+S`（或 `⌘S`）保存设置，按 `Esc` 关闭请求详情。控制台使用本机系统字体，加载时不依赖外部网络请求。

请求队列最多保留最近 100 条；进程重启后记录与设置恢复默认值。

## 配置

默认地址 `127.0.0.1:8000`，默认 API Key `test-key`。可用环境变量 `MOCK_HOST`、`MOCK_PORT`、`MOCK_API_KEY` 覆盖。服务不实现真正的模型推理或持久化；流式模式会模拟标准 SSE 片段。

## 测试

```powershell
python -m unittest discover -s tests -v
```

## 发布

推送 `v*` 标签（例如 `v1.0.0`）会触发测试并创建或更新 GitHub Release，附带 `.zip`、`.tar.gz` 源码包以及 `SHA256SUMS` 校验文件。带连字符的标签（如 `v1.0.0-beta.1`）会发布为预发布版本。

```powershell
git tag v1.0.0
git push origin v1.0.0
```

## 许可证

本项目采用 MIT 许可证，详情请参阅 [LICENSE](LICENSE)。
