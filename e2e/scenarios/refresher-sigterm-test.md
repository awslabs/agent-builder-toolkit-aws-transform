# Scenario: the SIGTERM reset test catches a lost reset in the token refresher

Verifies the test that this pull request adds, the way a partner developer would meet it: build an
agent in Kiro that carries the SDK's token refresher test file, deploy and register that agent, and
run the new test from an AWS Transform job. Every prompt below is typed verbatim by the simulated
builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "refresher-sigterm-test",
  "title": "The SIGTERM reset test catches a lost reset in the token refresher",
  "pr": 150,
  "agent": "sigterm-",
  "chat_label": "Sigterm Test Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Sigterm-Test-Demo",
  "chat": {
    "run-test": {"has": ["reset kept: passed=1 failed=0", "reset removed: passed=0 failed=1"]}
  },
  "logs": {
    "has": ["reset kept: passed=1 failed=0; reset removed: passed=0 failed=1"]
  }
}
```

The pull request changes only a test file: the SDK already resets SIGTERM in the token refresher
child, so that an agent stop does not wait 5 seconds for it. The agent runs the new test two times,
on the installed SDK and on a copy without the reset line. The test must pass on the first and fail
on the second. Without the pull request the test does not exist, so all four counts are 0 and the
check fails. No prompt holds the expected counts, and the `logs` check reads the tool's own line.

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

## 2. Get the toolkit's own test

```kiro source
I want to use one of the toolkit's own tests in an agent. Download the source archive of the commit
under test, {archive}, into a new folder /kiro/toolkit-src and unpack it there. Show me the path of
packages/sdk/tests/test_auth_token_refresher.py in it. Change nothing in the source.
```

Expected: the path of the test file in the unpacked folder.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including agent_builder_sdk/_auth_token_refresher.py.

Goal: in an AWS Transform job chat, the agent shows whether the SDK's own test notices when the
token refresher child no longer resets its SIGTERM handler.

Fixed choices:
- Copy packages/sdk/tests/test_auth_token_refresher.py from the unpacked toolkit source in
  /kiro/toolkit-src into src/orchestrator/ unchanged. Do not write or change a test.
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients.
- The tool is sigterm_test_check(), with no arguments. It does exactly this:
  1. Make a new temporary folder with two subfolders, run (empty) and copy. Copy the folder of the
     installed agent_builder_sdk package into copy. In the copy's _auth_token_refresher.py, delete
     the line signal.signal(signal.SIGTERM, signal.SIG_DFL). Raise an error if the file does not
     hold that line exactly once. Never change the installed package.
  2. Run one test in a subprocess with a 60 second timeout, with run as its working directory
     (python -m imports from the working directory first, so it must not hold the copy):
     <sys.executable> -m pytest -q -p no:cacheprovider
     <the test file>::test_auth_process_main_resets_inherited_sigterm_handler
     Run it once with the environment as it is, and once with PYTHONPATH set to the copy
     subfolder, so that the copy is imported. Run only this test, not the whole file.
  3. For each run, read the number before " passed" and the number before " failed" in the last
     line of pytest's output; a number that is not there is 0. Log the full output of a run at
     WARNING when both are 0.
  4. Delete the temporary folder, then log at INFO and return one line in this form:
     "reset kept: passed=<n> failed=<n>; reset removed: passed=<n> failed=<n>". The first pair is
     the run on the installed package, the second is the run on the copy.
- The system prompt says: when the user asks for the SIGTERM test check, call sigterm_test_check
  and reply with the line it returns, unchanged. Never make up a result; if the tool fails, show
  its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git), and then pytest==9.2.0:
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent
the way the container's entrypoint does, show me the model's tool list (it must hold
sigterm_test_check), and call sigterm_test_check directly once with /kiro/.venv/bin/python. Show me
the result line as it is, also when a count is not what you expect. Do not build or deploy yet.
```

Expected: the tool list holds `sigterm_test_check`, and the local run returns the line with one
passed test on the installed SDK and one failed test on the copy.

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
and the chat UI label from the registry's reply.

## 6. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send the message below. A first reply that
says the agent is working on your request is not the answer: wait for the next one (up to five
minutes).

```web run-test
Run the SIGTERM test check and show me its result line.
```

Expected (`chat` check): the reply is the tool's line: the test passes with the reset and fails
without it. Then the `logs` check: the agent's log has the same line from the tool.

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
