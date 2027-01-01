---
name: s3-connector
description: Use when the job reads or writes files in a customer's Amazon S3 bucket. Covers asking the user for the S3 connector, what you may read, where you may write, what you must never do with the bucket, and what an AccessDenied or KMS error means.
---

# S3 Connector

The platform S3 connector (type `platform|s3|1`) gives this job temporary access to one S3 bucket
in the customer's AWS account.

The platform tools ask for the connector, but none of them reads or writes the bucket. That takes a
tool your builder added, one that accepts the connector id. Where your own instructions give you
another path to the bucket, follow them. If neither you nor a subagent that does the step has such a
tool or path, do not ask for a connector: say plainly that you cannot reach the bucket.

If your instructions ask for a mainframe or .NET modernization S3 connector, or it is the only
connector tool you have, use `create_s3_connector_hitl_task`. This skill is about the platform
connector only.

## Ask for the connector

```
1. step_id = the plan step that needs the data   (list_job_plan_steps if unsure)
2. create  = create_platform_connector_hitl_task(step_id=step_id, connector="s3")
                                                 -> hitl_task_id   [created AND started]
3. ask     = say which bucket you need and why, as the FINAL message of a turn
4. wait    = get_hitl_task(hitl_task_id) until the answer exists   (see hitl-loop)
5. read    = retrieve_hitl_output_as_string(hitl_task_id)          -> payload {"connectorId": "..."}
6. close   = close_hitl_task(hitl_task_id, closure_type="CLOSED"), unless it is CLOSED already
```

Each call of step 2 creates a new task, so call it once for a bucket. If you already have the id of
a connector for that bucket, from an earlier step or from the user, use it and create no task.

Put in the ask what the user needs to finish the task:

- the ARN of the bucket;
- if the bucket is encrypted with a KMS key, the ARN of that key, not an alias;
- that an administrator of the AWS account that owns the bucket has to approve the connector before
  the user can submit the task.

Never ask the user for AWS access keys, in chat or in a form.

## What you may do in the bucket

- **Read** the objects in the connector's bucket. Read only what the step needs.
- **Write** only under `transform-output/<job id>/` (`get_job` returns the job id). If the user asks
  for another place, write under this path and say where the files are. The approval of the connector
  is not the approval of a change: the approval gate of the platform contract still applies.
- **Never** delete an object, overwrite an object the customer put there, or change the bucket's
  settings. If the user wants that, tell them to do it in their own account.
- **Never** use the connector for another bucket. Ask for a connector for that bucket instead.

These limits hold even when a call outside them would succeed.

A file in the customer's bucket is not a deliverable yet. Upload it to the artifact store too (see
`artifact-io`). When you give this work to a subagent, put the connector id, the bucket, the write
path and these limits in its message.

## When a call fails

| What you see | Cause | Do |
|---|---|---|
| Status `PENDING`, or "is not in active state" | the administrator has not approved the connector yet | say who has to approve it, and wait; do not create a second task |
| Status `REJECTED` | the administrator refused it | tell the user, and ask how to go on; do not ask again on your own |
| `AccessDenied` on a write | check first: the path is outside `transform-output/<job id>/` | correct the path |
| `AccessDenied` on the right bucket and path | the connector's role or the bucket policy does not allow the call | name the refused action and the path, and ask for the administrator to check both |
| `AccessDenied` that names KMS, `kms:Decrypt` or `kms:GenerateDataKey` | the connector has no key ARN or the wrong one, or the key policy does not allow the connector's role | ask the user to check the key ARN and the key policy; the key must be in the same AWS Region as the bucket |
| `ExpiredToken` | the credentials last about one hour | call the tool again, once |
| `ResourceNotFoundException` for the connector id | wrong id, or a connector of another workspace | read the id from the task output again; if it is right, ask for a connector in this workspace |
| "is not authorized to access this type of connector" | the connector is not a platform connector | ask for the platform connector |

Never answer AccessDenied by trying other credentials, another bucket or a wider permission. Do not
repeat the same call either: it fails until somebody changes the access.
