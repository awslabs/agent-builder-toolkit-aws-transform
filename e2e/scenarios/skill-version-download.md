# Scenario: an agent downloads a chosen version of a skill from the skill registry

Verifies the skill version download (PR #135) the way a partner developer would meet it: publish
two versions of a skill, build an agent in Kiro whose tool downloads the skill with the SDK, deploy
and register that agent, and ask it in an AWS Transform job for an answer from the latest version
and from an older one. Every prompt below is typed verbatim by the simulated builder. Placeholders
in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "skill-version-download",
  "title": "An agent downloads a chosen version of a skill from the skill registry",
  "pr": 135,
  "agent": "skillver-",
  "chat_label": "Skill Version Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Skill-Version-Demo",
  "chat": {
    "ask-latest": {"has": ["480000"]},
    "ask-pinned": {"has": ["320000"], "lacks": ["480000"]}
  },
  "logs": {
    "has": ["extracted to"],
    "lacks": ["Failed to download skill", "Failed to create download URL for skill",
              "unexpected keyword argument 'version'"]
  }
}
```

The two skill versions hold different rate cards, and only the agent's tool reads them: the system
prompt holds the lines of code and no rate. ledger-svc costs 480000 with the latest rate card
(2.0.0) and 320000 with rate card 1.0.0, so only a download of the chosen version gives the second
answer. Without this change, `download_skill` takes no `version` and the tool call fails with a
`TypeError`, or, if the tool leaves the version out, the answer is the latest one, 480000. `logs`
holds the SDK's line for an extracted skill, so the tool used the SDK's download and not its own,
and the SDK's lines for a failed download.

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

## 2. Publish two versions of a skill

```kiro skill
Publish a skill with two versions to the AWS Transform skill registry. The skill name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), the same as my
agent's name, and the description is "Migration rate card".
- Version 1.0.0 is a folder with SKILL.md ("# Migration rate card") and rates.json:
  {"Java": 3, ".NET": 4, "Node.js": 2}
- Version 2.0.0 is the same, but rates.json is {"Java": 5, ".NET": 6, "Node.js": 3}
Upload 1.0.0 first, then 2.0.0, with /kiro/.venv/bin/python calling the toolkit's own upload_skill
function in agent_builder_mcp.tools.skill_operations (it uploads and activates a version). Show me
each result; if one holds an error, stop there and show it. If both versions are already there
from an earlier run in this account, upload nothing: show me the skill's metadata instead.
```

Expected: both uploads say the skill was uploaded and activated (or, on a rerun, the metadata
lists both versions).

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv, including its AgentRegistry.

Goal: in an AWS Transform job chat, the agent answers questions about the migration cost of a
fixed application inventory, with the rate card of the skill from step 2, latest or a chosen
version.

Fixed choices:
- Create the orchestrator with the SDK's async agent factory.
- One custom tool, migration_cost(application, rate_card=None). It downloads the skill (its name
  is the agent name) into a new temporary folder with the SDK's AgentRegistry.download_skill,
  passing version=rate_card, so None takes the latest version. Build the AgentRegistry with the
  agent context from the environment and the SDK's agentic API client. The tool reads rates.json
  from the folder that download_skill returns and returns the lines of code times the rate of the
  application's language, as an integer. No rate is in the agent's code, docstrings or prompt.
  Add no other tools and no MCP clients.
- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with
  delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt holds the inventory: payments-api (Java, 120000 lines of code), ledger-svc
  (.NET, 80000), portal-web (Node.js, 45000). It says: call migration_cost for a cost and never
  work it out yourself; pass rate_card only when the user names a rate card version.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does, check that the model's tool list holds migration_cost, and call the tool with
download_skill mocked to return a folder whose rates.json gives .NET the rate 7: ledger-svc must
cost 560000, and the mock must get version="1.0.0" when rate_card="1.0.0" and version=None
without it. Show me the results. Do not build or deploy yet.
```

Expected: the local check passes and shows both calls of the mock.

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
job with the **{chat_label}** agent and rename it. Then send the two messages in order, the second
after the answer to the first.

```web ask-latest
What does it cost to migrate ledger-svc? Answer with the number only, in digits.
```

Expected (`chat` check): the reply holds 480000, the cost with the latest rate card (2.0.0).

```web ask-pinned
And with rate card 1.0.0? Answer with the number only, in digits.
```

Expected (`chat` check): the reply holds 320000 and not 480000: the tool downloaded version 1.0.0.
Then the `logs` check: the agent's log has the SDK's line that a skill was extracted, and no
failed download.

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
