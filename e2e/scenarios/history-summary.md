# Scenario: a long conversation is summarized and the summary is stored

Verifies `summarize_history=True` of the orchestrator factories the way a partner developer would
meet it: build an agent in Kiro with it, deploy and register that agent, and let it read enough in
an AWS Transform job that its conversation nears the context window. Every prompt below is typed
verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "history-summary",
  "title": "A long conversation is summarized and the summary is stored",
  "pr": 999999,
  "agent": "summary-",
  "chat_label": "Summary Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Summary-Demo",
  "chat": {
    "ask-code": {"has": ["84cb24e31f"]}
  },
  "logs": {
    "has": ["messages replaced by a summary"],
    "lacks": [
      "Folded history not stored",
      "not stored, so for this turn only",
      "unexpected keyword argument"
    ]
  }
}
```

The agent tells Strands that its model has a small context window, so twelve short log pages are
enough to reach 80% of it. Each page holds the key of the next one, so the agent reads them one
after the other. The tool `history_code` computes the code of the `chat` check, and only when the
history of its turn holds a summary that the SDK wrote; no prompt holds the code. On `main` the
factory rejects `summarize_history` with a `TypeError`, so step 2 already stops there.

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
installed SDK source in /kiro/.venv, including the section "Summarizing a Long Conversation" of the
developer guide in the agent_builder_mcp package there.

Goal: in an AWS Transform job chat, the agent reads a long migration log page by page, its older
messages are summarized before they fill the context window, and its next turn starts from the
stored summary.

Fixed choices:
- Two Strands tools. The first is @tool read_log_page(key: str), which returns a str. The key of
  page 1 is "start"; the key of page p from 2 to 12 is
  hashlib.sha256(("page-" + str(p)).encode()).hexdigest()[:8]. For any other key it returns "Unknown
  key. Use the key at the end of the page before." For page p it returns the line "Log page <p> of
  12.", then 100 lines "step <p>-<n>: table t<p * n> copied, <p * n * 37> rows, checksum ok" for n
  from 1 to 100, then the line "Key of the next page: <key>", or on page 12 "This was the last
  page."
- The second is @tool(context=True) history_code(tool_context: ToolContext), which returns a str. It
  looks at tool_context.agent.messages. When the text of a content block there starts with
  HISTORY_SUMMARY_HEADING (import it from
  agent_builder_sdk.orchestrator_strands.hooks.history_summary_hook_provider), it returns "Code: "
  and hashlib.sha256(b"history-summary-e2e").hexdigest()[:10], computed in the tool; never write
  that digest out. Otherwise it returns "Code: none".
- An agent factory agent_factory(mcp_client, storage_dir, model=None, **kwargs) that returns the
  SDK's create_default_async_orchestrator with summarize_history=True, custom_tools set to the two
  tools, storage_dir passed on, and no MCP client. Without a model argument the model is
  BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000, context_window_limit=15000 and
  a boto client config with read_timeout=900.
- The system prompt says: to read the log, call read_log_page with the key "start", then with the
  key at the end of each page, until the last page. When I ask for the history code, call
  history_code and reply with what it returns.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with that
  factory and delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Call agent_factory with no MCP client, a new temporary storage_dir and, as model, a stub: a small
subclass of strands.models.Model whose get_config returns {"context_window_limit": 15000}. Its
stream method answers with Converse stream events. A request without tool_specs gets the text "The
log was read." A request with tool_specs is answered from its last message: for the text "Read the
log." with a call of read_log_page with the key "start", for a page that holds the key of the next
page with a call of read_log_page with that key, for the text "history code" with a call of
history_code, and for any other tool result with the last line of that result as text. Each answer
ends with a metadata event whose usage counts one token for every 4 characters of the request. Run
one turn with invoke_with_source_async("Read the log.", "user-1", MessageSourceType.USER). Then, as
after a restart, call agent_factory again with the same storage_dir and a new stub, run a turn with
the text "history code", and show me its reply and the number of messages that a new
FileMultiSourceConversationRepository on that storage_dir holds for user-1. Do not build or deploy
yet.
```

Expected: the reply of the second turn is the line with the code, not "Code: none", and fewer than
30 messages are stored. On the base commit the factory call stops with a `TypeError` that names
`summarize_history`, or the import of `HISTORY_SUMMARY_HEADING` fails first.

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
job with the **{chat_label}** agent and rename it, then send the messages below one at a time, each
after the agent's answer. A first reply that says the agent is working on your request is not the
answer: wait for the next one (up to five minutes).

```web read-log
Call the tool read_log_page with the key start, then with the key at the end of each page, until
the last page. Then tell me how many pages you read.
```

Expected: the agent reads the twelve pages in one turn. They pass 80% of the window that the agent
set, so the SDK summarizes the oldest half during this turn and stores the summary.

```web ask-code
Call the tool history_code and tell me the code that it returns.
```

Expected (`chat` check): the reply holds the code. This turn loads its history from the store, and
the tool returns the code only when a summary of the SDK is in it. Then the `logs` check: the
agent's log has the SDK's line for the summary, and none that says it was not stored.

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
