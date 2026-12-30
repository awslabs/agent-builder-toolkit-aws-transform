# Scenario: an agent reads its Bedrock shared-capacity role ARN only from the environment

Verifies PR #124 the way a partner developer would meet it: learn from the toolkit docs how to
test a HITL component (the docs now give the steps without a non-public playground), build an
agent in Kiro that reads the shared-capacity role ARN through the SDK, deploy and register that
agent, and ask it in an AWS Transform job which role it uses. Every prompt below is typed verbatim
by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "shared-capacity-role",
  "title": "An agent reads its Bedrock shared-capacity role ARN only from the environment",
  "pr": 124,
  "agent": "rolearn-",
  "chat_label": "Role ARN Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Role-ARN-Demo",
  "chat": {
    "ask-role": {"has": ["\"shared_capacity_role_arn\": null"],
                 "lacks": ["arn:aws:iam::", "Error"]}
  },
  "logs": {
    "has": ["BEDROCK_SHARED_CAPACITY_ROLE_ARN is not set; no shared-capacity role ARN for region: us-east-1"],
    "lacks": ["Using BedrockSharedCapacityRole ARN for region"]
  }
}
```

The runtime does not set `BEDROCK_SHARED_CAPACITY_ROLE_ARN`. Before the PR, the SDK's
`get_bedrock_shared_capacity_role_arn` returned a hard-coded role ARN for us-east-1 in that case,
and logged the line in `logs.lacks`. At the PR commit it returns `None` and logs the warning in
`logs.has`, which names the variable. No prompt holds the tool's JSON or the warning: both come
from the SDK at the commit.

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

## 2. Find the docs

```kiro discover
The power's MCP server runs the released toolkit, so use the docs of the commit under test
directly: with /kiro/.venv/bin/python, call the toolkit's own functions behind its
get_hitl_generation_prompt and keyword_search MCP tools (in the agent_builder_mcp package
installed there). Search for "how do I test a HITL component that I generated" and "which IAM
role does my agent use for Bedrock shared capacity". From the prompt and the results, answer in
at most eight lines: give the steps to test a generated HITL component, say where the SDK gets
the shared-capacity role ARN, and cite the doc sections you found. Open no link that the docs
give.
```

Expected: the test steps are: save the JSON as an agent artifact (under
`properties.domTreeJson`), create a HITL task with `uxComponentId: "DynamicHITLRenderEngine"` and
that artifact, and open the task in the web app. The answer names no Storybook URL and no
non-public link: the PR removed them. The role ARN comes from the
`BEDROCK_SHARED_CAPACITY_ROLE_ARN` environment variable only.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including agent_builder_sdk.env_var.

Goal: in an AWS Transform job chat, the agent tells the user which Bedrock shared-capacity role
it would use, as the SDK reports it.

Fixed choices:
- One custom tool, shared_capacity_role(). It reads the region from the REGION environment
  variable, calls the SDK's get_bedrock_shared_capacity_role_arn with it, and returns
  json.dumps of a dict with two keys: region, and shared_capacity_role_arn with the helper's
  return value as is. Add no other tools and no MCP clients.
- Create the orchestrator with the SDK's async agent factory. The entrypoint calls the SDK's
  configure_logging() first, then runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt says: when the user asks about the shared-capacity role, call
  shared_capacity_role and reply with the tool's result unchanged, in a code block, and nothing
  else. Answer other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does, check that the model's tool list holds shared_capacity_role, and call the tool with
REGION=us-east-1 twice: once with BEDROCK_SHARED_CAPACITY_ROLE_ARN unset, and once with it set
to the AgentCoreExecutionRole ARN in my account. Show me both results and the log lines. Do not
build or deploy yet.
```

Expected: `shared_capacity_role` is in the tool list. With the variable unset, the tool gives a
null ARN and the SDK logs a warning that names the variable and the region. With it set, the tool
gives that ARN. Without the PR, the first call gives a hard-coded ARN in another account.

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
`STAGE=prod`, and no `BEDROCK_SHARED_CAPACITY_ROLE_ARN`.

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

```web ask-role
Which Bedrock shared-capacity role would you use?
```

Expected (`chat` check): the reply is the tool's JSON with region `us-east-1` and a null ARN, and
holds no role ARN. Then the `logs` check: the agent's log has the SDK's warning that names the
variable, and not the line that the hard-coded fallback logged.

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
