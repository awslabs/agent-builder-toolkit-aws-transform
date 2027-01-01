---
name: subagent-orchestration
description: Use when delegating work to another agent - discovering registered subagents, invoking one, exchanging messages with it, and tracking its instance status. Covers the discover -> invoke -> message -> poll loop and its failure modes.
---

# Sub-agent Orchestration

Delegation is a four-step loop: discover what exists, invoke an instance, converse with
it, and track it to completion. Each step has a distinct tool and failure mode.

## 1. Discover

`discover_subagents()` is meant to list agents registered with the platform, with their cards
(name, description, skills). It currently returns placeholder data rather than real registry
results, so don't rely on its output as a real catalog — invoke an agent id only when it came
from the user or a source you trust, not from a fabricated card.

## 2. Invoke

```
invoke_agent(agent_id=..., agent_input={"serializedPayload": "<your input as one string>"})
  -> {"agentInstanceId": "<agent_instance_id>"}
```

- `agent_input` must be a dict with the single key `serializedPayload` whose value is your
  entire input as ONE string (serialize a JSON payload to a string first). Don't pass raw
  dicts as values, and don't double-encode an already-serialized string.
- Save the returned `agent_instance_id`; it is the handle for everything that follows.
- Check for an existing running instance first (`list_agent_instances`) — invoking twice
  creates two workers on the same job.

## 3. Converse

`send_message_to_subagent(subagent_instance_id=..., message=...)` sends one message and
returns the reply. Treat the exchange as a conversation with an async worker:

- A slow or empty reply does not mean failure — the subagent may still be working. Check
  instance status before concluding anything.
- Keep messages self-contained: the subagent does not share your conversation history,
  only what you send it (plus the shared job state: plan, artifacts, worklogs).
- Exchange large data through artifacts (send the artifact id), never inline in messages.

## 4. Track and finish

`get_agent_instance(agent_instance_id)` returns the instance status. Poll it to decide when the
delegated work is done. A freshly invoked instance is `INVOKING`/`INVOKED` before it reaches
`RUNNING` — that's startup, not a hang. `RUNNING` means working; `IDLE` means alive but not
working (parked, for example waiting for input) — not terminal, not a failure;
`COMPLETED`/`FAILED`/`STOPPED` are terminal; `UNRESPONSIVE` means the platform lost contact
(treat as failed after it persists). Only `RUNNING`, `IDLE`, `COMPLETED`, `FAILED`, `STOPPED`
are states a subagent sets on itself (step 4 below).

- Poll status rather than trusting the last message; the final message and the terminal
  status can arrive in either order.
- `stop_agent(agent_instance_id)` when the work is no longer needed — do not abandon
  running instances.
- If you are yourself a subagent: report your own terminal state via
  `update_agent_instance(agent_instance_status="COMPLETED"|"FAILED", ...)` with your full
  output, as your last platform call. That output is how your result reaches the caller: once
  your status is terminal the platform rejects your later messages, so a reply written after it
  may never arrive. Your caller polls exactly the same way.

## Plan steps: dispatch instead, when you have the tools

If you have `dispatch_subagent`, use it for a step of the job plan in place of parts 2 to 4. It
invokes the subagent, sends the brief, and keeps track of the step for you.

1. `dispatch_subagent(plan_step_id, agent_id, brief, artifact_ids)`. Put all that the subagent
   needs in the brief, and name input files by artifact id. Set the step to `IN_PROGRESS`.
2. Go on with other work or end your turn. Do not poll, and do not call `invoke_agent` for the
   same step: that starts a second worker, which nothing tracks.
3. When the subagent ends, a turn starts with its report. Check the report against the brief,
   write one worklog for the step, and set the step to `SUCCEEDED` or `FAILED`. Nobody reads a
   reply in that turn. To have the work done again, dispatch the step again, unless 3 subagents
   have had it: then set the step to `FAILED`.
4. If a turn says that the platform lost contact with the subagent, read its status with
   `get_agent_instance`. Still `UNRESPONSIVE`: call `stop_subagent`, then dispatch the step again
   or set it to `FAILED`. Otherwise do nothing: its end starts a turn.

`steer_subagent(plan_step_id, message)` adds an instruction while it works.
`stop_subagent(plan_step_id)` ends it, no turn follows, and the step's status stays as it was:
update the step yourself. A subagent that someone else stopped starts no turn either.

## Division of labor

You (the orchestrator) own the platform surface: the job plan, HITL tasks with the user,
approvals, and final deliverables. Subagents do the work you delegate. Do not delegate
the approval gate or plan ownership — human contact points stay with you unless the
subagent's card explicitly covers them.

## Symptoms and causes

| Symptom | Cause | Fix |
|---|---|---|
| Subagent errors on its input | payload double-serialized or a raw dict | serialize once; values are plain strings |
| "Failed" conclusion from a message timeout | reply slow while work continues | poll `get_agent_instance` before declaring failure |
| Two subagents doing the same work | invoked without checking existing instances | `list_agent_instances` first |
| Delegated work invisible to the user | subagent output never surfaced | attach its artifacts/worklogs to your plan steps |
