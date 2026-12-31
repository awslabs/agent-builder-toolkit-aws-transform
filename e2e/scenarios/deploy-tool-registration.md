# Scenario: the toolkit's deploy tool registers an agent that a job can use

Verifies PR #999999 the way a partner developer would meet it: build a plain agent in Kiro, deploy
and register it with one call of the toolkit's MCP tool `deploy_agent_full_pipeline`, and chat with
it in an AWS Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "deploy-tool-registration",
  "title": "The toolkit's deploy tool registers an agent that a job can use",
  "pr": 999999,
  "agent": "deptool-",
  "chat_label": "Deploy Tool Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Deploy-Tool-Demo",
  "chat": {
    "ask-total": {"has": ["245000"]}
  }
}
```

The registry requires seven boolean flags in `agentCard.capabilities`. Before the PR, the toolkit
sent six: the tool deployed the runtime, but the registry refused the version because
`allowChatWhenJobTerminated` was missing. The agent then has no version, so no job can use it and the
chat check fails. This scenario calls the tool as it is, with no wrapper around the registry client.
It does not check the chat after the job has ended.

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
added. `pkg-proof` must say `ok: true`. Step 3 starts the MCP server from this environment, because
the power's own server keeps running the released toolkit.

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

## 3. Deploy and register it with the toolkit's deploy tool

The tool has its own build phase. Without a local container runtime, that phase starts the CodeBuild
project `atx-agent-builder`, which the developer creates once per account. The first prompt creates
it, after a first build in the agent's own project shows that the image builds.

```kiro build-project
Prepare the image build of my agent in us-east-1. The agent name is {agent} followed by my 12-digit
AWS account ID (get it with aws sts get-caller-identity), and the agent folder is the /kiro folder
of the same name. There is no local container runtime, so use AWS CodeBuild:
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://{artifact_bucket}/codebuild-source/<the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its source, the existing
  {build_role} as service role, environment type ARM_CONTAINER, image
  aws/codebuild/amazonlinux2-aarch64-standard:3.0, compute BUILD_GENERAL1_SMALL, privileged mode
  on, and the environment variables ECR_REPO=aws-transform-agents/<the agent name> and
  IMAGE_TAG=latest. Do not create or change any IAM role or policy.
- The buildspec logs in to ECR, creates the repository $ECR_REPO if it is missing, builds the
  Dockerfile for linux/arm64, and pushes it to $ECR_REPO with the tag $IMAGE_TAG. The buildspec
  makes no other AWS call.
- Start the build and wait for SUCCEEDED.
- Then create a second project with the same settings and the name atx-agent-builder: the toolkit's
  deploy tool starts the project with that name. If a project with that name already exists, stop
  and tell me. Do not start it yourself.
Do not deploy or register the agent yet.
```

Expected: the build of the agent's own project SUCCEEDED, and `atx-agent-builder` exists.

```kiro deploy
Deploy and register my agent in AWS Transform with one call of the toolkit's MCP tool
deploy_agent_full_pipeline. The agent name is {agent}ACCOUNT_ID and the owner contact is
toolkit-e2e-ACCOUNT_ID@example.com, where ACCOUNT_ID is my 12-digit AWS account ID (get it with aws
sts get-caller-identity).

The running MCP server is the released toolkit, so call the tool on a server from the commit under
test. Write a short script outside the agent folder and run it with /kiro/.venv/bin/python:
- With the mcp package's stdio_client and ClientSession, start /kiro/.venv/bin/agent-builder-mcp.
  Pass the server a copy of os.environ with AWS_DEFAULT_REGION=us-east-1: by default the client
  hands over only a few variables.
- Call deploy_agent_full_pipeline once, with a read timeout of 30 minutes and these arguments:
  agent_path (the agent folder), agent_name, owner_contact_info, agent_version "1.0.0",
  use_codebuild true, execution_role_arn (the AgentCoreExecutionRole ARN in this account),
  access_role_arn (the AWSTransformAgentInvokeRole ARN in this account), job_orchestrator true and
  chat_ui_label "{chat_label}". Print the JSON text that the tool returns.
The call takes several minutes, because it builds the image again. Run the script in the background
with its output in a file, and wait until it ends.

The tool can say success: true at the top although the registration failed, so check
phases.register.success. If that isn't true, stop there and show me the error. Do not change the
toolkit, do not wrap or patch its registry client, and do not register the agent another way: a
failure here is a result I need to see.
```

Expected: `phases.build`, `phases.deploy` (status `READY`) and `phases.register` in the result, and
`phases.register.success` is `true`. Before the PR, `phases.register` holds an error that names
`agentCard.capabilities.allowChatWhenJobTerminated`, and the run stops here.

```kiro deploy-check
Show the runtime's network mode and environment variables. Then, read-only, with
/kiro/.venv/bin/python and get_agent_version from agent_builder_mcp.tools.agent, poll for up to 2
minutes until version 1.0.0 of my agent is ACTIVE. Show its status and all the flags in
configuration.agentCard.capabilities. Do not deregister or delete anything.
```

Expected: network mode `PUBLIC`, `REGION=us-east-1`, `STAGE=prod`; version 1.0.0 `ACTIVE`, with
seven flags in the published agent card and `allowChatWhenJobTerminated` `false`.

## 4. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-total
How many lines of code do all three applications have together?
```

Expected (`chat`): the reply gives the total, 245000, so the web app lists the agent that the tool
registered and routes the chat to it.

## 5. Clean up

Stop the job, delete the workspace, then:

```kiro cleanup
My agent is {agent} followed by my 12-digit AWS account ID (get it with aws sts
get-caller-identity). Delete the CodeBuild project atx-agent-builder that you created for it. Then
deregister the agent from the AWS Transform Agent Registry with deregister_agent, without force. If
the call is refused because of active instances in running jobs, stop and tell me. Then poll GetAgent
every few minutes until it returns ResourceNotFoundException.
```

```kiro cleanup-force
Retry the deregister with force=true. I checked that {workspace} is deleted and none of my jobs is
running, so go ahead without asking again. Then poll GetAgent every few minutes until it returns
ResourceNotFoundException.
```

Expected: `verify` says the agent is deregistered. The test account is reset after
the run, so the runtime, image and the agent's own build project are not deleted here.
