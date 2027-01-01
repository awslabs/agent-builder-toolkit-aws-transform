# Scenario: chips stay with their own reply, and a redelivered message runs one turn

Verifies the SDK's message handling when messages overlap, the way a partner developer would meet
it: build an agent in Kiro whose tool runs the SDK's queue and message handler with three test
messages, deploy and register that agent, and run the tool from an AWS Transform job. Every prompt
below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the
runner (see `e2e/README.md`).

```json scenario
{
  "id": "message-handling",
  "title": "Chips stay with their own reply, and a redelivered message runs one turn",
  "pr": 999999,
  "agent": "msghandl-",
  "chat_label": "Message Handling Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Message-Handling-Demo",
  "chat": {
    "run-check": {
      "has": [
        "acknowledgement of message two: 0 chips",
        "answer to message one: 1 chips",
        "message three: 1 turns, 1 delayed replies"
      ]
    }
  },
  "logs": {
    "has": ["was delivered again"]
  }
}
```

**Limit:** the chat cannot make the platform deliver a message again, and two users cannot write at
the same time in this run. So the tool gives the messages to the SDK's own `MessageHandler`, queue
and queue worker, with a small agent stub in place of the model. On the base commit the three lines
have other counts: the chip goes out with the acknowledgement of message two, and message three
runs two turns with two delayed replies. The SDK's log line is not there.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/messages/message_handler.py and
agent_builder_sdk/request_handler/queue_handler.py.

Goal: in an AWS Transform job chat, the agent reports what the SDK does with suggestion chips when
two messages overlap, and with a message that is delivered two times.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is async, is called message_check and has no arguments. It does exactly this:
  1. Make a QueueService with a new temporary folder as storage_path, a QueueRequestHandler on its
     request_queue and response_store, and a MessageHandler on the queue with timeout=1 and
     delayed_timeout=30. Start the QueueRequestHandler's start_processing as an asyncio task, with
     an async function that returns the agent stub.
  2. The agent stub has only async process_message_async(request). It counts its calls for each
     message text and returns a strands AgentResult with stop_reason "end_turn", an assistant
     message with the text "done", EventLoopMetrics() and an empty state. Before that:
     for "one" it waits for event A, calls add_suggestions(["Approve"]) from
     agent_builder_sdk.util.suggestions_manager, then waits for event B;
     for "three" it waits for event C; for "two" it waits for nothing.
  3. For the whole check, replace get_agentic_api_client in
     agent_builder_sdk.messages.message_handler with unittest.mock.patch.object by a function that
     returns a stub client. The stub's send_message keeps the message that it gets in its params,
     so no delayed reply leaves the agent.
  4. Each test message is an InvocationRequest with an A2AMessage: role user, kind message, one
     text part, its own messageId and contextId, and the SDK's source information extension with
     senderAgentInstanceId "ATX_CHAT". Build a new one for each send_message call.
  5. Overlap: start send_message for "one" as a task and 0.5 seconds later send_message for "two"
     as a task. When the first returns, set event A. When the second returns, set event B. Wait
     until the stub client has two messages.
  6. Delivered two times: forget the stored messages. Call send_message two times at the same time
     with asyncio.gather, for "three" with the same messageId and contextId. Then set event C, wait
     until the stub client has a message, and wait 3 seconds more.
  7. Cancel the worker task and return three lines:
     acknowledgement of message two: <n> chips
     answer to message one: <n> chips
     message three: <n> turns, <n> delayed replies
     The chips of a reply are the list under A2A_CHAT_SUGGESTIONS_EXT (agent_builder_sdk.utils) in
     its metadata, and <n> is 0 when the key is missing. The acknowledgement is what send_message
     returned for "two". The answer is the stored message with the contextId of "one". The turns
     are the stub's calls for "three".
  Each wait has a limit of 20 seconds, after which the tool raises an error.
- The tool copies no SDK code and changes no SDK class.
- The system prompt says: when the user asks for the message check, call message_check and reply
  with the three lines it returns, unchanged. Never make up a result; if the tool fails, show its
  error.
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
message_check), and call message_check directly with /kiro/.venv/bin/python, with made-up IDs and a
made-up auth token. Show me the three lines and the SDK's log line about the second delivery. Do not
build or deploy yet.
```

Expected: the tool list holds `message_check`. At the PR commit the lines say 0 chips, 1 chips, and
1 turns with 1 delayed replies. On the base commit they say 1 chips, 0 chips, and 2 turns with 2
delayed replies, and there is no log line.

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
Run the message check and show me its three result lines.
```

Expected (`chat` check): message two's acknowledgement has no chip, message one's answer has its
chip, and message three ran one turn. Then the `logs` check: the agent's log has the SDK's own line
for the second delivery.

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
