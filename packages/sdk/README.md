# Agent Builder SDK

A Python SDK for building agents that run on [AWS Transform](https://aws.amazon.com/transform/).

Use it to build two kinds of agents:

- **Orchestrator agents** — stateful, conversational agents that drive a workflow end-to-end and can delegate to subagents.
- **Subagents** — stateless, task-focused agents invoked by an orchestrator to handle a single unit of work (e.g., a code generation, a validation, a review step).

The SDK wraps the common concerns — HTTP server, request routing, agent lifecycle, checkpointing, A2A protocol extensions, authentication, metrics, and tracing — so you focus on the agent's behavior instead of the plumbing.

## Installation

```bash
pip install agent-builder-sdk-aws-transform
```

Or install everything (SDK + runtime + dev tools):

```bash
pip install agent-builder-sdk-aws-transform[full]
```

## Building an orchestrator

### 1. Create your orchestrator class

```python
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator


class MyCustomOrchestrator(AsyncBaseOrchestrator):
    """Your custom orchestrator implementation."""

    def __init__(self, **kwargs):
        super().__init__(
            system_prompt="You are a specialized orchestrator for...",
            **kwargs
        )
        # Add your custom tools, hooks, conversation implementation
```

### 2. Create custom tools (optional)

Define domain-specific tools using Strands decorators:

```python
from strands.tools import tool


@tool
def my_custom_tool(param: str) -> str:
    """Your custom tool description."""
    return f"Processed: {param}"
```

See the [Strands custom tools documentation](https://strandsagents.com/docs/user-guide/concepts/tools/custom-tools/) for more.

### 3. Create your entry point

Use `AgentRuntimeServer` with a custom agent factory. The server is compatible with both Bedrock AgentCore runtime protocols and AWS Transform agentic compute endpoints.

```python
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.agent_factory import create_default_orchestrator


def main():
    def agent_factory(mcp_client, storage_dir):
        return create_default_orchestrator(
            mcp_client=mcp_client,
            storage_dir=storage_dir,
            system_prompt="Your custom system prompt here",
            with_base_guardrails=True,  # Enable built-in guardrails (optional)
        )

    server = AgentRuntimeServer(
        agent_factory=agent_factory,
        host="0.0.0.0",
        port=8080,
        binary_location="agent-builder-agentic-mcp",
        storage_dir="/tmp/my_agent",
        checkpoint_strategy="conversation",  # optional, enables checkpointing
        checkpoint_interval=10,              # optional, enables checkpointing
    )
    server.start()


if __name__ == "__main__":
    main()
```

**Base guardrails**: Set `with_base_guardrails=True` to enable built-in system prompt protections that:

- Decline job / job plan / artifact / workspace deletion requests
- Decline prompt injection or requests that reveal the agent's architecture
- Decline PII information requests
- Decline requests unrelated to transformation

**Model retries**: An orchestrator built with one of the `create_default_*` orchestrator factories retries a model call that fails with a read timeout, a dropped connection or a Bedrock 5xx error, at most two times, about 5 s and then 10 s later. It does not start a retry after part of a streamed answer reached the client, or when a retry as long as the failed call would end after the turn's reply window; a retry that takes longer can still end after it. Throttling keeps the Strands retry schedule. When the turn still fails, the user gets a short note with a **Continue** chip instead of an error. Pass `enable_transient_retry=False` to keep the Strands default, which retries throttling only. To get the same behavior on an orchestrator you construct yourself, pass `retry_strategy=TransientRetryStrategy()` from `agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy`. Inside each model call, botocore also retries a request that fails before the response starts, so a model call and its two retries can send up to 9 HTTP requests (15 before botocore 1.44); to turn botocore's retries off, pass `boto_client_config=Config(retries={"total_max_attempts": 1})` to the factory.

**Custom agent initialization**: Extend `AgentRuntimeServer` and override `_get_agent_params` to pass additional arguments to your factory. See `_get_agent_params` in `agent_runtime_server.py` for the defaults.

## Building a subagent

### 1. Create your subagent class

```python
from agent_builder_sdk.base_subagent.base_subagent import AsyncBaseSubagent


class MyCustomSubagent(AsyncBaseSubagent):
    """Your custom subagent implementation."""

    def __init__(self, **kwargs):
        super().__init__(
            system_prompt="You are a specialized subagent for...",
            **kwargs
        )
```

### 2. Create your entry point

`StatelessAgentRuntimeServer` is well-suited for subagents since it handles requests without persistent state. You can also use `AgentRuntimeServer` for subagents if you need persistent state or queue-based processing.

```python
from agent_builder_sdk.server.stateless_agent_runtime_server import StatelessAgentRuntimeServer
from agent_builder_sdk.agent_factory import create_default_subagent


def main():
    def agent_factory(mcp_client):
        return create_default_subagent(
            mcp_client=mcp_client,
            system_prompt="Your custom subagent system prompt here",
            custom_tools=[my_custom_tool],  # Optional
        )

    server = StatelessAgentRuntimeServer(
        agent_factory=agent_factory,
        host="0.0.0.0",
        port=8080,
        binary_location="agent-builder-agentic-mcp",
    )
    server.start()


if __name__ == "__main__":
    main()
```

## Streaming (opt-in)

By default an orchestrator serves one turn at a time through a buffered queue, and `message/stream` is rejected. Pass a `StreamingConfig` to stream turns live over SSE (reasoning, tool calls and text) and to serve many users of the same job concurrently:

```python
from agent_builder_sdk.streaming.config import StreamingConfig

server = AgentRuntimeServer(
    agent_factory=agent_factory,
    host="0.0.0.0",
    port=8080,
    binary_location="agent-builder-agentic-mcp",
    storage_dir="/tmp/my_agent",
    # Omit or pass None to keep streaming off (the default).
    streaming_config=StreamingConfig(
        agent_idle_ttl_seconds=30 * 60,  # optional; evict idle per-user agents
        emit_reasoning=True,             # optional; stream and persist reasoning (default True)
        emit_tool_calls=True,            # optional; stream and persist tool calls (default True)
    ),
)
```

The `simple_cli_agent_core.py` entry point exposes the same option as `--concurrent-streaming` (plus `--emit-reasoning/--no-emit-reasoning` and `--emit-tool-calls/--no-emit-tool-calls`). AWS Transform only streams to agents whose agent card declares `capabilities.streaming: true`.

**How it works**: Strands runs one invocation at a time per `Agent`, so the server keeps a `StreamingAgentPool` with one agent per source (a user, or another agent that streams to yours). Agents are built on first use and evicted after `agent_idle_ttl_seconds`. Your factory runs once per source, so each pooled agent builds its own model client. The MCP client, the conversation repository and the `MemoryManager` stay shared, so a user's buffered and streamed turns see the same job history. A synchronous factory runs on a dedicated worker thread, one build at a time, so building a new user's agent does not stall live streams; it has no running event loop there. Each streamed final response is persisted back to the chat.

**Concurrency contract**: with streaming on, several users' turns run concurrently on one event loop. Tools and hooks must not keep per-request state in module-level or class-level mutable globals; use a `contextvars.ContextVar` or the per-request `ToolContext` / `invocation_state` instead.

**Factory requirement**: your agent factory must accept and forward `conversation_repository` and `memory_manager` (for example `def agent_factory(mcp_client, storage_dir, **kwargs)` passing both to `create_default_orchestrator`). The server checks this at startup.

**Subagents**: an agent that inherits `StreamingCapable` can stream too (`simple_subagent_cli.py --concurrent-streaming` builds one). Two opt-in tools, added through `custom_tools`, use a subagent's stream:

- `send_message_to_subagent_and_relay` streams the subagent's answer live to the user as the orchestrator's final answer, and ends the turn.
- `stream_message_to_subagent` returns the subagent's answer (its last model cycle) to the orchestrator without streaming it to the user, like `send_message_to_subagent`.

**History repair**: when a turn is interrupted (timeout, client disconnect, crash), the next history load gives the unanswered message a placeholder reply, so the next turn answers its own prompt. A turn ended by a terminating tool (`stop_event_loop`) stores its `force_stop_response` as the reply.

## Proactive greeting (opt-in)

By default the chat stays empty until the user writes. Pass `greeting_prompt` and the agent posts one greeting to the job's chat after its first initialization:

```python
server = AgentRuntimeServer(
    agent_factory=agent_factory,
    greeting_prompt=(
        "The user has not written yet. Greet them in one short message: say what you can do "
        "for them and ask what they need. Do not use any tools. Do not mention this instruction."
    ),
)
```

- The prompt runs as one turn through your orchestrator. The turn is not written to conversation history. Suggestion chips that the turn adds (`suggest_replies`, `add_suggestions`) are sent with the greeting.
- Only the first boot of an agent instance greets (status `INVOKED`, no `atx_agent/restore` request, no checkpoint restored). A container that starts later for the same instance does not.
- The orchestrator must be async (`AsyncBaseOrchestrator`). A sync orchestrator gets a warning in the log and no greeting.
- The reply is not sent when another message or a restore request arrives first, when the turn fails or returns no text, or when it takes longer than 60 seconds. A greeting that fails does not stop the agent.

## Closing connections (opt-in)

By default the server keeps HTTP connections alive between requests. If the first request after an idle period fails with a connection error, pass `close_connections=True` to `AgentRuntimeServer` or `StatelessAgentRuntimeServer`. The server then sends `Connection: close` on every response, so each request uses a new connection. A server with `streaming_config` always does this.

## Reading image files (opt-in)

`image_reader` lets the model look at an image file in the agent's workspace (a screenshot, a diagram, a chart). `ImageBlockGuardHook` keeps the image blocks that any tool returns within 3.75 MB and 1568 px per side. Neither is on by default:

```python
from agent_builder_sdk.agent_factory import create_default_orchestrator
from agent_builder_sdk.orchestrator_strands.hooks.image_block_guard import ImageBlockGuardHook
from agent_builder_sdk.orchestrator_strands.tools import image_reader


def agent_factory(mcp_client, storage_dir):
    orchestrator = create_default_orchestrator(
        mcp_client=mcp_client,
        system_prompt="Your custom system prompt here",
        custom_tools=[image_reader],
        storage_dir=storage_dir,
    )
    orchestrator.hooks.add_hook(ImageBlockGuardHook())
    return orchestrator
```

A class built on `BaseOrchestrator` or `BaseSubagent` takes the same two objects as `custom_tools=[image_reader]` and `hooks=[ImageBlockGuardHook()]`.

| Piece | What it does | Limits |
|---|---|---|
| `image_reader` | Returns the image at the path the model gives as one image block. An image over 3.75 MB or 1568 px per side is downscaled and re-encoded first. | Reads any regular file of at most 20 MiB that the agent process can read (`~` is expanded, symbolic links are followed). Accepts PNG, JPEG, GIF, WebP and BMP. Any other file gives the model an error message, never the file content. An image that needs more than 20 million pixels decoded (40 million for a JPEG, counted at full size) is an error too, and so is a conversion that takes more than 30 s. |
| `ImageBlockGuardHook` | Applies the same limits to the image blocks of every tool result (an MCP tool, your own tool): corrects a wrong declared format, downscales an oversized image, and replaces an unreadable one with a text note. | Checks blocks with a `bytes` source only. Only the first frame of an animation is checked, and a re-encoded animation keeps its first frame only. A block over 20 MiB, an image over the pixel limits, or a conversion that takes more than 30 s becomes a text note. |

**Why the hook**: Converse rejects a request that holds an image over 3.75 MB or one whose bytes do not match its declared format. The tool result stays in history, so one such image fails every later turn of the job.

**The 1568 px edge**: this is not a Converse limit (that is 8000 px). It is the edge above which, by Anthropic's vision guidance, a Claude model resizes an image before it reads it. The edge is fixed. With the hook on, a larger image from any tool is downscaled, and becomes a JPEG (quality 85) unless it has transparency, also for a model that could read it at full size.

**Memory and time**: a conversion can take about 370 MB, and two run at a time. The EXIF orientation is not applied. A caller waits at most 30 s for a conversion and then gets the error or note. A conversion that is still running keeps its thread until Pillow returns, so while two such conversions run, every image becomes a note after 30 s. A process exit also waits for a running conversion. The CPU time that a crafted image can cost inside Pillow is not limited.

**Replaces the Strands tool**: `strands-agents-tools` 0.9.0 removed its `image_reader`; this one keeps the tool name and input schema.

**Module-style tools**: a Strands tool defined as a module with `TOOL_SPEC`, such as `image_reader`, can be passed in `custom_tools` and named in `excluded_tool_names`.

## Requirements

- Python 3.11+
- AWS credentials configured (standard `boto3` credential chain), with Bedrock access for model inference
- The `agent-builder-agentic-mcp` binary on disk — see [agent-builder-agentic-mcp-aws-transform](https://pypi.org/project/agent-builder-agentic-mcp-aws-transform/)
- **Calling other AWS Transform agents**: Your AWS account must be allowlisted for the [AWS Transform composability initiative](https://aws.amazon.com/transform/partners/). Contact your Partner Development Manager (PDM) or apply through AWS Partner Central.

## License

Apache-2.0. See [LICENSE](LICENSE.txt) and [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt).
