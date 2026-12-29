# Scenario: an agent whose name is longer than 30 characters registers

Verifies PR #143 the way a partner developer would meet it: deploy a job orchestrator agent whose
name is longer than 30 characters, register it with the toolkit, and ask it in an AWS Transform job
what the registry holds. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "long-agent-name",
  "title": "An agent whose name is longer than 30 characters registers",
  "pr": 143,
  "agent": "registry-owner-name-",
  "chat_label": "Long Name Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Long-Name-Demo",
  "chat": {
    "ask-owner": {
      "has": ["agent name: longer than 30 characters",
              "owner name: first 30 characters of the agent name",
              "allowlist hint: AccessDeniedException"],
      "lacks": ["ValidationException", "not saved yet"]
    }
  }
}
```

The prefix has 20 characters, so the agent name has at least 32 with the account ID. The registry
allows 64 characters in an agent name but only 30 in `ownerName`. Before the PR, the toolkit sent the
full agent name as `ownerName`: `RegisterAgent` failed with a `ValidationException`, and the result
told the developer to check the account's allowlisting. With the PR, `ownerName` is the first 30
characters of the name, and only an `AccessDeniedException` carries the allowlist hint.

Two limits of this scenario:

- It calls the registration code of the MCP server package at the commit in-process, not through a
  running MCP server: the power's server runs the released toolkit, and the registry needs a field
  that the toolkit does not send yet (see `e2e/README.md`).
- The hint is checked with stubbed errors: the account is allowlisted, so the live registry does not
  refuse it. The agent cannot call the registry, so it reads both results from a file in the test
  account's artifact bucket.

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

Goal: in an AWS Transform job chat, the agent reports how the registry holds its long name. A later
step saves the facts as one JSON file in S3, so the agent never calls the registry itself.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory and exactly one custom tool,
  registry_owner (the factory adds its own memory tool). No MCP clients.
- registry_owner takes no arguments. With boto3 in us-east-1 it reads the object
  registry-readback/<agent name>/owner.json from the bucket {artifact_bucket} (write the agent
  name into the source as a constant). The JSON has the keys name, ownerName and hinted_errors (a
  list). The tool returns three lines, each a label, a colon, a space and a value:
  label "agent name", value "longer than 30 characters" or "30 characters or fewer", from name;
  label "owner name", value "first 30 characters of the agent name" when ownerName is exactly
  that, else "something else";
  label "allowlist hint", value the hinted_errors joined with a comma and a space, or "none".
  When the object does not exist, it returns "not saved yet".
- The system prompt says: when the user asks about the registry entry, call registry_owner and
  reply with its three lines unchanged and nothing else. Answer other questions in two sentences.
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run two local checks with no AWS calls: each script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave.
1. Build the agent the way the container's entrypoint does, check that the model's tool list holds
   registry_owner and the SDK's memory tool and nothing else, and call registry_owner with a stubbed
   S3 client for a long name with a matching ownerName, and for a missing object.
2. With /kiro/.venv/bin/python, import agent_builder_mcp.tools.deployment._pipeline and replace its
   boto3 with a mock and its registry_client with a mock client. The client's
   exceptions.ConflictException is a new Exception subclass, and its register_agent raises a
   botocore ClientError. Call _register_with_atx with the agent name and placeholder values for the
   other required arguments, once with the error code ValidationException and once with
   AccessDeniedException. Write the list of the codes whose result has a "hint" key to
   hinted_errors.json in the agent folder.
Show me both scripts' results. Do not build or deploy yet.
```

Expected: registry_owner and memory are the only tools, and its results follow the rules above.
`hinted_errors.json` holds `AccessDeniedException` only. Before the PR it holds both codes.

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

## 4. Register the agent under its long name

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

Then, in the same script, poll the toolkit's get_agent_version tool function (from
agent_builder_mcp.tools.agent, in-process) for up to 2 minutes until version 1.0.0 is ACTIVE, and
call its get_agent. Show the length of the agent name, and the metadata.ownerName that get_agent
returns with its length. Upload a JSON object with name (the agent name), ownerName (as get_agent
returned it) and hinted_errors (the list in hinted_errors.json, unchanged) to
s3://{artifact_bucket}/registry-readback/<the agent name>/owner.json. Do not deregister or delete
anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, an agent name of more than 30 characters and an
ownerName of exactly 30. The runner's account check then finds the same long name `ACTIVE`. Before
the PR, the result is `success: false` with a `ValidationException` on `metadata.ownerName` and the
allowlist hint, and the run stops here: the account check finds no agent.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-owner
What does your registry entry say?
```

Expected (`chat` check): the reply holds the three lines: a name longer than 30 characters, an owner
name that is its first 30 characters, and the allowlist hint for `AccessDeniedException` only.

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

Expected: `verify` says the agent is deregistered. The runner deletes the runtime,
image, build project and source after the run. The small owner.json file stays in the bucket.
