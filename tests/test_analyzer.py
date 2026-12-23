from pathlib import Path

import pytest
from conftest import WriteFiles

from dockerpilot.schemas.agent import AgentSettings
from dockerpilot.tools.analyzer import analyze_project, choose_stack, target_stack
from dockerpilot.tools.registry import ToolError
from dockerpilot.tools.scanner import scan_project


def analyze(root: Path):
    return analyze_project(scan_project(root))


def test_python_with_requirements_uses_pip(write_files: WriteFiles) -> None:
    root = write_files({"requirements.txt": "fastapi", "main.py": ""})

    [stack] = analyze(root).stacks

    assert (stack.folder, stack.language, stack.package_manager) == (".", "python", "pip")
    assert [entry.path for entry in stack.entry_points] == ["main.py"]
    assert stack.package_manager_evidence[0].file == "requirements.txt"


def test_one_stack_per_language_per_folder(write_files: WriteFiles) -> None:
    root = write_files(
        {
            "api/requirements.txt": "",
            "api/app.py": "",
            "web/package.json": "{}",
            "web/package-lock.json": "{}",
            "web/server.js": "",
        }
    )

    stacks = analyze(root).stacks

    assert [(s.folder, s.language, s.package_manager) for s in stacks] == [
        ("api", "python", "pip"),
        ("web", "node", "npm"),
    ]
    assert [e.path for e in stacks[1].entry_points] == ["web/server.js"]


def test_conflicting_lockfiles_give_unknown(write_files: WriteFiles) -> None:
    root = write_files({"package.json": "{}", "package-lock.json": "{}", "yarn.lock": ""})

    [stack] = analyze(root).stacks

    assert stack.package_manager == "unknown"
    assert "Conflicting lockfiles" in stack.notes[0]


def test_node_without_lockfile_is_unknown(write_files: WriteFiles) -> None:
    root = write_files({"package.json": "{}"})

    [stack] = analyze(root).stacks

    assert stack.package_manager == "unknown"


def test_maven_and_gradle_together_give_unknown(write_files: WriteFiles) -> None:
    root = write_files({"pom.xml": "", "build.gradle": ""})

    [stack] = analyze(root).stacks

    assert stack.package_manager == "unknown"


def test_gradle_settings_file_counts_as_gradle(write_files: WriteFiles) -> None:
    root = write_files({"settings.gradle.kts": "", "build.gradle.kts": ""})

    [stack] = analyze(root).stacks

    assert stack.package_manager == "gradle"


def test_go_entry_point_in_subfolder_belongs_to_module(write_files: WriteFiles) -> None:
    root = write_files({"go.mod": "module example.com/app", "cmd/server/main.go": ""})

    [stack] = analyze(root).stacks

    assert stack.package_manager == "go modules"
    assert [e.path for e in stack.entry_points] == ["cmd/server/main.go"]


def test_entry_point_without_manifest_is_its_own_stack(write_files: WriteFiles) -> None:
    root = write_files({"tools/app.py": ""})

    [stack] = analyze(root).stacks

    assert (stack.folder, stack.package_manager) == ("tools", "unknown")
    assert "dependencies are unknown" in stack.notes[0]


def test_no_main_stack_is_chosen(write_files: WriteFiles) -> None:
    root = write_files({"requirements.txt": "", "package.json": "{}"})

    analysis = analyze(root)

    assert len(analysis.stacks) == 2
    assert any("does not pick one" in note for note in analysis.notes)


def test_empty_project_has_a_note(tmp_path: Path) -> None:
    analysis = analyze(tmp_path)

    assert analysis.stacks == []
    assert analysis.notes


def test_docker_files_are_listed_separately(write_files: WriteFiles) -> None:
    root = write_files({"Dockerfile": "FROM x", ".dockerignore": "", "go.mod": ""})

    analysis = analyze(root)

    assert analysis.docker_files == [".dockerignore", "Dockerfile"]


# Facts read from manifests (analyze_project with the root).


def analyze_with_facts(root: Path):
    return analyze_project(scan_project(root), root)


def test_python_facts_and_start_command(write_files: WriteFiles) -> None:
    root = write_files({"requirements.txt": "fastapi==0.115.0\nuvicorn\n", ".python-version": "3.12.4\n", "main.py": ""})

    [stack] = analyze_with_facts(root).stacks

    assert stack.framework == "fastapi"
    assert stack.language_version == "3.12.4"
    assert stack.language_version_evidence == ".python-version"
    assert [c.command for c in stack.start_commands] == [["python", "main.py"]]
    assert stack.ports == []  # no evidence for a port


def test_procfile_gives_start_command_and_port(write_files: WriteFiles) -> None:
    root = write_files({"requirements.txt": "flask\ngunicorn\n", "Procfile": "web: gunicorn app:app --bind 0.0.0.0:5000"})

    [stack] = analyze_with_facts(root).stacks

    assert stack.start_commands[0].command == ["gunicorn", "app:app", "--bind", "0.0.0.0:5000"]
    assert stack.start_commands[0].key_tokens == ["gunicorn", "app:app"]
    assert stack.ports == [5000]


def test_node_start_script_and_package_manager_field(write_files: WriteFiles) -> None:
    root = write_files(
        {"package.json": '{"scripts": {"start": "node server.js"}, "dependencies": {"express": "4"}, '
                         '"packageManager": "pnpm@9.0.0"}', "server.js": ""}
    )

    [stack] = analyze_with_facts(root).stacks

    assert stack.package_manager == "pnpm"
    assert stack.framework == "express"
    assert ["pnpm", "start"] in [c.command for c in stack.start_commands]


def test_lockfile_and_package_manager_field_disagree(write_files: WriteFiles) -> None:
    root = write_files({"package.json": '{"packageManager": "pnpm@9.0.0"}', "yarn.lock": ""})

    [stack] = analyze_with_facts(root).stacks

    assert stack.package_manager == "unknown"


def test_go_build_command(write_files: WriteFiles) -> None:
    root = write_files({"go.mod": "module x\n\ngo 1.22\n", "cmd/api/main.go": "package main"})

    [stack] = analyze_with_facts(root).stacks

    assert stack.language_version == "1.22"
    assert stack.start_commands[0].kind == "go_build"
    assert stack.start_commands[0].command[-1] == "./cmd/api"


def test_maven_jar_start_command(write_files: WriteFiles) -> None:
    root = write_files({"pom.xml": "<project><artifactId>demo</artifactId><version>2.1</version></project>"})

    [stack] = analyze_with_facts(root).stacks

    assert stack.start_commands[0].command == ["java", "-jar", "target/demo-2.1.jar"]


def test_existing_dockerfile_expose_is_port_evidence(write_files: WriteFiles) -> None:
    root = write_files({"package.json": "{}", "Dockerfile": "FROM node:20\nEXPOSE 3000\n"})

    [stack] = analyze_with_facts(root).stacks

    assert stack.ports == [3000]


def test_sensitive_file_is_never_read(write_files: WriteFiles, monkeypatch: pytest.MonkeyPatch) -> None:
    import dockerpilot.tools.analyzer as analyzer

    opened = []
    real_read = analyzer.read_project_file
    monkeypatch.setattr(analyzer, "read_project_file", lambda root, path: opened.append(path) or real_read(root, path))
    root = write_files({"requirements.txt": "flask", ".env": "SECRET=1", ".npmrc": "token", "package.json": "{}"})

    analyze_with_facts(root)

    assert sorted(opened) == ["package.json", "requirements.txt"]


def test_choose_stack_needs_the_user_when_there_are_several(write_files: WriteFiles) -> None:
    analysis = analyze_with_facts(write_files({"api/requirements.txt": "", "web/package.json": "{}"}))

    with pytest.raises(ToolError) as caught:
        choose_stack(analysis, None)
    assert caught.value.needs_user
    assert "--stack" in str(caught.value)
    assert choose_stack(analysis, "web").language == "node"
    assert choose_stack(analysis, "api:python").folder == "api"


def test_user_start_command_and_port_replace_guesses(write_files: WriteFiles, tmp_path: Path) -> None:
    analysis = analyze_with_facts(write_files({"requirements.txt": "fastapi", "main.py": ""}))
    settings = AgentSettings(project_root=tmp_path, start_command="uvicorn main:app --port 8000", ports=[8000])

    stack = target_stack(analysis, settings)

    assert [c.command for c in stack.start_commands] == [["uvicorn", "main:app", "--port", "8000"]]
    assert stack.ports == [8000]
