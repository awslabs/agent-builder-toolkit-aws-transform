# Scenario: options that shape what a streamed turn sends and stores

Verifies three `StreamingConfig` options of the SDK, the way a partner developer would meet them:
build an agent in Kiro with a tool that runs a streamed turn for each option, deploy and register
that agent, and run the tool from an AWS Transform job. Every prompt below is typed verbatim by the
simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "stream-shaping",
  "title": "Options that shape what a streamed turn sends and stores",
  "pr": 999999,
  "agent": "streamopt-",
  "chat_label": "Stream Options Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Stream-Options-Demo",
  "chat": {
    "run-check": {"has": ["c896a58a", "edbcbd68", "ac118429"]}
  },
  "logs": {
    "has": [
      "silent tool: keepalive yes, last event RUN_FINISHED",
      "cleaned argument: stream hidden, stored copy hidden",
      "empty end: final response Three apps found, suggestions 1"
    ]
  }
}
```

**Limit:** the turns run inside the tool, with the SDK's real orchestrator, stream and persist hook
on a scripted model, and a stand-in for the chat service. So the run does not show how the web app
treats the keepalive event, or a message that is stored a second time under the same id. On the base
commit `StreamingConfig` does not know the options, and each line ends with the word unsupported.

The tool logs one result line for each option and returns a code made from each line, so the model
can neither know a code without the tool nor change what the log holds.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/streaming/config.py and
agent_builder_sdk/orchestrator_strands/base_orchestrator.py.

Goal: in an AWS Transform job chat, the agent gives the codes of a tool that tries three options of
the SDK's StreamingConfig on a streamed turn.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory, on BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add one custom tool and no MCP clients. Do not turn on streaming for the server.
- The tool is stream_option_check(), with no arguments. It is a plain function, not async, and runs
  its turns with asyncio.run. It makes no AWS call. For each of the three checks below it does this:
  - Make the StreamingConfig of the check. When that raises TypeError, the line of the check is its
    name, a colon and the word unsupported, and the check ends.
  - Make a second orchestrator, AsyncBaseOrchestrator(system_prompt="", callback_handler=None,
    custom_tools=<the tools of the check>, model=<a scripted model>), and add each hook of its
    get_streaming_hook_providers(config) with agent.hooks.add_hook. The scripted model is a subclass
    of strands.models.model.Model. Its stream method yields fixed Strands stream events for each
    model call: messageStart, the content blocks, messageStop.
  - With unittest.mock.patch, replace two names in agent_builder_sdk.streaming.response_persist_hook
    while the turn runs: get_a2a_manager (a Mock, its return value is the stand-in for the chat
    service) and get_agent_context_from_env (it returns a SimpleNamespace with agent_instance_id
    "check").
  - Read all frames of process_message_stream(ProcessMessageRequest("go", ConversationContext(
    user_id="check", a2a_context=A2AContext(context_id="check", task_id=None))), "check", config).
    The event of a frame is the one value in frame["status"]["message"]["parts"][0]["data"]. The
    stored messages are the "message" keyword arguments of the stand-in's send_message calls.
- The checks, each with one result line:
  1. StreamingConfig(keepalive_seconds=1). First model call: a tool that sleeps 3 seconds. Second
     call: the text "Scan done". Line: "silent tool: keepalive <K>, last event <E>". <K> is yes when
     an event has the type CUSTOM and the name keepalive, else no. <E> is the type of the last event.
  2. StreamingConfig(tool_argument_sanitizer=<a function that gets the tool name and the arguments
     and returns the arguments without "password">). First model call: a tool connect(target,
     password) with the arguments db-1 and hunter2, in two pieces that cut the JSON text in the
     middle. Second call: the text "Connected". Line: "cleaned argument: stream <S>, stored copy <C>".
     <S> is shown when the text hunter2 is in any frame, else hidden. <C> is the same for the text of
     the stored messages.
  3. StreamingConfig(trailing_tools={"suggest_replies"}), with the SDK's own suggest_replies tool
     from agent_builder_sdk.ui_chat.a2ui. First model call: the text "Three apps found" and, in the
     same message, a suggest_replies call with one suggestion. Second call: no content, stop reason
     end_turn. Line: "empty end: final response <T>, suggestions <N>". The final response is the
     stored message without the key A2A_MESSAGE_TYPE_EXT (from agent_builder_sdk.utils) in its
     metadata. <T> is its text and <N> the number of suggestions under A2A_CHAT_SUGGESTIONS_EXT in
     its metadata. Without a final response, <T> is the word none and <N> is 0.
  The tool logs each line as its own INFO record. It returns only the three codes, parted by
  commas. The code of a line is hashlib.sha256(line.encode()).hexdigest()[:8]. Let any other error
  propagate.
- The tool copies no SDK code.
- The system prompt says: when the user asks for the stream option codes, always call the tool
  stream_option_check, and give the user every code that it returns.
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
stream_option_check), and call stream_option_check directly with /kiro/.venv/bin/python. Show me the
three lines that it logs and the three codes that it returns. Do not build or deploy yet.
```

Expected: the tool list holds `stream_option_check`. At the PR commit the three codes and lines are
the ones in the feature check; on the base commit each line ends with `unsupported`.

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
Call the tool stream_option_check now. Which three codes does it return?
```

Expected: the reply holds the three codes (`chat` check) and the log the three lines (`logs` check).
They say: a keepalive came while the tool was silent and the turn ended normally; the password is in
neither copy; the text next to the tool call is the final response, with its suggestion.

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
