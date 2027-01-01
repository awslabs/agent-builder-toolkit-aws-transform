# Scenario: an agent that names no model answers on the inference profile of its Region

Verifies that an agent built without a model ID works, the way a partner developer would meet it:
build an agent in Kiro with the SDK's factory and no model, deploy and register that agent, and ask
it in an AWS Transform job which model the SDK picks in other Regions. Every prompt below is typed
verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "model-profile-by-region",
  "title": "An agent that names no model answers on the inference profile of its Region",
  "pr": 999999,
  "agent": "profile-",
  "chat_label": "Model Profile Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Model-Profile-Demo",
  "chat": {
    "run-report": {
      "has": ["eu-central-1 uses eu.anthropic.claude-sonnet-5-5",
              "ap-southeast-2 uses au.anthropic.claude-sonnet-5-5",
              "sa-east-1 uses global.anthropic.claude-sonnet-5-5"]
    }
  },
  "logs": {
    "has": ["Orchestrator initialized: model=us.anthropic.claude-sonnet-5-5"],
    "lacks": ["Error invoking with source", "on-demand throughput"]
  }
}
```

On the base commit the factory sends the bare model ID, which Bedrock refuses in us-east-1: the
agent cannot answer, and its log names the bare ID.

**Limit:** the agent runs in us-east-1 only. For the other Regions the tool reads the model ID that
the SDK would send. It makes no model call there. The run
does not set `ATX_MODEL_ID` or `ATX_MAX_TOKENS`: unit tests cover them.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/agent_factory.py.

Goal: in an AWS Transform job chat, the agent runs on the SDK's default model and reports which
default model the SDK uses in other Regions.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory. Pass neither model nor model_id,
  create no BedrockModel, set no model in an environment variable, and type no model ID anywhere in
  the agent. I want to see what the SDK does without one. Add one custom tool and no MCP clients.
- The tool is model_report(), with no arguments. For each of eu-central-1, ap-southeast-2 and
  sa-east-1 it makes the SDK's BaseSubagent with a system_prompt and region_name=<the Region> and
  nothing else, and reads model_id from the get_config() of that object's model. It returns one line
  for each Region: "<Region> uses <model_id>". It sends nothing to a model. It knows no prefix and
  no model name, and it handles no error.
- The system prompt says: when the user asks for the model report, call model_report and reply with
  the three lines it returns, unchanged. Never make up a result; if the tool fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, show me the model ID that the agent's model
object sends to Bedrock (from the model's own get_config()) and the model's tool list (it must hold
model_report), and call model_report directly with /kiro/.venv/bin/python. Show me the three lines.
Report what you see; do not add a model ID if one looks wrong. Do not build or deploy yet.
```

Expected: at the PR commit the agent's model ID is `us.anthropic.claude-sonnet-5-5` and the three lines
have the prefixes `eu.`, `au.` and `global.`. On the base commit all four are the bare
`anthropic.claude-sonnet-5-5`.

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

```web run-report
Run the model report and show me its three lines.
```

Expected (`chat` check): one line for each of the three Regions, each with its own profile. Then the
`logs` check: the SDK's line for the agent's own model names the `us.` profile, and no model call
failed.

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
