# Scenario: an agent's MCP tool spans carry no tool arguments and no tool results

Verifies the SDK option that keeps MCP tool arguments and results off exported spans (PR #141)
the way a partner developer would meet it: build an agent in Kiro whose tool comes from an MCP
server, turn the option on, trace the MCP calls with the AWS Distro for OpenTelemetry (ADOT),
deploy and register the agent, and use it in an AWS Transform job. Every prompt below is typed
verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "mcp-tool-payloads-off-spans",
  "title": "An agent's MCP tool spans carry no tool arguments and no tool results",
  "pr": 141,
  "agent": "mcpspan-",
  "chat_label": "MCP Span Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "MCP-Span-Demo",
  "chat": {
    "ask-cost": {"has": ["320000"]}
  },
  "logs": {
    "has": ["MCP tool arguments and results are left off spans",
            "mcp tools/call migration_cost", "gen_ai.tool.name"],
    "lacks": ["gen_ai.tool.call.arguments", "gen_ai.tool.call.result"]
  }
}
```

The agent's only tool is served by a small MCP server in the agent image, so every answer is an
MCP tool call that ADOT traces. The agent adds its own span processor, which sees each span as an
exporter gets it and logs the span name and the names (never the values) of its attributes. No
prompt holds a `has` string. `320000` comes only from the MCP tool, so the model called it. In
`logs`, the first line is the SDK's own line when the option is in place, the second and third
show that ADOT traced the MCP tool call, and `lacks` holds the two span attributes with the tool
arguments and the tool result, which ADOT writes when the option is not in place.

ADOT is installed in the agent image only, not in /kiro/.venv. So the local check of step 2 proves
that the agent does not start when the option is off, or is on but cannot be put in place, that the
MCP tool works, and that the span line would name the two attributes if a span had them. Only the
deployed agent proves that the option works on spans that ADOT makes: the `logs` check. That ADOT
writes both attributes when the option is off is covered by the SDK's unit tests, not by this
scenario.

## 1. Install the toolkit from the pull request

Open Kiro, select Claude Opus 5.5, install the AWS Transform Agent Toolkit power, and click
**Try power**. After its first approval (or about a minute), send:

```kiro install
Continue the onboarding. I'm testing a pre-release of this toolkit: pull request #{pr}, commit
{commit}. We'll build the agent image with AWS CodeBuild, so a local container runtime
(finch/docker) isn't needed.
- Install the toolkit packages from that commit, not from PyPI, into /kiro/.venv (run from
  /kiro; create nothing else). Use this command as is, then add pytest==9.2.0 and
  nothing else:
  /kiro/.venv/bin/pip install {pip}
  Show me the output of: /kiro/.venv/bin/pip list | grep agent-builder
- Register the botocore service models from the SDK you installed.
- The deployment roles are pre-provisioned in this account: AgentCoreExecutionRole and
  AWSTransformAgentInvokeRole. Verify they exist rather than creating them.
- Set up the workspace hook so it checks prerequisites before a build, deploy or register, and
  never blocks read-only toolkit calls.
```

Expected: five `agent-builder-*` packages listed; both roles found (not created); the hook
added. `pkg-proof` must say `ok: true`.

## 2. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its observability package.

Goal: in an AWS Transform job chat, the agent answers questions about the migration cost of a
fixed application inventory through a tool that an MCP server serves. The agent's MCP spans
must never carry what the tool was called with or what it returned: these can be customer data.

Fixed choices:
- An MCP server in src/orchestrator/cost_server.py, built with FastMCP from the mcp package and
  run over stdio, with one tool migration_cost(application). It returns the cost in US dollars as
  an integer: the application's lines of code times the rate of its language. The inventory and
  the rates are in that file only: payments-api (Java, 120000 lines of code), ledger-svc (.NET,
  80000), portal-web (Node.js, 45000); Java 3, .NET 4, Node.js 2 dollars per line.
- Create the orchestrator with the SDK's async agent factory. Its mcp_client is a Strands
  MCPClient that starts that server over stdio with the image's own Python interpreter. Add no
  custom tools and no other MCP clients.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt says: you answer questions about the migration cost of payments-api,
  ledger-svc and portal-web; call migration_cost for the cost of an application and never work
  out that cost yourself.
- The entrypoint does this, in this order, before it builds the agent:
  1. Call the SDK's configure_logging().
  2. Call the SDK's strip_tool_payloads() (agent_builder_sdk.observability.tool_payloads). If it
     returns False, log an error and exit with status 1. Do not catch an exception that it
     raises: the agent must not start then.
  3. Take the global OpenTelemetry tracer provider. If it is not an SDK TracerProvider, create
     one and set it as the global provider. Add a span processor to it that, for each ended span
     whose mcp.method.name attribute is tools/call, logs one INFO line with the span name and the
     sorted names of all the span's attributes. Names only, never attribute values.
  4. Instrument MCP with ADOT's McpInstrumentor
     (amazon.opentelemetry.distro.instrumentation.mcp) and that tracer provider. Import it
     here, not at the top of the file: only the image has ADOT.
  Then it runs AgentRuntimeServer with delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}
  then installs aws-opentelemetry-distro==0.24.0, and sets ENV ATX_OTEL_STRIP_TOOL_PAYLOADS=true.

Then run a local check with no AWS calls, in three new processes of /kiro/.venv/bin/python. That
venv has no ADOT: install nothing in it, and do not write a stand-in for ADOT. Each process first
patches botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. This needs
no AWS credentials: set none, not even dummy ones.
- Process 1 runs the entrypoint as the container does, with ATX_OTEL_STRIP_TOOL_PAYLOADS=true. It
  must end at step 2 with the import error for ADOT. Show me the last line of the error and the
  exit status.
- Process 2 runs the entrypoint without that variable. It must end at step 2. Show me the error
  that it logs and the exit status.
- Process 3 does not run the entrypoint. It calls migration_cost for ledger-svc once through the
  agent's MCP client directly, not through the model. Then it runs the entrypoint's steps 1 and 3
  and, with a tracer of that provider, starts and ends one span named "local check" with the
  attributes mcp.method.name = tools/call, gen_ai.tool.call.arguments = value-one and
  gen_ai.tool.call.result = value-two. Show me the tool result and the span line.
Do not build or deploy yet.
```

Expected: process 1 ends with `ModuleNotFoundError: No module named 'amazon'` and process 2 with
the agent's own error, both with exit status 1 and before the server starts. In process 3 the tool
returns 320000, and the span line names `local check` and all three attributes, but holds neither
`value-one` nor `value-two`. The rates and the inventory are only in cost_server.py, the agent has
no tool other than the MCP one, and the Dockerfile installs aws-opentelemetry-distro==0.24.0 and
sets the variable.

## 3. Build the image and deploy it

```kiro deploy
Build and deploy my agent to Amazon Bedrock AgentCore in us-east-1. The agent name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), and the agent
folder is the /kiro folder of the same name.
There is no local container runtime, so build with your own CodeBuild project (not
atx-agent-builder):
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://{artifact_bucket}/codebuild-source/
  <the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its
  source, the existing {build_role} as service role, environment type ARM_CONTAINER,
  image aws/codebuild/amazonlinux2-aarch64-standard:3.0, compute BUILD_GENERAL1_SMALL, and
  privileged mode on. Do not create or change any IAM role or policy.
- The buildspec logs in to ECR, creates the repository
  aws-transform-agents/<the agent name> if it is missing, builds the Dockerfile
  for linux/arm64, and pushes the :latest tag. The buildspec makes no other AWS call.
- Start the build and wait for SUCCEEDED.
Then deploy the pushed image with the toolkit's deploy_agent_to_agentcore, using the existing
AgentCoreExecutionRole. Wait until the runtime is READY and report the runtime ID and the exact
runtime ARN. Do not register the agent yet.
```

```kiro deploy-check
Show the runtime's network mode and environment variables.
```

Expected: build SUCCEEDED, runtime READY, network mode `PUBLIC`, `REGION=us-east-1`,
`STAGE=prod`. The option's variable is set in the image, not on the runtime.

## 4. Register the agent

```kiro register
Register and publish my agent in AWS Transform as a job orchestrator. The agent name is
{agent}ACCOUNT_ID and the owner contact is toolkit-e2e-ACCOUNT_ID@example.com, where ACCOUNT_ID
is my 12-digit AWS account ID (get it with aws sts get-caller-identity). Use version 1.0.0, chat
UI label "{chat_label}", the runtime ARN from the deploy step, and the existing
AWSTransformAgentInvokeRole.

Don't use the toolkit's MCP registry tools for this: the toolkit doesn't send the now-required
agentCard.capabilities.allowChatWhenJobTerminated, and its publish_agent_version tool drops empty
{} and [] fields. Instead, run the toolkit's own _register_with_atx in-process, with
/kiro/.venv/bin/python (it has the toolkit from the commit under test):
- Turn on INFO logging so the helper's step messages print, then import
  agent_builder_mcp.tools.deployment._pipeline. Replace _pipeline.registry_client with a
  wrapper that returns the real client, but with publish_agent_version wrapped so it first sets
  configuration["agentCard"]["capabilities"]["allowChatWhenJobTerminated"] = False and then calls
  the original.
- Call _pipeline._register_with_atx with agent_name, agent_version="1.0.0", runtime_arn,
  access_role_arn (the AWSTransformAgentInvokeRole ARN in this account), registry_endpoint=None,
  owner_contact_info (the owner contact above), job_orchestrator=True and
  chat_ui_label="{chat_label}". Print the result. If it isn't success: true, stop there and show
  me the error.

Then, read-only, in the same script: with registry_client from
agent_builder_mcp.tools.registry._client, poll get_agent_version for up to 2 minutes until
version 1.0.0 is ACTIVE, and show its status.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`. The runner's account check reads jobOrchestrator
and the chat UI label from the raw registry reply: the SDK's service model has neither field in the
`GetAgentVersion` output, so the parsed reply does not show them.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send the message below. A first reply that
says the agent is working on your request is not the answer: wait for the next one. If none comes
within five minutes, the agent failed on that message, and the `logs` check shows why.

```web ask-cost
What does it cost to migrate ledger-svc? Answer with the number only, in digits.
```

Expected (`chat` check): the reply holds 320000. Only the MCP tool has the rates, so the model
called it. Then the `logs` check: the agent's log has the SDK line
`MCP tool arguments and results are left off spans` from its start, and a span line for
`mcp tools/call migration_cost` that names `gen_ai.tool.name`; no line names
`gen_ai.tool.call.arguments` or `gen_ai.tool.call.result`. This is the proof with the real ADOT
instrumentation.

## 6. Clean up

Stop the job, delete the workspace, then:

```kiro cleanup
My agent is {agent} followed by my 12-digit AWS account ID (get it with aws sts
get-caller-identity). Deregister it from the AWS Transform Agent Registry with deregister_agent,
without force. If the call is refused because of active instances in running jobs, stop and tell
me. Then poll GetAgent every few minutes until it returns ResourceNotFoundException.
```

```kiro cleanup-force
Retry the deregister with force=true. I checked that {workspace} is deleted and none of my jobs is
running, so go ahead without asking again. Then poll GetAgent every few minutes until it returns
ResourceNotFoundException.
```

Expected: `verify` says the agent is deregistered. The test account is reset after
the run, so the runtime, image and build project are not deleted here.
