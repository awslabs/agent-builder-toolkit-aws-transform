# Scenario: one turn at a time for each user

Verifies that a user's streamed turn waits while a buffered turn of the same user runs, and that the
conversation still works afterwards, the way a partner developer would meet it: build an agent with
streaming on in Kiro, deploy and register it, and chat with it in an AWS Transform job. Every prompt
below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner
(see `e2e/README.md`).

```json scenario
{
  "id": "one-turn-per-conversation",
  "title": "One turn at a time for each user",
  "pr": 176,
  "agent": "oneturn-",
  "chat_label": "One Turn Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "One-Turn-Demo",
  "chat": {
    "run-check": {"has": ["84281"], "lacks": ["84823", "83197"]},
    "next-message": {"has": ["85907"], "lacks": ["89701"]}
  }
}
```

**How it works:** the job chat sends its messages to the agent's buffered endpoint. While that turn
runs, the agent's own tool sends a second message of the same user to the agent's streaming endpoint.
Only the tools make the codes of the checks. 84281: the second turn waits for the first one. 84823:
it ran inside the first one, as on the base commit. Then the stored conversation has a tool result
without its tool call, the model refuses the next message, and that message gets no code. 85907: the
second turn ended normally after the first one. 89701: it did not. 83197: the second request failed
at once, so look at the agent's log.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/agent_factory.py and
agent_builder_sdk/server/agent_runtime_server.py.

Goal: in an AWS Transform job chat, the agent reports whether a second turn of the same user can run
while its current turn runs.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add two custom tools and no MCP clients. The server's agent_factory takes
  mcp_client, storage_dir, conversation_repository, memory_manager and **kwargs, and passes
  storage_dir, conversation_repository and memory_manager on to the SDK's factory.
- Both tools are async functions with no arguments. They share one module-level dict, in which the
  first tool keeps its task and its code.
- second_turn_check() does exactly this:
  1. When the dict has a code, return that code again and do nothing else.
  2. Start an asyncio task that sends one HTTP POST with httpx (timeout 120 seconds) to
     http://127.0.0.1:8080/message/stream and returns the text of the whole response. Keep the task
     in the dict, so that it goes on after the tool returns. The JSON body has one key, message,
     with: role "user", kind "message", a new UUID as messageId, contextId from
     a2a_context_id_var.get(), one text part "Reply with the word ready.", extensions
     [A2A_SOURCE_INFORMATION_EXT], and metadata {A2A_SOURCE_INFORMATION_EXT: {"onBehalfOfUser":
     a2a_user_id_var.get(), "senderAgentInstanceId": "ATX_CHAT"}}. The two context variables are in
     agent_builder_sdk.orchestrator_strands.base_orchestrator, the constant in agent_builder_sdk.utils.
     Read the two variables in the tool, before the task starts.
  3. Wait at most 20 seconds for the task with asyncio.wait, which does not cancel it.
  4. The code is 271 * 311 when the task is not done, 271 * 313 when it is done and the text that it
     returned contains RUN_FINISHED, and 271 * 307 when it is done in any other way, also when it
     raised. Keep the code in the dict and return it as a string of digits.
- second_turn_result() waits at most 60 seconds for the task in the dict with asyncio.wait. It
  returns, as a string of digits, 271 * 317 when the task is done and the text that it returned
  contains RUN_FINISHED, and 271 * 331 in every other case, also when the task raised.
- The system prompt says: when the user names a tool, call that tool once and reply with the code
  that it returns. Never make up a code; if the tool fails, show its error.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600 and streaming_config=StreamingConfig().
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls and no server: before it imports the agent, the check
script sets STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request
to raise, so that no request can leave. It also replaces
httpx.AsyncHTTPTransport.handle_async_request with an async function that waits a number of seconds
and then returns httpx.Response(200, text="RUN_FINISHED"), so that the tool's POST gets its answer
without a server. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, show me the model's tool list (it must hold
second_turn_check and second_turn_result). Then await second_turn_check() and after it
second_turn_result() in one asyncio.run: the task of the first tool lives in that event loop. Do this
two times with /kiro/.venv/bin/python, each in a new process: the first time the answer comes after 1
second, the second time after 25 seconds. Show me the codes. Do not start a server, build or deploy
yet.
```

Expected: the tool list holds both tools. The codes are 84823 and 85907 when the answer comes after 1
second, 84281 and 85907 when it comes after 25 seconds.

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
job with the **{chat_label}** agent and rename it, then send the first message below. A first reply
that says the agent is working on your request is not the answer: wait for the next one (up to five
minutes). The second turn's own reply, "ready", may appear too. Then send the second message.

```web run-check
Call the tool second_turn_check and tell me the code that it returns.
```

```web next-message
Call the tool second_turn_result and tell me the code that it returns.
```

Expected (`chat` check): the code of the first reply says that the second turn waited, and the code
of the second reply that it ended normally afterwards.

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
