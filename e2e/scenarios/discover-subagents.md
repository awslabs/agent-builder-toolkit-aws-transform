# Scenario: discover_subagents finds a registered subagent

Verifies that the SDK's `discover_subagents` tool reads the AWS Transform agent registry, the way a
partner developer would meet it: register a subagent, then ask an orchestrator in an AWS Transform
job which subagents exist. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "discover-subagents",
  "title": "discover_subagents finds a registered subagent",
  "pr": 154,
  "agent": "disco-",
  "chat_label": "Subagent Finder",
  "workspace": "toolkit-pr-e2e",
  "job": "Subagent-Finder",
  "chat": {
    "ask-subagents": {
      "has": ["maple-harbor-lantern"],
      "lacks": ["dynamic-showcase-subagent", "get_forecast"]
    }
  }
}
```

The checked string is the name of a skill in the subagent's card. The register step builds it from
three words, and no prompt or agent source holds it, so it can only come from the registry. On a
toolkit that returns the fixed sample agent, the reply does not hold it.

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

Goal: in an AWS Transform job chat, the agent tells which subagents are registered.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator_with_subagent, which
  adds the discover_subagents tool. Add no other tools and no MCP clients. Do not wrap, replace or
  configure discover_subagents.
- Use exactly this system prompt: "When the user asks about subagents, call discover_subagents and
  answer only from its result. Write one line per subagent: its card name, its version and the
  names of its card's skills, copied exactly. If the result starts with Error, copy the error. Never
  invoke a subagent. Answer other questions in two sentences."
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent the
way the container's entrypoint does and show me the model's tool list. Do not call the tools, and do
not build or deploy yet.
```

Expected: the tool list holds discover_subagents, send_message_to_subagent and memory, and nothing
else.

## 3. Build the image and deploy it

```kiro deploy
Build and deploy my agent to Amazon Bedrock AgentCore in us-east-1. The agent name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), and the agent
folder is the /kiro folder of the same name.
There is no local container runtime, so build with your own CodeBuild project (not
atx-agent-builder):
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://{artifact_bucket}/codebuild-source/<the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its source, the existing
  {build_role} as service role, environment type ARM_CONTAINER, image
  aws/codebuild/amazonlinux2-aarch64-standard:3.0, compute BUILD_GENERAL1_SMALL, and privileged
  mode on. Do not create or change any IAM role or policy.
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

## 4. Register the orchestrator and a subagent

```kiro register
Register and publish two agents in AWS Transform. ACCOUNT_ID is my 12-digit AWS account ID (get it
with aws sts get-caller-identity). Both use version 1.0.0, the runtime ARN from the deploy step, the
existing AWSTransformAgentInvokeRole and the owner contact toolkit-e2e-ACCOUNT_ID@example.com:
- {agent}ACCOUNT_ID, a job orchestrator with chat UI label "{chat_label}".
- {agent}sub-ACCOUNT_ID, a subagent. It is only listed, never invoked, so it can share the runtime.

Don't use the toolkit's MCP registry tools for this: the toolkit doesn't send the now-required
agentCard.capabilities.allowChatWhenJobTerminated, and its publish_agent_version tool drops empty
{} and [] fields. Instead, run the toolkit's own _register_with_atx in-process, with
/kiro/.venv/bin/python (it has the toolkit from the commit under test):
- Turn on INFO logging so the helper's step messages print, then import
  agent_builder_mcp.tools.deployment._pipeline. Replace _pipeline.registry_client with a
  wrapper that returns the real client, but with publish_agent_version wrapped so it first sets
  configuration["agentCard"]["capabilities"]["allowChatWhenJobTerminated"] = False and then calls
  the original. For the subagent, it also sets configuration["agentCard"]["skills"] to one skill:
  id "s1", description "Sample skill", tags ["sample"], and as name the words maple, harbor and
  lantern in this order, joined with hyphens.
- Call _pipeline._register_with_atx once per agent with agent_name, agent_version="1.0.0",
  runtime_arn, access_role_arn (the AWSTransformAgentInvokeRole ARN in this account),
  registry_endpoint=None and owner_contact_info. For the orchestrator, add job_orchestrator=True
  and chat_ui_label="{chat_label}"; for the subagent, job_orchestrator=False. Print each result. If
  one isn't success: true, stop there and show me the error.

Then, read-only, in the same script: poll the toolkit's get_agent_version tool function (from
agent_builder_mcp.tools.agent, in-process) for up to 2 minutes until version 1.0.0 of both agents is
ACTIVE, and show both statuses and the skills in the subagent's card. Do not write the skill name
into the orchestrator's source. Do not deregister or delete anything.
```

Expected: `success: true` and version 1.0.0 `ACTIVE` for both agents; the subagent's card has the
one skill.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-subagents
Which registered subagents have a skill with the description "Sample skill"? List each one's skills.
```

Expected (`chat` check): the reply names the subagent and its skill `maple-harbor-lantern`. With a
toolkit that returns sample data, the tool never shows this subagent, so the check fails.

## 6. Clean up

Stop the job, delete the workspace, then:

```kiro cleanup
My agents are {agent} and {agent}sub-, each followed by my 12-digit AWS account ID (get it with aws
sts get-caller-identity). Deregister both from the AWS Transform Agent Registry with
deregister_agent, without force. If a call is refused because of active instances in running jobs,
stop and tell me. Then poll GetAgent every few minutes until it returns ResourceNotFoundException
for both.
```

```kiro cleanup-force
Retry the deregister of both agents with force=true. I checked that {workspace} is deleted and none
of my jobs is running, so go ahead without asking again. Then poll GetAgent every few minutes until
it returns ResourceNotFoundException for both.
```

Expected: `verify` says the agent is deregistered. The test account is reset after the run, so the
runtime, image and build project are not deleted here.
