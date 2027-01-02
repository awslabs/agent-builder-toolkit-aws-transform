# Scenario: a user's turn reads that a tool of a notification turn is still running

Verifies what a user's turn reads while a turn that handles a platform notification is still inside
its tool, the way a partner developer would meet it: build an agent in Kiro that starts a long
import in a notification turn, deploy and register it, and ask about the import in an AWS Transform
job. Every prompt below is typed verbatim by the simulated builder. Placeholders in `{braces}` are
filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "live-tool-call-label",
  "title": "A user's turn reads that a notification turn's tool is still running",
  "pr": 168,
  "agent": "livecall-",
  "chat_label": "Running Import Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Running-Import-Demo",
  "chat": {
    "history-check": {
      "has": ["run_import result: status success, still running yes, did not complete no"]
    }
  },
  "logs": {
    "has": ["run_import result: status success, still running yes, did not complete no"]
  }
}
```

**Limit:** no platform notification is sent in this run. The agent's own tool starts the
notification turn, with the SDK's orchestrator and the real model, on the conversation repository
that the chat uses. The result line comes from a tool that reads the messages that the model reads, so
it does not show what the model makes of them. On the base commit the line is "run_import result:
status error, still running no, did not complete yes".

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
installed SDK source in /kiro/.venv, including its conversation repository
(orchestrator_strands/conversation).

Goal: in an AWS Transform job chat, the user starts a long import that runs in a turn of its own,
like the turn for a platform notification. While it runs, a tool reports what the model of the user's
turn reads about it.

Fixed choices:
- One FileMultiSourceConversationRepository on the storage_dir that the server gives the agent
  factory. Create two orchestrators with the SDK's create_default_async_orchestrator, both with
  that repository as conversation_repository, both on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add no MCP clients.
- The import orchestrator has one custom tool, run_import, async and with no arguments. It sets an
  asyncio.Event, sleeps for 1800 seconds and returns "imported 120 files". Its system prompt says:
  when a form is submitted, call run_import once.
- The chat orchestrator, which the agent factory returns, has two custom tools, start_import and
  history_check. start_import is async and has no arguments. It starts an asyncio task with
  context=contextvars.Context(), so that the import turn gets a context of its own, and keeps a
  reference to the task. The task calls the import orchestrator's process_message_async with a
  ProcessMessageRequest: the text "The user submitted the upload form." and a ConversationContext
  with user_id=None, agent_instance_id=None and an A2AContext with a new context_id. With neither ID
  the SDK runs it as a notification turn.
  The tool waits at most 90 seconds for the event and returns "import started", or raises an error.
- history_check is a strands tool with @tool(context=True) that takes only tool_context. It calls a
  function history_line(messages) with tool_context.agent.messages, which are the messages that the
  model reads, logs the returned line at INFO with a module logger from logging.getLogger(__name__),
  and returns it. history_line finds the toolUse block named run_import and the toolResult block with
  the same toolUseId, and returns one line in this form:
  run_import result: status <status>, still running <yes or no>, did not complete <yes or no>
  <status> is the status of the toolResult. Each word is yes when the text of the toolResult holds
  "still running" or "did not complete", and no when it does not. When there is no such block,
  history_line raises an error.
- The chat orchestrator's system prompt says: when the user asks to start the import, call
  start_import once and say that it started. When the user asks for the history check, call
  history_check and reply with the line it returns, unchanged. Never make up a result; if a tool
  fails, show its error.
- Write nothing to the repository or its files yourself, and do not change the SDK.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Call the agent factory the way the server does, with a temporary storage dir, and show me the chat
orchestrator's tool list. Give the import orchestrator a small strands Model subclass in place of
its model, which asks for run_import. Call start_import directly with /kiro/.venv/bin/python. Then
set conversation_source_type to MessageSourceType.USER and conversation_source_id to "local-user"
(agent_builder_sdk.orchestrator_strands.conversation), print the role and the content blocks of
each message that the repository's get_conversation_history_for_agent returns, print what history_line
returns for these messages, and cancel the task. Show me the output. Do not build or deploy yet.
```

Expected: the tool list holds `start_import` and `history_check`. The history holds the form message,
the `run_import` call, a user message with the result of that call, and an assistant placeholder text.
At the PR commit the line is the one in the feature check; on the base commit it is "run_import
result: status error, still running no, did not complete yes".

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
job with the **{chat_label}** agent and rename it. Then send the two messages in order, the second
one after the answer to the first and within 20 minutes of it. A first reply that says the agent is
working on your request is not the answer: wait for the next one (up to five minutes).

```web start
Start the import.
```

Expected: the agent says that the import started.

```web history-check
Run the history check and show me its result line.
```

Expected (`chat` check): the line says that the result of the call is no error, that the call still
runs, and that it is not reported as stopped. Then the `logs` check: the agent's log has the same line.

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
