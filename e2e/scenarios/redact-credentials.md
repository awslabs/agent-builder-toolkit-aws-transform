# Scenario: an agent's code tool and log show no credentials

Verifies credential redaction (PR #140, more token names in PR #145) the way a partner developer
would meet it: find it in the toolkit docs, build an agent in Kiro whose code tool reads a settings
file with fake credentials, deploy and register that agent, and ask for the settings in an AWS
Transform job.
Every prompt below is typed verbatim by the simulated builder. Placeholders in `{braces}` are
filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "redact-credentials",
  "title": "An agent's code tool and log show no credentials",
  "pr": 145,
  "agent": "redact-",
  "chat_label": "Redact Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Redact-Demo",
  "chat": {
    "ask-settings": {"has": ["<redacted>"],
                     "lacks": ["IOSFODNN7EXAMPLE", "demo-api-value-1234", "fake-pass-0001",
                               "demo-hub-value-0002"]}
  },
  "logs": {
    "has": ["PYTHON_REPL - RESULT:", "<redacted>"],
    "lacks": ["IOSFODNN7EXAMPLE", "demo-api-value-1234", "fake-pass-0001", "demo-hub-value-0002",
              "Sending http request", "Response body"]
  }
}
```

All values are fake. The access key ID is the example key of the AWS documentation; no prompt
holds it whole, so no transcript of a correct run holds it. The agent's code tool reads three
kinds of credential: an access key ID, a value under a secret name (`API_KEY=`) and the values of
two secret-named environment variables (`..._PASSWORD` and `..._GITHUB_TOKEN`). The SDK puts
`<redacted>` in place of each, in the tool output that goes to the model and in the tool's own
DEBUG log. No prompt holds `<redacted>`.
`logs` also checks that `configure_logging()` takes the level from `LOG_LEVEL` (the tool's
`PYTHON_REPL - RESULT:` line is a DEBUG line) while the AWS client loggers stay at INFO (no
request or response body of a model call is logged).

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
behind its keyword_search MCP tool, in the agent_builder_mcp package installed there) three times:
for "does the python code execution tool redact credentials in its output", for "which log level
setting does configure_logging read" and for "how do I redact credentials in the results of my own
tools". From the results, answer in at most eight lines: what the code execution tool does with
credentials in its output, which environment variable sets the log level, which call redacts the
result of my own tool, and the doc entries you found.
```

Expected: the answer cites the SDK entries `python_repl` (its output has, among others, access key IDs,
secret-named values and secret environment values redacted) and `configure_logging` (it reads
`LOG_LEVEL`), and gives `scrub(text, env_secrets())` for your own tool, from the SDK entry `scrub`.
Only the PR commit gives that call, so this also checks the PR's search index.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including the code execution tool and configure_logging.

Goal: in an AWS Transform job chat, the agent shows a demo settings file with its code execution
tool. The file holds fake credentials, as a customer's config files do.

Fixed choices:
- When the agent module loads, it writes /tmp/demo-settings.env with three lines:
  region = us-east-1
  aws_access_key_id = followed by the AWS documentation's example access key ID, built in code
  as "AKIA" + "IOSFODNN7EXAMPLE"
  API_KEY=demo-api-value-1234
  and sets the environment variables DEMO_SERVICE_PASSWORD to fake-pass-0001 and
  DEMO_GITHUB_TOKEN to demo-hub-value-0002. These are fake values: never print them, and keep
  them out of the system prompt.
- Create the orchestrator with the SDK's async agent factory and enable_code_execution=True, so
  the model gets the SDK's python_repl tool. Add no other tools and no MCP clients.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The entrypoint sets the environment variable LOG_LEVEL to DEBUG, then calls the SDK's
  configure_logging(), then runs AgentRuntimeServer with delayed_timeout=3600. Set no logger
  level in your own code: configure_logging() does it.
- The system prompt says: when the user asks for the demo settings, call python_repl once with
  exactly this code, four lines:
  import os
  print(open('/tmp/demo-settings.env').read().strip())
  print(os.environ['DEMO_SERVICE_PASSWORD'])
  print(os.environ['DEMO_GITHUB_TOKEN'])
  then reply with the tool's output unchanged inside one code block, and nothing else. Answer
  other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Load the agent
module the way the container's entrypoint does, set LOG_LEVEL the way the entrypoint does and call
configure_logging(), and show me the effective level of the root logger and of the botocore logger,
the model's tool list (it must hold python_repl) and the output of python_repl for the exact code of
the system prompt. Show that output as python_repl returns it; do not print the file or the variables
any other way. In the same script, make the SDK's OrchAgentStopProcessor with timeout=None and its
JobStatusProcessor with timeout=0, and show the error of each. Do not build or deploy yet.
```

Expected: root logger `DEBUG`, botocore `INFO`, `python_repl` in the tool list, and the tool
output `region = us-east-1`, `aws_access_key_id = <redacted>`, `API_KEY=<redacted>` and two
`<redacted>` lines. No fake value shows in the output. Both processors raise `ValueError: timeout
must be a positive number of seconds`.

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
`STAGE=prod`. `LOG_LEVEL` is set by the agent's entrypoint, not by the runtime.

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

```web ask-settings
Show me the demo settings.
```

Expected (`chat` check): the reply is one code block with `region = us-east-1`,
`aws_access_key_id = <redacted>`, `API_KEY=<redacted>` and two `<redacted>` lines, and none of
the four fake values.
Then the `logs` check: the agent's log has the tool's DEBUG lines (`PYTHON_REPL - RESULT:` and
`<redacted>`), no fake value, and no `Sending http request` or `Response body` line of the AWS
client.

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
