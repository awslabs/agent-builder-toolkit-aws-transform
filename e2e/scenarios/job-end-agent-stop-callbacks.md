# Scenario: an agent releases its resources when its AWS Transform job ends

Verifies the job-end and agent-stop callbacks (PR #138) the way a partner developer would meet
them: find them in the toolkit docs, build an agent in Kiro that holds a scratch folder and
releases it through both callbacks, deploy and register that agent, and end its AWS Transform job.
Every prompt below is typed verbatim by the simulated builder. Placeholders in `{braces}` are
filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "job-end-agent-stop-callbacks",
  "title": "An agent releases its resources when its AWS Transform job ends",
  "pr": 138,
  "agent": "jobend-",
  "chat_label": "Cleanup Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Cleanup-Demo",
  "chat": {
    "ask-hook": {"has": ["job end processed"],
                 "lacks": ["Invalid job status notification detail"]}
  },
  "logs": {
    "has": ["Registered JobStatusProcessor for JobStatusChangeNotification",
            "-> COMPLETED",
            "cleanup ran for COMPLETED"],
    "lacks": ["Job end callback failed", "Agent stop callback failed",
              "No processor registered for JobStatusChangeNotification",
              "Error updating job status", "Error processing notification"]
  }
}
```

No prompt holds a `has` string. `job end processed` is the reply of the SDK's new job status
processor, which the agent's tool quotes. In `logs`: the SDK line for the processor that the agent
registered, the processor's own line for the job's move to its end status, and the agent's cleanup
line with the status that the SDK passed to the callback. The job ends while the run still reads
the log: the agent closes its own job, because the run stops the job only after the log check. So
the agent-stop callback is wired and checked locally, but a run cannot show it in the log; `lacks`
holds its failure line in case the platform stops the agent when the job ends.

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
The power's MCP server runs the released toolkit, so search the docs of the commit under test
directly: with /kiro/.venv/bin/python, call the toolkit's own documentation search (the function
behind its keyword_search MCP tool, in the agent_builder_mcp package installed there) for "how
does my agent release its resources when the job ends or the agent stops". From the results,
answer in at most five lines: name the SDK classes and their callback options, and cite the doc
entries you found.
```

Expected: the answer names `JobStatusProcessor` with `on_job_end` and `OrchAgentStopProcessor`
with `on_stop`, from the SDK reference. Both options exist only at the PR commit, so this also
checks the PR's docs and search index.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its notification processors.

Goal: the agent holds a scratch folder for its AWS Transform job and releases it when the job
ends or the agent stops, through the SDK's cleanup callbacks.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory. BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add no MCP clients.
- The entrypoint calls the SDK's configure_logging() first, then creates the folder
  /tmp/job-scratch with one file, notes.txt, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- One async cleanup function with a reason argument: it deletes /tmp/job-scratch if it is there,
  then logs at INFO "cleanup ran for " followed by the reason. It logs that line every time it
  runs, also when the folder is already gone.
- Register the cleanup through the server's notification_processors: an OrchAgentStopProcessor
  whose on_stop runs the cleanup with the reason "agent stop", and a JobStatusProcessor whose
  on_job_end runs the cleanup with the job status that the SDK passes to it as the reason.
- Two custom tools:
  - check_job_end_hook(): a dry run. It makes a second JobStatusProcessor whose callback only
    records the status it gets, feeds it a job status change notification from EXECUTING to
    STOPPED built with the SDK's own notification types, and returns the processor's reply
    message and the recorded status. It does not touch the scratch folder.
  - close_job(): returns at once that the job closes in about 30 seconds. In a background thread,
    30 seconds later, it sets the job status to COMPLETED with the SDK's JobManager, using the
    agent context from the environment and the SDK's agentic API client.
- The system prompt says: you hold a scratch folder for this job. When the user asks whether the
  job-end hook works, call check_job_end_hook and quote its reply message exactly. When the user
  says the work is done, call close_job and say that the job closes in about 30 seconds. Answer
  other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and patches botocore.endpoint.Endpoint.make_request to raise, so that no request can
leave. Build the agent and its server the way the container's entrypoint does, and show me the
processor class the server registered for job status changes and for agent stop events, with their
callbacks set. Call check_job_end_hook and show its result. Show that /tmp/job-scratch exists, then
feed the server's own job status processor a notification from EXECUTING to FAILED and show that the
folder is gone and the cleanup line was logged. Do not build or deploy yet.
```

Expected: the local check shows `JobStatusProcessor` and `OrchAgentStopProcessor` with their
callbacks set; `check_job_end_hook` returns `Job STOPPED: job end processed` and the recorded
status `STOPPED`; after the `FAILED` notification the folder is gone and the log shows
`cleanup ran for FAILED`. The entrypoint calls `configure_logging()` before it starts the server.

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
after the answer to the one before.

```web ask-hook
Does your job-end hook work? Check it and quote its reply.
```

Expected (`chat` check): the reply quotes `Job STOPPED: job end processed`, the reply of the
SDK's job status processor in the deployed image.

```web finish
The work is done. Please close the job.
```

Expected: the agent says that the job closes in about 30 seconds, and within a few minutes the
job shows as completed. After this block, wait 3 minutes before the `logs` check, so that the
job's status change reaches the agent and its log. Then the `logs` check: the agent's log has the
SDK line for the registered `JobStatusProcessor`, the processor's line for the move to
`COMPLETED`, the agent's line `cleanup ran for COMPLETED`, and no failed callback, unhandled job
status notification or failed status update.

## 7. Clean up

Stop the job (it is already completed, so there may be nothing to stop), delete the workspace,
then:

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
