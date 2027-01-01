# Scenario: a task survives a killed writer, and the task store lists what is left to do

Verifies the task store change (PR #153) the way a partner developer would meet it: build an agent
in Kiro whose tool kills a process while it saves a task, then opens the store again and asks it
for the unfinished tasks. Deploy and register that agent, and run the tool from an AWS Transform
job. Every prompt below is typed verbatim by the simulated builder. Placeholders in `{braces}` are
filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "task-store-list-tasks",
  "title": "A task survives a killed writer, and the store lists the unfinished tasks",
  "pr": 153,
  "agent": "taskstore-",
  "chat_label": "Task Store Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Task-Store-Demo",
  "chat": {
    "run-check": {"has": ["broken task files: 0 of 10, unfinished tasks: 5 of 9"]}
  },
  "logs": {
    "has": [
      "broken task files: 0 of 10, unfinished tasks: 5 of 9",
      "Skipping unreadable task file"
    ],
    "lacks": ["Failed to retrieve task"]
  }
}
```

Before this change `FileTaskStore` writes the task file in place, so a process that is killed
during a write leaves a file that `get_task` cannot parse: 10 of 10 kills did in a local test on
the base commit. The base commit also has no `list_tasks` and no `TERMINAL_TASK_STATES`, so the
agent below cannot be built on it as asked. With the change the count is 0, and the listing skips
the one unreadable file with a warning. No prompt holds the result: only the tool can give it, and
the `logs` check reads the tool's own log line.

Not checked here: the lock that keeps a task in the listing while the same store renames its file.
That race needs a tmpfs folder and exact timing, so a unit test covers it
(`test_update_during_listing_renames_after_directory_scan`).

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
installed SDK source in /kiro/.venv: agent_builder_sdk/task and
agent_builder_sdk/custom_types/task_types.py.

Goal: in an AWS Transform job chat, the agent checks that a saved task survives a process that is
killed while it saves, and that the store can list the tasks that are not finished.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is task_store_check(), a plain def with no arguments. It calls the store's async
  methods with asyncio.run and does exactly this:
  1. Make a new temporary folder and a FileTaskStore on it. Store one A2ATask for each member of
     TaskState, with the id "task-" followed by the state's value, in that state.
  2. Ten times: start a child process (subprocess, sys.executable) that opens its own
     FileTaskStore on the folder and calls update_task in an endless loop for "task-working", in
     the WORKING state, with metadata {"rows": <a list of 20000 short strings>}. The child prints
     "ready" after its first update. Wait for that line, sleep a random 0 to 0.1 seconds, kill the
     child with SIGKILL and wait for it. Then read "task-working" with get_task of a new
     FileTaskStore, and count each read that raises.
     The child must import agent_builder_sdk.custom_types.common_types before any other SDK
     module: the SDK's task modules cannot be the first import.
  3. In the store's storage_dir, write a broken JSON file half.json that holds only {"id":
  4. Call list_tasks() of a new FileTaskStore, and count the listed tasks whose state is not in
     TERMINAL_TASK_STATES.
  5. Delete the folder, then log at INFO and return the line "broken task files: <count> of
     <kills>, unfinished tasks: <unfinished> of <listed>", for example "broken task files: 3 of
     10, unfinished tasks: 2 of 9".
  Use list_tasks and TERMINAL_TASK_STATES from the installed SDK. If one is missing, stop and tell
  me; do not write a replacement. Let any other error propagate.
- The system prompt says: when the user asks for the task store check, call task_store_check and
  reply with the line it returns, unchanged. Never make up a result; if the tool fails, show its
  error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent
the way the container's entrypoint does, show me the model's tool list (it must hold task_store_check), and call task_store_check
directly two times with /kiro/.venv/bin/python. Show me the two result lines. Do not build or
deploy yet.
```

Expected: the tool list holds `task_store_check`, and both local runs return the line with 0 broken
files of 10 and 5 unfinished tasks of 9. The tool uses the SDK's store and constant and has no copy
of them.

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
Run the task store check and show me its result line.
```

Expected (`chat` check): the reply is the tool's line, with 0 broken files of 10 and 5 unfinished
tasks of 9. Then the `logs` check: the agent's log has the same line and the warning for the
skipped file, and no failed read of a task.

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
