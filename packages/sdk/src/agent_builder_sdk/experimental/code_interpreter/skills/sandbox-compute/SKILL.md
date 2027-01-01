---
name: sandbox-compute
description: Use when a step needs code to run - to parse, convert, count or chart data with Python (pandas, numpy, pyarrow), to run code for a long time, or to make a file for the user. Covers moving files into and out of the sandbox, long runs, and what to do when the sandbox session has ended.
---

# Sandbox compute

`code_interpreter` runs Python in an isolated sandbox. The sandbox does not see your files, and you do
not see its files, until you copy them. Only files in the work folder can be copied: the descriptions
of the two `stage_file_*` tools name it.

## When to use it

- Compute it, do not estimate it: totals, joins, digests, schema checks, format conversions, charts.
- Do not send code to the sandbox that needs the internet or AWS, unless the description of
  `code_interpreter` says that it can have them. Get the data first, then copy it in.

## From input to deliverable

Other agents in this container share the work folder, so use a folder of your own for each task, here
`sales-q3`. An agent in another container does not see it: send it an artifact.

1. Save the input in that folder. For an artifact, pass its full path as `output_dir` of
   `download_artifact`.
2. `stage_file_to_sandbox(local_path="sales-q3/input.csv", sandbox_path="input.csv")`
3. `code_interpreter(code=...)` reads `input.csv`, prints a short summary and writes `report.csv`.
   Print only what you need to read.
4. `stage_file_from_sandbox(sandbox_path="report.csv", local_path="sales-q3/report.csv")` returns the
   path, the size and the base64 SHA-256 digest. Do the same with a chart: save it to a file first.
5. Upload that file as an artifact with that path and digest. The user cannot reach the work folder or
   the sandbox.

A file can have 16 MiB. Copy only the part that you need, or compress it first.

## Code that takes over 2 minutes

`code_interpreter` stops waiting after 2 minutes. Start long code in the background instead:

1. `run_code_async(code=...)` returns a `task_id` at once. The code is a program of its own, so it must
   import and load everything it needs. Copy its files in first.
2. `check_code_status(task_id, wait_seconds=300)` waits and returns the output when the code has ended.
   While it says `RUNNING`, tell the user, do other work, then call it again.

## When the session has ended

A session ends after a fixed time, also while code runs. Files, variables and background code are then
gone. The tool says so, and the next call starts an empty session: copy the files in again and run the
code again. So copy each result out as soon as it is ready, and do not keep work in the sandbox while you
wait for the user.
