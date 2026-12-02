#!/usr/bin/env python3
"""Build an isolated registry projection and prove it against the fixed Git source."""

import argparse
from contextlib import contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import tomllib
from types import ModuleType
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

TOOLS_COMMIT = "8df81739982dd60c760d0d47c4f7b02df0e1db74"
TOOLCHAIN = "1.100.0"
TOOL_MODULES = ("cargo_versions", "release_projection", "release_receipts",
                "release_projection_receipts")
REPOSITORY = "https://github.com/LIghtJUNction/zterm"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def regular_bytes(path):
    require(path.is_file() and not path.is_symlink(), "Expected a regular file: " + str(path))
    return path.read_bytes()


def run(*command, cwd=None):
    result = subprocess.run(
        [str(part) for part in command], cwd=cwd, check=False, capture_output=True,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "RUSTUP_TOOLCHAIN": TOOLCHAIN},
    )
    if result.stderr:
        print(result.stderr.decode(errors="replace"), file=sys.stderr, end="")
    result.check_returncode()
    return result.stdout


def git(repo, *arguments):
    return run("git", "-C", repo, *arguments)


def load_tools(root):
    require(git(root, "rev-parse", "HEAD").decode().strip() == TOOLS_COMMIT,
            "Project Z tools must be at " + TOOLS_COMMIT)
    sources = {}
    for relative in (".gitmodules", *("scripts/" + name + ".py" for name in TOOL_MODULES)):
        expected = git(root, "show", TOOLS_COMMIT + ":" + relative)
        require(regular_bytes(root / relative) == expected,
                "Shared tool differs from its pinned source: " + relative)
        sources[relative] = expected
    # Compile the authenticated bytes, never a pre-existing Python bytecode cache.
    modules = {}
    for name in TOOL_MODULES:
        relative = "scripts/" + name + ".py"
        module = ModuleType(name)
        module.__file__ = str(root / relative)
        module.__package__ = ""
        sys.modules[name] = module
        exec(compile(sources[relative], module.__file__, "exec"), module.__dict__)
        modules[name] = module
    return (modules[name] for name in TOOL_MODULES[1:])


def source_snapshot(repo, candidate):
    require(re.fullmatch(r"[0-9a-f]{40}", candidate), "Expected a full candidate commit SHA")
    require(git(repo, "rev-parse", "HEAD").decode().strip() == candidate,
            "Source checkout differs from the validated candidate")
    require(not git(repo, "status", "--porcelain", "--untracked-files=all"),
            "Registry projection requires a clean committed source")
    blobs = {name: git(repo, "show", candidate + ":" + name)
             for name in ("Cargo.toml", "Cargo.lock")}
    for name, value in blobs.items():
        require(regular_bytes(repo / name) == value, "Source input changed: " + name)
    package = tomllib.loads(blobs["Cargo.toml"].decode())["package"]
    require(package["name"] == "zterm" and package.get("repository") == REPOSITORY,
            "Unexpected source package or repository")
    require(re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", package["version"]),
            "Expected a stable zterm version")
    return {"commit": candidate, "tree": git(repo, "rev-parse", candidate + "^{tree}").decode().strip(),
            "blobs": blobs, "package": package}


@contextmanager
def committed_git_bytes():
    count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    values = {"GIT_CONFIG_COUNT": str(count + 2),
              "GIT_CONFIG_KEY_" + str(count): "core.autocrlf",
              "GIT_CONFIG_VALUE_" + str(count): "false",
              "GIT_CONFIG_KEY_" + str(count + 1): "core.eol",
              "GIT_CONFIG_VALUE_" + str(count + 1): "lf"}
    original = {key: os.environ.get(key) for key in values}
    try:
        os.environ.update(values)
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def project(projection, repo, candidate, destination):
    with committed_git_bytes():
        report = projection.stage(repo, candidate, "Cargo.toml", destination,
                                  projection.internal_repositories())
    require(not report["remaining_git_dependencies"], "Registry projection retains Git dependencies")
    source = destination / "source"
    probe = subprocess.run(["git", "-C", str(source), "rev-parse", "--show-toplevel"],
                           capture_output=True, env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"})
    require(probe.returncode != 0 and not (source / ".git").exists()
            and not (source / ".cargo_vcs_info.json").exists(),
            "Registry projection must be outside Git without fabricated VCS metadata")
    return report


def download(url, destination):
    require(urlsplit(url).scheme == "https", "Release inputs require HTTPS")
    with urlopen(Request(url, headers={"User-Agent": "zterm-registry-release"}), timeout=30) as response:
        require(urlsplit(response.geturl()).scheme == "https", "Release download left HTTPS")
        payload = response.read(64 * 1024 * 1024 + 1)
    require(len(payload) <= 64 * 1024 * 1024, "Release input exceeds 64 MiB")
    destination.write_bytes(payload)


def lock_graph(document):
    packages = document["package"]
    result = []
    for item in packages:
        normalized = {key: value for key, value in item.items() if key != "dependencies"}
        edges = []
        for reference in item.get("dependencies", []):
            name, *rest = reference.split(" ", 2)
            candidates = [p for p in packages if p["name"] == name
                          and (not rest or p["version"] == rest[0])
                          and (len(rest) < 2 or "(" + p.get("source", "") + ")" == rest[1])]
            require(len(candidates) == 1, "Ambiguous dependency in Cargo.lock: " + reference)
            selected = candidates[0]
            edges.append((selected["name"], selected["version"], selected.get("source", "")))
        normalized["dependencies"] = sorted(edges)
        result.append(normalized)
    return sorted(result, key=lambda item: (item["name"], item["version"], item.get("source", "")))


def verify_registry_lock(payload, snapshot, dependencies, projection, gate):
    original = tomllib.loads(snapshot["blobs"]["Cargo.lock"].decode())
    actual = gate.validate_registry_lock(payload, snapshot["blobs"]["Cargo.lock"],
                                         snapshot["package"], projection,
                                         projection.internal_repositories())
    expected = copy.deepcopy(original)
    replacements = {}
    for package in expected["package"]:
        source = package.get("source", "")
        if not source.startswith("git+"):
            continue
        url, _, revision = source[4:].rpartition("#")
        matches = [item for item in dependencies if item["package"] == package["name"]
                   and item["version"] == package["version"] and item["git_sha"] == revision
                   and projection.github_url(url) == item["github"]]
        require(len(matches) == 1, "Every Git lock entry needs an exact verified receipt: " + package["name"])
        replacements[source] = REGISTRY
        package.update(source=REGISTRY, checksum=matches[0]["archive_sha256"])
    for package in expected["package"]:
        if "dependencies" in package:
            package["dependencies"] = [
                next((ref.replace("(" + old + ")", "(" + new + ")") for old, new in replacements.items()
                      if ref.endswith("(" + old + ")")), ref) for ref in package["dependencies"]]
    require(lock_graph(actual) == lock_graph(expected),
            "Registry lock changed the committed dependency graph, external versions, or checksums")


def compare_projection(source, expected):
    def paths(root):
        return {path.relative_to(root) for path in root.rglob("*") if not path.is_dir() or path.is_symlink()}
    require(paths(source) == paths(expected) | {Path("Cargo.lock")},
            "Registry stage has missing or additional source files")
    for relative in paths(expected):
        left, right = source / relative, expected / relative
        require(left.is_symlink() == right.is_symlink(), "Registry source type changed: " + str(relative))
        same = os.readlink(left) == os.readlink(right) if right.is_symlink() else (
            left.is_file() and left.read_bytes() == right.read_bytes()
            and left.stat().st_mode & 0o111 == right.stat().st_mode & 0o111)
        require(same, "Registry source differs from the exact projection: " + str(relative))


def verify_archive(crate, source, version, gate):
    gate.archive_identity(crate, "zterm", version)
    prefix = "zterm-" + version + "/"
    files = {}
    with tarfile.open(crate, "r:gz") as archive:
        for member in archive:
            require(member.name.startswith(prefix) and ".." not in PurePosixPath(member.name).parts,
                    "Unexpected archive path")
            if member.isdir():
                continue
            relative = member.name[len(prefix):]
            require(member.isfile() and relative not in files, "Non-file or duplicate archive member")
            files[relative] = archive.extractfile(member).read()
    listed = run("cargo", "package", "--list", "--locked", "--registry", "crates-io", cwd=source).decode().splitlines()
    require(len(listed) == len(set(listed)) and set(files) == set(listed),
            "Archive differs from the complete Cargo publication file list")
    require({"Cargo.toml", "Cargo.toml.orig", "Cargo.lock"} <= files.keys(),
            "Archive lacks registry provenance inputs")
    require(files["Cargo.toml.orig"] == regular_bytes(source / "Cargo.toml"), "Packaged original manifest changed")
    for path, payload in files.items():
        if path not in ("Cargo.toml", "Cargo.toml.orig"):
            require(payload == regular_bytes(source / path), "Packaged source changed: " + path)


def read_validation(bundle, expected_sha256, gate):
    require(re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or ""), "A validated proof SHA-256 is required")
    payload = regular_bytes(bundle / "registry-validation.json")
    require(digest(payload) == expected_sha256, "Candidate validation proof SHA-256 mismatch")
    return gate.unique_json(payload)


def prepare(repo, tools, candidate, receipts_url, trusted_receipts_sha256, destination,
            *, validated_bundle=None, validated_proof_sha256=None):
    repo, tools, destination = (Path(value).resolve() for value in (repo, tools, destination))
    require(re.fullmatch(r"[0-9a-f]{64}", trusted_receipts_sha256),
            "Supply the independently trusted dependency receipt SHA-256")
    require(urlsplit(receipts_url).scheme == "https", "Dependency receipts require an HTTPS URL")
    require((validated_bundle is None) == (validated_proof_sha256 is None), "Incomplete validation artifact input")
    projection, receipts_gate, package_gate = load_tools(tools)
    snapshot = source_snapshot(repo, candidate)
    reference = None
    if validated_bundle is not None:
        validated_bundle = Path(validated_bundle).resolve()
        reference = read_validation(validated_bundle, validated_proof_sha256, receipts_gate)
        require(reference.get("source_commit") == candidate and reference.get("projection_tool_sha") == TOOLS_COMMIT
                and reference.get("dependency_receipts_sha256") == trusted_receipts_sha256
                and reference.get("cargo_toolchain") == TOOLCHAIN,
                "Validation artifact does not identify these trusted release inputs")
    report = project(projection, repo, candidate, destination)
    source = destination / "source"
    receipts_path = destination / "receipts.json"
    if validated_bundle is None:
        download(receipts_url, receipts_path)
    else:
        receipts_path.write_bytes(regular_bytes(validated_bundle / "receipts.json"))
    receipts = receipts_gate.read_receipts(receipts_path, trusted_receipts_sha256)
    archives = destination / "dependencies"
    archives.mkdir()
    for name, version in sorted({(item["package"], item["version"]) for item in report["conversions"]}):
        label = name + "-" + version + ".crate"
        download("https://static.crates.io/crates/" + quote(name, safe="") + "/" + quote(label, safe=""), archives / label)
    plan = receipts_gate.source_plan(repo, candidate, "Cargo.toml", (), projection.internal_repositories())
    dependencies = receipts_gate.verify_archives(plan, receipts, archives)
    if validated_bundle is None:
        run("cargo", "generate-lockfile", cwd=source)
    else:
        payload = regular_bytes(validated_bundle / "registry.Cargo.lock")
        require(digest(payload) == reference["registry_lock_sha256"], "Validated registry lock changed")
        (source / "Cargo.lock").write_bytes(payload)
    registry_lock = regular_bytes(source / "Cargo.lock")
    verify_registry_lock(registry_lock, snapshot, dependencies, projection, package_gate)
    target = destination / "build"
    run("cargo", "package", "--locked", "--registry", "crates-io", "--target-dir", target, cwd=source)
    run("cargo", "publish", "--dry-run", "--locked", "--registry", "crates-io", "--target-dir", target, cwd=source)
    crate = target / "package" / ("zterm-" + snapshot["package"]["version"] + ".crate")
    checksum = digest(regular_bytes(crate))
    verify_archive(crate, source, snapshot["package"]["version"], package_gate)
    # Sidecars do not establish provenance: rebuild independently from the pinned
    # Git inputs and registry lock, outside every Git checkout and build directory.
    with TemporaryDirectory(prefix="zterm-projection-check-", dir=destination.parent) as directory:
        fresh = Path(directory) / "projection"
        require(project(projection, repo, candidate, fresh) == report, "Projection report changed")
        compare_projection(source, fresh / "source")
        (fresh / "source" / "Cargo.lock").write_bytes(registry_lock)
        rebuild = Path(directory) / "build"
        run("cargo", "package", "--locked", "--registry", "crates-io", "--target-dir", rebuild,
            cwd=fresh / "source")
        require(regular_bytes(fresh / "source" / "Cargo.lock") == registry_lock, "Rebuild changed its registry lock")
        rebuilt = rebuild / "package" / crate.name
        package_gate.archive_identity(rebuilt, "zterm", snapshot["package"]["version"])
        require(digest(regular_bytes(rebuilt)) == checksum, "Official projection rebuild differs from candidate archive")
    require(regular_bytes(source / "Cargo.lock") == registry_lock and digest(regular_bytes(crate)) == checksum,
            "Candidate archive or registry lock changed during validation")
    require(source_snapshot(repo, candidate) == snapshot, "Source changed during registry validation")
    proof = {"schema": 2, "status": "SOURCE_PROJECTION_REBUILT", "package": "zterm",
             "version": snapshot["package"]["version"], "repository": REPOSITORY,
             "source_commit": candidate, "source_tree": snapshot["tree"],
             "source_inputs": {name: digest(value) for name, value in snapshot["blobs"].items()},
             "projection_tool_sha": TOOLS_COMMIT, "cargo_toolchain": TOOLCHAIN,
             "projected_manifest_sha256": report["projected_manifest_sha256"],
             "registry_lock_sha256": digest(registry_lock), "dependency_receipts_sha256": trusted_receipts_sha256,
             "dependencies": dependencies, "bytes": crate.stat().st_size, "sha256": checksum}
    if reference is not None:
        require(proof == reference, "Rebuilt package differs from the validated candidate proof")
        require(digest(regular_bytes(validated_bundle / crate.name)) == checksum, "Validated archive changed")
    artifacts = destination / "artifacts"
    artifacts.mkdir()
    (artifacts / "registry.Cargo.lock").write_bytes(registry_lock)
    (artifacts / "receipts.json").write_bytes(regular_bytes(receipts_path))
    shutil.copyfile(crate, artifacts / crate.name)
    proof_path = artifacts / "registry-validation.json"
    proof_path.write_text(json.dumps(proof, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    # This build proof is not an independently trusted downstream consumer receipt.
    return {"proof": proof, "proof_sha256": digest(proof_path.read_bytes()), "proof_path": proof_path,
            "registry_lock": artifacts / "registry.Cargo.lock", "source": source, "target": target, "crate": crate}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "tools", "commit", "receipts-url", "trusted-receipts-sha256", "output"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    result = prepare(args.repo, args.tools, args.commit, args.receipts_url,
                     args.trusted_receipts_sha256, args.output)
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("proof_sha256=" + result["proof_sha256"] + "\n")
    print(json.dumps(result["proof"], indent=2))


if __name__ == "__main__":
    main()
