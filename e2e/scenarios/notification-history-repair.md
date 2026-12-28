# Scenario: a notification turn that stopped inside a tool does not break the user's chat

Verifies the notification history repair (PR #107) the way a partner developer would meet it: build
an agent in Kiro whose job history holds a platform notification turn that stopped inside a tool,
deploy and register it, and chat with it in an AWS Transform job. Every prompt below is typed
verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

A user's turn sends the model the user's own history and then the notification conversation. Amazon
Bedrock refuses a request in which a tool call has no result in the next message. Without the PR,
the open call reaches Bedrock as it is stored, so every chat message of the job fails and no
answer comes. With it, the SDK adds an error result to the loaded history.

```json scenario
{
  "id": "notification-history-repair",
  "title": "A notification turn that stopped inside a tool does not break the user's chat",
  "pr": 107,
  "agent": "notifrep-",
  "chat_label": "Notification Repair Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Notification-Repair",
  "chat": {
    "ask-upload": {"has": ["91787"]},
    "ask-total": {"has": ["245000"]}
  }
}
```

The agent computes the upload number in code and stores it only in the input of the open tool call.
So a reply that holds it proves two things: the open call was in the request, and Bedrock accepted
the request. `ask-total` checks that a later turn of the same job works too.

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
added. `pkg-proof` must say `ok: true`. The agent image installs the SDK from the commit, so the
power's MCP server can keep running the released toolkit.

## 2. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its conversation repository
(orchestrator_strands/conversation).

Goal: in an AWS Transform job chat, the agent answers the user although an earlier turn, which
handled a platform notification, stopped inside a tool and never got the tool's result. The agent
starts with such a history, so I can test it without a real crash.

Fixed choices:
- One FileMultiSourceConversationRepository on the storage_dir that the server gives the agent
  factory. Create the orchestrator with the SDK's create_default_async_orchestrator and pass the
  repository as conversation_repository. Add no MCP clients.
- One custom tool, preflight_upload(upload_id: str), which returns "preflight queued".
- After it creates the orchestrator, the agent factory writes the stopped turn, but only when the
  repository's notification conversation is empty. Set the SDK's conversation_source_type context
  variable to MessageSourceType.NOTIFICATION, then store exactly two messages with the
  repository's add_message_for_agent:
  1. role user, one text block: "A new upload is ready for its preflight check."
  2. role assistant, one toolUse block: name "preflight_upload", toolUseId "preflight-1", input
     {"upload_id": str(263 * 349)}.
  Store no toolResult for it: that is the point of the test. Do not work around the open call
  anywhere in the agent, and do not write to the repository's files yourself.
- Compute the upload number in code only, as above. Do not write the product as digits in the
  source, the system prompt, a tool description or a log line.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt holds the inventory: payments-api (Java, 120000 lines of code), ledger-svc
  (.NET, 80000), portal-web (Node.js, 45000). It says: answer in at most two sentences and give
  sums as a single number. When the user asks which upload a preflight check was started for,
  answer with the upload_id of that call in the conversation history, or say that you see none.
  Never call preflight_upload unless the user asks you to start a new check.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Call the agent
factory the way the server does, with a temporary storage dir. Set conversation_source_type to
MessageSourceType.USER and conversation_source_id to "local-user", and print the role and the
content blocks of each message that the repository's get_conversation_history_for_agent returns.
Then print the messages stored in the notification conversation. If the open call has no result in
the returned history, stop and tell me: do not change the SDK or the stored messages. Do not build
or deploy yet.
```

Expected: the returned history holds four messages: the notification, the `preflight_upload` call,
a user message with a `toolResult` of status `error` for `preflight-1`, and an assistant
placeholder text. The stored notification conversation still holds only the first two.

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

Expected: `success: true`, version 1.0.0 `ACTIVE`. The runner's account check reads
jobOrchestrator and the chat UI label from the raw registry reply: the SDK's service model has
neither field in the `GetAgentVersion` output, so the parsed reply does not show them.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it. Then send the two messages in order, the second
one after the reply to the first.

```web ask-upload
Which upload was the preflight check started for? Give me its number.
```

Expected (`chat`): the reply holds the upload number. Without the PR, Bedrock refuses the request
and no answer with the number comes.

```web ask-total
How many lines of code do all three applications have together?
```

Expected (`chat`): the reply gives the total, 245000.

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
