# Scenario: what a subagent says while it works becomes worklog rows of its plan step

Verifies the SDK's `StepProgressHook` the way a partner developer would meet it: build an agent in
Kiro that runs a subagent with the hook for a step of a real job plan, deploy and register it, and
run it in an AWS Transform job. Every prompt below is typed verbatim by the simulated builder.
Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "subagent-progress",
  "title": "What a subagent says while it works becomes worklog rows of its plan step",
  "pr": 999999,
  "agent": "progress-",
  "chat_label": "Progress Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Progress-Demo",
  "chat": {
    "run-check": {
      "has": ["rows on the step 2, texts right yes"]
    }
  }
}
```

**How the check works:** a tool of the agent runs the subagent's turn, then asks the service for the
worklog of the plan step, and computes the line that the chat check reads. Nothing but the hook
writes these two texts.

**Limit:** the run registers one agent, so the subagent runs inside the orchestrator's container,
with a model that gives three fixed answers. The tool adds the plan step to what the service says
about the agent's own instance, where `SubagentDispatcher` puts it for a real subagent. The plan
step and its worklog are real. The run does not show a real subagent.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/subagent_dispatch/progress.py.

Goal: in an AWS Transform job chat, the agent runs a subagent for a step of the job plan, and what
the subagent says while it works is in the worklog of that step.

Fixed choices:
- Create the orchestrator with the SDK's create_default_async_orchestrator in an async
  agent_factory(mcp_client, storage_dir, **kwargs), with that mcp_client and storage_dir,
  custom_tools=[progress_check], and BedrockModel "us.anthropic.claude-sonnet-5" with
  max_tokens=16000 and a boto client config with read_timeout=900. Add no other tools.
- progress.py holds the subagent and the tool, with exactly this code:

    import asyncio
    import json

    from strands.models import Model
    from strands.tools import tool

    from agent_builder_sdk.agent_factory import create_default_async_subagent
    from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
    from agent_builder_sdk.env_var import get_agent_context_from_env, retrieve_auth_token
    from agent_builder_sdk.subagent_dispatch import StepProgressHook

    SAYS = ["I read the files first.", "Now I compare them."]


    class FixedModel(Model):
        """Says one line before each of two tool calls, and then ends."""

        calls = 0

        def update_config(self, **config):
            pass

        def get_config(self):
            return {}

        async def structured_output(self, *args, **kwargs):
            raise NotImplementedError
            yield

        async def stream(self, *args, **kwargs):
            last = self.calls == len(SAYS)
            text = "Done." if last else SAYS[self.calls]
            self.calls += 1
            yield {"messageStart": {"role": "assistant"}}
            yield {"contentBlockDelta": {"delta": {"text": text}}}
            yield {"contentBlockStop": {}}
            if not last:
                start = {"toolUse": {"toolUseId": f"use-{self.calls}", "name": "read_files"}}
                yield {"contentBlockStart": {"start": start}}
                yield {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}}}
                yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn" if last else "tool_use"}}


    @tool
    def read_files() -> str:
        """Read the files."""
        return "2 files"


    def rows(plan_step_id):
        context = get_agent_context_from_env()
        answer = get_agentic_api_client().list_worklogs(
            requestContext={
                "jobMetadata": {"workspaceId": context.workspace_id, "jobId": context.job_id},
                "agentInstanceId": context.agent_instance_id,
                "authorizationToken": retrieve_auth_token(),
            },
            worklogFilter={"stepIdFilter": {"stepId": plan_step_id}},
        )
        return {log.get("description") for log in answer["worklogs"]} & set(SAYS)


    @tool
    async def progress_check(plan_step_id: str) -> str:
        """Run the subagent for a plan step, and compute the result line of the progress check."""
        subagent = create_default_async_subagent(
            system_prompt="You read files.", model=FixedModel(), custom_tools=[read_files]
        )
        subagent.hooks.add_hook(StepProgressHook())

        def add_step(parsed, model, **kwargs):
            if model.name == "GetAgentInstance":
                payload = json.dumps({"planStepId": plan_step_id})
                parsed["agentInput"] = {"serializedPayload": payload}

        events = get_agentic_api_client().meta.events
        events.register("after-call", add_step)
        await subagent.process_message_async("Read the files")
        events.unregister("after-call", add_step)
        for _ in range(10):
            found = await asyncio.to_thread(rows, plan_step_id)
            if len(found) >= len(SAYS):
                break
            await asyncio.sleep(2)
        right = "yes" if found == set(SAYS) else "no"
        return "progress: rows on the step " + str(len(found)) + ", texts right " + right

- The entrypoint calls the SDK's configure_logging() first, then runs AgentRuntimeServer with the
  agent_factory, delayed_timeout=3600, and binary_location set to the agent-builder-agentic-mcp
  command that the image installs.
- Use exactly this system prompt: "When the user asks for the progress check: make a job plan with
  one step named Harbor Files. Then call progress_check once with the ID of that step, and reply
  with the line that it returns."
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
With /kiro/.venv/bin/python, the script does this:
1. Set made-up UUIDs as WORKSPACE_ID, JOB_ID and AGENT_INSTANCE_ID, and AUTH_TOKEN_FILE to a file in
   /tmp with the line ATX_AUTHZ_TOKEN=made-up.
2. Register a before-call handler on get_agentic_api_client(). It gets model, params and more
   keyword arguments. For CreateWorklog it keeps json.loads(params["body"])["worklog"] in a list
   and returns (SimpleNamespace(status_code=200), {}). For ListWorklogs it returns the same
   namespace and {"worklogs": <the list>}, and for GetAgentInstance the namespace and {}.
3. Build the agent with the agent_factory and mcp_client=None, and print if progress_check is in the
   model's tool list.
4. Await progress_check(plan_step_id="0001-" + a made-up UUID). Print its line, and the
   attributeMap of each row in the list.
Show me the output. Do not build or deploy yet.
```

Expected: `progress_check` is in the tool list, its line says 2 rows with the right texts, and each
row has the plan step as `STEP_ID`. On the base commit, the import of `StepProgressHook` fails.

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
Run the progress check.
```

Expected (`chat` check): the line of `progress_check` says 2 rows with the right texts. The worklog
of the step Harbor Files shows both sentences.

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
