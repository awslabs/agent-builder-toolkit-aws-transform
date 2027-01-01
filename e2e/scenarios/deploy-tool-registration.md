# Scenario: the toolkit's deploy tool registers an agent that a job can use

Verifies PR #159 the way a partner developer would meet it: build a plain agent in Kiro, deploy
it, register it with the register phase of the toolkit's deploy tool, and chat with it in an AWS
Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "deploy-tool-registration",
  "title": "The toolkit's deploy tool registers an agent that a job can use",
  "pr": 159,
  "agent": "deptool-",
  "chat_label": "Deploy Tool Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Deploy-Tool-Demo",
  "chat": {
    "ask-total": {"has": ["245000"]}
  }
}
```

The registry requires seven boolean flags in `agentCard.capabilities`. Before the PR, the register
phase of `deploy_agent_full_pipeline` sent six, so the registry refused the version because
`allowChatWhenJobTerminated` was missing. The agent then has no version, so no job can use it and
the chat check fails. This scenario runs that register phase as it is, with no wrapper around the
registry client. It does not run the tool's own build phase, and it does not check the chat after
the job has ended.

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
added. `pkg-proof` must say `ok: true`. Step 4 runs the register code of this environment, because
the power's own MCP server keeps running the released toolkit.

## 2. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: in an AWS Transform job chat, the agent answers questions about a fixed application
inventory.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator. Add no tools and no
  MCP clients.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt holds the inventory: payments-api (Java, 120000 lines of code), ledger-svc
  (.NET, 80000), portal-web (Node.js, 45000). It says: answer questions about the inventory in
  two sentences, and give sums as a single number.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent
the way the container's entrypoint does and show me its class and its tool list. Do not build or
deploy yet.
```

Expected: the agent builds, and its tool list holds only the SDK's own memory tool.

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

## 4. Register the agent with the toolkit's own code

```kiro register
Register and publish my agent in AWS Transform as a job orchestrator. The agent name is
{agent}ACCOUNT_ID and the owner contact is toolkit-e2e-ACCOUNT_ID@example.com, where ACCOUNT_ID
is my 12-digit AWS account ID (get it with aws sts get-caller-identity). Use version 1.0.0, chat
UI label "{chat_label}", the runtime ARN from the deploy step, and the existing
AWSTransformAgentInvokeRole.

I want to see if the register phase of the toolkit's deploy tool works as it is. The running MCP
server is the released toolkit, so run the toolkit's own _register_with_atx in-process, with
/kiro/.venv/bin/python (it has the toolkit from the commit under test):
- Turn on INFO logging so the helper's step messages print, then import
  agent_builder_mcp.tools.deployment._pipeline. Do not wrap or patch its registry client, and do not
  add a flag to the agent card.
- Call _pipeline._register_with_atx with agent_name, agent_version="1.0.0", runtime_arn,
  access_role_arn (the AWSTransformAgentInvokeRole ARN in this account), registry_endpoint=None,
  owner_contact_info (the owner contact above), job_orchestrator=True and
  chat_ui_label="{chat_label}". Print the result. If it isn't success: true, stop there and show
  me the error. Do not register the agent another way: a failure here is a result I need to see.

Then, read-only, in the same script: with registry_client from
agent_builder_mcp.tools.registry._client, poll get_agent_version for up to 2 minutes until
version 1.0.0 is ACTIVE, and show its status and all the flags in
configuration.agentCard.capabilities.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, and seven flags in the published agent card, with
`allowChatWhenJobTerminated` `false`. Before the PR, the result is an error that names
`agentCard.capabilities.allowChatWhenJobTerminated`, and the run stops here. The runner's account
check reads jobOrchestrator and the chat UI label from the registry's reply.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-total
How many lines of code do all three applications have together?
```

Expected (`chat`): the reply gives the total, 245000, so the web app lists the agent that the
register phase published and routes the chat to it.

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
