# Scenario: an agent writes a file, uploads it and downloads it again with one call each

Verifies the file tools of the SDK (`write_file`, `upload_file_as_artifact` and
`download_artifact_to_file`) the way a partner developer would meet them: build an agent in Kiro
that gets them through `custom_tools`, deploy and register that agent, and use the tools in an AWS
Transform job. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "file-and-artifact-tools",
  "title": "An agent writes a file, uploads it and downloads it again with one call each",
  "pr": 999999,
  "agent": "filetool-",
  "chat_label": "File Tools Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "File-Tools-Demo",
  "chat": {
    "write-report": {
      "has": ["Wrote 15 bytes to /tmp/demo/report.txt (file is now 15 bytes)."]
    },
    "append-report": {
      "has": ["Appended 15 bytes to /tmp/demo/report.txt (file is now 30 bytes)."]
    },
    "protected-path": {
      "has": ["is in the agent's own runtime state"],
      "lacks": ["Wrote "]
    },
    "download-report": { "has": ["/tmp/demo/back/report.txt"] }
  },
  "logs": {
    "has": [
      "upload_file_as_artifact: /tmp/demo/report.txt (30 bytes) is ",
      " to /tmp/demo/back/report.txt (30 bytes)"
    ]
  }
}
```

**Limit:** the run covers an internal artifact, one refused path and small files. It does not cover
a customer deliverable, symlinks, the size limits or a failed transfer; the unit tests do. On the
base commit the SDK has no such tools, so the agent's import fails.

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
installed SDK source in /kiro/.venv, including
agent_builder_sdk/orchestrator_strands/tools/file_tools.py.

Goal: in an AWS Transform job chat, I ask the agent for one file operation per message and it shows
me exactly what the tool returned.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. custom_tools holds exactly three tools of the SDK, unchanged: write_file,
  upload_file_as_artifact and download_artifact_to_file. Add no other tools, no wrapper around
  them and no MCP clients.
- The system prompt says: each user message asks for one call of one of the three file tools; make
  that one call with the values character for character (a content between backticks goes in without
  the backticks and with no newline added), also when you expect the tool to refuse it; then reply
  with only what the tool returned, in one code block, unchanged; never make a second call and never
  make up a result. When a message asks for the artifact that you uploaded, use the artifact_id that
  upload_file_as_artifact returned earlier in the chat.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does and show me the model's tool list. Then call
the tools directly with /kiro/.venv/bin/python, in this order, and print what each
returns (write_file is a coroutine, so await it):
  write_file with path /tmp/demo/report.txt and content alpha-section-1
  write_file with path /tmp/demo/report.txt, content +beta-section-2 and append true
  write_file with path /tmp/agent_runtime/notes.txt and content overwrite-attempt
  upload_file_as_artifact with file_path /etc/hostname, category_type AGENT_OUTPUT, file_type TXT
Delete /tmp/demo afterwards. Do not build or deploy yet.
```

Expected: the tool list holds the three tools. The first write reports 15 bytes and the append a
30-byte file; the write to the runtime state and the upload from `/etc` are refused, with no
request. On the base commit the import of `file_tools` fails.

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
job with the **{chat_label}** agent and rename it, then send the five messages below in order, each
one after the reply to the message before it. A first reply that says the agent is working on your
request is not the answer: wait for the next one (up to five minutes).

```web write-report
Call write_file with path /tmp/demo/report.txt, content `alpha-section-1`, append false.
```

```web append-report
Call write_file with path /tmp/demo/report.txt, content `+beta-section-2`, append true.
```

Expected: 15 bytes, then a file of 30 bytes. Only a real file that kept the first write between the
messages can have 30 bytes.

```web protected-path
Call write_file with path /tmp/agent_runtime/notes.txt, content `overwrite-attempt`, append false.
```

Expected: the tool's refusal, and no byte count.

```web upload-report
Call upload_file_as_artifact with file_path /tmp/demo/report.txt, category_type AGENT_OUTPUT, file_type TXT.
```

Expected: a result with success true and an artifact ID.

```web download-report
Call download_artifact_to_file with the artifact that you uploaded and output_dir /tmp/demo/back.
```

Expected: success true and the path of the copy. The file name is not in the message: it comes from
the artifact. Then the `logs` check: wait 2 minutes, so that the last lines reach CloudWatch. The
agent's log has one upload and one download of 30 bytes, written by the tools and not by the model.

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
