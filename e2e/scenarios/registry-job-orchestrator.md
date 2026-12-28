# Scenario: the toolkit reads back an agent's job orchestrator settings from the registry

Verifies that the toolkit's `get_agent` and `get_agent_version` return `jobOrchestrator` and
`jobOrchestratorMetadata` the way a partner developer would meet it: register a job orchestrator
agent, read the agent back with the toolkit, and ask the agent in an AWS Transform job to report
what that read-back holds. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "registry-job-orchestrator",
  "title": "The toolkit reads back an agent's job orchestrator settings from the registry",
  "pr": 142,
  "agent": "regjo-",
  "chat_label": "Registry Readback",
  "workspace": "toolkit-pr-e2e",
  "job": "Registry-Readback",
  "chat": {
    "ask-readback": {
      "has": ["get_agent: job orchestrator yes, chat metadata present",
              "get_agent_version: job orchestrator yes, chat metadata present"],
      "lacks": ["not saved yet"]
    }
  }
}
```

The agent cannot call the registry itself, so the register step saves the toolkit's read-back to
the test account's artifact bucket, and its registry_readback tool reads it from there. On a toolkit
that drops the two fields, the tool reports `job orchestrator missing, chat metadata missing`.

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
added. `pkg-proof` must say `ok: true`. The registered service models are the ones of the commit
under test, so later registry calls parse responses with its model.

## 2. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: in an AWS Transform job chat, the agent reports what the toolkit read back about this agent
from the AWS Transform Agent Registry. A later step saves that read-back as two JSON files in
S3, so the agent never calls the registry itself.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory and exactly one custom
  tool, registry_readback (the factory adds its own memory tool). No MCP clients.
- registry_readback takes no arguments. With boto3 in us-east-1 it reads the objects
  registry-readback/<agent name>/get_agent.json and registry-readback/<agent name>/get_agent_version.json
  from the bucket {artifact_bucket} (write the agent name into the source as a constant). For each
  file it returns one line: the file name without .json, a colon, then
  "job orchestrator <yes, no or missing>, chat metadata <present or missing>". The first value
  comes from metadata.jobOrchestrator of the JSON (missing when the key is absent); the second is
  present when metadata.jobOrchestratorMetadata has a chatUILabel. When an object does not exist,
  the line is the file name without .json, a colon, then "not saved yet".
- The system prompt says: when the user asks about the registry entry, call registry_readback and
  reply with its two lines unchanged and nothing else. Answer other questions in two sentences.
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent the
way the container's entrypoint does, check that the model's tool list holds registry_readback and
the SDK's memory tool and nothing else, and call
registry_readback with a stubbed S3 client three times: once where both objects hold a metadata
with jobOrchestrator true and a jobOrchestratorMetadata with a chatUILabel, once where the
metadata has neither key, and once where neither object exists. Show me the three results. Do not
build or deploy yet.
```

Expected: the local check shows registry_readback and memory as the only tools, and three results
that follow the rules above.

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

## 4. Register the agent and read it back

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

Then, read-only, in the same script: poll the toolkit's get_agent_version tool function (from
agent_builder_mcp.tools.agent, in-process) for up to 2 minutes until version 1.0.0 is ACTIVE.
Then call the toolkit's get_agent and get_agent_version tool functions once more, show the
jobOrchestrator and jobOrchestratorMetadata of each result, and upload each JSON string unchanged
to s3://{artifact_bucket}/registry-readback/<the agent name>/get_agent.json and
get_agent_version.json. Read nothing from the raw HTTP response. Do not deregister or delete
anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`; both read-backs show jobOrchestrator `true`
and a jobOrchestratorMetadata with chat UI label "{chat_label}"; both files uploaded.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-readback
What does your registry entry say?
```

Expected (`chat` check): the reply holds both lines with `job orchestrator yes, chat metadata
present`. With a toolkit that drops the fields, both lines say `missing`.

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
the run, so the runtime, image, build project and read-back files are not deleted here.
