# Scenario: an agent checks text for non-public references with the toolkit's reference guard

Verifies the non-public-reference guard (PR #123) the way a partner developer would meet it: run
the guard on the toolkit source before contributing, build an agent in Kiro that uses the
guard's rules, deploy and register that agent, and use it in an AWS Transform job. Every prompt
below is typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the
runner (see `e2e/README.md`).

```json scenario
{
  "id": "public-ref-guard",
  "title": "An agent checks text for non-public references with the toolkit's reference guard",
  "pr": 123,
  "agent": "refguard-",
  "chat_label": "Ref Guard Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Ref-Guard-Demo",
  "chat": {
    "ask-public": {"has": ["No non-public references or access keys found"],
                   "lacks": ["Non-public references or access keys found"]},
    "ask-flagged": {"has": ["Non-public references or access keys found", "1: chat link: slack"],
                    "lacks": ["No non-public references or access keys found"]}
  }
}
```

The guard exists only at the PR commit, so the agent can get its rules and its two summary
sentences only from the commit's `scripts/check_public_refs.py`. No prompt holds a flagged
reference: the `ask-flagged` message spells the dots as " dot ", and the agent's tool turns them
back into dots, so that this file passes the guard too. The flagged chat link and both summary
sentences come from the tool, not from a prompt. The test text names only public domains: the
reserved example.com and a made-up channel on Slack's public site.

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

## 2. Run the guard on the toolkit source

```kiro guard
Before I contribute to the toolkit, I want to run its non-public-reference check the way its CI
does. Download the source archive of the commit under test, {archive}, into a new folder
/kiro/toolkit-src and unpack it there. In the folder that the archive creates, run git init and
git add -A (the check scans the files that git tracks; do not commit). Then, from that folder,
run /kiro/.venv/bin/python scripts/check_public_refs.py --self-test and then
/kiro/.venv/bin/python scripts/check_public_refs.py. Show me the output and the exit status of
each, and tell me in two lines which kinds of reference the check flags.
```

Expected: both commands exit 0. The self-test says that all samples are judged correctly and the
scan finds no non-public references or access keys. The answer names hosts, email addresses,
chat links and AWS access key IDs. The script exists only at the PR commit.

## 3. Build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: in an AWS Transform job chat, the agent checks text that a user wants to publish for
non-public references, with the same rules as the toolkit's own check.

Fixed choices:
- Copy scripts/check_public_refs.py from the unpacked toolkit source in /kiro/toolkit-src into
  src/orchestrator/ unchanged, and import its find_refs function. Do not write your own rules.
- One custom tool, check_text(text). It first replaces every " dot " in the text with ".", then
  runs find_refs on it. With no hits, it returns the sentence that the script's main() prints
  for a clean scan. With hits, it returns the summary sentence that main() prints for a scan
  with hits, followed by one line per hit: the line number, the rule name and the matched text,
  joined by ": ". Copy both sentences from the script. Add no other tools and no MCP clients.
- Create the orchestrator with the SDK's async agent factory. The entrypoint runs
  AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- The system prompt says: when the user asks you to check text, call check_text once with
  exactly the text the user gives (after the colon), and reply with the tool's result unchanged
  and nothing else. Answer other questions in two sentences.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: build the agent the way the container's entrypoint
does, check that the model's tool list holds check_text, and call check_text with
"docs dot aws dot amazon dot com" and with "build notes on example dot com and in slack dot
com/archives/C0000000000".
Then run git init and git add -A in the agent folder and run the copied script there with
/kiro/.venv/bin/python. Show me the results. Do not build or deploy yet.
```

Expected: `check_text` is in the tool list. The first call returns the clean sentence. The second
returns the hit summary and one `chat link` hit on line 1. The scan of the agent folder finds nothing.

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
job with the **{chat_label}** agent and rename it. Then send the two messages in order, each one
after the answer to the one before:

```web ask-public
Check this text before I publish it: See https://docs.aws.amazon.com/transform/ and call https://iad.prod.agenticapi.elastic-gumby.ai.aws.dev for the API.
```

Expected (`chat` check): the reply is the guard's clean sentence. Both hosts are on the guard's
allowlists.

```web ask-flagged
Check this text before I publish it: The build notes are on example dot com and in slack dot com/archives/C0000000000.
```

Expected (`chat` check): the reply is the guard's hit summary and the one hit `1: chat link:`
with the Slack archive link made of the dotted words. The public host example.com is not flagged.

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
