# dockerpilot

dockerpilot is a local-first command-line tool that writes a Dockerfile for your
project with an AI agent running on your own machine through
[Ollama](https://ollama.com). The agent inspects the project, writes a
Dockerfile, validates it, fixes its own mistakes, suggests improvements and
saves the result. Nothing leaves your computer.

It understands Python, Node.js, Java (Maven and Gradle) and Go projects.

## Install

You need Python 3.11 or later and Ollama.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     Linux and macOS: source .venv/bin/activate
pip install -e ".[dev]"

ollama pull qwen3:4b
```

Docker is optional. Without it, the Docker checks are reported as skipped.

## Commands

```bash
dockerpilot version                 # print the version
dockerpilot analyze [PATH]          # show the stacks found, without the AI model
dockerpilot generate [PATH]         # run the agent and save a Dockerfile
python -m dockerpilot ...           # the same, without the installed script
```

Useful `generate` options:

| Option | Meaning |
| --- | --- |
| `--model NAME` | Ollama model, default `qwen3:4b`. It must support tool calling. |
| `--output PATH` | Where to save, inside the project. Default `Dockerfile`. |
| `--force` | Overwrite the output file if it exists. Otherwise you are asked, or nothing is written. |
| `--build` | Also run a real `docker build`. See "Builds" below. |
| `--stack FOLDER[:LANGUAGE]` | Which stack to containerize when the project has several. |
| `--start-command "..."` | How to start the program, when the project files don't say. |
| `--port N` | A port the program listens on. Repeat for more. |
| `--max-iterations N` | Most model steps, default 15. |
| `--max-minutes N` | Longest run, default 15. |
| `--llm-timeout S` | Seconds to wait for one model answer, default 600. |
| `--context-size N` | Model context window in tokens, default 8192. |
| `--gpu-layers N` | Layers on the GPU. Lower it if Ollama runs out of GPU memory. |
| `--think` | Let thinking models think (better answers, much slower). |
| `--log FILE` | Write the tool-call log as JSON lines. |

Ollama's address is `http://localhost:11434`. Set `DOCKERPILOT_OLLAMA_URL`
to use another one.

The exit code is 0 when a validated Dockerfile was saved, and 1 otherwise.

## How the agent works

`dockerpilot generate` is a real agent: the model chooses every step. There is
no fixed sequence in the code.

1. The model gets a system prompt, the goal, and a list of tools described as
   JSON schemas. The schemas are generated from the tools' Pydantic argument
   models (`tools/registry.py`).
2. Each step, the loop (`agent/loop.py`) sends the conversation to Ollama's
   `/api/chat` with native tool calling, and reads the tool call the model chose.
3. The loop checks the tool name and the arguments, runs the tool, and adds the
   result to the conversation as a `tool` message. An unknown tool, bad
   arguments or a tool error also goes back as a result, so the model can recover.
4. Tools update the agent's state (`agent/state.py`): the scan, the analysis,
   the current Dockerfile candidate, validation and build results, suggestions,
   and what was saved.
5. This repeats until the model stops calling tools, a limit is reached, or a
   tool says only the user can solve the problem (for example a missing start
   command).

The tools:

| Tool | What it does |
| --- | --- |
| `scan_project` | Lists relevant files by name and size. Opens nothing. |
| `analyze_project` | Finds stacks (one per language per folder) and reads facts from allowlisted manifests. |
| `generate_dockerfile` | Asks the model for a Dockerfile as structured JSON, from facts only. Accepts feedback for a corrected version. |
| `validate_dockerfile` | Runs our checks, `docker build --check` if Docker is available, and an approved build. |
| `get_build_errors` | Returns the relevant lines of a failed build. |
| `optimize_dockerfile` | Suggestions, with rule issues and model recommendations kept apart. |
| `save_dockerfile` | Saves the current candidate, only if it passed validation. |

Limits keep the agent from running forever. It stops after `--max-iterations`
model steps or `--max-minutes`. If the model makes the same call with the same
arguments while nothing changed, it is warned once, and the run stops if it
does it again. If the model writes a tool call as text instead of calling the
tool, the text is not run. The model is told once to use native tool calls, and
the run stops if it does it again.

The final report is built from the state, never from what the model says. The
run counts as succeeded only when the current Dockerfile passed validation and
was saved.

## Architecture

![DockerPilot system architecture](docs/architecture/system-architecture.png)

- [Agent execution workflow](docs/architecture/agent-workflow.png): how one task
  runs, from start to end.
- [Security architecture](docs/architecture/security-architecture.png): how
  unsafe or unauthorized actions are prevented.
- [Architecture document](docs/architecture/architecture.md): the full details.

## Security rules

- **Files are untrusted.** The scanner looks at names and sizes only. The
  analyzer opens only allowlisted manifests (`requirements.txt`,
  `pyproject.toml`, `package.json`, `go.mod`, `pom.xml`, Gradle files, version
  files, `Procfile`, `Dockerfile`, `.dockerignore`), through one reader
  (`utils/filesystem.py`). The reader refuses sensitive files, symlinks, paths
  outside the project, and files over 1 MB.
- **Facts, not files.** The model gets extracted facts: dependency names,
  scripts, versions, ports and start commands. It never gets raw files.
  Free-text fields such as `description` are never extracted. Values are
  shortened and cleaned, and credentials are removed from URLs.
- **Secrets are only counted.** `.env*`, keys, `.npmrc`, `.pypirc`, `.netrc`,
  `gradle.properties` and similar files are never opened, and their names are
  never reported. Only their count is.
- **No invention.** Start commands and ports must be backed by evidence: a
  script, a `Procfile`, a console script, an entry file, an existing `EXPOSE`,
  or your `--start-command` and `--port`. The validator fails any `CMD` or
  `EXPOSE` without evidence. If there is no evidence for a start command at
  all, the agent stops and asks you for one.
- **Builds need your approval.** See below.
- **Saving needs your approval.** You choose the path with `--output`; the
  model can't choose it. The path must be inside the project and must not go
  through a symlink. An existing file is overwritten only with `--force` or
  your yes. Files are written atomically.
- **The log is clean.** The tool-call log (`--log`) holds tool names, shortened
  and redacted arguments, and one-line results. It never holds file contents or
  the Dockerfile.
- **Output is escaped.** File names and model text are escaped before Rich
  prints them, so they cannot inject markup or terminal control codes.

## Builds

Validation always runs our own checks. If Docker is running, it also runs
`docker build --check` with an empty build context, so no project files are
sent. If Docker isn't available, that check is reported as **skipped**, never
as passed.

A real build runs only if you pass `--build`, or answer yes when asked (only in
an interactive terminal). The model can never approve one. **A build runs the
project's own install scripts** (for example `pip install` or `npm install`),
with network access. Only build projects you trust.

When a build runs, dockerpilot:

- uses fixed argument lists, never a shell, and never a command from the model;
- limits memory and CPU with `docker buildx build --resource` (or asks you
  first if your Docker can't);
- writes the candidate to a temporary folder outside the project;
- stops docker and its child processes on timeout (10 minutes);
- never runs or pushes the image, and removes it afterwards;
- warns you if the project has `.env` files that `.dockerignore` doesn't exclude.

## Development

```bash
pytest
```

The tests need no Ollama, Docker or network. Ollama is replaced by
`httpx.MockTransport` with scripted replies (`tests/conftest.py`), and Docker
by a fake runner. Symlink tests are skipped where the system refuses to create
symlinks (Windows without developer mode); a Windows junction test covers the
same rule there.

## Known limitations

- Local models are slow. On a laptop GPU, one step can take 30 seconds to a few
  minutes, and a full run can approach the 15-minute limit. Raise
  `--max-minutes` if needed.
- Small models make mistakes. They may invent start commands or ports; the
  validator catches these, but the agent might not fix them within the limits.
- The model's recommendations are labelled as such because they can be wrong
  (in testing, qwen3:8b claimed python:3.12-bookworm is smaller than -slim).
  The rule issues are deterministic; the model's ideas are only ideas.
- The whole conversation is resent every step. A long run can outgrow the
  8192-token context window, and Ollama then silently drops the oldest
  messages. Raise `--context-size` if a run goes off track late.
- Only Python, Node.js, Java and Go are supported. Monorepos with several
  stacks need `--stack`.
- Start commands come only from evidence. A FastAPI or Django project without a
  `Procfile`, console script or runnable entry file needs `--start-command`.
  `python main.py` is offered when `main.py` exists, but it only works if the
  file starts the server itself.
- The Gradle output jar name is not known, so Gradle projects need
  `--start-command`.
- Our checks don't read `.dockerignore` when checking `COPY` sources, and they
  don't check paths inside a build stage.
- `docker build --check` fails validation on any Docker lint warning.
- Resource limits with `--resource` depend on your Docker build driver. They
  were not verified here on a real build.
- A build timeout stops the docker client and its children. BuildKit then
  cancels the build in the daemon.
