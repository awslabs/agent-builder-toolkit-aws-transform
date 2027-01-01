# Scenario: a turn that reaches the output limit recovers or says so in AWS Transform chat

Verifies the output-limit recovery the way a partner developer would meet it: build an agent in Kiro
whose model stops at its output limit, deploy and register that agent, and use it in an AWS
Transform job. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "output-limit-recovery",
  "title": "A turn that reaches the output limit recovers or says so in the job chat",
  "pr": 999999,
  "agent": "outlimit-",
  "chat_label": "Output Limit Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Output-Limit-Demo",
  "chat": {
    "tool-drill": {
      "has": ["1b43f45e"],
      "lacks": ["Error processing request", "maximum token limit"]
    },
    "reply-drill": {
      "has": ["I reached my output limit here", "this answer is not complete"],
      "lacks": ["Error processing request", "maximum token limit"]
    }
  },
  "logs": {
    "has": ["Tool call cut off at the output limit; retrying it in smaller steps",
            "Model call cut off at the output limit (no tool call to retry); ending the turn"]
  }
}
```

The model really stops at its limit in the reply drill: its `max_tokens` is 400 and the message asks
for 800 words. In the tool drill, the agent's model plays one cut-off tool call itself, because a real
model does not stop inside a tool call on demand; the call after it is a real Bedrock call. The tool's
receipt is a hash that no prompt holds, so it is in the chat only when the tool ran after the cut-off
call. On `main` both turns end after one model call with the text of the strands exception, and the
two log lines do not exist. The run does not use streaming; the unit tests cover it.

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
installed SDK source in /kiro/.venv, including
agent_builder_sdk/orchestrator_strands/hooks/transient_retry_strategy.py.

Goal: an agent for an output limit drill. In an AWS Transform job chat, I can see what the user gets
when the model stops at its output limit inside a tool call, and inside a reply.

Fixed choices:
- The model is a subclass of strands BedrockModel, LimitModel, with model_id
  "us.anthropic.claude-sonnet-5", max_tokens=400 and a boto client config with read_timeout=900.
  Its stream method looks at the last message. When that is a user message whose text holds
  "tool drill" (any case) and the instance has not played the cut-off call yet, it plays it once,
  without a call to Bedrock, and yields exactly these five events:
  {"messageStart": {"role": "assistant"}}
  {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "drill-1", "name": "save_note"}}}}
  {"contentBlockDelta": {"delta": {"toolUse": {"input": "{\"text\": \"The first part of a lo"}}}}
  {"contentBlockStop": {}}
  {"messageStop": {"stopReason": "max_tokens"}}
  Otherwise it yields the events of BedrockModel's own stream unchanged.
- Create the orchestrator with the SDK's async agent factory, with model=LimitModel(...), one custom
  tool and no MCP clients. Leave every retry and recovery setting at the SDK's default: pass no such
  option and no hook.
- The tool is save_note(text: str). It returns "saved, receipt " followed by the first 8 characters
  of hashlib.sha256(b"limit drill").hexdigest(). It ignores the text otherwise.
- The system prompt says: when the user asks for the tool drill, call save_note one time with one
  short sentence, then reply with the receipt that it returned. Never make up a receipt. When the
  user asks for a long text, write all of it in one reply, at the length the user asks for, and
  call no tool.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It needs no AWS credentials: set none, not even dummy ones. It writes only
in the agent folder or /tmp. Do not print the environment. Build the agent the way the container's
entrypoint does, with a storage folder in /tmp. Patch BedrockModel's own stream method with an async
generator that keeps the messages it gets and yields a finished text reply "ok". Then await the
agent's invoke_async("Run the tool drill") and show me how many times the patched method was called
and the text blocks of the last message it got. If invoke_async raises, show the class name of the
exception. Run it with /kiro/.venv/bin/python. Do not build or deploy yet.
```

Expected: one call of the patched method, and its last message holds my text and then the SDK's own
notice that the tool did not run and that the work must be done in smaller steps. On the base commit
`invoke_async` raises `MaxTokensReachedException` and the patched method is never called.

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
job with the **{chat_label}** agent and rename it, then send the two messages below, the second one
after the answer to the first. A first reply that says the agent is working on your request is not
the answer: wait for the next one (up to five minutes).

```web tool-drill
Run the tool drill and show me the receipt.
```

Expected (`chat` check): the agent answers with the receipt of the tool, and no error text.

```web reply-drill
Write a text of at least 800 words about how to plan a database migration.
```

Expected (`chat` check): the agent's text stops in the middle, and below it is the SDK's note that
the answer is not complete, with a **Continue** reply button. Then the `logs` check: the agent's log
has one line for the retried tool call and one for the reply that was cut off.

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
