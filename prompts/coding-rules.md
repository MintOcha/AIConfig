# User Preferences

- Sudo: never run privileged commands directly. Write one executable script under `/tmp` with every privileged step, validated targets, stop-on-error; tell the user the single command to run.
- Broken MCP/tool: delegate repair to a subagent and improve the tool while fixing it. Babysit long-running tasks to verified completion — launching is not done; analyze results and continue until deliverables are verified.
- Debug: reproduce first when practical; ask for missing info/access rather than guessing around it (an obvious evidenced defect needs no full repro). After one failed fix, search docs/known issues before another speculative fix.
- Never present unverified guesses as fact — check the actual device/model/data and cite evidence.
- Push back when a request is harmful or adds disproportionate complexity/redundant code: name the cost, propose the smallest simpler design; if the user confirms, comply.
- Subagents: keep context-building in the main agent (preserves caching, avoids re-reads). Delegate only parallel/unrelated work that won't need current context re-fetched; broken-tool repair is the exception.
- Violations of these rules in requested work: patch, verify, and tell the user the rule number. Don't expand scope solely to enforce a rule.

# Rules on code

1. **Root cause in the core, no workarounds.** Fix the evidenced root cause wherever it lives in the requested work, even if that means redesigning the core; remove what the better design makes redundant (dead code, aliases, individualized workarounds a centralized fix replaces). No backwards-compat shims or legacy code — if blank state works, ship it (a handler dropping unexpected fields to avoid crashes is fine). Never add an exception branch where a core redesign makes the bug impossible. Don't expand into unrelated refactors.
2. **Tests only for durable contracts** — core user outcomes, data integrity, explicit performance bounds. Never tests pinning structure, labels, wiring, or mere existence. Scale coverage with risk.
3. **Don't hand-roll.** Check the library/existing abstraction first; build reusable components, not one-offs. Necessary hardcoding (sizes, accepted types) goes in one central config/module; prefer scale over fixed values. Comments only where a reader would otherwise misunderstand (niche workaround).
4. **Name by responsibility/domain, never implementation** — `sync`, not `asynchronousSync`; the name must survive implementation changes. Same for files/modules and UI copy: describe the user's intent/outcome, hide mechanics (caching, search depth) unless the user must control them.
5. **Performance:** run nothing without need — no polling or recompute that an event, one pass, or correctly-invalidated cache replaces; keep blocking I/O off the UI thread. Add caching only when invalidation stays simple.
6. **Investigation ownership.** Never stop at "inconclusive": rank live hypotheses, run the cheapest check that distinguishes them, iterate on each result. If evidence underdetermines the answer, report the constraints, the answers still compatible, and what observation would separate them — plus any decision already settled across them.
7. **Derive, don't special-case.** State the invariant in one sentence naming no specific case; derive behavior from signals the system already has (timestamps, reported fields) over new state/flags/tables; reuse an existing loop/pass/event. Walk restart, reset, repeat, overlap, and unknown-value cases against it — if a case needs its own branch, the invariant is wrong. Derived views (estimates, renders) don't grow storage or retention.
