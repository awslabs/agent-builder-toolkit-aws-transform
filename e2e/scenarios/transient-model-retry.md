# Scenario: a model outage ends the turn with a Continue note in AWS Transform chat

Verifies the transient model retry feature (PR #132) the way a partner developer would meet it:
find it in the toolkit docs, build an agent in Kiro whose model fails on purpose, deploy and
register that agent, and use it in an AWS Transform job. Every prompt below is typed verbatim by
the simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "transient-model-retry",
  "title": "A model outage ends the turn with a Continue note in AWS Transform chat",
  "pr": 132,
  "agent": "retry-",
  "chat_label": "Retry Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Retry-Demo",
  "chat": {
    "ask-drill": {
      "has": ["so I stopped here", "Nothing was lost", "pick up from this step"],
      "lacks": ["Error processing request", "An internal error occurred",
                "ServiceUnavailableException", "Simulated Bedrock outage"]
    }
  },
  "logs": {
    "has": ["retry 1 of 2 in", "retry 2 of 2 in", "); ending the turn"],
    "lacks": ["Model call not retried", "after its output reached the client; not retried"]
  }
}
```

The agent's model fails on purpose: a `BedrockModel` subclass raises the Bedrock 503 error
`ServiceUnavailableException` before it calls Bedrock, on every call for a user message that holds
the words "outage drill". The SDK's retry strategy then makes all three model calls it allows, and
the turn ends with its note. `chat` holds parts of that note (`RESUME_NOTE` in
`transient_retry_strategy.py`), and `logs` the strategy's two retry lines and its last line. None
of these strings exists in the SDK on `main`: there a failed turn sends the raw exception or
nothing, after one model call.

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
does my agent retry a model call that fails with a transient Bedrock error". From the results,
answer in at most six lines: name the SDK class and the factory option that turn it on, its
default, and cite the doc entry you found.
```

Expected: the first result cites `[AgentBuilderSDK:TransientRetryStrategy]`; the answer names
`TransientRetryStrategy` and the factory option `enable_transient_retry`, on by default. Both
exist only at the PR commit, so this also checks the PR's SDK reference and search index.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: an agent for an outage drill. In an AWS Transform job chat, it answers in two sentences,
but its model is down for any message that asks for the outage drill, so I can see what the user
gets when Bedrock fails.

Fixed choices:
- The model is a subclass of strands BedrockModel, DrillModel, with model_id
  "us.anthropic.claude-sonnet-5", max_tokens=16000 and a boto client config with read_timeout=900.
  Its stream method looks at the last message: when that is a user message whose text holds
  "outage drill" (any case), it raises, before it calls Bedrock, botocore's ClientError with
  error code ServiceUnavailableException, message "Simulated Bedrock outage", HTTP status 503
  and operation name ConverseStream. Otherwise it yields the events of BedrockModel's own stream
  unchanged.
- Create the orchestrator with the SDK's async agent factory, with model=DrillModel(...). Leave
  every retry setting at the SDK's default: pass no retry option and no retry strategy. Add no
  tools and no MCP clients.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- The system prompt says: you are an outage drill assistant; answer in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls. The script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. It needs no AWS
credentials: set none, not even dummy ones. It writes only in the agent folder or /tmp. Build the
agent the way the container's entrypoint does, and show me the class name of the retry strategy the
orchestrator got from the factory and the class name of its model. Then call DrillModel's stream with one user message "Run the outage
drill" and show the exception it raises, its error code, and what the SDK's is_transient (next to
that retry strategy in the installed SDK) returns for it. Do not build or deploy yet.
```

Expected: the retry strategy is `TransientRetryStrategy`, the model is `DrillModel`, and the
stream raises `ClientError` with code `ServiceUnavailableException`, for which `is_transient`
returns `True`. The agent passes no retry option, so the PR's default turns the retry on.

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
version 1.0.0 is ACTIVE, and show its status.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`. The runner's account check reads jobOrchestrator
and the chat UI label from the raw registry reply: the SDK's service model has neither field in the
`GetAgentVersion` output, so the parsed reply does not show them.

## 6. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-drill
Run the outage drill.
```

Expected (`chat` check): within a few minutes the agent answers with the SDK's note that the
model didn't answer and that a reply of "Continue" picks up from this step, with a **Continue**
reply button, and no error text. A first reply that says the agent is working on your request is
not the answer: wait for the next one. Then the `logs` check: the agent's log has two retry
lines and the line that ends the turn, and no line that skipped a retry.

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
