from pathlib import Path

from conftest import WriteFiles

from dockerpilot.tools.analyzer import analyze_project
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
