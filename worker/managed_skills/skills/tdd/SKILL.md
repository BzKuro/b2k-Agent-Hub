---
name: tdd
description: 仅用于明确要求测试优先、编写回归测试或修复可复现代码缺陷的任务；不适用于文档、调研、简单文件操作或禁止测试的任务。
---

# Test-Driven Development

## Worker task boundaries (local adaptation)

Follow the assigned task's scope and repository rules. Do not run tests the user has prohibited. Use only the assigned disposable workspace; never modify shared configuration, credentials, production, or unrelated data. Do not publish commits or PRs yourself. If tools, dependencies, permission, or evidence are unavailable, report the limitation rather than bypassing it.

TDD is the red → green loop. This skill is the reference that makes that loop produce tests worth keeping: what a good test is, where tests go, the anti-patterns, and the rules of the loop. Every section applies on every cycle: consult them before and during the loop, not after.

When exploring the codebase, read `GLOSSARY.md` (if it exists) so test names and interface vocabulary match the project's domain language, and respect ADRs in the area you're touching.

## What a good test is

Tests verify behavior through public interfaces, not implementation details. Code can change entirely; tests shouldn't. A good test reads like a specification: "user can checkout with valid cart" tells you exactly what capability exists, and it survives refactors because it doesn't care about internal structure.

See [tests.md](tests.md) for examples and [mocking.md](mocking.md) for mocking guidelines.

## Seams: where tests go

A **seam** is the public boundary you test at: the interface where you observe behavior without reaching inside. Tests live at seams, never against internals.

**Test only at the agreed seams.** Use the assignment's acceptance criteria and public interfaces as the agreed seams for this non-interactive Worker. Record the relevant seam and what it proves. If the request is unclear enough to change the result, report the blocked decision to the dispatcher instead of inventing requirements.

Identify the public interface and state what each selected test catches and misses; avoid unrelated tests.

If the public interface or architecture is unclear, preserve existing interfaces and let the dispatcher decide; do not expand the scope or invoke another skill merely to decide architecture.

## Anti-patterns

- **Implementation-coupled**: mocks internal collaborators, tests private methods, or verifies through a side channel (querying the database instead of using the interface). The tell: the test breaks when you refactor but behavior hasn't changed.
- **Tautological**: the assertion recomputes the expected value the way the code does (`expect(add(a, b)).toBe(a + b)`, a snapshot derived by hand the same way, a constant asserted equal to itself), so it passes by construction and can never disagree with the code. Expected values must come from an independent source of truth: a known-good literal, a worked example, the spec.
- **Mock drift**: a boundary mock returns, raises or writes something the real dependency never would, so the test passes against behaviour that doesn't exist. Take the mock's behaviour from an independent source of truth too: a recorded response, the dependency's docs or types, a contract test.
- **Horizontal slicing**: writing all tests first, then all implementation. Bulk tests verify _imagined_ behavior: you test the _shape_ of things rather than user-facing behavior, the tests go insensitive to real changes, and you commit to test structure before understanding the implementation. Work in **vertical slices** instead: one test → one implementation → repeat, each test a **tracer bullet** that responds to what the last cycle taught you.

## Rules of the loop

- **Red before green.** Write the failing test first, then only enough code to pass it. Don't anticipate future tests or add speculative features.
- **One slice at a time.** One seam, one test, one minimal implementation per cycle.
- **Refactoring is not part of the loop.** It belongs to the subsequent review stage led by the dispatcher, not the red → green implementation cycle.
