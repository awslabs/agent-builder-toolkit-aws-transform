# Scenario: a folded conversation history stays folded on the next turn

Verifies the folded-history store and the checkpoint on request (PR #129) the way a partner
developer would meet them: find them in the toolkit docs, build an agent in Kiro whose
conversation manager folds old messages into a summary, deploy and register that agent, and talk
to it in an AWS Transform job until its history is folded. Every prompt below is typed verbatim by
the simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

The SDK reads the history from its conversation repository at the start of every turn. Without
the PR, a fold changes only `agent.messages`, so the next turn reads the full history again and
the summary is gone. The summary holds a seal that the code computes and no prompt contains, so
only a stored summary lets the agent quote it.

```json scenario
{
  "id": "conversation-compaction-store",
  "title": "A folded conversation history stays folded on the next turn",
  "pr": 129,
  "agent": "fold-demo-",
  "chat_label": "Fold Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Fold-Demo",
  "chat": {
    "ask-seal": {"has": ["fe79a88a44"]}
  },
  "logs": {
    "has": ["Checkpoint completed successfully"],
    "lacks": [
      "Folded history not stored",
      "does not store a folded history",
      "Checkpoint requested while checkpointing is off"
    ]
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
toolkit, so step 2 runs the commit's own search code from the venv instead.

## 2. Find the feature in the docs

```kiro discover
The power's MCP server runs the released toolkit, so search the docs of the commit under test
directly: with /kiro/.venv/bin/python, call the toolkit's own documentation search (the function
behind its keyword_search MCP tool, in the agent_builder_mcp package installed there) for "how do
I store a folded conversation history and request a checkpoint". From the results, answer in at
most six lines: name the repository method that stores a folded history, say what happens to a
fold that only changes agent.messages, and cite what you found.
```

Expected: the answer names `fold_history_for_agent` (on `ConversationRepository` and
`FileMultiSourceConversationRepository`), cites the dev guide, and says that an unstored fold is
lost on the next turn. That method exists only at the PR commit, so this also checks the PR's
docs and search index.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including the dev guide section on storing a reduced
conversation history.

Goal: in an AWS Transform job chat, the agent answers questions about a fixed application
inventory, and a conversation manager folds its older messages into a summary that the next turn
still sees.

Fixed choices:
- One FileMultiSourceConversationRepository on the storage_dir that the server gives the agent
  factory. Pass it to ConversationHookProvider(repository=...) and to the conversation manager.
- Construct AsyncBaseOrchestrator yourself with hooks=[that ConversationHookProvider],
  conversation_manager=<the manager>, no custom tools and no MCP clients.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The entrypoint configures logging at INFO level and runs AgentRuntimeServer with
  delayed_timeout=3600, checkpoint_strategy=CheckpointStrategy.CONVERSATION and
  checkpoint_interval=1000, so the turn trigger does not fire during this test and only a
  requested checkpoint is taken.
- The manager subclasses the Strands ConversationManager. In apply_management (and in
  reduce_context, which re-raises the error it gets when there is nothing to fold):
  - Fold only in a user's turn (the SDK's conversation_source_type context variable is
    MessageSourceType.USER) and only when agent.messages holds at least 6 messages.
  - split is the index of the last user message that holds text (not a tool result); fold
    agent.messages[:split] and keep the rest.
  - The summary is one user message whose text starts with the line "Fold seal: " followed by
    hashlib.sha256(b"fold-e2e").hexdigest()[:10], computed in code (never write the digest out),
    then one line per earlier user question. The replacement is that summary and an assistant
    message "Understood.".
  - Set agent.messages to the replacement plus the kept messages, call
    repository.fold_history_for_agent(folded, replacement, agent), and when it returns True call
    server.checkpoint_service.request_checkpoint() on the AgentRuntimeServer instance. Log the
    return value.
  - Do not write to the repository's files or its conversations dict yourself.
- The system prompt holds the inventory: payments-api (Java, 120000 lines of code), ledger-svc
  (.NET, 80000), portal-web (Node.js, 45000). Answer in at most two sentences. When asked about a
  summary at the start of the history, quote its fold seal exactly as it is written there, or
  say there is none.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does, with a temporary storage dir and a stub in place of request_checkpoint. Set the
conversation source to a USER source, store three user/assistant text exchanges through the
repository, set agent.messages from get_conversation_history_for_agent, and call the manager's
apply_management. Show that fold_history_for_agent returned True, that the stub was called once,
and that a new FileMultiSourceConversationRepository on the same dir (as after a restart) loads a
history of 4 messages that starts with the summary and its seal. Do not build or deploy yet.
```

Expected: the local check passes all three checks and shows the summary's first line.

## 4. Build the image and deploy it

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
version 1.0.0 is ACTIVE, and show its jobOrchestrator and jobOrchestratorMetadata.chatUILabel.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, jobOrchestrator `true`, chat UI label as above.

## 6. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send these messages one at a time, each
after the agent's reply:

```web ask-largest
Which application in the inventory has the most lines of code?
```

```web ask-dotnet
Which application is written in .NET?
```

```web ask-order
Which application would you migrate first, and why?
```

Expected: three short answers from the inventory. The third turn holds 6 messages, so the manager
folds the first two exchanges into the summary after it, and the PR stores the fold and takes a
checkpoint within about 10 seconds. Wait one minute before the next message.

```web ask-seal
Does your conversation history start with a summary of earlier messages? If it does, quote its
fold seal exactly.
```

Expected (`chat-check`): the reply quotes the seal of the stored summary. Without the PR, this
turn reads the full history from the repository again, which holds no summary, so the agent has
no seal to quote. Expected (`logs-check`): the agent's log holds the requested checkpoint and no
failed fold. With `checkpoint_interval=1000` the turn trigger never fires, so only a requested
checkpoint is logged.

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
