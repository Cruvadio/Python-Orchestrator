---
name: python-orchestrator-delegation
description: Choose direct work, local Python Orchestrator tools or authorized delegation for coding tasks, registered checks, diagnostics and resumable work. Use for bounded implementation and review of its results. Skip unrelated requests.
---

# Python Orchestrator

Follow explicit user choices and project restrictions. Keep architecture, investigation of unknown causes, security, authentication, permissions, production, deployments, sensitive data, large changes and final review with Codex. For mixed requests, consider only independent bounded implementation tasks.

## Choose the least costly sufficient action

Use the connected server's actual schemas. Verify the repository, allowed files, relevant local changes, base revision, checks and acceptance criteria. For a registered project use `list_repositories()` and `get_settings()` as needed. Never transmit secrets, private data outside the authorized scope or raw logs. Index access does not imply write access.

If a needed tool, permission, scope or check is unavailable or unclear, stay with Codex within the authorized scope or report the blocker. Never switch providers or broaden access on failure. Prefer direct work for trivial edits. Apply the first three restrictions before choosing any action below.

| Situation | Action | Limits and fallback |
|---|---|---|
| Unknown cause, high risk or sensitive work | Keep with Codex | Investigate locally. Reconsider only a separate bounded fix with a known cause. |
| No paid runs or no cloud | Direct work or model-free local tools | No worker, CLI review or cloud fallback. Use a local model only if explicitly requested and allowed. |
| Uncommitted changes affect the result | Check the actual working tree directly | A detached check on HEAD cannot verify those edits. Preserve user changes. |
| Related code | `inspect_task_context(repo, goal, files, base_ref)` | Batch allowed files. Read only missing details locally. |
| Local tests | `run_workflow(request_id, repo, name, base_ref)` | Choose a registered, trusted model-free check or workflow covering the requested SHA. Confirm it has no unauthorized side effects. |
| Failed checks | `get_check_diagnostics(workflow_id)` or `get_check_diagnostics(task_id, attempt)` | Supply one ID. Omit the model. For incomplete evidence inspect the relevant excerpt locally. |
| Pause | `recommend_checkpoint(repo, task_class, pause_seconds, model, long_history)` then optionally `save_checkpoint(repo, task_id, summary, files, checks)` | Weigh handoff cost. Include goal, acceptance and next_step in summary. Link operation IDs when applicable. Never save approvals, secrets or logs. |
| Resume | `resume_checkpoint(repo, checkpoint_id)` then optionally `get_project_context(repo, checkpoint_id, files)` | Recheck access, status and missing checks. Revalidate stale decisions. Read linked operations by ID. Never restart from notes. |
| Single bounded fix | After the authorization checks below, `submit_task(repo, goal, acceptance, files, checks, base_ref, model, routing, baseline)` | One submission. Use baseline unless fixing a known failing baseline. Keep with Codex if the route is declined. |
| Compatible batch | After the authorization checks below, `run_series(request_id, repo, items, limits, authorized, review_authorized, base_ref)` | Low-risk Flash small fixes on disjoint allowed files. No forced grouping of overlapping, ambiguous or unsafe tasks. |
| Exchange measurement | Compare `get_context_usage()` before and after | Process-wide UTF-8 bytes. Isolate other activity and discard deltas across restarts. These figures do not establish savings. |

## Before any delegated launch

1. Require provider authorization for execution and separate authorization for CLI review. Verify scope, provider, allowed retries, costs and budget. A recommendation grants no permission. Never infer consent from a forecast, checkpoint or previous unrelated task.
2. Verify `list_repositories()` and `get_settings()`. Preview each candidate with `route_task(repo, task_type, complexity, risk, has_tests, requires_investigation, files, checks)`. Supply exact minimal files and checks. Use accurate types such as small_fix, unit_test or traceback_fix only for a known cause. Use other when unmatched. For a series preview each item with flash_only enabled. Stop if delegate is false or the returned model or retry policy exceeds authorization.
3. For one fix pass the returned model and routing unchanged with the verified SHA, precise goal and measurable acceptance criteria. For a series use the same verified scope and SHA. Each item needs id, bullet goal, files, all required container checks, low risk and requires_investigation=false. Preserve dependencies. Bound budget_rub, max_worker_runs, max_cli_calls and timeout_seconds. Set authorized only for approved work. Without CLI consent use zero CLI calls and review_authorized=false. Keep auto_repair off unless separately approved and budgeted.

## Recover and verify

- For workflows and series save a unique request_id before submission. Wait within the client deadline. Prefer compact replies. On a lost response before receiving the operation ID, reuse the same request_id and identical plan. With an ID use `get_workflow_result(workflow_id)` or `get_series_result(series_id)`. Avoid frequent polling. Fetch details only for unresolved evidence. Stop new spending on uncertain outcomes or unknown costs.
- For uncertain single submissions reconcile `list_tasks()` before any retry. Use `get_task_status(task_id)` only as needed and `get_task_result(task_id, compact)` with compact enabled. Do not retry blindly. On requested cancellation use `cancel_task(task_id)`, `cancel_workflow(workflow_id)` or `cancel_series(series_id)` and confirm terminal state.
- Review every page of `get_task_diff(task_id, offset)` or `get_task_graph_diff(graph_id, offset, patch_sha256)` using the current digest and next_offset. Check scope, correctness, security and tests. Stop on changed evidence. For review-only work report findings. For requested edits apply only reviewed changes within scope and verify in the target checkout. Keep separate authority for repair, application, commit, push and deployment. Report the route, checks and remaining issues.
