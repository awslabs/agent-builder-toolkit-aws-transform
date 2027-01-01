# Scenario: a failed artifact upload is tried again, then fetched by URL

Verifies the download URL and the error details of the SDK's `ArtifactStore`, and artifact links for
storage keys, the way a partner developer would meet them: build an agent in Kiro whose tool recovers
from a failed upload, deploy and register that agent, and run the tool from an AWS Transform job.
Every prompt below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled
by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "artifact-url-and-links",
  "title": "A failed artifact upload is tried again, then fetched by URL",
  "pr": 999999,
  "agent": "arturl-",
  "chat_label": "Artifact URL Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Artifact-URL-Demo",
  "chat": {
    "run-check": {
      "has": [
        "first upload: HTTP status 4",
        "second upload: same artifact yes",
        "download URL: content matches yes",
        "link: jobs%2Fj-1%2Fplan%20%28v2%29.pdf"
      ],
      "lacks": ["X-Amz-Signature"]
    }
  }
}
```

**Limit:** the run has no artifact whose ID is a storage key, so the last line builds a link for a
made-up key and nobody opens it. The run submits no HITL form, so the links in the reply to a form
are covered by the unit tests only. On the base commit the first line has no status, and the tool
then stops, because the error does not name the artifact.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/agentic_framework/artifact_store.py
and agent_builder_sdk/errors.py.

Goal: in an AWS Transform job chat, the agent reports how the SDK's ArtifactStore recovers from a
failed upload and gives a download URL.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is artifact_recovery_check(), with no arguments. It builds an ArtifactStore from
  get_agent_context_from_env() (workspace_id, job_id, agent_instance_id) and
  create_agentic_api_client(), takes the bytes b"artifact recovery check" as content, and does
  exactly this:
  1. Call upload_artifact with the content, category_type="AGENT_OUTPUT", file_type="TXT" and, on
     purpose, the calculate_digest of the other bytes b"wrong". Storage refuses it. Catch the
     exception as error, and read getattr(error, "status_code", None) and
     getattr(error, "artifact_id", None). Result line: "first upload: HTTP status <status_code>".
     If the upload does not fail, the line is "first upload: not refused".
  2. If that artifact ID is None, return the lines so far and the line "stopped: no artifact ID".
     Else call upload_artifact again with the content, its right calculate_digest and
     artifact_id=<that ID>, with no category_type and no file_type. Result line:
     "second upload: same artifact <yes or no>", yes when the returned ID is that ID.
  3. Call create_download_url with the ID. Send requests.get to its s3preSignedUrl with the first
     value of each of its requestHeaders and timeout=(5, 60). Result line:
     "download URL: content matches <yes or no>", yes when the body is the content.
  4. Call Deeplinks.artifact("Plan", artifact_id="jobs/j-1/plan (v2).pdf") and take the part of the
     link after "artifacts/", without the last ")". Result line: "link: <that part>".
  It returns the lines, one below the other. It never returns, prints or logs the URL. Let any other
  error propagate. Use only the SDK's own functions; do not call the service client directly.
- The system prompt says: when the user asks for the artifact check, call artifact_recovery_check
  once and reply with the lines it returns, unchanged, in a code block. Never make up a result; if
  the tool fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, show me the model's tool list (it must hold
artifact_recovery_check), and call artifact_recovery_check directly with /kiro/.venv/bin/python, with
made-up IDs and a made-up auth token. For that call, use a unittest.mock.Mock in place of the service
client (upload URL reply: artifactId "a-1", s3preSignedUrl "https://storage.invalid/a-1" and empty
requestHeaders; metadata reply: an empty artifact; download URL reply: the same URL and headers),
patch requests.Session.put to answer first with status 400 and the text
"<Error><Code>BadDigest</Code></Error>" and then with status 200, and patch requests.get to answer
with the content. Show me the lines. Do not build or deploy yet.
```

Expected: the tool list holds `artifact_recovery_check`. At the PR commit the lines are
`first upload: HTTP status 400`, `second upload: same artifact yes`,
`download URL: content matches yes` and `link: jobs%2Fj-1%2Fplan%20%28v2%29.pdf`. On the base commit
they are `first upload: HTTP status None` and `stopped: no artifact ID`.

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
Run the artifact check and show me its result lines.
```

Expected (`chat` check): the first upload has an HTTP status of 400 or another 4xx, the second upload
keeps the artifact, the content behind the download URL matches, and the link holds the encoded key.
No line holds a URL.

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
