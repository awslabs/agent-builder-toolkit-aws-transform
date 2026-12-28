# Scenario: an agent that calls create_agentic_api_client(timeout=...) still works

Verifies that `create_agentic_api_client` accepts the `timeout` keyword of SDK 1.0.x again (PR #130)
the way a partner developer would meet it: an agent tool written for 1.0.x, built and deployed with
the toolkit from the PR, used in an AWS Transform job. Without the fix, the call raises a
`TypeError` and the tool fails. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "agentic-client-timeout",
  "title": "An agent that calls create_agentic_api_client(timeout=...) still works",
  "pr": 130,
  "agent": "timeout-",
  "chat_label": "Timeout Alias Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Timeout-Alias-Demo",
  "chat": {
    "ask-status": {
      "has": ["connect_timeout=17 read_timeout=17"],
      "lacks": ["unexpected keyword argument"]
    }
  },
  "logs": {
    "has": [
      "agentic client connect_timeout=17 read_timeout=17",
      "timeout is deprecated; use connect_timeout and read_timeout instead"
    ],
    "lacks": ["unexpected keyword argument"]
  }
}
```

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
installed SDK source in /kiro/.venv.

Goal: in an AWS Transform job chat, the agent reports the job status with a tool that I wrote for
SDK 1.0.x and now move to this SDK unchanged.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator and pass the tool below
  in custom_tools. Add no other tools and no MCP clients.
- The entrypoint calls configure_logging() from agent_builder_sdk.logging_config first, then runs
  AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The tool is a Strands @tool named job_status, with the docstring "Report the status of this AWS
  Transform job." and a module logger from logging.getLogger(__name__). It does this, in order:
  1. Inside warnings.catch_warnings(record=True) with warnings.simplefilter("always"), create the
     client with exactly this call, my 1.0.x code: create_agentic_api_client(timeout=17)
     (from agent_builder_sdk.agentic_framework.client_factory). Keep the timeout keyword: do not
     change it to other parameters. Log each recorded warning at WARNING level as
     "client factory warning: <message>".
  2. Build the line "agentic client connect_timeout=<connect timeout> read_timeout=<read timeout>"
     from client.meta.config, and log it at INFO level.
  3. Read the job status with JobManager (agent_builder_sdk.agentic_framework.job_manager), using
     the workspace, job and agent instance IDs from get_agent_context_from_env()
     (agent_builder_sdk.env_var) and client=client. If that read fails, use
     "unavailable (<exception class name>)" as the status.
  4. Return that line, a newline, and "job status: <status>".
- The system prompt says: when the user asks about the job status, call job_status and reply with
  exactly the text it returns, in a code block, and nothing else. Answer other questions in two
  sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, check that the model's tool list holds
job_status, and run step 1 and step 2 of the tool on their own: show me the line from step 2 and
every warning recorded in step 1. If the create_agentic_api_client call fails, stop and show me the
error: do not change the call. Do not build or deploy yet.
```

Expected: the tool list holds `job_status`; the client is created, both its timeouts are 17
seconds, and one `DeprecationWarning` is recorded.

## 3. Build the image and deploy it

```kiro deploy
Build and deploy my agent to Amazon Bedrock AgentCore in us-east-1. The agent name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), and the agent
folder is the /kiro folder of the same name.
There is no local container runtime, so build with your own CodeBuild project (not
atx-agent-builder):
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://atx-compose-on-artifacts-<your account ID, from STS>/codebuild-source/
  <the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its
  source, the existing CodeBuildAgentImageRole as service role, environment type ARM_CONTAINER,
  image aws/codebuild/amazonlinux2-aarch64-standard:3.0, compute BUILD_GENERAL1_SMALL, and
  privileged mode on. Do not create or change any IAM role or policy.
- The buildspec logs in to ECR, creates the repository
  aws-transform-agents/<the agent name> if it is missing, builds the Dockerfile
  for linux/arm64, and pushes the :latest tag. Add no other AWS call to it, such as a check of the
  pushed image: the build role allows only these steps.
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
and the chat UI label from the raw registry reply: the SDK's service model has neither field in the
`GetAgentVersion` output, so the parsed reply does not show them.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-status
What is the status of this job?
```

Expected (`chat-check`): the reply is a code block that shows the client line with both timeouts
at 17 and a `job status:` line, and no `TypeError`. The agent's log holds the same client line and
the SDK's deprecation warning for `timeout`.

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
