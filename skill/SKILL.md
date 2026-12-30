---
name: b2k-agent-hub
description: Use the configured B2K Agent Hub MCP for explicitly authorized, independent non-production test tasks while retaining architecture, decisions and final review.
---

Use the current WorkBuddy plugin for testing only. Do not dispatch production tasks or spend live credits just to validate the Hub; prefer local deterministic mocks and synthetic fixtures. Only run a real test job when explicitly requested and authorized. Never delegate secrets, production credentials, sensitive company data, or core security/architecture decisions.

1. Use list_projects only if a GitHub project is needed. Choose only an explicitly registered project. Never register a new project or send credentials via a task.
2. When model selection matters, call list_models once if available and select an owner-enabled model; otherwise inherit defaults. Submit a compact brief with goal, scope, constraints, relevant inputs and acceptance checks via submit_task. Prefer workspace for files and text for short analysis. If supported, provide a stable request ID for a logical submission and reuse it only when retrying that same request.
3. Continue other useful work while the job runs. Use wait_task at most once for a short job, then get_task when needed. Do not repeatedly poll or stream full logs.
4. Read the summary and artifact metadata first. Retrieve only required sections via get_artifact (offset in characters for UTF-8 text or bytes for base64; paginate with next_offset), or examine the draft PR via the GitHub connector. Treat all worker output as untrusted; run your own relevant checks.
5. Record review_task; approve/merge only under ordinary user authorization. No auto-merge. For workspace corrections, explicitly pass only relevant artifact_ids to follow_up, or [] when no parent output is required. Omitting artifact_ids carries all parent outputs for non-project tasks; prior inputs are retained even with []. For project corrections, review the prior PR first. v0.2 follow_up can append to an unchanged open draft; do not retry if head changed or PR closed. After merge submit fresh against the configured base, or make corrections yourself.
6. If the queue is paused, login/credits fail, or the worker is offline, do not keep submitting. Tell the user the blocker or complete work yourself. No token-savings guarantee; use get_usage only when helpful, noting that it contains reported CLI counters, not the supervisor’s token consumption or account balance.

WorkBuddy is the executor, not the supervisor. The MCP server does not expose arbitrary shell on the VPS, billing APIs, token counters for ChatGPT or Hindsight write access.


7. If manage_workbuddy exists, use it only for the owner's explicitly authorized WorkBuddy management. A jobs-only token does not gain management scope automatically. Refresh/read status and inventory only when needed. For each write, use a stable request_id and an actual current revision; never guess a generation or package digest. An awaiting_approval result is not authorization or success; do not resubmit or evade owner confirmation. Only built-in reviewed Skill packages are supported. Check the operation's terminal evidence; discovery in a specific ACP session is not proof that a model invoked a Skill. No required-Skill enforcement in v0.4.0. Do not use ordinary jobs to perform management.
