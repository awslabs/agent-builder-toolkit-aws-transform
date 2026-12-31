# Scenario: a checkpoint restore that is killed midway loses no files

Verifies the safe checkpoint restore (PR #156) the way a partner developer would meet it: build an
agent in Kiro whose tool kills a checkpoint restore at every step of its file swap and then starts
again, deploy and register that agent, and run the tool from an AWS Transform job. Every prompt
below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the
runner (see `e2e/README.md`).

```json scenario
{
  "id": "checkpoint-safe-restore",
  "title": "A checkpoint restore that is killed midway loses no files",
  "pr": 156,
  "agent": "ckptsafe-",
  "chat_label": "Checkpoint Restore Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Checkpoint-Restore-Demo",
  "chat": {
    "run-check": {"has": ["restores that lost files: 0 of 12"]}
  },
  "logs": {
    "has": ["restores that lost files: 0 of 12"],
    "lacks": ["restore lost files at rename"]
  }
}
```

A restore moves the live files out of the checkpoint folder and moves the checkpoint in, one
rename at a time. The tool kills a restore before each of the 12 renames that move files, then
starts again with a checkpoint list call that fails, so the agent has only the files on disk. On
the base commit the moved files stay in a folder that nothing reads again, and 11 of 12 restores lose files (the
kill before the first rename does no harm). With the change the next start puts the files back,
so the count is 0. No prompt holds that count, and the `logs` check reads the tool's own log line.

Not checked here: a checkpoint folder that is a mount point, is read-only or has a read-only
subfolder. The agent container cannot mount a file system, and file permissions do not stop its
root user. The unit tests in `packages/sdk/tests/checkpoint` cover these cases.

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

Goal: in an AWS Transform job chat, the agent checks that no file is lost when the process that
restores a checkpoint is killed and the next start cannot reach the checkpoint service.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is checkpoint_restore_check(), with no arguments. For each k from 1 to 12 it does
  exactly this:
  1. Make a new temporary folder with an empty subfolder "state" in it. Write six files,
     note-0.txt to note-5.txt, each with the text "live", in state. Write a zip file next to
     state (not in it) with the same six names, each with the text "checkpoint".
  2. Run a child process with sys.executable that restores the zip into state and is killed
     before its k-th rename. The child makes CheckpointRepository(workspace_id="local",
     job_id="local", agent_instance_id="local", checkpoint_location=<state>, client=object()).
     On its artifact_store it replaces list_artifacts with a function that returns
     {"artifacts": [{"artifactId": "a"}]} and download_artifact(artifact_id, path) with one that
     copies the zip to path. It replaces os.replace with a wrapper that counts its calls, sends
     SIGKILL to its own process instead of the k-th call, and passes every other call on. Then it
     calls restore_if_available().
     If the child's return code is not -9, raise an error: the restore was not killed.
  3. In the tool's own process, make the same kind of CheckpointRepository on state, with
     list_artifacts replaced by a function that raises RuntimeError("list failed"), and call
     restore_if_available(). It returns False.
  4. Count the note files in state that are missing or do not hold "live". If the count is above
     0, log at WARNING "restore lost files at rename <k>: <count>". Delete the temporary folder.
  At the end, log at INFO and return the line "restores that lost files: <number of k with a
  count above 0> of 12", for example "restores that lost files: 5 of 12". Use the SDK's own
  restore and copy none of its code.
- The system prompt says: when the user asks for the restore check, call
  checkpoint_restore_check and reply with the line it returns, unchanged. Never make up a
  result; if the tool fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. The child
processes use client=object() and the replaced store functions, so they make no AWS call. Build
the agent the way the container's entrypoint does, show me the model's tool list (it must hold
checkpoint_restore_check), and call checkpoint_restore_check directly once with
/kiro/.venv/bin/python. Show me the result line. Do not build or deploy yet.
```

Expected: the tool list holds `checkpoint_restore_check`, and the local run returns a line in the
form `restores that lost files: <count> of 12`. At the PR commit the count is 0; on the base commit
it is 11.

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

```web run-check
Run the restore check and show me its result line.
```

Expected (`chat` check): the reply is the tool's line with a count of 0 out of 12. Then the
`logs` check: the agent's log has the tool's own result line with the same count, and no
`restore lost files at rename` line.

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
