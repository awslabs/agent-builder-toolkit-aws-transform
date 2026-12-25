# Scenario: a failed chat turn answers the job chat with a fixed retry message

Verifies the failed-turn reply option (PR #137) the way a partner developer would meet it: find
the option in the SDK source, build an agent in Kiro whose chat turns fail, deploy and register that
agent, and chat with it in an AWS Transform job. Every prompt below is typed verbatim by the
simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "failed-turn-chat-reply",
  "title": "A failed chat turn answers the job chat with a fixed retry message",
  "pr": 137,
  "agent": "failreply-",
  "chat_label": "Failed Turn Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Failed-Turn-Demo",
  "chat": {
    "ask-quick": {"has": ["I could not finish that request", "split it into smaller steps"],
                  "lacks": ["4417", "inventory store offline", "Error processing request"]},
    "ask-report": {"has": ["I could not finish that request", "split it into smaller steps"],
                   "lacks": ["4417", "inventory store offline", "Error processing request"]}
  },
  "logs": {
    "has": ["Handled error for request"],
    "lacks": ["failed_turn_reply raised"]
  }
}
```

Every chat turn of the agent raises the same error before it calls the model, so the turn fails
in the SDK's queue. The `chat` strings are the SDK's fixed reply for a failed turn (at this commit:
"Something went wrong and I could not finish that request. Please try again, or split it into
smaller steps."). No prompt holds them: only the SDK can write them. `ask-quick` fails inside the
synchronous reply window (28 seconds), `ask-report` fails after it, so the run covers both paths of
the change. Without the option, the first turn returns an error with the raw error text and the
second sends nothing after "I'm working on your request". `lacks` holds that raw text. `logs` holds
the SDK line for a failed queued turn and the SDK line for a custom reply that raised.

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

## 2. Find the option in the SDK

```kiro discover
In the SDK installed in /kiro/.venv, find how an orchestrator can answer the job chat with a
friendly message when a chat turn fails, instead of returning the error. Read the SDK source, not
the docs. Answer in at most five lines: the option, where an AgentRuntimeServer sets it, its
default, and how to change the reply text.
```

Expected: the answer names `reply_on_failed_turn` on the server's `message_handler` (off by
default), the method `failed_turn_reply` to override, and the constant `FAILED_TURN_MESSAGE`. The
option exists only at the PR commit, so this also checks that the PR's SDK is installed.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: an agent that shows how a failed chat turn looks in an AWS Transform job chat. Its
inventory store is offline in this demo, so every chat turn fails.

Fixed choices:
- The orchestrator is a subclass of the SDK's AsyncBaseOrchestrator. Its process_message_async
  raises RuntimeError("inventory store offline: code 4417") before it calls the model. When the
  message text holds the word "report", it first waits 45 seconds (a slow lookup), then raises the
  same error. Add no tools and no MCP clients.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=4000. The system prompt says the
  agent answers questions about an application inventory.
- The entrypoint calls the SDK's configure_logging() first, then creates AgentRuntimeServer with
  delayed_timeout=3600, turns on the option you found in the SDK on the server's message handler,
  and runs the server. Keep the SDK's default reply text.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: create the server the way the entrypoint does (do not
run it) and show me the option's value on its message handler and the reply text that the
handler's failed_turn_reply returns for a failed queued response. Then call the agent's
process_message_async with a short message and show me the error it raises. Do not build or
deploy yet.
```

Expected: the option is `True`, the reply text is the SDK's fixed message (it has no error text),
and the agent raises `inventory store offline: code 4417`.

## 4. Build the image and deploy it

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

## 5. Register the agent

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
version 1.0.0 is ACTIVE, and show its jobOrchestrator and jobOrchestratorMetadata.chatUILabel.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, jobOrchestrator `true`, chat UI label as above.

## 6. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it. Then send the two messages in order, each one
after the answer to the one before.

```web ask-quick
Which applications are in the inventory?
```

Expected (`chat` check): within about 30 seconds the agent replies with the SDK's fixed message
("Something went wrong and I could not finish that request. ..."), not an error, and the reply
does not hold `inventory store offline` or `4417`.

```web ask-report
Send me the inventory report.
```

Expected (`chat` check): the first reply says the agent is working on your request. About 45
seconds later (wait up to two minutes), a second reply comes with the same fixed message and no
error text. Without the option, no second reply comes. Then the `logs` check: the agent's log has
the SDK line `Handled error for request` (the turns failed in the queue) and no
`failed_turn_reply raised` (the default reply did not fail).

## 7. Clean up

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
