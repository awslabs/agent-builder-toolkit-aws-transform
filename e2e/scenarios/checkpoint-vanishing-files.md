# Scenario: a checkpoint zip skips files that disappear while it runs

Verifies the checkpoint fix (PR #134) the way a partner developer would meet it: build an agent
in Kiro whose tool zips a busy folder with the SDK's checkpoint code while a writer saves files
in it, deploy and register that agent, and run the tool from an AWS Transform job. Every prompt
below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the
runner (see `e2e/README.md`).

```json scenario
{
  "id": "checkpoint-vanishing-files",
  "title": "A checkpoint zip skips files that disappear while it runs",
  "pr": 134,
  "agent": "ckptzip-",
  "chat_label": "Checkpoint Zip Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Checkpoint-Zip-Demo",
  "chat": {
    "run-check": {"has": ["zips failed: 0 of 40"]}
  },
  "logs": {
    "has": ["zips failed: 0 of 40"],
    "lacks": ["zip run failed"]
  }
}
```

The SDK zips the agent's checkpoint folder while the agent can still write to it. The writer in
the tool saves files the safe way (write a temporary file, then rename it over the target), so a
temporary file that the zip listed is gone when the zip reads it. Before this change that lost the
whole checkpoint zip with `FileNotFoundError`: on the base commit the tool counts a failed zip in
almost every run (39 or 40 of 40 in a local test), and logs `zip run failed` for each one. With
the change each zip leaves out the files that are gone, so the count is 0. No prompt holds the
count: only the tool can give it, and the `logs` check reads the tool's own log line, so a reply
that guesses the number does not pass.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/checkpoint.

Goal: in an AWS Transform job chat, the agent checks that the SDK's checkpoint zip still works
while files in the folder are saved during the zip.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is checkpoint_zip_check(), with no arguments. It does exactly this:
  1. Make a new temporary folder with 200 files note-0.txt to note-199.txt, 2000 bytes each.
  2. Start a writer thread that, until it is told to stop, repeats one save round: write
     note-<i>.tmp (2000 bytes) for all 200 notes, then os.replace each note-<i>.tmp over
     note-<i>.txt.
  3. While the writer runs, zip the folder 40 times with the SDK's own checkpoint zip code:
     CheckpointRepository(workspace_id="local", job_id="local", agent_instance_id="local",
     client=object())._create_zip_from_path(<the folder>). This is the method the SDK's
     checkpoints use to zip the checkpoint folder; it makes no AWS call. Count each run that
     raises FileNotFoundError, and log each one at WARNING as "zip run failed: " followed by the
     error. Let any other error propagate.
  4. Stop and join the writer, delete the folder, then log at INFO and return the line
     "zips failed: <count> of <runs>", for example "zips failed: 3 of 40".
- The system prompt says: when the user asks for the checkpoint check, call checkpoint_zip_check
  and reply with the line it returns, unchanged. Never make up a result; if the tool fails,
  show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does, show me the model's tool list (it must hold checkpoint_zip_check), and call
checkpoint_zip_check directly three times with /kiro/.venv/bin/python. Show me the three result
lines. Do not build or deploy yet.
```

Expected: the tool list holds `checkpoint_zip_check`, and each of the three local runs returns a
line in the form `zips failed: <count> of 40`. At the PR commit the count is 0 every time; on the
base commit almost every zip fails. The tool calls the SDK's zip method and copies none of its
code.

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
job with the **{chat_label}** agent and rename it, then send the message below. A first reply that
says the agent is working on your request is not the answer: wait for the next one (up to five
minutes).

```web run-check
Run the checkpoint check and show me its result line.
```

Expected (`chat` check): the reply is the tool's line with a count of 0 failed zips out of 40.
Then the `logs` check: the agent's log has the tool's own result line with the same count, and no
`zip run failed` line.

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
