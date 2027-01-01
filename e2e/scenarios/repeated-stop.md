# Scenario: a repeated stop makes one final checkpoint and reaches every live subagent

Verifies how the SDK's `AgentRuntimeServer` stops an agent and starts a session, the way a partner
developer would meet it: build an agent in Kiro whose tool sends two stop requests at the same time
to a second server object with a stub service, deploy and register that agent, and run the tool from
an AWS Transform job. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "repeated-stop",
  "title": "A repeated stop makes one final checkpoint and reaches every live subagent",
  "pr": 999999,
  "agent": "stoponce-",
  "chat_label": "Stop Once Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Stop-Once-Demo",
  "chat": {
    "run-check": {
      "has": ["179312"]
    }
  },
  "logs": {
    "has": ["Subagent 42 has already ended, skipping shutdown", "Stopped subagent 93"]
  }
}
```

**Limit:** the two stop requests go to a second server object in the agent's process, with a stub in
place of the service, because a real stop would end the agent before the runner reads the chat. The
run does not compare two sessions of one snapshot either: the tool sets the state of Python's
`random` back to the same point twice, as a restored snapshot does.

The number in the reply holds the three results: the subagents that were stopped (17 and 93), the
final checkpoints (1) and the different random values of two sessions (2). On the base commit it is
174221 (17 and 42 stopped, 2 checkpoints, 1 value), and both log lines are missing.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/server/base_server.py,
agent_builder_sdk/server/agent_runtime_server.py and
agent_builder_sdk/agentic_framework/agent_lifecycle.py.

Goal: in an AWS Transform job chat, the agent reports one number. It shows what the SDK's server does
with two stop requests that arrive at the same time, and with Python's random state at the start of
a session.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is an async function, stop_check(), with no arguments. It imports the SDK module
  agent_builder_sdk.agentic_framework.agent_lifecycle as agent_lifecycle and does exactly this:
  1. Stub service: a plain Python object that makes no request. list_agent_instances(**request)
     returns two pages. The first has the subagents "17" (RUNNING) and "42" (COMPLETED) and the
     nextToken "page-2". The page for that token has "93" (RUNNING) and no nextToken. Each entry
     has agentInstanceId, agentType "SUB_AGENT" and agentInstanceStatus.
     stop_agent(**request) adds the agentInstanceId to a list and returns an empty dict.
     update_agent_instance(**request) returns an empty dict.
  2. Server: one object of the SDK's AgentRuntimeServer, with an agent_factory that returns None and
     a new folder from tempfile.mkdtemp() as storage_dir. Never start it. Set its initialized to
     True, and its checkpoint_service.manager to a plain Python object whose force_checkpoint()
     adds 1 to a counter, sleeps 0.2 seconds with time.sleep and returns True.
  3. Two stops: make an agent_lifecycle.AgentInstanceManager with the stub as client and the
     workspace_id, job_id and agent_instance_id of agent_lifecycle.get_agent_instance_manager().
     With unittest.mock.patch.object(agent_lifecycle, "get_agent_instance_manager",
     return_value=<that manager>), await asyncio.gather of two calls of the server's handle_jsonrpc,
     each with a JSON-RPC 2.0 request for the method "atx_agent/stop" and params with the
     agentInstanceId "demo-agent".
  4. Two sessions: keep random.getstate(). Two times: call random.setstate with the kept state,
     create a new server object as in step 2 but change nothing on it, await its
     ensure_initialized with a JSON-RPC 2.0 request for the method "atx_agent/handshake" and empty
     params, and take random.random().
  5. Return one string of digits with nothing between its parts: the IDs in the stub's list, in
     order, then the counter after step 3, then how many different numbers step 4 gave (1 or 2).
- The tool copies no SDK code and catches no error.
- The system prompt says: when the user asks for the stop check, always call stop_check, and reply
  with the number it returns. Never give a number that the tool did not return.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, show me the model's tool list (it must hold
stop_check), and call stop_check directly with /kiro/.venv/bin/python, with made-up IDs and a
made-up auth token. Show me the number. Do not build or deploy yet.
```

Expected: the tool list holds `stop_check`, and the number is the one of the `chat` check. On the
base commit the tool stops `42`, which has ended, and misses `93`.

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
and the chat UI label from the registry's reply.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send the message below. A first reply that
says the agent is working on your request is not the answer: wait for the next one (up to five
minutes).

```web run-check
Call your stop_check tool now and tell me the number it returns.
```

Expected (`chat` check): the reply holds the number, which the model can only get from the tool. Then
the `logs` check: the agent's log has the SDK's own lines for the subagent that had ended and for
the live one of page 2.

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
