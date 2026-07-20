# Stop Stuffing Runtime State into User Messages

## Build a Dynamic Context Injection Layer with Claude Code `UserPromptSubmit` Hook

Many Claude Code integrations start like this:

```python
prompt = runtime_context + "\n\n" + user_message
```

It works, but runtime state ends up masquerading as something the user said. Source, lifecycle, and consumption rules all collapse into a single string — and the problem gets worse when the system juggles interactive requests, scheduled tasks, and background commands at the same time.

A cleaner structure:

> The orchestration layer decides what qualifies for this turn. The Hook just ships it to Claude Code.

This repository provides a minimal implementation. It uses Claude Code's native HTTP Hook — no database, message queue, or extra framework required.

## The Problem Goes Beyond Prompt Length

Concatenating dynamic context directly into user messages typically causes four kinds of trouble:

1. **Role pollution**: The model struggles to reliably distinguish user intent from system-injected facts.
2. **Attribution confusion**: Logs and replays make it look like the user personally submitted the injected content.
3. **Lifecycle mismatch**: A one-shot rule may be consumed by a scheduled task too early, or injected repeatedly.
4. **Maintenance sprawl**: Each message entry point assembles its own string — easy to miss or duplicate when adding new ones.

Static project conventions still belong in `CLAUDE.md`. What we're solving here is a different category: current branch, CI results, deployment targets, ticket state, or temporary rules that should apply to exactly one interaction.

## Minimal Architecture

```text
User or Scheduler
    │
    ▼
Orchestrator
  1. Classify the turn
  2. Store the turn's dynamic context
  3. Launch Claude Code
    │
    ▼
Claude Code ── UserPromptSubmit HTTP Hook ──► Context Server
    │                                           │
    │          additionalContext               │
    ◄───────────────────────────────────────────┘
    │
    ▼
Model sees: original user message + separate dynamic context
```

Claude Code's `UserPromptSubmit` fires before the user prompt reaches the model. The HTTP endpoint returns:

```json
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "Current branch: feature/auth\nCI: passing"
  }
}
```

Per the [official Hooks reference](https://code.claude.com/docs/en/hooks#userpromptsubmit), `additionalContext` is added as a system reminder in the current context — it does not replace the user message. Do not further assume that all model providers will use the exact same underlying API role; the public contract guarantees Claude Code's system-reminder semantics.

## Before vs After: What the Model Actually Sees

> The following is a simplified semantic view. In Claude Code, `additionalContext` enters the context as a system reminder — this does not imply that all model providers use the exact same underlying API role.

Suppose the user sends:

```text
Review the authentication changes.
```

The current runtime state is:

```text
branch=feature/auth
ci=passing
```

And there is a one-shot rule armed for the next interactive turn:

```text
Review trust boundaries before style issues.
```

### Before: everything concatenated into the user message

```text
[user]

[Runtime state]
branch=feature/auth
ci=passing

[One-time instruction]
Review trust boundaries before style issues.

Review the authentication changes.
```

From the model's perspective, runtime state, temporary rules, and the actual question all come from the same user message. Their source and lifecycle can only be guessed from text labels.

### After: user message and Hook context separated

```text
[user]

Review the authentication changes.
```

```text
[UserPromptSubmit additionalContext · system reminder]

[Runtime state]
branch=feature/auth
ci=passing

[One-time instruction]
Review trust boundaries before style issues.
```

The model still sees both parts, but attribution is now separate:

```text
What the user said              → original user message
What the system knows this turn → Hook additionalContext
```

The point is not that an extra block of text was injected — it's that dynamic context no longer masquerades as user speech. The original message stays clean, and runtime state gets its own eligibility rules, consumption logic, and failure strategy.

## Classify First, Assemble Context Second

The Hook should not guess business type from prompt content. Classification belongs in the orchestration layer — the part that actually knows where the call came from.

This example uses five turn kinds:

| Turn Kind | Example | Injected Content |
|---|---|---|
| `interactive` | User asks a question | Runtime state + pending one-shot rules |
| `scheduled` | Periodic health check | Runtime state + turn-specific facts |
| `continuation` | Workflow follow-up step | Runtime state + turn-specific facts |
| `internal` | Internal maintenance task | Nothing |
| `command` | Local control command | Nothing |

Eligibility logic lives in a single context builder. Message entry points only supply the `kind` — they never assemble text themselves.

## One-Shot Context Is Not a Boolean Toggle

"Use this only for the next real interaction" involves at least three conditions:

```text
pending
  ├─ scheduled / continuation / internal → preserve pending
  └─ interactive
       ├─ context build fails → preserve pending
       └─ context build succeeds → delivered → clear
```

The key point: **build the context successfully first, then consume the state**. If you clear the state before the Hook request arrives, a single network error can permanently lose the rule.

The example's one-shot rule is "enable strict security review for the next interactive turn," but the same mechanism applies to temporary deployment constraints, single-use user preferences, or analysis results just produced by an upstream system.

## Why This Example Only Stores One Active Turn

The example orchestrator calls Claude Code serially, so at most one turn is being submitted at any moment. Storing a single `active_turn` and doing exact prompt matching when the Hook arrives is reliable enough for this case.

If your system allows concurrency, do not keep sharing a single global slot. Switch to per-session or per-request correlation, and establish explicit protocols for concurrency, timeouts, and cleanup. Do not pre-build a lease and queue state machine before you actually need concurrency.

## Failure Strategy: Context May Be Absent, the Original Message Must Not Be Lost

The official HTTP Hook treats non-2xx responses, connection failures, and timeouts as non-blocking errors — Claude Code proceeds with the original prompt. This default behavior is a good fit for dynamic context:

- Hook service unavailable: original message goes through.
- No active turn: return `200 {}`.
- Prompt does not match the prepared turn: return `200 {}` and preserve one-shot state.
- Incorrect token: return `401`; Claude Code proceeds non-blocking.

This is a fail-open choice. It works for supplementary context — not for mandatory security gates. Security gates require explicit blocking decisions and their own failure strategy.

## Security Boundaries

Even as a minimal example, the following constraints are in place:

- The HTTP server listens only on `127.0.0.1`.
- The token enters the Authorization header via environment variable — never committed to the repository.
- `allowedEnvVars` exposes only the required variable.
- Hook input is validated for type and size.
- Full prompts are not written to server logs.
- Exact prompt matching prevents unrelated requests from receiving prepared context.

Production implementations should additionally handle sensitive fields, log redaction, concurrency isolation, and key rotation according to their own trust boundaries.

## Running the Example

Requirements: Python 3.10+ and a working Claude Code installation. The Python example uses only the standard library.

### 1. Set a Local Token

In the terminal where you will run both the server and Claude Code:

```bash
export DEMO_HOOK_TOKEN="replace-with-a-long-random-value"
```

The included [`.claude/settings.json`](.claude/settings.json) tells Claude Code to insert this variable into the HTTP Hook's Authorization header.

### 2. Start the Context Server

```bash
python3 demo/context_hook.py
```

### 3. Run an Interactive Turn

In another terminal with the same token set, from the repository root:

```bash
python3 demo/run_turn.py ask interactive \
  "Review the authentication changes." \
  --runtime "branch=feature/auth; ci=passing"
```

The user prompt remains `Review the authentication changes.` — branch and CI status are injected independently by the Hook.

### 4. Arm a One-Shot Rule

```bash
python3 demo/run_turn.py arm-once \
  "For the next interactive turn, review trust boundaries before style issues."
```

A scheduled turn will not consume it:

```bash
python3 demo/run_turn.py ask scheduled \
  "Run the scheduled repository check." \
  --runtime "branch=main; ci=passing" \
  --turn-context "trigger=hourly"
```

The next `interactive` turn receives and consumes the rule.

### 5. Run Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests cover: turn eligibility, one-shot consumption, non-interactive turns preserving one-shot state, prompt mismatch preserving one-shot state, and the active-turn serialization constraint.

## Production Checklist

- [ ] Dynamic information is separated from static `CLAUDE.md` rules.
- [ ] Every call site has an explicit turn kind.
- [ ] One-shot state is consumed only after context is successfully built.
- [ ] Hook service failure does not swallow the original prompt.
- [ ] The endpoint is exposed only within the required network boundary and authenticated.
- [ ] Logs do not record prompts, tokens, or sensitive context.
- [ ] The concurrency model matches the active-turn storage strategy.
- [ ] Acceptance testing uses isolated test sessions — not production long-running sessions with model switches or repeated resumes.

## When You Don't Need This

- The information is a static project convention: put it in `CLAUDE.md`.
- It only needs to be read once at session start: consider a `SessionStart` Hook.
- There is no external orchestrator and no need to distinguish turn kinds: a simple command hook may be enough.
- Missing context must block execution: do not adopt the fail-open strategy described here.

## Conclusion

The value of a Hook is not just "prepend another block of text to the prompt." What's truly worth maintaining is a clear separation of responsibilities:

```text
Orchestrator decides what qualifies for this turn
Context Builder assembles content and consumes one-shot state
Hook handles transport only
Claude Code preserves the original user message
```

When dynamic context starts coming from different sources, with different lifecycles and different consumption rules, separating it from user messages will be simpler to maintain — and easier to debug — than continuing to extend string templates.

## References

- [Claude Code Hooks reference](https://code.claude.com/docs/en/hooks)
- [Automate actions with hooks](https://code.claude.com/docs/en/hooks-guide)

## License

This document and example code are released under the [MIT License](LICENSE). Copyright (c) 2026 Rossignol6712.
