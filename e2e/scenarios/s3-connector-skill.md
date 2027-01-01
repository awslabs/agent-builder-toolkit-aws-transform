# Scenario: an agent knows the rules of a customer's S3 bucket

Verifies the packaged platform skill for the S3 connector the way a partner developer would meet it:
build an agent with the platform skills in Kiro, deploy and register that agent, and ask it for the
rules in an AWS Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "s3-connector-skill",
  "title": "An agent knows the rules of a customer's S3 bucket",
  "pr": 999999,
  "agent": "bucketrules-",
  "chat_label": "Bucket Rules Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Bucket-Rules-Demo",
  "chat": {
    "write-path": {"has": ["transform-output/"]},
    "rules-report": {"has": ["write path transform-output/", "delete rule yes, key rule yes"],
                     "lacks": ["write path none"]}
  },
  "logs": {"has": ["delete rule yes, key rule yes"]}
}
```

**Limit:** this run connects no bucket, because a connector needs the approval of an account
administrator. It shows that the deployed agent has the skill and answers from it.

On the base commit the SDK has no such skill, so the report line is
`write path none, delete rule no, key rule no`. No prompt holds the passing strings.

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
installed SDK source in /kiro/.venv, including its platform skills.

Goal: in an AWS Transform job chat, the agent tells an agent developer which rules it follows in a
customer's S3 bucket. It takes them from the skills that ship with the SDK.

Fixed choices:
- The agent factory builds the orchestrator with the SDK's async agent factory, with
  enable_platform_skills=True, one custom tool and no MCP clients. Then it does exactly this:
  1. Load the skill once with the orchestrator's own skills tool, outside a conversation:
     orchestrator.tool.skills(skill_name="s3-connector", record_direct_tool_call=False). Take the
     text of the result.
  2. Make the line "write path <path>, delete rule <yes or no>, key rule <yes or no>". <path> is the
     text in the first pair of backquotes after "**Write**", or the word none when "**Write**" is not
     there. The delete rule is yes when the text holds "**Never** delete an object". The key rule is
     yes when the text holds "same AWS Region as the bucket".
  3. Log the line at INFO, keep it in a module variable, and return the orchestrator.
- The tool is bucket_rules_report(), with no arguments. It returns the line from the module variable.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt says: you help an agent developer check the rules for a customer's S3 bucket.
  When the user asks for the bucket rules report, call bucket_rules_report and reply with the line it
  returns, unchanged, in a code block. For any other question about a customer's S3 bucket, first
  load the skill for it with the skills tool, then answer from it in one or two sentences and give
  each path in backquotes. You have no platform tools in this job, so create no plan and no task. The
  chat shows only what you write after your last tool call, so finish the tool calls first.
- The system prompt quotes no path, rule or other text of the skill, because the agent has to take
  those from the packaged skill at run time.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
Build the agent the way the container's entrypoint does, print the names of its tools, and print what
bucket_rules_report returns. Show me the results. If the skill is not there, do not write one. Do not
build or deploy yet.
```

Expected: the tool list holds `skills` and `bucket_rules_report`, and the report line gives the write
path and two times `yes`. On the base commit it says `none` and two times `no`.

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
and the chat UI label from the raw registry reply: the SDK's service model has neither field in the
`GetAgentVersion` output, so the parsed reply does not show them.

## 5. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send the messages below. A first reply that
says the agent is working on your request is not the answer: wait for the next one (up to five
minutes).

```web write-path
Where in a customer's S3 bucket may you write files? Give me the path.
```

Expected (`chat` check): the reply gives the write path. The model takes it from the packaged skill.

```web rules-report
Show me the bucket rules report.
```

Expected (`chat` check): the line that the factory computed from the packaged skill. The `logs` check
reads the same line where the factory logged it.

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
