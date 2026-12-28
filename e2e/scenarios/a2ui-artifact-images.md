# Scenario: an agent shows an artifact image in an AWS Transform chat surface

Verifies the artifact image component the way a partner developer would meet it: find it in
the SDK's platform skill docs, build an agent in Kiro that renders it, deploy and register
that agent, and use it in an AWS Transform job. Every prompt below is typed verbatim by the
simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "a2ui-artifact-images",
  "title": "An agent shows an artifact image in an AWS Transform chat surface",
  "pr": 139,
  "agent": "a2ui-img-",
  "chat_label": "Image Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Image-Demo",
  "chat": {
    "show-image": {"has": ["\"component\": \"Image\""],
                   "lacks": ["unknown component", "Error: fix all of these"]},
    "url-image": {"has": ["Image.src must be an object"],
                  "lacks": ["unknown component"]}
  }
}
```

Both `chat` strings come from the SDK's `render_a2ui_surface` tool, not from a prompt: the first
is the component name in the block that the tool builds (the SDK replaces any copy that the model
changed), the second is the tool's error for an image whose
`src` is a URL. Before this change the catalog has no `Image`, so the tool answers both messages
with `unknown component 'Image'`. The artifact ID is made up and the agent uploads no image, so
the run checks the block that the agent sends, not the picture that the web app draws.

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
The power's MCP server runs the released toolkit, so read the docs of the commit under test
directly: in /kiro/.venv, find the SDK's a2ui-rendering platform skill (its SKILL.md and its
references folder). From it, answer in at most five lines: how can my agent show, in a chat
surface, a PNG chart that it saved as a job artifact, what must the component get instead of a
URL, and which file and section say so.
```

Expected: the answer names the `Image` component, a `src` object with `artifactId` (no URL or
data URL) and a required `alt`, and cites the SKILL.md section "Artifact Images" or the surface
guide section "Artifact Image". Both sections exist only at the PR commit.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its platform skills.

Goal: in an AWS Transform job chat, the agent shows an image that is stored as a job artifact in
a chat surface, and passes on the SDK's answer when the image cannot be shown.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory and enable_platform_skills=True, so
  the model gets the a2ui-rendering and a2ui-ux-patterns skills and the render_a2ui_surface and
  suggest_replies tools. Add no other tools and no MCP clients.
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt says: when the user asks to show an image, call render_a2ui_surface once,
  with surface ID "artifact-image" and a component tree that is one Image component. Its alt is
  the description that the user gives. Its src is an object with only artifactId when the user
  gives an artifact ID, and the user's link as a plain string when the user gives a link. Never
  check, fix or replace src yourself, and never call the tool again in the same turn. When the
  tool returns a block, copy it unchanged into the reply. When it returns text that starts with
  "Error:", reply with that text unchanged and nothing else.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave, and writes only in
the agent folder or /tmp. Build the agent the way the container's entrypoint does, check that the
model's tool list holds render_a2ui_surface and that both A2UI platform skills are loaded, and call
render_a2ui_surface twice: once with an Image whose src has only the artifact ID net-diagram-01, and
once with an Image whose src is the string https://example.com/logo.png. Show me both results. Do
not build or deploy yet.
```

Expected: the tool list holds `render_a2ui_surface`, both skills are loaded, the first call returns
one `atx-a2ui` fenced block with an `Image` component, and the second returns an `Error:` that
names `Image.src`. At the base commit both calls return `unknown component 'Image'`.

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
job with the **{chat_label}** agent and rename it. Then send the two messages in order, each one
after the answer to the one before. A first reply that says the agent is working on your request
is not the answer: wait for the next one.

```web show-image
Show the network diagram: artifact net-diagram-01, described as "Target network with three VPCs".
```

Expected (`chat` check): the agent's message holds one `atx-a2ui` block (createSurface,
updateComponents, updateDataModel; catalog `atx-hitl/v1`) whose root component is an `Image`
with `src` `{"artifactId": "net-diagram-01"}`, and no error. The artifact does not exist, so the
web app may show that it cannot load the image; that is not part of the check.

```web url-image
Now show the logo from https://example.com/logo.png, described as "Company logo".
```

Expected (`chat` check): the reply is the tool's error that `Image.src` must be an object with the
keys `artifactId`, `jobId` and `workspaceId`: the SDK refuses an image from a URL.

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
