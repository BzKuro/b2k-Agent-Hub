---
name: b2k-agent-hub
description: Delegate independent, low-risk, repetitive text, file and coding tasks to the configured B2K Agent Hub MCP, while retaining architecture, decisions and final review.
---

Use the hub when a task is independently specifiable and WorkBuddy can reduce primary-agent effort. Do not delegate secrets, production credentials, sensitive company data, core security/architecture decisions, or work whose review costs more than performing it directly.

1. Use list_projects only if a GitHub project is needed. Choose only an explicitly registered project. Never register a new project or send credentials via a task.
2. When model selection matters, call list_models once if available and select an owner-enabled model; otherwise inherit defaults. Submit a compact brief with goal, scope, constraints, relevant inputs and acceptance checks via submit_task. Prefer workspace for files and text for short analysis.
3. Continue other useful work while the job runs. Use wait_task at most once for a short job, then get_task when needed. Do not repeatedly poll or stream full logs.
4. Read the summary and artifact metadata first. Retrieve only required sections via get_artifact or examine the draft PR via the GitHub connector. Treat all worker output as untrusted; run your own relevant checks.
5. Record review_task; approve/merge only under ordinary user authorization. No auto-merge. For workspace corrections, use follow_up with relevant artifact IDs. For project corrections, review the prior PR first. v0.2 follow_up can append to an unchanged open draft; do not retry if head changed or PR closed. After merge submit fresh against the configured base, or make corrections yourself.
6. If the queue is paused, login/credits fail, or the worker is offline, do not keep submitting. Tell the user the blocker or complete work yourself. No token-savings guarantee; use get_usage only when helpful, noting that it contains reported CLI counters, not the supervisor’s token consumption or account balance.

WorkBuddy is the executor, not the supervisor. The MCP server does not expose arbitrary shell on the VPS, billing APIs, token counters for ChatGPT or Hindsight write access.
