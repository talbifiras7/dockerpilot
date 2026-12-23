"""Read facts out of manifest text: dependencies, scripts, versions and ports.

Every function here takes text and returns small, cleaned facts. Values are
data from untrusted files: they are shortened, stripped of control characters
and secrets, and names must look like package names.
"""

import json
import re
import tomllib
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from typing import Any

from dockerpilot.utils.security import redact_secrets, redact_url_credentials

MAX_DEPENDENCIES = 60
MAX_SCRIPTS = 12
MAX_TEXT = 200

_PACKAGE_NAME = re.compile(r"^@?[A-Za-z0-9][A-Za-z0-9._\-/:]*(\[[A-Za-z0-9,._\-]+\])?")
_VERSION_SPEC = re.compile(r"^[A-Za-z0-9.*^~<>=!,\s\-+:]*$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_VERSION_NUMBER = re.compile(r"^v?(\d+(?:\.\d+){0,2})")


def clean_text(value: Any, limit: int = MAX_TEXT) -> str:
    """Return value as one short line without control characters or secrets."""
    text = _CONTROL.sub(" ", str(value))
    text = redact_secrets(" ".join(text.split()))
    return text if len(text) <= limit else text[:limit] + "..."


def clean_dependency(name: str, spec: str = "") -> str | None:
    """Return 'name spec' if the name looks like a package name, else None."""
    match = _PACKAGE_NAME.match(name.strip())
    if not match or match.group(0) != name.strip():
        return None
    spec = spec.strip()
    if spec and _VERSION_SPEC.match(spec) and len(spec) <= 40:
        return f"{match.group(0)} {spec}"
    return match.group(0)


def version_number(text: str) -> str | None:
    """Return the leading version number in text, such as 3.12 from '3.12.1\\n'."""
    match = _VERSION_NUMBER.match(text.strip())
    return match.group(1) if match else None


@dataclass
class ManifestFacts:
    """What one manifest says. Fields stay empty when the file says nothing."""

    dependencies: list[str] = field(default_factory=list)
    scripts: dict[str, str] = field(default_factory=dict)
    language_version: str | None = None
    package_manager: str | None = None
    console_scripts: list[str] = field(default_factory=list)
    main: str | None = None
    module: str | None = None
    artifact: str | None = None  # Java: the jar file name the build produces
    plugins: list[str] = field(default_factory=list)
    ports: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _limit(items: list[str]) -> list[str]:
    return items[:MAX_DEPENDENCIES]


def parse_requirements(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    for raw_line in text.splitlines():
        line = raw_line.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r", "--requirement", "-c", "--constraint")):
            facts.notes.append("requirements.txt includes another file: " + clean_text(line))
        elif line.startswith("-"):
            option = line.split()[0].split("=")[0]
            facts.notes.append(f"requirements.txt uses the pip option {clean_text(option, 40)}")
        elif "://" in line or line.startswith("git+"):
            facts.dependencies.append("direct URL dependency: " + clean_text(redact_url_credentials(line)))
        else:
            requirement = line.split(";", 1)[0]
            match = _PACKAGE_NAME.match(requirement)
            if match:
                cleaned = clean_dependency(match.group(0), requirement[match.end() :])
                if cleaned:
                    facts.dependencies.append(cleaned)
    facts.dependencies = _limit(facts.dependencies)
    return facts


def _requirement_strings(items: Any) -> list[str]:
    result = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, str):
            match = _PACKAGE_NAME.match(item.strip())
            if match:
                cleaned = clean_dependency(match.group(0), item.strip()[match.end() :].split(";", 1)[0])
                if cleaned:
                    result.append(cleaned)
    return result


def _table_dependencies(table: Any, skip: tuple[str, ...] = ()) -> list[str]:
    result = []
    if isinstance(table, dict):
        for name, value in table.items():
            if name in skip:
                continue
            spec = value if isinstance(value, str) else ""
            cleaned = clean_dependency(str(name), spec if spec != "*" else "")
            if cleaned:
                result.append(cleaned)
    return result


def parse_pyproject(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        facts.notes.append("pyproject.toml could not be parsed")
        return facts
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else None

    facts.dependencies = _requirement_strings(project.get("dependencies"))
    requires_python = project.get("requires-python")
    if isinstance(requires_python, str):
        facts.language_version = clean_text(requires_python, 30)
    scripts = project.get("scripts")
    if isinstance(scripts, dict):
        facts.console_scripts = [name for name in scripts if clean_dependency(str(name)) == name][:MAX_SCRIPTS]

    if poetry is not None:
        facts.package_manager = "poetry"
        facts.dependencies += _table_dependencies(poetry.get("dependencies"), skip=("python",))
        python = (poetry.get("dependencies") or {}).get("python") if isinstance(poetry.get("dependencies"), dict) else None
        if isinstance(python, str) and not facts.language_version:
            facts.language_version = clean_text(python, 30)
        poetry_scripts = poetry.get("scripts")
        if isinstance(poetry_scripts, dict):
            facts.console_scripts += [n for n in poetry_scripts if clean_dependency(str(n)) == n][:MAX_SCRIPTS]
    elif "uv" in tool:
        facts.package_manager = "uv"
    elif project:
        facts.package_manager = "pip"
    facts.dependencies = _limit(facts.dependencies)
    return facts


def parse_pipfile(text: str) -> ManifestFacts:
    facts = ManifestFacts(package_manager="pipenv")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        facts.notes.append("Pipfile could not be parsed")
        return facts
    facts.dependencies = _limit(_table_dependencies(data.get("packages")))
    requires = data.get("requires")
    if isinstance(requires, dict) and isinstance(requires.get("python_version"), str):
        facts.language_version = clean_text(requires["python_version"], 20)
    return facts


def parse_version_file(text: str) -> ManifestFacts:
    """.python-version, .nvmrc and .node-version hold just a version."""
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    return ManifestFacts(language_version=version_number(first_line))


_PORT_PATTERNS = (
    re.compile(r"--port[= ](\d{2,5})\b"),
    re.compile(r"(?:^|\s)-p\s+(\d{2,5})\b"),
    re.compile(r"\bPORT=(\d{2,5})\b"),
    re.compile(r"(?:--bind|-b)[= ]\S*:(\d{2,5})\b"),
)


def find_ports(text: str) -> list[int]:
    """Return ports named in a command line, such as --port 8000 or PORT=3000."""
    ports = []
    for pattern in _PORT_PATTERNS:
        for match in pattern.finditer(text):
            port = int(match.group(1))
            if 0 < port < 65536 and port not in ports:
                ports.append(port)
    return ports


def parse_package_json(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    try:
        data = json.loads(text)
    except ValueError:
        facts.notes.append("package.json could not be parsed")
        return facts
    if not isinstance(data, dict):
        facts.notes.append("package.json is not a JSON object")
        return facts
    for key in ("dependencies", "devDependencies"):
        for name, spec in (data.get(key) or {}).items() if isinstance(data.get(key), dict) else []:
            spec_text = redact_url_credentials(str(spec)) if isinstance(spec, str) else ""
            cleaned = clean_dependency(str(name), spec_text if _VERSION_SPEC.match(spec_text) else "")
            if cleaned:
                facts.dependencies.append(cleaned + (" (dev)" if key == "devDependencies" else ""))
    facts.dependencies = _limit(facts.dependencies)
    scripts = data.get("scripts")
    if isinstance(scripts, dict):
        for name, command in list(scripts.items())[:MAX_SCRIPTS]:
            if isinstance(command, str) and clean_dependency(str(name).replace(":", "-")):
                facts.scripts[clean_text(name, 40)] = clean_text(command)
                facts.ports += [port for port in find_ports(command) if port not in facts.ports]
    if isinstance(data.get("main"), str):
        facts.main = clean_text(data["main"], 100)
    engines = data.get("engines")
    if isinstance(engines, dict) and isinstance(engines.get("node"), str):
        facts.language_version = clean_text(engines["node"], 30)
    manager = data.get("packageManager")
    if isinstance(manager, str):
        name = manager.split("@", 1)[0]
        if name in ("npm", "yarn", "pnpm", "bun"):
            facts.package_manager = name
    return facts


def parse_go_mod(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    in_require_block = False
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if line.startswith("module "):
            facts.module = clean_text(redact_url_credentials(line.split(None, 1)[1]), 100)
        elif line.startswith("go "):
            facts.language_version = version_number(line.split(None, 1)[1])
        elif line.startswith("require ("):
            in_require_block = True
        elif in_require_block and line == ")":
            in_require_block = False
        elif in_require_block or line.startswith("require "):
            parts = line.removeprefix("require ").split()
            if len(parts) >= 2:
                cleaned = clean_dependency(parts[0], parts[1])
                if cleaned:
                    facts.dependencies.append(cleaned)
    facts.dependencies = _limit(facts.dependencies)
    return facts


def _strip_namespaces(element: ElementTree.Element) -> None:
    for node in element.iter():
        if isinstance(node.tag, str) and "}" in node.tag:
            node.tag = node.tag.split("}", 1)[1]


def parse_pom(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        facts.notes.append("pom.xml declares a DOCTYPE or entities and was not parsed")
        return facts
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        facts.notes.append("pom.xml could not be parsed")
        return facts
    _strip_namespaces(root)

    def child_text(element: ElementTree.Element | None, path: str) -> str | None:
        if element is None:
            return None
        found = element.find(path)
        return clean_text(found.text, 100) if found is not None and found.text else None

    parent_artifact = child_text(root, "parent/artifactId")
    if parent_artifact:
        facts.plugins.append(parent_artifact)
    for dependency in root.findall("dependencies/dependency"):
        group, artifact = child_text(dependency, "groupId"), child_text(dependency, "artifactId")
        if artifact:
            cleaned = clean_dependency(f"{group}:{artifact}" if group else artifact)
            if cleaned:
                facts.dependencies.append(cleaned)
    facts.dependencies = _limit(facts.dependencies)

    properties = root.find("properties")
    for key in ("java.version", "maven.compiler.release", "maven.compiler.source"):
        value = child_text(properties, key)
        if value:
            facts.language_version = version_number(value)
            break

    artifact_id = child_text(root, "artifactId")
    version = child_text(root, "version") or child_text(root, "parent/version")
    packaging = child_text(root, "packaging") or "jar"
    final_name = child_text(root, "build/finalName")
    if packaging == "jar" and final_name and "$" not in final_name:
        facts.artifact = f"{final_name}.jar"
    elif packaging == "jar" and artifact_id and version and "$" not in version:
        facts.artifact = f"{artifact_id}-{version}.jar"
    return facts


_GRADLE_PLUGIN = re.compile(r"""id\s*\(?\s*["']([A-Za-z0-9._\-]+)["']""")
_GRADLE_BARE_PLUGIN = re.compile(r"^\s*(application|java)\s*$", re.MULTILINE)
_GRADLE_JAVA_VERSION = (
    re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)\s*\)"),
    re.compile(r"sourceCompatibility\s*=\s*['\"]?(?:JavaVersion\.VERSION_)?(\d+)"),
)


def parse_gradle(text: str) -> ManifestFacts:
    facts = ManifestFacts()
    facts.plugins = sorted(set(_GRADLE_PLUGIN.findall(text)) | set(_GRADLE_BARE_PLUGIN.findall(text)))
    for pattern in _GRADLE_JAVA_VERSION:
        match = pattern.search(text)
        if match:
            facts.language_version = match.group(1)
            break
    return facts


def parse_procfile(text: str) -> ManifestFacts:
    """A Procfile has lines like 'web: uvicorn main:app --port 8000'."""
    facts = ManifestFacts()
    for line in text.splitlines():
        name, separator, command = line.partition(":")
        if separator and name.strip() and command.strip():
            facts.scripts[clean_text(name.strip(), 40)] = clean_text(command.strip())
            facts.ports += [port for port in find_ports(command) if port not in facts.ports]
    return facts


def parse_dockerfile_ports(text: str) -> list[int]:
    """Return the ports in an existing Dockerfile's EXPOSE lines."""
    ports = []
    for line in text.splitlines():
        parts = line.strip().split()
        if parts and parts[0].upper() == "EXPOSE":
            for value in parts[1:]:
                number = value.split("/", 1)[0]
                if number.isdigit() and 0 < int(number) < 65536:
                    ports.append(int(number))
    return ports


PARSERS = {
    "requirements.txt": parse_requirements,
    "pyproject.toml": parse_pyproject,
    "Pipfile": parse_pipfile,
    ".python-version": parse_version_file,
    "package.json": parse_package_json,
    ".nvmrc": parse_version_file,
    ".node-version": parse_version_file,
    "go.mod": parse_go_mod,
    "pom.xml": parse_pom,
    "build.gradle": parse_gradle,
    "build.gradle.kts": parse_gradle,
    "Procfile": parse_procfile,
}
