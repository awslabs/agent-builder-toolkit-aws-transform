# Scenario: an agent sends a chat message with reply suggestions to the job creator

Verifies the `send_message` suggestions and targeting options (PR #136) the way a partner
developer would meet them: find the options in the toolkit docs, build an agent in Kiro that sends
a chat message with both, deploy and register that agent, and see the message and its suggestion
buttons in an AWS Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "chat-message-suggestions",
  "title": "An agent sends a chat message with reply suggestions to the job creator",
  "pr": 136,
  "agent": "chatsug-",
  "chat_label": "Wave Plan Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Wave-Plan-Demo",
  "chat": {
    "ask-plan": {"has": ["Wave plan, smallest first: portal-web, ledger-svc, payments-api",
                         "Start wave 1 with portal-web", "Start wave 2 with ledger-svc",
                         "Start wave 3 with payments-api"]}
  },
  "logs": {
    "has": ["A2A message sent successfully to ATX_CHAT"],
    "lacks": ["unexpected keyword argument", "Failed to send A2A message"]
  }
}
```

No prompt holds a `chat` string: the agent's tool sorts the inventory and builds the message and
the suggestion texts in its body, and the model never sees them. The first string shows that the
message reached the chat; the other three are the suggestion buttons, which the chat shows only
from the message's suggestions. `logs` holds the SDK's line for a sent message and the errors of a
call that the SDK refused or the service rejected. The tool sends after the model's reply, so the
message with the buttons is the last one in the chat.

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
added. `pkg-proof` must say `ok: true`. The power's MCP server keeps running the released
toolkit: Kiro's permission policy (rightly) doesn't let an agent rewrite `~/.kiro/settings`, so
step 2 runs the commit's own search code from the venv instead.

## 2. Find the feature in the docs

```kiro discover
The power's MCP server runs the released toolkit, so search the docs of the commit under test
directly: with /kiro/.venv/bin/python, call the toolkit's own documentation search (the function
behind its keyword_search MCP tool, in the agent_builder_mcp package installed there) for "how
can my agent send a message to the job chat with reply suggestions for one chat user". From the
results, answer in at most five lines: name the SDK function and its parameters for suggestions
and for the chat user, and cite the result you found.
```

Expected: the answer cites `[AgentBuilderSDK:send_message]` and names its `suggestions` and
`targeting` parameters, with the example `{"userSelection": "jobCreator"}`. The SDK docs list
these parameters only at the PR commit, so this also checks the PR's docs and search index.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its example research_topic tool.

Goal: in an AWS Transform job chat, the agent sends the job creator a migration wave plan as a
chat message with one reply suggestion for each wave.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory. Add one custom tool and no MCP
  clients.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The tool, send_wave_plan, takes the tool context the way research_topic does: it reads the
  A2A context from the invocation state, starts a background task (keep a strong reference to
  it) and returns "The plan is on its way." at once. Its docstring says only that it sends the
  migration wave plan to the chat.
- The inventory is a constant in the tool's module only: payments-api (120000 lines of code),
  ledger-svc (80000), portal-web (45000). The background task waits 5 seconds, sorts the
  applications by lines of code, smallest first, and calls the SDK's send_message from
  agent_builder_sdk.messages.a2a_message_helper once, with target_agent_instance_id="ATX_CHAT",
  the A2A context ID, and:
  - message: "Wave plan, smallest first: " and the application names in that order, joined
    with ", "
  - suggestions: for each application in that order, "Start wave <n> with <application>",
    with n from 1
  - targeting={"userSelection": "jobCreator"}
  If the call raises, log it with logger.exception and do not retry.
- The system prompt says: when the user asks for the migration plan, call send_wave_plan once
  and reply only "The plan is on its way."; never list the applications or the waves yourself.
  Answer other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does and show me the model's tool list (it must hold send_wave_plan). Then run the background
task once with a fake A2A context and the SDK's get_a2a_manager patched to a mock, and show me
the message that the mock received: its text, its metadata and its extensions. Do not build or
deploy yet.
```

Expected: the tool list holds `send_wave_plan`. The mock got one message whose text names the
three applications smallest first, whose metadata holds the three suggestions under the chat
suggestions extension and `{"userSelection": "jobCreator"}` under the message targeting extension,
and whose extensions list those two. The tool's docstring and the system prompt hold no
application name and no suggestion text.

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
job with the **{chat_label}** agent and rename it, then send the message below. The agent first
replies that the plan is on its way; wait up to two minutes for a second agent message after
that reply, and click none of its buttons.

```web ask-plan
Send me the migration plan.
```

Expected (`chat` check): the second message reads
`Wave plan, smallest first: portal-web, ledger-svc, payments-api` and shows three suggestion
buttons: `Start wave 1 with portal-web`, `Start wave 2 with ledger-svc` and
`Start wave 3 with payments-api`. The message comes to you as the job creator. Then the `logs`
check: the agent's log has the SDK line `A2A message sent successfully to ATX_CHAT`, and no
refused argument and no failed send.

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
