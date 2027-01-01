# Scenario: an agent shows a form with an editable table in AWS Transform chat

Verifies the editable table column and the multi-step form the way a partner developer would meet
them: find them in the SDK's platform skill docs, build an agent in Kiro that shows such a form,
deploy and register that agent, and use it in an AWS Transform job. Every prompt below is typed
verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "a2ui-tables-and-forms",
  "title": "An agent shows a form with an editable table in AWS Transform chat",
  "pr": 160,
  "agent": "a2ui-form-",
  "chat_label": "Sizing Form Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Sizing-Form-Demo",
  "chat": {
    "imported-servers": {"lacks": ["\"valueMap\"", "has no key 'editor'"]},
    "current-servers": {"has": ["\"component\": \"MultiStepForm\"", "\"valueMap\": {\"path\": \"/form/",
                                "\"nextButtonText\": \""],
                        "lacks": ["Error: fix all of these", "has no key 'editor'", "\"nextButtonText\": \"\""]}
  },
  "logs": {"has": ["needs a unique text or number in every row"]}
}
```

Each `has` string comes from the SDK's `render_a2ui_surface` tool, not from a prompt. The `chat` ones
are parts of the block that the tool builds (the SDK replaces any copy that the model changed). The
`logs` one is the tool's error for two rows with the same row key, which the agent logs, so the
model does not have to repeat it. Before this change the catalog has no
editable column: no row key is checked and no block holds a `valueMap`, so both checks fail.

**Limit:** no check can fill in the form, because the web app draws a surface in a frame of its own
and `chat` reads only the text of the job chat. So the form goes last, and the screenshot of the job
chat at the end of the run shows it. Look at it: each of the two rows must have a dropdown, and the
button under the table must have a text.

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
The power's MCP server runs the released toolkit, so read the docs of the commit under test
directly: in /kiro/.venv, find the SDK's a2ui-rendering platform skill (its SKILL.md and its
references folder). From it, answer in at most six lines: how can my agent let the user choose a
value in each row of a table, where do the chosen values arrive, how do I split a form into steps,
where do I keep the number of the visible step, and which file and section say so.
```

Expected: the answer names the `editor` of a `Table` column, the value map under `/form/` with the
`trackBy` values as keys, and `MultiStepForm` with an `activeStep` path outside `/form`, and cites
the SKILL.md section "Editable Tables and Multi-Step Forms" or the surface guide. That section exists
only at the PR commit.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its platform skills.

Goal: in an AWS Transform job chat, the agent shows one form in two steps. In the first step the user
chooses a target size for each server in the rows of a table, in the second step the user gives a
contact email.

Fixed choices:
- Create the orchestrator with create_default_async_orchestrator_with_subagent and
  enable_platform_skills=True, so the model gets the a2ui-rendering and a2ui-ux-patterns skills and
  the render_a2ui_surface and suggest_replies tools. Add no other tools and no MCP clients.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt holds two server lists. Current servers: web-01 with ID s-1 and db-01 with ID
  s-2. Imported servers: web-02 with ID s-9 and db-02 with ID s-9. It also holds the sizes
  m7g.large and r7g.xlarge.
- The system prompt says: this is a chat demo, so make no job plan, worklog or approval task. When
  the user asks for the sizing form of a list, first read the a2ui-rendering skill, then call
  render_a2ui_surface with surface ID "server-sizes" and a form in two steps. Step one is a
  table of that list, with the columns Server and Target size. Target size is an editable column
  with a dropdown of the sizes that may stay empty, and the row key is the server ID. Step two is an email
  field. Use the lists as they are: never check, change or leave out a server or an ID. When the tool
  returns a block, copy it unchanged into the reply. When it returns an error about a component
  property, correct that property and call it again, at most three times in one turn. When the only
  error left is about the server IDs, do not call it again: tell the user in one sentence what is
  wrong with the list. Attach no reply suggestions.
- After it builds the orchestrator, the factory adds a callback for the Strands AfterToolCallEvent to
  it. When the result of render_a2ui_surface starts with "Error:", the callback logs the whole text
  at INFO as one line, with each line break replaced by a space. It changes nothing in the result.
- Do not write names of component properties in the system prompt: the model must take them from the
  skill.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, and check that the model's tool list holds
render_a2ui_surface and suggest_replies and that both A2UI skills are loaded. Then call
render_a2ui_surface twice with the form of the system prompt, written the way the skill says: once
with the current servers and once with the imported servers. Show me both results and the line that
the callback logs for an error result. Do not build or deploy yet.
```

Expected: the tool list holds both tools and both skills are loaded. The first call returns one
`atx-a2ui` fenced block, and the second returns an `Error:` that says that the row key is not unique.
The callback logs that text as one line.
At the base commit both calls with this form return an error that says that the column has no key
`editor`.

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
after the answer to the one before. A first reply that says the agent is working on your request
is not the answer: wait for the next one.

```web imported-servers
Show me the sizing form for the imported servers.
```

Expected: the reply shows no form (`chat` check), and the agent's log holds the tool's error that the
row key is not unique (`logs` check). Two rows with one key would write to the same value, so the SDK
refuses the form.

```web current-servers
Now show me the sizing form for the current servers.
```

Expected (`chat` check): the agent's message holds one `atx-a2ui` block (createSurface,
updateComponents, updateDataModel; catalog `atx-hitl/v1`) with a `MultiStepForm` and a `Table` whose
Target size column is editable, a text for the Next button, and no error. On the page, and in the
screenshot at the end of the run: a table with web-01 and db-01, a dropdown in each row, and a Next
button with its text.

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
