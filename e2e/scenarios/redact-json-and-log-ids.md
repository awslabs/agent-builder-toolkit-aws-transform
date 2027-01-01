# Scenario: redacted JSON keeps its names, and the SDK's log shows no user ID

Verifies two changes of the SDK's redaction the way a partner developer would meet them: build an
agent in Kiro whose tool redacts a JSON reply and counts the log lines that hold the user's ID,
deploy and register that agent, and run the tool from an AWS Transform job. Every prompt below is
typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "redact-json-and-log-ids",
  "title": "Redacted JSON keeps its names, and the SDK's log shows no user ID",
  "pr": 999999,
  "agent": "redjson-",
  "chat_label": "Redact JSON Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Redact-JSON-Demo",
  "chat": {
    "run-check": {
      "has": ["JSON reply: db.password=<redacted> db.port=5432",
              "SDK log: 0 lines with the user ID, log ID found yes"],
      "lacks": ["fake-pass-0001"]
    }
  },
  "logs": {
    "lacks": ["fake-pass-0001"]
  }
}
```

The password is fake. On the base commit `scrub` removes the name `password` with its value, so the
reply is not JSON any more and the first line says so. The SDK also logs the ID of the user who sends
the message, so the second line counts at least one line with it. The tool reads the user ID of the
real chat message and shows only the count, so the ID is in no transcript.

**Limit:** the user's message arrives through the queue, so the run checks the SDK's `Set source
context` line. The log lines of a streaming turn have unit tests only.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/util/redact.py.

Goal: in an AWS Transform job chat, the agent reports what the SDK's scrub does with a JSON reply
and whether the SDK's own log lines hold the ID of the user.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- When the agent module loads, it adds one logging.Handler to the logger "agent_builder_sdk". The
  handler appends record.getMessage() of each record to a collections.deque with maxlen=1000.
- The tool is redaction_check(), an async function with no arguments. It does exactly this:
  1. Build the text json.dumps({"db": {"password": "fake-pass-0001", "port": 5432}}) and call scrub
     from agent_builder_sdk.util.redact on it. Parse the result with json.loads. The first line is
     "JSON reply: " and then, for each name and value of the parsed "db" object, "db.<name>=<value>",
     with one space between them. When json.loads raises ValueError, the first line is
     "JSON reply: not JSON after scrub".
  2. Read the user ID of this message from conversation_source_id.get() of the SDK module
     agent_builder_sdk.orchestrator_strands.conversation.repository. Count the collected log
     messages that hold it. Then import log_id from agent_builder_sdk.util.redact and look for
     log_id(<the user ID>) in the collected messages: the word is yes when a message holds it, and
     no when none does or when the import raises ImportError. The second line is
     "SDK log: <count> lines with the user ID, log ID found <yes or no>".
  3. Return the two lines. Never return, print or log the user ID.
- The tool copies no SDK code.
- The system prompt says: when the user asks for the redaction check, call redaction_check and reply
  with the two lines it returns, unchanged, inside one code block. Never make up a result; if the tool
  fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Call configure_logging(), build the agent the way the container's entrypoint does, and show me the
model's tool list (it must hold redaction_check). Then, in one async function, call the agent's
_set_current_source_context(MessageSourceType.USER, "demo-user-0001"), as the SDK does for each chat
message, and await redaction_check directly with /kiro/.venv/bin/python. Show me the two lines. Do not
build or deploy yet.
```

Expected: the tool list holds `redaction_check`. At the PR commit the first line has both names, with
`<redacted>` as the password, and the second has a count of 0 and `yes`. On the base commit the first
line says that the reply is not JSON, and the second has a count of 1 and `no`.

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
Run the redaction check and show me its two result lines.
```

Expected (`chat` check): the first line has the name `password` with `<redacted>` and the port, and the
second has a count of 0 and `yes`. Then the `logs` check: the agent's log does not hold the fake
password.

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
