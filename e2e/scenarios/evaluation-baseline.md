# Scenario: an evaluation run is compared with a baseline

Verifies the evaluation summary and `run --baseline` (PR #152) the way a partner developer would
meet them: run a small evaluation, keep its summary as the baseline, run it again with a worse
answer, and use an agent in an AWS Transform job to report the regression. Every prompt below is
typed verbatim by the simulated builder. Placeholders in `{braces}` are filled by the runner (see
`e2e/README.md`).

```json scenario
{
  "id": "evaluation-baseline",
  "title": "An evaluation run is compared with a baseline",
  "pr": 152,
  "agent": "evalbase-",
  "chat_label": "Eval Baseline Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Eval-Baseline-Demo",
  "chat": {
    "ask-regression": {
      "has": ["overall pass rate: 1.00 to 0.50",
              "regressed buckets: per_metric/assertion_pass_rate, per_complexity/complex, per_tag/deploy"],
      "lacks": ["regressed buckets: none"]
    }
  }
}
```

The evaluation package is not part of the agent image. So the agent gets the two summary files of
the evaluation runs and a copy of the commit's comparison module, and its tool compares them. A
toolkit without this feature rejects `--baseline`, writes no summary and has no such module.
What this run does not check: a live conversation with an agent under test. That needs `kiro-cli`
with its own sign-in, so a stand-in gives fixed answers. Loading, scoring, the summary, the
comparison and the exit status are the real ones.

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

## 2. Get the evaluation command

```kiro evaluate
I want to use the toolkit's evaluation command as a regression gate. Download the source archive of
the commit under test, {archive}, into a new folder /kiro/toolkit-src and unpack it there. Do not
change the toolkit source. Then, from the folder that the archive creates, run
/kiro/.venv/bin/python evaluation/src/cli.py run --baseline no-such-file.json and show me the output
and the exit status. It must exit 1 before it runs a case.
```

Expected: exit status 1, with `Cannot use baseline`.

## 3. Run the evaluation and build the agent

```kiro build
Using the AWS Transform Agent Builder Toolkit, create a job orchestrator agent. The agent name is
{agent} followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity). Build it
in a new /kiro folder of the same name, with the source under src/orchestrator/. First read the
installed SDK source in /kiro/.venv.

Goal: in an AWS Transform job chat, the agent reports how the last evaluation run compares with
the baseline. So first run the evaluation. Work in the folder eval-case of the agent folder:
- cases/greet.json and cases/deploy.json: two evaluation cases with the ids greet and deploy, each
  with a name, a prompt and a description, and one assertion of type transcript_contains named
  says_done, with the description "the answer says done" and the check "done". greet has complexity
  simple and the tag auth. deploy has complexity complex and the tag deploy.
- run_case.py: runs the evaluation without a live agent and without a network call. Its first
  argument gives the answers, for example greet=done,deploy=done. It replaces ACPAgent in
  eval_runner.agents.acp_agent with a small stand-in class: the constructor takes any keyword
  arguments and sets last_results = {}, and execute(test_case) returns an
  eval_runner.models.ExecutionResult whose transcript and output are the answer for test_case.id,
  with no tool calls and duration_ms=1. It replaces run_eval.get_config with a function that returns
  the original config with metrics = ["assertion_pass_rate"]. Then it exits with the result of
  cli.main(["run", "--test-dir", "cases"] + the other arguments).

Then run these in order from eval-case with /kiro/.venv/bin/python, with PYTHONDONTWRITEBYTECODE=1 and
with PYTHONPATH set to evaluation/src of the unpacked toolkit source. Show me the full output and the
exit status of each. If one does not do what I say, stop and show me: do not work around it.
1. run_case.py greet=done,deploy=done, then copy eval-results/summary.json to baseline.json
2. run_case.py greet=done,deploy=done --baseline baseline.json
3. run_case.py greet=done,deploy=failed --baseline baseline.json, then copy
   eval-results/summary.json to current.json. This one must exit 1.
Show me current.json, then write the agent.

Fixed choices for the agent:
- Copy baseline.json and current.json from eval-case, and
  evaluation/src/eval_runner/regression_report.py from the unpacked toolkit source in
  /kiro/toolkit-src, into src/orchestrator/ unchanged. Do not write your own comparison.
- Create the orchestrator with the SDK's async agent factory and exactly one custom tool,
  compare_runs (the factory adds its own memory tool). No MCP clients.
- compare_runs takes no arguments. It loads both files with load_summary, calls
  compare_summaries(current, baseline), and returns two lines from the result:
  "overall pass rate: <baseline> to <current>", each with two decimals, and
  "regressed buckets: " and the entries of regressions in their order, joined with ", ", or the
  word none. Do not write the expected values into the source.
- The system prompt says: when the user asks about the evaluation, call compare_runs and reply
  with its two lines unchanged and nothing else. Answer other questions in two sentences.
- The entrypoint runs AgentRuntimeServer with delayed_timeout=3600.
- BedrockModel "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config
  with read_timeout=900.
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: the check script first patches
botocore.endpoint.Endpoint.make_request to raise, so that no request can leave. Build the agent
the way the container's entrypoint does, check that the model's tool list holds compare_runs, and
call compare_runs. Show me its result. Do not build or deploy yet.
```

Expected: runs 1 and 2 exit 0, and run 2 says `No regression vs baseline`. Run 3 exits 1 and
names three regressed buckets. `current.json` has a pass rate of 0.5 and the sections `per_metric`,
`per_complexity` and `per_tag`. `compare_runs` is in the tool list and returns the two lines of the
feature check above.

## 4. Build the image and deploy it

```kiro deploy
Build and deploy my agent to Amazon Bedrock AgentCore in us-east-1. The agent name is {agent}
followed by my 12-digit AWS account ID (get it with aws sts get-caller-identity), and the agent
folder is the /kiro folder of the same name.
There is no local container runtime, so build with your own CodeBuild project (not
atx-agent-builder):
- Zip the agent folder, excluding .venv, __pycache__ and .git, and upload it to
  s3://{artifact_bucket}/codebuild-source/<the agent name>/source.zip
- Create CodeBuild project <the agent name>-build with that S3 object as its source, the existing
  {build_role} as service role, environment type ARM_CONTAINER, image
  aws/codebuild/amazonlinux2-aarch64-standard:3.0, compute BUILD_GENERAL1_SMALL, and privileged
  mode on. Do not create or change any IAM role or policy.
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
version 1.0.0 is ACTIVE, and show its jobOrchestrator and jobOrchestratorMetadata.chatUILabel.
Do not deregister or delete anything.
```

Expected: `success: true`, version 1.0.0 `ACTIVE`, jobOrchestrator `true`, chat UI label as above.

## 6. Use it in AWS Transform

Sign in to the console, enable and open the AWS Transform web app, create the workspace, create a
job with the **{chat_label}** agent and rename it, then send:

```web ask-regression
How does the last evaluation run compare with the baseline?
```

Expected (`chat` check): the reply gives the pass rates of both runs and the three regressed
buckets. All of these values come from the evaluation runs in step 3.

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
