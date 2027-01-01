# Scenario: the user's language reaches the agent factory

Verifies that the server gives the user's locale to an agent factory that names a `locale`
parameter, the way a partner developer would meet it: build an agent in Kiro whose factory takes
`locale`, deploy and register that agent, and ask it in an AWS Transform job which locale its
factory got. Every prompt below is typed verbatim by the simulated builder. Placeholders in
`{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "locale-to-factory",
  "title": "The user's language reaches the agent factory",
  "pr": 999999,
  "agent": "locale-",
  "chat_label": "Locale Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Locale-Demo",
  "chat": {
    "ask-locale": {"has": ["factory locale ja-JP, prompt language Japanese"]}
  },
  "logs": {
    "has": ["factory locale ja-JP, prompt language Japanese"],
    "lacks": ["prompt language none"]
  }
}
```

On the base commit the server builds the agent without the locale, so the line is
`factory locale None, prompt language none`. No prompt holds the passing line, and the `logs` check
reads the line that the factory itself logs, so a reply that guesses does not pass.

**Limit:** the entrypoint sets the locale of the server's context to `ja-JP` itself, because the
simulated builder's browser is in English. The run does not show which locale the web app sends.
The log line `platform locale` records that value for the reader; no check uses it.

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
installed SDK source in /kiro/.venv, including AgentRuntimeServer and locale_utils.py.

Goal: in an AWS Transform job chat, the agent reports which user locale its agent factory got from
the server, and which language its system prompt asks for.

Fixed choices:
- The agent factory is def agent_factory(mcp_client, storage_dir, locale=None, **kwargs). It does
  exactly this:
  1. Build the orchestrator with the SDK's create_default_async_orchestrator, with locale=locale,
     on BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
     with read_timeout=900, with one custom tool and no MCP clients.
  2. Make the line "factory locale <locale>, prompt language <language>". <locale> is the argument
     as Python prints it. <language> is the text between "Respond to the user in " and the next
     full stop in the system_prompt attribute of the orchestrator, or the word none when that text
     is not there. Log the line at INFO and keep it in a module variable.
  3. Return the orchestrator. The factory reads the locale from its argument only.
- The tool is locale_report(), with no arguments. It returns the line from the module variable.
- The system prompt says: when the user asks about the locale, call locale_report and reply with
  the line it returns, unchanged and not translated. Never make up a result; if the tool fails,
  show its error.
- The server is a subclass of AgentRuntimeServer that overrides only
  async def initialize_agent(self, auth_token=None): it logs at INFO "platform locale: " and
  self.context.locale, sets self.context.locale to "ja-JP", and then awaits the original method. It
  copies no SDK code and passes no locale to the factory itself.
- The entrypoint calls the SDK's configure_logging() first, then runs that server with
  delayed_timeout=3600.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls and no server, as one script with /kiro/.venv/bin/python.
Before it imports the agent, the script sets STAGE=prod and AWS_REGION=us-east-1 and patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. It writes only in
the agent folder or /tmp. Do not print the environment. It creates the server object the way the
entrypoint does but does not start it, with a new folder under /tmp as storage_dir, sets
server.context to an AgentRuntimeContext with made-up IDs and the locale "ja-JP", and runs
asyncio.run(server._create_agent(None, **server._get_agent_params())). Show me the agent's tool
list (it must hold locale_report) and the line that locale_report returns. If the line has None or
none, show it to me as it is and do not work around it. Do not build or deploy yet.
```

Expected: the tool list holds `locale_report`. At the PR commit the line names `ja-JP` and
Japanese; on the base commit it is `factory locale None, prompt language none`.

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

```web ask-locale
Which locale did your agent factory get? Show me the line of your locale report.
```

Expected (`chat` check): the reply is the tool's line with `ja-JP` and Japanese. Then the `logs`
check: the agent's log has the same line, written by the factory.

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
