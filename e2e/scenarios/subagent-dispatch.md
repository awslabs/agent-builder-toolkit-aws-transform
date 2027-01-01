# Scenario: a plan step is dispatched to a subagent, and its report closes the step

Verifies the SDK's `SubagentDispatcher` the way a partner developer would meet it: build an
orchestrator in Kiro that has the dispatch tools, deploy and register it, and let it give a step of
a real job plan to a subagent in an AWS Transform job. Every prompt below is typed verbatim by the
simulated builder. Placeholders in `{braces}` are filled by the runner (see `e2e/README.md`).

```json scenario
{
  "id": "subagent-dispatch",
  "title": "A dispatched plan step is closed with the report of its subagent",
  "pr": 999999,
  "agent": "dispatch-",
  "chat_label": "Dispatch Demo",
  "workspace": "toolkit-pr-e2e",
  "job": "Dispatch-Demo",
  "chat": {
    "ask-result": {
      "has": ["report in its turn yes, step closed yes"]
    }
  },
  "logs": {
    "has": ["Processing request write-up-"]
  }
}
```

**How the check works:** a tool of the agent computes the line that the chat check reads. It looks
up the turn that the SDK queued when the subagent ended, and asks the service for the status of the
plan step. Only that turn closes the step. The log line is the queue that starts the turn.

**Limit:** the run registers one agent, so the subagent is a stand-in inside the orchestrator's
container. It answers the calls that start, read and message the subagent, and it posts the end
event to the agent's own server as the platform does. The job plan, the worklog and the step's
status are real. The run does not show a real subagent, and it does not restart the agent.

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
installed SDK source in /kiro/.venv, including agent_builder_sdk/subagent_dispatch/dispatcher.py.

Goal: in an AWS Transform job chat, the agent gives a step of the job plan to a subagent, and closes
the step when the subagent ends.

Fixed choices:
- agent.py makes one agent_builder_sdk.subagent_dispatch.SubagentDispatcher with
  storage_dir="/tmp/dispatch_demo". Its async agent_factory(mcp_client, storage_dir, **kwargs)
  awaits dispatcher.resume() and returns the SDK's create_default_async_orchestrator with that
  mcp_client and storage_dir, custom_tools=[*dispatcher.tools, harbor_result], and BedrockModel
  "us.anthropic.claude-sonnet-5" with max_tokens=16000 and a boto client config with
  read_timeout=900. Add no other tools. Do not wrap, copy or patch the SDK's dispatcher.
- agent.py also holds the tool harbor_result with exactly this code. Import what it needs:
  get_agentic_api_client from agent_builder_sdk.agentic_framework.client_factory,
  get_agent_context_from_env and retrieve_auth_token from agent_builder_sdk.env_var, and tool from
  strands.tools.

    @tool
    async def harbor_result() -> str:
        """Compute the result line of the harbor check."""
        context = get_agent_context_from_env()
        answer = get_agentic_api_client().list_job_plan_steps(
            requestContext={
                "jobMetadata": {"workspaceId": context.workspace_id, "jobId": context.job_id},
                "agentInstanceId": context.agent_instance_id,
                "authorizationToken": retrieve_auth_token(),
            }
        )
        step = next(s for s in answer["steps"] if s["stepName"] == "Harbor Check")
        turn = await dispatcher.queue.request_queue.get_request(f"write-up-{step['stepId']}-1-1")
        report = "yes" if turn and stand_in.REPORT in turn.message else "no"
        closed = "yes" if step.get("status") in ("SUCCEEDED", "FAILED") else "no"
        return "dispatch: report in its turn " + report + ", step closed " + closed

- stand_in.py is the subagent. It holds exactly this code:

    import json
    import threading
    import urllib.request
    import uuid
    from types import SimpleNamespace

    from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client

    AGENT_ID = "stand-in-subagent"
    REPORT = "Pier 7 is free from 14:00 to 18:00."
    instance = {"agentInstanceId": str(uuid.uuid4()), "agentType": "SUB_AGENT"}


    def post(event):
        body = json.dumps(event).encode()
        headers = {"Content-Type": "application/json"}
        url = "http://127.0.0.1:8080/invocations"
        urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=60).read()


    def end():
        instance["agentInstanceStatus"] = "COMPLETED"
        instance["agentOutput"] = {"serializedPayload": REPORT}
        detail = {"agentInstanceId": instance["agentInstanceId"]}
        detail.update(oldStatus="RUNNING", newStatus="COMPLETED")
        post({"type": "AgentStatusChangeNotification", "detail": json.dumps(detail)})


    def answer(model, params, **_):
        request = str(params)
        if model.name == "InvokeAgent" and AGENT_ID in request:
            instance.pop("agentOutput", None)
            instance.update(agentInstanceId=str(uuid.uuid4()), agentInstanceStatus="RUNNING")
            return SimpleNamespace(status_code=200), dict(instance)
        if instance["agentInstanceId"] not in request:
            return None
        if model.name == "SendMessage":
            threading.Timer(5, end).start()
            return SimpleNamespace(status_code=200), {}
        if model.name == "GetAgentInstance":
            return SimpleNamespace(status_code=200), dict(instance)


    def install():
        get_agentic_api_client().meta.events.register("before-call", answer)

- The entrypoint calls the SDK's configure_logging() first, then stand_in.install(), then runs
  AgentRuntimeServer with the agent_factory, storage_dir="/tmp/dispatch_demo",
  delayed_timeout=3600, binary_location set to the agent-builder-agentic-mcp command that the image
  installs, and notification_processors={NotificationType.AGENT_STATUS_CHANGE: dispatcher}.
- Use exactly this system prompt: "When the user asks to run the harbor check: make a job plan with
  one step named Harbor Check, or use that step when the plan has it. Call dispatch_subagent for
  the step with the agent ID stand-in-subagent and the brief: Find out which pier is free today. Set
  the step to IN_PROGRESS and end your turn. When the user asks for the result of the harbor check:
  call harbor_result and reply with the line that it returns. For a turn that an event started,
  follow its text."
- Dockerfile: the Power's dockerfile-orchestrator steering, except that it installs the toolkit
  packages from the commit under test instead of PyPI, with exactly this command (archive URLs,
  so the image needs no git):
  pip install {pip_runtime}

Then run a local check with no AWS calls: before it imports the agent, the check script sets
STAGE=prod and AWS_REGION=us-east-1 and patches botocore.endpoint.Endpoint.make_request to raise, so
that no request can leave. It writes only in the agent folder or /tmp. Do not print the environment.
With /kiro/.venv/bin/python, the script does this:
1. Set made-up UUIDs as WORKSPACE_ID, JOB_ID and AGENT_INSTANCE_ID, and AUTH_TOKEN_FILE to a file in
   /tmp with the line ATX_AUTHZ_TOKEN=made-up. Call stand_in.install(), and replace stand_in.post
   with a function that keeps the event in a list.
2. Set dispatcher.queue to the SDK's QueueService with a LocalRequestQueue and a
   LocalResponseStore in new /tmp folders, as the server does, and do not start it. Build the agent
   with the agent_factory and mcp_client=None. Print the names in the model's tool list that end in
   _subagent or _result.
3. Await dispatcher.dispatch_subagent(plan_step_id="0001-" + a made-up UUID,
   agent_id="stand-in-subagent", brief="Find out which pier is free today.") and print what it
   returns.
4. Wait until the event is in the list, and give it twice to dispatcher.process, each time as
   Notification.from_dict(event). Print both results.
5. Register one more before-call handler on get_agentic_api_client() that answers ListJobPlanSteps
   with one step: that plan step ID, parentStepId "ROOT", stepLabel "harbor", stepName
   "Harbor Check", description "Harbor", status "SUCCEEDED". Call harbor_result and print its line.
Show me the output. Do not build or deploy yet.
```

Expected: the tool list holds `dispatch_subagent`, `steer_subagent`, `stop_subagent` and
`harbor_result`. The dispatch returns that the subagent has its brief, the second event was already
processed, and the line of `harbor_result` has two times yes. On the base commit, the import of
`agent_builder_sdk.subagent_dispatch` fails.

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
job with the **{chat_label}** agent and rename it, then send the first message below. A first reply
that says the agent is working on your request is not the answer: wait for the next one (up to five
minutes).

```web run-check
Run the harbor check.
```

Expected: the reply says that the subagent works on the step. The plan has the step Harbor Check.
Wait one more minute, and then send:

```web ask-result
What is the result of the harbor check?
```

Expected (`chat` check): the line of `harbor_result` with two times yes. The step's worklog has the
outcome. Then the `logs` check: the queue started the turn.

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
