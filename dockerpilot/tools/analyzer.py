"""Turn a project scan into stacks: one per language per folder.

The analyzer never picks a main stack. When the evidence is missing or
contradicts itself, it says "unknown" and explains why in a note.
"""

import posixpath
from typing import Any

from dockerpilot.schemas.agent import ToolResult
from dockerpilot.schemas.project import EntryPoint, Evidence, Language, ProjectAnalysis, ProjectScan, Stack
from dockerpilot.tools.scanner import (
    DOCKER_FILES,
    GO_FILES,
    JAVA_FILES,
    NODE_FILES,
    PYTHON_FILES,
    scan_project,
)
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext

MANIFESTS: dict[Language, frozenset[str]] = {
    "python": PYTHON_FILES,
    "node": NODE_FILES,
    "java": JAVA_FILES,
    "go": GO_FILES,
}

ENTRY_EXTENSIONS: dict[str, Language] = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".ts": "node",
    ".go": "go",
}

PYTHON_LOCKFILES = {"poetry.lock": "poetry", "uv.lock": "uv", "Pipfile.lock": "pipenv"}
NODE_LOCKFILES = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "yarn.lock": "yarn",
    "pnpm-lock.yaml": "pnpm",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}

LANGUAGE_NAMES: dict[Language, str] = {"python": "Python", "node": "Node.js", "java": "Java", "go": "Go"}


def folder_of(path: str) -> str:
    """Return the folder part of a project path, with '.' for the root."""
    return posixpath.dirname(path) or "."


def name_of(path: str) -> str:
    """Return the file name part of a project path."""
    return posixpath.basename(path)


def _ancestors(folder: str) -> list[str]:
    """Return folder, its parent, and so on up to '.'."""
    result = []
    while folder not in ("", "."):
        result.append(folder)
        folder = posixpath.dirname(folder)
    result.append(".")
    return result


def _language_of_manifest(name: str) -> Language | None:
    for language, names in MANIFESTS.items():
        if name in names:
            return language
    return None


def _manifest_detail(language: Language, name: str) -> str:
    if name in PYTHON_LOCKFILES or name in NODE_LOCKFILES or name in ("go.sum",):
        return f"{LANGUAGE_NAMES[language]} lockfile"
    if name in (".python-version", ".nvmrc", ".node-version"):
        return f"{LANGUAGE_NAMES[language]} version file"
    if name in ("mvnw", "gradlew"):
        return "Java build tool wrapper script"
    return f"{LANGUAGE_NAMES[language]} project manifest"


def _choose_from_lockfiles(stack: Stack, names: dict[str, str], lockfiles: dict[str, str]) -> bool:
    """Set the package manager from lockfiles. Return True if lockfiles decided it.

    names maps file name to project path for the files in this stack.
    """
    found = {name: manager for name, manager in lockfiles.items() if name in names}
    managers = sorted(set(found.values()))
    if len(managers) > 1:
        stack.package_manager = "unknown"
        stack.notes.append("Conflicting lockfiles: " + ", ".join(sorted(found)) + ".")
        return True
    if managers:
        stack.package_manager = managers[0]
        stack.package_manager_evidence = [
            Evidence(file=names[name], detail=f"{name} is the {manager} lockfile") for name, manager in found.items()
        ]
        return True
    return False


def _detect_package_manager(stack: Stack, names: dict[str, str]) -> None:
    """Fill in the package manager from the file names of one stack."""
    if stack.language == "python":
        if _choose_from_lockfiles(stack, names, PYTHON_LOCKFILES):
            return
        for name, manager in (("Pipfile", "pipenv"), ("requirements.txt", "pip"), ("setup.py", "pip"), ("setup.cfg", "pip")):
            if name in names:
                stack.package_manager = manager
                stack.package_manager_evidence = [Evidence(file=names[name], detail=f"{name} is installed with {manager}")]
                return
        if "pyproject.toml" in names:
            stack.notes.append("pyproject.toml without a lockfile: the build tool is not certain.")
        else:
            stack.notes.append("No Python dependency manifest was found.")

    elif stack.language == "node":
        if _choose_from_lockfiles(stack, names, NODE_LOCKFILES):
            return
        if "package.json" in names:
            stack.notes.append("No lockfile: the package manager is not certain.")
        else:
            stack.notes.append("No package.json was found.")

    elif stack.language == "java":
        maven = "pom.xml" in names or "mvnw" in names
        gradle_files = sorted(n for n in names if n.startswith(("build.gradle", "settings.gradle")) or n == "gradlew")
        if maven and gradle_files:
            stack.notes.append("Both Maven and Gradle build files were found.")
        elif maven:
            stack.package_manager = "maven"
            file = "pom.xml" if "pom.xml" in names else "mvnw"
            stack.package_manager_evidence = [Evidence(file=names[file], detail=f"{file} is a Maven build file")]
        elif gradle_files:
            stack.package_manager = "gradle"
            stack.package_manager_evidence = [
                Evidence(file=names[n], detail=f"{n} is a Gradle build file") for n in gradle_files
            ]

    elif stack.language == "go":
        if "go.mod" in names:
            stack.package_manager = "go modules"
            stack.package_manager_evidence = [Evidence(file=names["go.mod"], detail="go.mod defines a Go module")]
        else:
            stack.notes.append("No go.mod was found.")


def _entry_detail(language: Language, name: str) -> str:
    if name == "manage.py":
        return "manage.py is the file name Django projects use"
    if name == "__main__.py":
        return "__main__.py runs when the folder is run as a package"
    return f"{name} is a common {LANGUAGE_NAMES[language]} entry point file name"


def analyze_project(scan: ProjectScan) -> ProjectAnalysis:
    """Group the scanned files into stacks, one per language per folder."""
    stacks: dict[tuple[str, Language], Stack] = {}
    names_by_stack: dict[tuple[str, Language], dict[str, str]] = {}
    analysis = ProjectAnalysis()

    entry_files = []
    for file in sorted(scan.files, key=lambda f: f.path):
        name = name_of(file.path)
        if name in DOCKER_FILES:
            analysis.docker_files.append(file.path)
            continue
        if name == "README.md":
            analysis.readme_files.append(file.path)
            continue
        language = _language_of_manifest(name)
        if language is None:
            entry_files.append(file.path)
            continue
        key = (folder_of(file.path), language)
        if key not in stacks:
            stacks[key] = Stack(folder=key[0], language=language)
            names_by_stack[key] = {}
        stacks[key].evidence.append(Evidence(file=file.path, detail=_manifest_detail(language, name)))
        names_by_stack[key][name] = file.path

    for key, stack in stacks.items():
        _detect_package_manager(stack, names_by_stack[key])

    # An entry point belongs to the nearest folder above it with a stack of
    # the same language. Without one, it starts a stack of its own.
    for path in entry_files:
        name = name_of(path)
        language = ENTRY_EXTENSIONS.get(posixpath.splitext(name)[1])
        if language is None:
            continue
        owner = next(
            (stacks[(folder, language)] for folder in _ancestors(folder_of(path)) if (folder, language) in stacks),
            None,
        )
        if owner is None:
            owner = Stack(folder=folder_of(path), language=language)
            owner.notes.append(f"No {LANGUAGE_NAMES[language]} manifest was found: dependencies are unknown.")
            stacks[(owner.folder, language)] = owner
        owner.entry_points.append(EntryPoint(path=path, evidence=_entry_detail(language, name)))

    analysis.stacks = sorted(stacks.values(), key=lambda s: (s.folder, s.language))
    if not analysis.stacks:
        analysis.notes.append("No Python, Node.js, Java or Go project files were found.")
    elif len(analysis.stacks) > 1:
        analysis.notes.append(f"{len(analysis.stacks)} stacks were found. dockerpilot does not pick one for you.")
    if scan.truncated:
        analysis.notes.append("The scan is incomplete: " + "; ".join(scan.truncation_reasons) + ".")
    return analysis


# The analyze_project tool the agent calls.


class AnalyzeArgs(ToolArgs):
    """analyze_project takes no arguments besides the reason."""


def stack_for_model(stack: Stack) -> dict[str, Any]:
    """The facts about one stack that the model may see."""
    return {
        "folder": stack.folder,
        "language": stack.language,
        "package_manager": stack.package_manager,
        "entry_points": [entry.path for entry in stack.entry_points],
        "notes": stack.notes,
    }


def run_analyze_tool(args: AnalyzeArgs, context: ToolContext) -> ToolResult:
    state = context.state
    if state.scan is None:
        state.scan = scan_project(context.settings.project_root)
    analysis = analyze_project(state.scan)
    state.analysis = analysis
    if analysis.stacks:
        summary = f"Found {len(analysis.stacks)} stack(s): " + ", ".join(s.label for s in analysis.stacks)
    else:
        summary = "No supported stack was found"
    return ToolResult(
        ok=True,
        summary=summary,
        data={
            "stacks": [stack_for_model(stack) for stack in analysis.stacks],
            "docker_files": analysis.docker_files,
            "notes": analysis.notes,
        },
    )


ANALYZE_TOOL = Tool(
    name="analyze_project",
    description=(
        "Find the project's stacks (one per language per folder) with package manager and "
        "entry points. Scans the project first if needed."
    ),
    args_model=AnalyzeArgs,
    run=run_analyze_tool,
)
