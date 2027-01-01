# Scenario: an agent runs Python on a file in a sandbox

Verifies the experimental code-interpreter tools the way a partner developer would meet
them: build an agent in Kiro with the factory flag, deploy and register that agent, and let it
work on a file in an AWS Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "sandbox-tools",
  "title": "An agent runs Python on a file in a sandbox",
  "pr": 999999,
  "agent": "sandbox-",
  "chat_label": "Sandbox Tools Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Sandbox-Tools-Demo",
  "chat": {
    "largest": { "has": ["3500"] },
    "totals": { "has": ["437500", "439250"] },
    "check": {
      "has": [
        "files: digest yes, outside refused yes",
        "job end: sandbox stopped yes"
      ]
    }
  },
  "logs": {
    "has": [
      "Started sandbox session",
      "Stopped sandbox session"
    ]
  }
}
```

**Limit:** this run does not call the AgentCore Code Interpreter service, because the test account's
AgentCoreExecutionRole may not have the four `bedrock-agentcore` actions that it needs, and a run
changes no role. The agent replaces the SDK's service client with a small stand-in that runs the
Python in a subprocess. All the rest is the SDK's own code: the sandbox tools, the session
handling, the file checks, the skill and the callback. On `main` the factory flag does not exist, so
the agent cannot be built.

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
agent_builder_sdk/experimental/code_interpreter/.

Goal: in an AWS Transform job chat, the agent computes totals from a file with the SDK's sandbox
tools.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory,
  create_default_async_orchestrator_with_subagent, with enable_code_interpreter=True, on
  BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add no MCP clients.
- The entrypoint calls the SDK's configure_logging() first. Then its own Python code creates the
  folder /tmp/agent_files and writes sales.csv in it: the line id,region,amount and then one line for
  each i from 1 to 500 with i, the region (east when i is odd, west when i is even) and the amount
  i*7. Every line ends with \n and there are no spaces. Then it runs AgentRuntimeServer with
  delayed_timeout=3600.
- Stand-in for the sandbox service, because the role of this agent cannot call the real one: a class
  SandboxStandIn in its own module. Before it builds the agent, the entrypoint sets
  agent_builder_sdk.experimental.code_interpreter.code_interpreter_tool._client to a function that
  takes any arguments and returns one shared instance. Change nothing else in the SDK. The methods
  take keyword arguments and return what the boto3 client "bedrock-agentcore" returns:
  - start_code_interpreter_session: makes a new temporary folder and returns {"sessionId": <uuid>}.
  - get_code_interpreter_session: returns {"status": "READY"}, or "TERMINATED" after the stop.
  - stop_code_interpreter_session: forgets the session and leaves its folder. An attribute holds the
    number of sessions that are open.
  - invoke_code_interpreter(codeInterpreterIdentifier, sessionId, name, arguments): returns
    {"stream": [{"result": {"content": [...], "structuredContent": {...}, "isError": <bool>}}]}.
    The names: writeFiles writes each item of arguments["content"] (path, and blob or text) into
    the folder. readFiles returns for arguments["paths"] one content item each,
    {"type": "resource", "resource": {"type": "blob", "blob": <bytes>}}. executeCode runs
    arguments["code"] with sys.executable in the folder and returns the output as one text item.
    startCommandExecution starts arguments["command"], with sys.executable for python3, in the
    folder and returns {"taskId": <uuid>, "taskStatus": "working"} as structuredContent. getTask
    returns for arguments["taskId"] the taskStatus working or completed, and when completed also
    stdout, stderr and exitCode. Each subprocess gets an environment with PATH only.
- One custom tool, tools_check(), with no arguments. It computes two lines and returns them, and each
  value is the word yes or the word no:
  - "files: digest <a>, outside refused <b>". It makes the SDK's sandbox tools with
    create_code_interpreter_tools(). <a>: it copies sales.csv to the sandbox with
    stage_file_to_sandbox and back to copy.csv with stage_file_from_sandbox, and the text of the
    second call has the base64 SHA-256 digest that hashlib and base64 give for sales.csv. <b>:
    stage_file_to_sandbox with local_path /etc/hostname raises ValueError.
  - "job end: sandbox stopped <c>". It makes the SDK's JobStatusProcessor with
    on_job_end=stop_sandbox_sessions and feeds it a job status change notification from EXECUTING to
    COMPLETED built with the SDK's own notification types. <c>: the stand-in held at least one
    session before the notification and holds none after it.
- The system prompt says: the file sales.csv is in the work folder. Use the sandbox tools to compute.
  When the user asks for the tools check, call tools_check and reply with the two lines it returns.
  Never make up a result; if a tool fails, show its error.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, with the stand-in and with sales.csv, and
show me the model's tool list: it must hold code_interpreter, run_code_async, check_code_status,
stage_file_to_sandbox, stage_file_from_sandbox, skills and tools_check. Then call the tools directly
with /kiro/.venv/bin/python and show me each result:
1. stage_file_to_sandbox for sales.csv, then code_interpreter with Python that prints the largest
   amount
2. run_code_async with Python that writes the total amount of each region to totals.csv,
   check_code_status (a coroutine: await it) until it has ended, stage_file_from_sandbox for
   totals.csv, then print that file
3. tools_check
Do not build or deploy yet.
```

Expected: the tool list holds all seven names, call 1 prints 3500, call 2 prints two totals, and each
value in the two lines of call 3 is yes. On `main` the factory raises `TypeError` for
`enable_code_interpreter`.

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
job with the **{chat_label}** agent and rename it, then send the messages below one at a time. A first
reply that says the agent is working on your request is not the answer: wait for the next one (up to
five minutes).

```web largest
Copy sales.csv to the sandbox and find the largest amount in it with Python. Which amount is it?
```

```web totals
Now compute the total amount of each region in sales.csv with Python in the background, save the
totals as totals.csv, copy that file back to the work folder and tell me the two totals.
```

```web check
Run the tools check and show me its two result lines.
```

Expected (`chat` checks): the largest amount and the two totals, which only code that read the file
can know; yes for each value of the tools check. Then the `logs` check: the SDK's own lines for the
start and the stop of a sandbox session.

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
