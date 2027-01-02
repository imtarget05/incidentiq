import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
LOCK_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def _resolve_package(packages, location, dependency):
    ancestors = location.split("/") if location else []
    while ancestors:
        candidate = "/".join(ancestors + ["node_modules"] + dependency.split("/"))
        if candidate in packages:
            return candidate
        ancestors.pop()

    candidate = "/".join(["node_modules"] + dependency.split("/"))
    return candidate if candidate in packages else None


def _unresolved_dependency_edges(lock):
    packages = lock.get("packages", {})
    unresolved = []

    for location, package in packages.items():
        if not location or package.get("link") or package.get("inBundle"):
            continue

        for section in ("dependencies", "optionalDependencies", "peerDependencies"):
            for dependency in (package.get(section) or {}):
                if (
                    section == "peerDependencies"
                    and package.get("peerDependenciesMeta", {}).get(dependency, {}).get("optional")
                ):
                    continue
                if _resolve_package(packages, location, dependency) is None:
                    unresolved.append(f"{location} -> {dependency} ({section})")

    return unresolved


def _root_install_step(workflow):
    lines = workflow.splitlines()
    step_name = "- name: Install root Wrangler for Python Worker packaging"
    start = next((index for index, line in enumerate(lines) if line.strip() == step_name), None)
    if start is None:
        return None

    end = start + 1
    while end < len(lines) and not lines[end].lstrip().startswith("- "):
        end += 1
    return lines[start:end]


def test_root_manifest_matches_lock_metadata_and_entries():
    manifest = json.loads((ROOT / "package.json").read_text())
    lock = json.loads((ROOT / "package-lock.json").read_text())
    lock_root = lock["packages"][""]

    assert lock["lockfileVersion"] == 3
    assert (manifest["name"], manifest["version"]) == (lock_root["name"], lock_root["version"])
    for section in LOCK_SECTIONS:
        expected = manifest.get(section, {})
        assert expected == lock_root.get(section, {})
        assert all(_resolve_package(lock["packages"], "", name) for name in expected)


def test_lockfile_dependency_graph_has_no_missing_required_edges():
    lock = json.loads((ROOT / "package-lock.json").read_text())

    assert _unresolved_dependency_edges(lock) == []


def test_dependency_graph_check_detects_an_unlocked_peer():
    lock = {
        "packages": {
            "node_modules/consumer": {
                "peerDependencies": {"vite": "^8.0.0"},
            },
        },
    }

    assert _unresolved_dependency_edges(lock) == [
        "node_modules/consumer -> vite (peerDependencies)"
    ]


def test_dependency_graph_check_resolves_a_nested_dependency():
    lock = {
        "packages": {
            "node_modules/parent": {"dependencies": {"child": "1.0.0"}},
            "node_modules/parent/node_modules/child": {"version": "1.0.0"},
        },
    }

    assert _unresolved_dependency_edges(lock) == []


def test_root_ci_install_steps_use_the_root_lockfile():
    workflows = (
        ".github/workflows/ci.yml",
        ".github/workflows/deploy-preview.yml",
        ".github/workflows/deploy-prod.yml",
    )

    for workflow_path in workflows:
        workflow = (ROOT / workflow_path).read_text()
        step = _root_install_step(workflow)

        assert step is not None
        assert any(line.strip() == "run: npm ci --ignore-scripts" for line in step)
        assert not any(line.strip().startswith("working-directory:") for line in step)
