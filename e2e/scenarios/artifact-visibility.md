# Scenario: an agent saves a report that the user downloads from the job's Artifacts tab

Verifies the ArtifactStore upload options and streamed transfers (PR #125) the way a partner
developer would meet them: build an agent in Kiro whose tool writes a file, uploads it from disk
as a customer output with external visibility, a stored file name and a description, reads the
metadata back and downloads the file again; deploy and register that agent, and use it in an AWS
Transform job. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "artifact-visibility",
  "title": "An agent saves a report that the user downloads from the job's Artifacts tab",
  "pr": 125,
  "agent": "artifacts-",
  "chat_label": "Artifact Report Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Artifact-Report",
  "chat": {
    "save-report": {
      "has": [
        "Stored app-inventory.csv as CUSTOMER_OUTPUT (Application inventory for the migration plan)",
        "read back 100 bytes"
      ],
      "lacks": ["Traceback", "unexpected keyword argument"]
    }
  }
}
```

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
the next steps use the commit's SDK from the venv.

## 2. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, in particular agentic_framework/artifact_store.py and
agentic_framework/common.py.

Goal: in an AWS Transform job chat, the agent saves a fixed application inventory as a CSV file
that the user can download from the job's Artifacts tab.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator and one custom tool,
  save_inventory_report, in custom_tools. Add no other tools and no MCP clients.
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- save_inventory_report takes no arguments. It:
  1. writes inventory.csv in a new temp directory, as four lines, each ending in a newline:
     "Name,Language,Lines of code", "payments-api,Java,120000", "ledger-svc,.NET,80000",
     "portal-web,Node.js,45000";
  2. builds an ArtifactStore from get_agent_context_from_env() (workspace_id, job_id,
     agent_instance_id) and create_agentic_api_client();
  3. calls upload_artifact with empty content, digest=calculate_file_digest of the file,
     category_type="CUSTOMER_OUTPUT", file_type="CSV", source_file_path=the file,
     file_name="reports/app-inventory.csv",
     description="Application inventory for the migration plan" and visibility="EXTERNAL";
  4. calls get_artifact_metadata on the new artifact ID, then download_artifact to a "download"
     folder in the temp directory, under the name artifact_file_name(metadata) returns;
  5. returns one line: "Stored ", that file name, " as ", the metadata's
     artifact.artifactType.categoryType, a space, the metadata's artifact.fileMetadata.description
     in parentheses, then ", read back ", the size of the downloaded file, and " bytes".
  On an error it returns the error type and message. Use only the SDK's own functions for the
  upload, metadata, file name and download; do not call the service client directly.
- The system prompt says: when the user asks to save the inventory as a report, call
  save_inventory_report once, copy its line unchanged into the reply, then tell the user to
  download the file from the job's Artifacts tab. Answer other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does and check that the model's tool list holds save_inventory_report; check that
ArtifactStore.upload_artifact accepts source_file_path, file_name, description and visibility;
and call artifact_file_name on a metadata dict whose artifact has artifactId "a-1" and
fileMetadata path "reports/app-inventory.csv". Show me the results. Do not build or deploy yet.
```

Expected: the local check passes all three checks; artifact_file_name returns the last part of
the path. Without the PR, the SDK has no `source_file_path`, `get_artifact_metadata` or
`artifact_file_name`, so this check fails.

## 3. Build the image and deploy it

```kiro deploy
Build and deploy my agent to Amazon Bedrock AgentCore in us-east-1. The agent name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), and the agent
folder is the /kiro folder of the same name.
There is no local container runtime, so build with your own CodeBuild project (not
atx-agent-builder):
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://atx-compose-on-artifacts-<your account ID, from STS>/codebuild-source/
  <the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its
  source, the existing CodeBuildAgentImageRole as service role, environment type ARM_CONTAINER,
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
version 1.0.0 is ACTIVE, and show its jobOrchestrator and jobOrchestratorMetadata.chatUILabel.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, jobOrchestrator `true`, chat UI label as above.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web save-report
Save the application inventory as a report.
```

Expected (`chat-check`): the reply holds the tool's line with the file name the service stored,
the category, the stored description and the size read back (100 bytes), and no error. Then open
the job's **Artifacts** tab: it lists the CSV as a customer output under its stored file name.
Download it from there: the file holds the header line and the three applications, exactly as
the agent wrote them.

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
