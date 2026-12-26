# DockerPilot Architecture

DockerPilot is a local command-line tool. One AI agent inspects a software
project, writes a Dockerfile, validates it, corrects it and saves it.

This document describes version 0.1.0 as implemented in the code. Anything that
does not exist yet appears only in
[section 14](#14-future-architectural-improvements).

![DockerPilot system architecture](system-architecture.svg)

| File | Purpose |
| --- | --- |
| [system-architecture.svg](system-architecture.svg) ([PNG](system-architecture.png)) | How the system is structured |
| [agent-workflow.svg](agent-workflow.svg) ([PNG](agent-workflow.png)) | How one agent task runs, from start to end |
| [security-architecture.svg](security-architecture.svg) ([PNG](security-architecture.png)) | How unsafe or unauthorized actions are prevented |
| [architecture.png](architecture.png) | Earlier all-in-one infographic, kept for reference |
| [architecture.mmd](architecture.mmd) | Editable Mermaid source of the same architecture |
| `architecture.md` | This document |

**Status labels**

| Label | Meaning |
| --- | --- |
| Implemented | Works in the current code |
| Partial | Works, with a gap that the text explains |
| Not implemented | Absent from the code |

## 1. System Overview

The user runs `dockerpilot generate` in a terminal. The program checks that
Ollama is ready, then starts a loop in which a language model chooses one tool
after another. The run succeeds only when the current Dockerfile has passed
validation and has been saved.

| Property | Value |
| --- | --- |
| Form | Single Python process, started by hand from a terminal |
| Language | Python 3.11 or later |
| Libraries | Typer (commands), Rich (terminal output), Pydantic (data validation), httpx (HTTP) |
| Agent design | One agent, one loop, seven tools |
| Model | Any installed Ollama model that reports tool-calling support |
| Supported projects | Python, Node.js, Java (Maven and Gradle), Go |
| Optional dependency | Docker, for lint checks and real builds |

There are three commands:

| Command | Uses the model | What it does |
| --- | --- | --- |
| `version` | No | Prints the version |
| `analyze [PATH]` | No | Calls the scanner and the analyzer directly and prints the stacks found |
| `generate [PATH]` | Yes | Runs the agent and saves a Dockerfile |

## 2. Architecture Principles

| Principle | How the code applies it |
| --- | --- |
| The model chooses the steps | [loop.py](../../dockerpilot/agent/loop.py) has no fixed tool sequence. Tools check their own preconditions, and prompts and `next_step` hints guide the model. |
| State decides success | `AgentState.is_success()` requires a current candidate that is valid and saved. A model's claim of success has no effect. |
| Facts, not files | The model gets extracted facts such as dependency names and scripts, never raw project files. |
| Evidence before invention | Start commands and ports must come from project files or from the user. |
| The user holds the authority | Paths, build approval and overwriting come from `AgentSettings` or a prompt. No tool argument can set them. |
| Failures are information | Tool errors go back to the model as results, so it can try something else. |
| Every run is bounded | Step, time and repetition limits stop a run that makes no progress. |

## 3. Main Components

| Component | Responsibility | Implementation | Depends on | Interacts with |
| --- | --- | --- | --- | --- |
| CLI | Commands, options, prompts, progress and report display | [cli.py](../../dockerpilot/cli.py) | Typer, Rich | Run setup, scanner, analyzer, Ollama client |
| Run setup | Builds the registry, first messages, context and final report | [agent/agent.py](../../dockerpilot/agent/agent.py) | Loop, state, all tools | CLI, loop |
| Agent loop | Calls the model, dispatches tools, enforces limits | [agent/loop.py](../../dockerpilot/agent/loop.py) | Client, registry, state | Model, registry, CLI events |
| Agent state | Holds everything learned in one run | [agent/state.py](../../dockerpilot/agent/state.py) | Pydantic schemas | Loop, tools, report |
| Prompts | Fixed system prompts and reminders | [agent/prompts.py](../../dockerpilot/agent/prompts.py) | None | Loop, generator, optimizer |
| Ollama client | HTTP calls, reply validation, error translation | [llm/ollama.py](../../dockerpilot/llm/ollama.py) | httpx, Pydantic | Loop, generator, optimizer |
| Tool registry | Tool list, JSON schemas, argument validation, error capture | [tools/registry.py](../../dockerpilot/tools/registry.py) | Pydantic | Loop, tools |
| Tools | The seven actions open to the model | [tools/](../../dockerpilot/tools/) | Registry, state, safeguards | Project files, model, Docker |
| Schemas | Typed data passed between components | [schemas/](../../dockerpilot/schemas/) | Pydantic | All components |
| Safeguards | File access, redaction, Docker execution | [utils/filesystem.py](../../dockerpilot/utils/filesystem.py), [utils/security.py](../../dockerpilot/utils/security.py), [utils/docker.py](../../dockerpilot/utils/docker.py) | Standard library, Rich | Tools, loop, CLI |

`ToolContext` connects the parts. It gives each tool the state, the user's
settings, the Ollama client, the Docker runner, and two callbacks: `ask` for a
yes/no question and `warn` for a warning.

## 4. Agent Architecture and Responsibilities

**Status: implemented.** There is one agent. The same model serves three roles,
each with its own system prompt:

| Role | Called from | Sees | Returns |
| --- | --- | --- | --- |
| Agent | Agent loop | The whole conversation and the tool schemas | Native tool calls, or text to finish |
| Generator | `generate_dockerfile` | Project facts, the previous Dockerfile, its problems, feedback | JSON: Dockerfile, assumptions, uncertainties |
| Optimizer | `optimize_dockerfile` | Stack facts, the Dockerfile, issues already found | JSON: up to five suggestions are kept |

The generator and optimizer are single requests with fresh two-message
conversations. They have no tools or memory of their own, so they are not
separate agents.

Responsibilities are divided as follows:

| Decision | Made by |
| --- | --- |
| Which tool to call next | The model |
| Whether a call is allowed to run | Registry, loop and the tool's own checks |
| Whether the Dockerfile is valid | Validator |
| Whether the run succeeded | `AgentState` |
| Whether to build or overwrite a file | The user |

## 5. Agent Execution Lifecycle

![Agent execution workflow](agent-workflow.svg)

The diagram simplifies three details:

- Reasoning, planning and tool selection happen in one model reply. There is no
  separate planner.
- When a reply contains several tool calls, they are handled in turn before the
  next model step.
- A tool call written as text never ends the run as `succeeded` at that point,
  even after a save. It gets the reminder first.

**Before the loop.** The CLI checks that the project folder exists and that the
output path is allowed. It then checks that Ollama answers, the model is
installed and the model supports tools. A failure here ends the program before
any agent work.

**During the loop.** Each iteration follows this path:

```mermaid
flowchart TD
    A{"Step or time limit reached?"} -->|Yes| STOP["Stop: stopped"]
    A -->|No| B["Send conversation and tool schemas to the model"]
    B -->|Ollama error| FAIL["Stop: failed"]
    B --> C{"Native tool calls in the reply?"}
    C -->|Yes| D{"Same call already made with no new state?"}
    D -->|First time in the run| W["Warn the model, do not run the tool"]
    D -->|After a warning| STOP
    D -->|No| E["Registry validates and runs the tool"]
    E --> F["Record the call and add the result to the conversation"]
    F --> G{"Does the tool need the user?"}
    G -->|Yes| ASK["Stop: needs_input"]
    G -->|No| N{"More calls in this reply?"}
    W --> N
    N -->|Yes| D
    N -->|No| A
    C -->|No| T{"Tool call written as text?"}
    T -->|First time| R["Ask for native tool calls"]
    R --> A
    T -->|Again| FAIL
    T -->|No| S{"Current candidate valid and saved?"}
    S -->|Yes| OK["Stop: succeeded"]
    S -->|No, first time| M["Remind the model of the goal"]
    M --> A
    S -->|No, again| FAIL
```

**After the loop.** If a valid Dockerfile was saved, the status becomes
`succeeded` even when a limit was reached afterwards. `build_report()` then
creates the final report from the state.

| Status | Cause |
| --- | --- |
| `succeeded` | The current candidate passed validation and was saved |
| `failed` | Ollama failed, or the model gave up or kept writing tool calls as text |
| `stopped` | The step, time or repetition limit was reached |
| `needs_input` | Only the user can solve the problem |

**Limits**

| Limit | Default | Option |
| --- | --- | --- |
| Model steps | 15 | `--max-iterations` |
| Run time | 15 minutes | `--max-minutes` |
| Wait for one model reply | 600 seconds | `--llm-timeout` |
| Context window | 8,192 tokens | `--context-size` |

**Repetition guard.** The loop builds a key from the tool name, its arguments
(without `reason`) and a fingerprint of the state. A repeated key means that
nothing has changed since the same call. The first repeat in a run gives a
warning; any second repeat stops the run.

**Typical successful run.** The model chooses this order; the code does not
enforce it as a sequence.

```mermaid
sequenceDiagram
    actor User
    participant CLI
    participant Agent as Agent loop
    participant LLM as Ollama
    participant Tools as Registry and tools
    participant Docker

    User->>CLI: dockerpilot generate
    CLI->>LLM: Check version, model and tool support
    CLI->>Agent: run_agent()
    Agent->>LLM: Conversation and tool schemas
    LLM-->>Agent: analyze_project
    Agent->>Tools: Validate arguments and run
    Tools-->>Agent: Stacks, facts and evidence
    Agent->>LLM: Conversation with the result
    LLM-->>Agent: generate_dockerfile
    Agent->>Tools: Run
    Tools->>LLM: Facts and JSON schema
    LLM-->>Tools: Dockerfile as JSON
    Tools-->>Agent: Candidate version 1
    Agent->>LLM: Conversation with the result
    LLM-->>Agent: validate_dockerfile
    Agent->>Tools: Run
    opt Docker is available
        Tools->>Docker: docker build --check
        Docker-->>Tools: Lint result
    end
    opt No check failed and the user approved a build
        Tools->>Docker: docker buildx build
        Docker-->>Tools: Build result
    end
    Tools-->>Agent: Check results
    Note over Agent,Tools: If a check fails, the model can generate and validate a new version
    Agent->>LLM: Conversation with the result
    LLM-->>Agent: save_dockerfile
    Agent->>Tools: Run
    Tools-->>Agent: Saved path
    Agent->>LLM: Conversation with the result
    LLM-->>Agent: Closing text
    Agent-->>CLI: Final report
    CLI-->>User: Report and exit code
```

## 6. Data Flow

```mermaid
flowchart LR
    P[/"Project folder"/] -->|"names and sizes"| S["ProjectScan"]
    P -->|"allowlisted manifests"| A["ProjectAnalysis"]
    S --> A
    U["User options"] --> K["Chosen stack"]
    A --> K
    K -->|"cleaned facts"| G["Generator model"]
    G --> D["DockerfileCandidate"]
    D --> V["ValidationResult"]
    K --> V
    V -->|"failed checks"| G
    D -->|"only if valid"| F[("Saved Dockerfile")]
```

1. **Scan.** `scan_project` records the names and sizes of relevant files. It
   looks at up to 5,000 files, six folder levels deep.
2. **Analysis.** `analyze_project` groups files into stacks: one per language per
   folder. It reads manifests for dependencies, versions, scripts, ports and
   start commands, and keeps the evidence for its conclusions.
3. **Stack choice.** `target_stack()` takes the only stack or the one given with
   `--stack`, then applies `--start-command` and `--port`. With several stacks
   and no `--stack`, the run stops as `needs_input`.
4. **Generation.** The generator gets the facts as JSON. Later versions also get
   the previous Dockerfile, its failed checks and its build errors.
5. **Validation.** The result is linked to the candidate's version number. A new
   version always needs its own validation.
6. **Saving.** Only the current, valid candidate can be written.

`generate_dockerfile` and `validate_dockerfile` call `ensure_analysis()`, which
scans and analyzes the project if no earlier tool did. The model can therefore
skip those two tools safely.

## 7. Tools and Integrations

### Tools

**Status: implemented.** Each tool is a `Tool` object with a name, a description,
a Pydantic argument model and a function. The registry generates the JSON
schemas sent to the model from the argument models.

| Tool | Responsibility | Preconditions | State it changes |
| --- | --- | --- | --- |
| [`scan_project`](../../dockerpilot/tools/scanner.py) | List relevant files | None | `scan` |
| [`analyze_project`](../../dockerpilot/tools/analyzer.py) | Find stacks and facts | None; scans if needed | `scan`, `analysis` |
| [`generate_dockerfile`](../../dockerpilot/tools/generator.py) | Write a new candidate | One chosen stack with a known start command | `candidate`; `scan` and `analysis` if missing |
| [`validate_dockerfile`](../../dockerpilot/tools/validator.py) | Run checks, lint and an approved build | A candidate | `validations`, `builds`, `build_approved` |
| [`get_build_errors`](../../dockerpilot/tools/diagnostics.py) | Return relevant error lines | A failed build or failed Docker lint | None |
| [`optimize_dockerfile`](../../dockerpilot/tools/optimizer.py) | Suggest improvements | A candidate | `suggestions` |
| [`save_dockerfile`](../../dockerpilot/tools/saver.py) | Write the Dockerfile | A valid current candidate | `saved_path`, `saved_version` |

Every tool accepts an optional `reason`. Only `generate_dockerfile` has another
argument, `feedback`. Unknown arguments are rejected.

`optimize_dockerfile` keeps two kinds of suggestion apart: issues from fixed
rules and recommendations from the model. If the model cannot answer, the tool
still returns the rule issues. It never changes the Dockerfile.

### Ollama

| Endpoint | Use |
| --- | --- |
| `GET /api/version` | Check that Ollama answers |
| `POST /api/show` | Check that the model is installed and supports tools |
| `POST /api/chat` | Agent, generator and optimizer requests, without streaming |

The address is `http://localhost:11434` unless `DOCKERPILOT_OLLAMA_URL` is set.
If it points to another machine, project facts are sent to that machine.

### Docker

**Status: implemented and optional.** Without Docker, both Docker checks are
reported as skipped, and a Dockerfile can still pass validation.

| Command | Purpose |
| --- | --- |
| `docker version` | Check that the daemon answers |
| `docker build --check` | Lint with an empty build context; no project files are sent |
| `docker buildx build --help` | Check for resource-limit support |
| `docker buildx build` | Run the approved build with the project as its context |
| `docker image rm` | Remove the test image |

There are no other external integrations.

## 8. Database and Storage Architecture

**There is no database, cache or vector store.** All working data lives in one
`AgentState` object and is lost when the process ends.

| Data | Location | Lifetime |
| --- | --- | --- |
| Conversation, scan, analysis, candidate, checks, builds | `AgentState` in memory | One run |
| Saved Dockerfile | Inside the project; `Dockerfile` unless `--output` is set | Permanent |
| Tool-call log | Path given with `--log` | Permanent, optional |
| Dockerfile copies for Docker | System temporary folder | Removed after each Docker command |
| Test image | Docker | Removed after the build |

The state keeps only the current candidate's content. Earlier versions leave
their validation and build results, but their text remains only in the
conversation.

The Dockerfile is written to a temporary file in the target folder and then
swapped in with `os.replace`, so a half-written Dockerfile is never left behind.

## 9. Security and Validation

![Security architecture](security-architecture.svg)

The numbers in the diagram group the controls; they are not a strict sequence.
File checks run inside the tools, after the registry has accepted the call.

### Trust boundaries

| Source | Risk | Controls |
| --- | --- | --- |
| Project files | Secrets, prompt injection, symlink escapes | Name-only scan, one guarded reader, cleaned facts, "data, not instructions" prompts |
| Model output | Invented facts, bad arguments, unsafe content | Pydantic validation, evidence checks, no shell access, no path or approval arguments |
| Docker build | Runs the project's install scripts with network access | User approval, resource limits, timeout, image removal |

### File access

`read_project_file()` in
[utils/filesystem.py](../../dockerpilot/utils/filesystem.py) is the only function
that reads project files. It refuses:

- names outside a fixed allowlist, and names that look sensitive;
- absolute paths and paths containing `..`;
- symlinks and Windows junctions anywhere in the path;
- files larger than 1 MB.

Files such as `.env*`, private keys and `.npmrc` are counted but never opened,
and their names are not reported.

### Dockerfile validation

| Check | Fails when |
| --- | --- |
| `structure` | Instructions are unknown, `FROM` is missing or misplaced, or there is no final command |
| `copy_sources` | A source is missing, sensitive or outside the build context |
| `start_command` | The command does not match evidence |
| `ports` | A port in `EXPOSE`, `CMD`, `ENTRYPOINT` or `ENV` has no evidence |
| `no_secrets` | `ENV` or `ARG` gives a value to a secret-looking name |
| `env_files` | Never; it warns when `.env` files could reach the image |
| `docker_build_check` | Docker's lint reports a problem |
| `build` | An approved build fails or times out |

A skipped check or a warning does not block validation. The real build is
considered only when Docker is available and no earlier check has failed.

### Build controls

- Docker gets fixed argument lists through `subprocess` with `shell=False`.
- Builds use a 2 GB memory limit and two CPUs when Docker supports
  `--resource`. Otherwise the user must accept an unlimited build at the prompt;
  in a non-interactive run the build is skipped.
- A timeout, 10 minutes for builds, stops Docker and its child processes.
- The image is never run or pushed.

### Output protection

`redact_secrets()` removes common secret patterns and URL credentials from build
output, extracted facts and the log. `safe_text()` escapes text before Rich
prints it. Redaction is pattern-based, so it cannot guarantee that every secret
is found.

## 10. Error Handling and Observability

### Error handling

| Problem | Where it is handled | Result |
| --- | --- | --- |
| Bad folder, output path or Ollama setup | CLI | One error line, often with a fix, and exit code 1 |
| Unknown tool or bad arguments | Registry | Failed result returned to the model |
| Expected tool failure (`ToolError`) | Registry | Failed result; the run stops if only the user can help |
| Unexpected exception in a tool | Registry | Redacted failed result returned to the model |
| Ollama fails during an agent step | Loop | Run ends as `failed`; there is no retry |
| Ollama fails during generation | Generator | Failed result returned to the model |
| Ollama fails during optimization | Optimizer | Rule issues are still returned |
| Ctrl+C | CLI | Exit code 130 |

`generate` exits with code 0 only when a validated Dockerfile was saved.

### Observability

**Status: partial.**

- **Live progress.** The loop sends `AgentEvent` objects, which the CLI prints.
- **Tool history.** Each executed call is stored with its iteration, tool name,
  cleaned arguments, outcome, summary and duration.
- **Log file.** `--log` writes this history as JSON lines.

The log is written after the loop ends, so an interrupted run leaves no log.
Calls blocked by the repetition guard are shown on screen but not logged. The
code does not use Python's `logging` module, tracing or token counts.

## 11. Human-in-the-Loop Mechanisms

**Status: implemented.** The model cannot give any of these approvals.

| Decision | How the user decides | Without approval |
| --- | --- | --- |
| Run a real build | `--build`, or yes at the prompt; asked once per run | Build skipped |
| Build without resource limits | Yes at the prompt; `--build` alone is not enough | Build skipped |
| Overwrite an existing file | `--force`, or yes at the prompt | Run stops as `needs_input` |
| Choose between several stacks | `--stack` | Run stops as `needs_input` |
| Supply an unknown start command | `--start-command` | Run stops as `needs_input` |

Prompts appear only in an interactive terminal, and their default answer is no.
A new file is saved without a final prompt, because running `generate` is
already a request to write it.

A `needs_input` run cannot be resumed. The user runs the command again with the
missing option.

## 12. Evaluation and Performance

**Model evaluation: not implemented.** There is no benchmark, quality score or
model comparison in the repository.

**Run metrics: partial.** The report shows model steps, tool calls, failed calls
and total time. The log adds the duration of each tool call. Results are not
collected across runs.

**Automated tests: implemented.** The suite covers the loop, client, registry,
tools, security rules, CLI and complete agent runs. Ollama and Docker are
replaced by fakes, so the tests check the program's logic, not a real model's
quality.

| Code tested on 2026-12-24 (Windows) | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| Commit `5e77243` | 204 | 0 | 4 |
| Working tree with the uncommitted default-model change | 201 | 3 | 4 |

The three failures expect `qwen3:8b` as the default model; see
[section 13](#13-current-limitations).

**Performance characteristics**

- Model time is likely to dominate a run. The README reports from 30 seconds to
  a few minutes per step on a laptop GPU.
- One iteration can contain several model requests, because the generator and
  optimizer make their own.
- The whole conversation is sent at every step, so requests grow during a run.

## 13. Current Limitations

### Configuration mismatch

The committed default model is `qwen3:8b`, which the README and tests also use.
The working tree has an uncommitted change to `qwen2.5:0.5b` in
[llm/ollama.py](../../dockerpilot/llm/ollama.py). Until this is settled, pass
`--model` explicitly.

### Agent behaviour

- **The time limit is soft.** It is checked between iterations. A model request
  already in progress can run past it.
- **Identical retries are blocked.** When the generator returns invalid JSON, its
  message asks the model to call the tool again. If the analysis already exists,
  the same call counts as a repeat, so the model must change the feedback.
- **User overrides are missing from the analysis result.** `--stack`,
  `--start-command` and `--port` reach the generator and validator, but
  `analyze_project` does not show them to the agent.
- **High-priority issues do not block saving.** The prompt asks the agent to fix
  them, but `save_dockerfile` checks only validation.
- **No tool can create `.dockerignore`.** The optimizer can report a missing file
  as a high-priority issue that the agent cannot fix.
- **Suggestions can be out of date.** They are not cleared when a new candidate
  is written, so the report may list an issue that is already fixed.
- **Long runs can lose context.** The conversation is never shortened. The README
  warns that Ollama drops the oldest messages when the window is full.

### Validation

- Passing without Docker means that only DockerPilot's own checks ran.
- Start commands are matched by key words, not by the full command. For Maven
  projects, any `java -jar` command matches.
- `no_secrets` checks `ENV` and `ARG`, not `RUN`.
- `copy_sources` ignores `.dockerignore` and does not check paths inside build
  stages.
- Folder names are sent to the model without the cleaning applied to manifest
  values.

### Scope

- Only Python, Node.js, Java and Go are supported.
- Gradle projects need `--start-command`, or a `Procfile` with a web process.
- The README states that build resource limits were not verified on a real build.

## 14. Future Architectural Improvements

**None of these are implemented.** The repository contains no roadmap. These are
recommendations based on the limitations above, in suggested order.

| Improvement | Problem it solves |
| --- | --- |
| Settle the default model across code, README and tests | Conflicting defaults and three failing tests |
| Allow a retry after a failed generation | Identical retries are blocked |
| Show user overrides to the agent | The agent plans without information the user gave |
| Link suggestions to a candidate version | Reports can show fixed issues |
| Generate `.dockerignore`, with approval | A high-priority issue has no available fix |
| Write the log during the run | Interrupted runs leave no record |
| Shorten or summarize old messages | Long runs can lose context |
| Limit each model request to the time remaining | Runs can pass the time limit |
| Add a benchmark of sample projects and models | Model quality is not measured |
| Record token counts | Context use is not visible |
| Run the tests automatically on each change | The repository has no CI configuration |
