# ESKit — Agent Instructions

## Development Principles

- Prefer incremental, narrowly scoped implementation.
- Reuse existing architectural components before introducing new abstractions.
- Treat existing behavior and architectural contracts as intentional unless evidence suggests otherwise.
- Avoid unrelated refactoring and unnecessary dependencies.
- Do not silently expand the approved implementation scope.
- Report architectural conflicts, unexpected behavior, and implementation limitations.

## Development Workflow

For development phases requiring design and implementation review:

1. Review the provided handover and relevant repository code.
2. Prepare an implementation plan.
3. Wait for approval before implementing.
4. Implement the approved scope.
5. Run focused tests and the full regression suite.
6. Prepare implementation findings.
7. Wait for approval before committing.
8. Do not automatically proceed to the next development phase.

## Documentation

Include a human-readable **Executive Summary** at the beginning of handover, implementation plan, and implementation findings documents.

The summary should cover the following where applicable:

- **Motivation** — Why the change is needed.
- **Current capability** — What ESKit already supports.
- **Implementation scope** — What will change or has changed.
- **Practical example** — A concrete illustration of the problem or capability.
- **Expected or verified outcome** — What ESKit will gain or has gained.
- **Scope boundaries** — What remains unchanged or deferred.
- **Completion criteria** — How success is determined or validated.

Clearly distinguish existing functionality from newly introduced functionality, and expected outcomes from verified results.

Follow existing repository documentation naming and numbering conventions.

## Commit Messages

Use [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/).

### Format

```text
<type>(<scope>): <description>
```

### Commit Types

| Type | Purpose |
|---|---|
| `feat` | New functionality |
| `fix` | Bug fixes and correctness improvements |
| `refactor` | Internal restructuring without functional changes |
| `docs` | Documentation changes |
| `test` | Test additions or improvements |
| `chore` | General maintenance |
| `perf` | Performance improvements |
| `ci` | CI/CD changes |
| `build` | Build system or dependency changes |

### Scopes

Use concise scopes that identify the affected architectural component.

Examples include:

- `ai`
- `mcp`
- `config`
- `cli`
- `trace`
- `index`
- `snapshot`
- `repo`
- `ilm`
- `sdk`
- `deps`

These are examples, not an exhaustive list.

### Examples

```text
feat(mcp): support dynamic context loading
fix(mcp): enforce tool identity across configuration and registration
refactor(ai): simplify context compilation
test(mcp): cover catalog identity collisions
docs(trace): document observation timestamps
chore(deps): update MCP SDK
ci(sdk): automate upstream compatibility testing
```

### Guidelines

- Use an imperative description.
- Keep the subject concise and specific.
- Select the type based on the primary purpose of the change.
- Add a commit body when additional context or rationale is useful.
- Explicitly identify breaking changes using the Conventional Commits specification.
- Do not rewrite existing commit history solely to adopt this convention.
- Do not commit or push without authorization.

## Testing and Validation

- Prefer deterministic automated tests.
- Preserve existing test coverage and architectural guarantees.
- Run relevant focused tests before the full regression suite.
- Distinguish pre-existing failures from implementation regressions.
- Report actual test results, warnings, skipped tests, and validation limitations.
- Do not perform live external service or LLM requests without authorization.
- Validate supported SDK configurations when changes affect SDK compatibility.

## Backlog Management

Use `BACKLOG.md` to record deferred improvements and known limitations.

- Review existing entries before adding new ones.
- Avoid duplicate entries.
- Distinguish current implementation requirements from future improvements.
- Do not assign priorities or target releases without explicit agreement.
- Do not implement deferred items without approval.
