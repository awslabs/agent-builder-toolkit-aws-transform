# Scenario: /ping keeps answering while a slow agent factory builds the agent

Verifies the off-loop agent build (PR #144) the way a partner developer would meet it: build an
agent in Kiro whose synchronous factory takes 20 seconds and calls the server's own `/ping` during
that time, deploy and register that agent, and ask it in an AWS Transform job how many calls were
answered. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "ping-during-agent-build",
  "title": "/ping keeps answering while a slow agent factory builds the agent",
  "pr": 144,
  "agent": "slowbld-",
  "chat_label": "Slow Build Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Slow-Build-Demo",
  "chat": {
    "ask-pings": {"has": ["pings answered during the build: 5 of 5"]}
  },
  "logs": {
    "has": ["pings answered during the build: 5 of 5"],
    "lacks": ["ping not answered"]
  }
}
```

The server builds the agent on its first request in the job. On the base commit a synchronous
factory runs on the server's event loop, so `/ping` gets no answer until the factory returns: each
call times out, the count is `0 of 5`, and the log has five `ping not answered` lines. With the
change the factory runs in a worker thread and all five calls are answered. No prompt holds the
passing line, and the `logs` check reads the line that the factory itself logs, so a reply that
guesses the count does not pass.

Not checked here: the calls that AgentCore itself makes to `/ping` (the runner cannot read them),
and `StatelessAgentRuntimeServer`, which has the same change and is covered by the SDK's unit
test `test_ping_during_agent_build.py`.

## 1. Install the toolkit from the pull request

Open Kiro, select Claude Opus 5.5, install the AWS Transform Agent Toolkit power, and click
**Try power**. After its first approval (or about a minute), send:

```kiro install
Continue the onboarding. I'm testing a pre-release of this toolkit: pull request #{pr}, commit
{commit}. We'll build the agent image with AWS CodeBuild, so a local container runtime
(finch/docker) isn't needed.
- Install the toolkit packages from that commit, not from PyPI, into /kiro/.venv (run from
  /kiro; create nothing else). Use this command as is, then add pytest==9.2.0:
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
installed SDK source in /kiro/.venv, including AgentRuntimeServer.

Goal: in an AWS Transform job chat, the agent reports whether its server kept answering /ping
while the agent was being built.

Fixed choices:
- The agent factory that the entrypoint gives to AgentRuntimeServer is a plain synchronous
  function, def agent_factory(mcp_client, storage_dir, **kwargs), not async def. It is slow on
  purpose. It does exactly this, in its own thread, with no other threads and no asyncio:
  1. Run 5 rounds of 4 seconds each. A round sends one GET to http://127.0.0.1:8080/ping with
     urllib.request and timeout=3, and counts it as answered if the status is 200. If the call
     raises OSError, log at WARNING "ping not answered: " followed by the error. Then time.sleep
     for the rest of the 4 seconds.
  2. Log at INFO the line "pings answered during the build: <count> of <rounds>", for example
     "pings answered during the build: 3 of 5", and keep it in a module variable.
  3. Return the orchestrator from the SDK's create_default_async_orchestrator, on BedrockModel
     "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
     read_timeout=900, with one custom tool and no MCP clients.
- The tool is build_ping_report(), with no arguments. It returns the line from the module
  variable, and does not call /ping itself.
- The system prompt says: when the user asks about the pings, call build_ping_report and reply
  with the line it returns, unchanged. Never make up a result; if the tool fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer on its
  default port 8080 with delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls, as one script with /kiro/.venv/bin/python. The script
first patches botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. It
needs no AWS credentials: set none, not even dummy ones. It writes only in the agent folder or
/tmp. Create the AgentRuntimeServer the way the entrypoint does, but serve its app with
uvicorn.Server on 127.0.0.1 port 8080 as an asyncio task. When the server has started, await
server._create_agent(None) in the same event loop (this is how the server builds the agent on its
first request), then stop the server. Show me the model's tool list (it must hold
build_ping_report), the line that build_ping_report returns, and that agent_factory is not a
coroutine function. Do not build or deploy yet.
```

Expected: the tool list holds `build_ping_report`, the factory is synchronous, and the line has
the form `pings answered during the build: <count> of 5`. At the PR commit the count is 5; on the
base commit it is 0.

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
  for linux/arm64, and pushes the :latest tag.
- Start the build and wait for SUCCEEDED.
Then deploy the pushed image with the toolkit's deploy_agent_to_agentcore, using the existing
AgentCoreExecutionRole. Wait until the runtime is READY and report the runtime ID and the exact
runtime ARN. Do not register the agent yet.
```

```kiro deploy-check
Show the runtime's network mode and environment variables.
```

Expected: build SUCCEEDED, runtime READY, network mode `PUBLIC`, `REGION=us-east-1`,
`STAGE=prod`.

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
job with the **{chat_label}** agent and rename it, then send the message below. The agent needs
about 20 seconds to start. A first reply that says the agent is working on your request is not the
answer: wait for the next one (up to five minutes).

```web ask-pings
How many pings did your server answer while you were being built?
```

Expected (`chat` check): the reply is the tool's line with 5 of 5 pings answered. Then the `logs`
check: the agent's log has the same line, written by the factory, and no `ping not answered` line.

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
