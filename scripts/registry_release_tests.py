"""Exercise real projection/receipt parsing with local files and mocked Git/Cargo/HTTP."""

from contextlib import contextmanager
import copy
import gzip
import io
import json
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import registry_release as registry


def archive_bytes(files, prefix):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, payload in sorted(files.items()):
            member = tarfile.TarInfo(prefix + name)
            member.size, member.mode = len(payload), 0o644
            archive.addfile(member, io.BytesIO(payload))
    return gzip.compress(data.getvalue(), mtime=0)


class ProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("PROJECT_Z_TOOLS")
        if not configured:
            raise RuntimeError("PROJECT_Z_TOOLS must identify the pinned tools for release tests")
        cls.tools = Path(configured).resolve()
        cls.tool_sources = {path: (cls.tools / path).read_bytes() for path in (
            ".gitmodules", *("scripts/" + name + ".py" for name in registry.TOOL_MODULES))}

    def tool_git(self, root, *args):
        if args == ("rev-parse", "HEAD"):
            return (registry.TOOLS_COMMIT + "\n").encode()
        if args[:1] == ("show",):
            commit, path = args[1].split(":", 1)
            self.assertEqual(commit, registry.TOOLS_COMMIT)
            return self.tool_sources[path]
        raise AssertionError(args)

    @contextmanager
    def fixture(self):
        candidate, revision = "a" * 40, "b" * 40
        with TemporaryDirectory() as directory:
            base = Path(directory)
            repo = base / "source"
            repo.mkdir()
            manifest = ('[package]\nname = "zterm"\nversion = "0.5.0"\n'
                        'repository = "https://github.com/LIghtJUNction/zterm"\n'
                        '[dependencies]\nz64 = { git = "https://github.com/LIghtJUNction/z64.git", default-features = false }\n')
            lock = ('version = 4\n[[package]]\nname = "zterm"\nversion = "0.5.0"\ndependencies = ["z64"]\n'
                    '[[package]]\nname = "z64"\nversion = "0.1.2"\n'
                    'source = "git+https://github.com/LIghtJUNction/z64.git#' + revision + '"\n')
            committed = {"Cargo.toml": manifest.encode(), "Cargo.lock": lock.encode(),
                         "src/lib.rs": b"pub fn value() -> u8 { 1 }\n",
                         "README.md": b"fixture\n", "LICENSE": b"fixture\n"}
            for name, payload in committed.items():
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
            dependency_archive = archive_bytes({
                "Cargo.toml": b'[package]\nname = "z64"\nversion = "0.1.2"\nrepository = "https://github.com/LIghtJUNction/z64"\n',
                ".cargo_vcs_info.json": json.dumps({"git": {"sha1": revision, "dirty": False}}).encode(),
            }, "z64-0.1.2/")
            receipt = {"package": "z64", "version": "0.1.2", "github": "https://github.com/lightjunction/z64",
                       "git_sha": revision, "archive_sha256": registry.digest(dependency_archive)}
            receipt_bytes = json.dumps({"schema_version": 1, "receipts": [receipt]}).encode()
            state = {"dirty": False, "archive": dependency_archive, "receipts": receipt_bytes,
                     "rebuild_mismatch": False, "fake_vcs": False, "calls": []}
            with patch.object(registry, "git", side_effect=self.tool_git):
                projection, receipts, package_gate = registry.load_tools(self.tools)

            def git(root, *args, stdout=None):
                self.assertEqual(Path(root), repo)
                if args in (("rev-parse", "HEAD"), ("rev-parse", "--verify", candidate + "^{commit}")):
                    return (candidate + "\n").encode()
                if args == ("rev-parse", candidate + "^{tree}"):
                    return ("c" * 40 + "\n").encode()
                if args[:2] == ("status", "--porcelain"):
                    return b" M src/lib.rs\n" if state["dirty"] else b""
                if args == ("rev-parse", "--show-toplevel"):
                    return (str(repo) + "\n").encode()
                if args[:1] == ("show",):
                    commit, path = args[1].split(":", 1)
                    self.assertEqual(commit, candidate)
                    return committed[path]
                if args[:1] == ("ls-tree",):
                    if "--name-only" in args:
                        return b"\0".join(name.encode() for name in committed) + b"\0"
                    return b"\0".join(b"100644 blob " + b"d" * 40 + b"\t" + name.encode() for name in committed) + b"\0"
                if args == ("archive", "--format=tar", candidate):
                    stdout.write(gzip.decompress(archive_bytes(committed, "")))
                    return None
                raise AssertionError(args)

            registry_lock = tomllib.loads(lock)
            dependency = next(p for p in registry_lock["package"] if p["name"] == "z64")
            dependency.update(source=registry.REGISTRY, checksum=receipt["archive_sha256"])
            registry_payload = projection.render(registry_lock).encode()

            def cargo(*command, cwd=None):
                state["calls"].append(tuple(str(item) for item in command))
                self.assertEqual(command[0], "cargo")
                if command[1:] == ("generate-lockfile",):
                    (cwd / "Cargo.lock").write_bytes(registry_payload)
                    return b""
                files = {name: (cwd / name).read_bytes() for name in committed}
                files["Cargo.toml.orig"] = files["Cargo.toml"]
                if command[1:3] == ("package", "--list"):
                    self.assertIn("--locked", command)
                    return ("\n".join(sorted(files)) + "\n").encode()
                self.assertIn(command[1], ("package", "publish"))
                self.assertIn("--locked", command)
                self.assertIn("--registry", command)
                self.assertNotIn("--allow-dirty", command)
                self.assertNotIn("--no-verify", command)
                if command[1] == "publish":
                    self.assertIn("--dry-run", command)
                if state["rebuild_mismatch"] and "zterm-projection-check-" in str(cwd):
                    files["src/lib.rs"] = b"different rebuilt source"
                if state["fake_vcs"]:
                    files[".cargo_vcs_info.json"] = b"{}"
                target = Path(command[command.index("--target-dir") + 1])
                crate = target / "package/zterm-0.5.0.crate"
                crate.parent.mkdir(parents=True, exist_ok=True)
                crate.write_bytes(archive_bytes(files, "zterm-0.5.0/"))
                return b""

            def download(url, path):
                if url == "https://example.invalid/receipts.json":
                    path.write_bytes(state["receipts"])
                else:
                    self.assertEqual(url, "https://static.crates.io/crates/z64/z64-0.1.2.crate")
                    path.write_bytes(state["archive"])

            def probe(command, **kwargs):
                self.assertEqual(command[0], "git")
                self.assertEqual(command[-2:], ["rev-parse", "--show-toplevel"])
                return SimpleNamespace(returncode=128)

            def prepare(name="bundle", **kwargs):
                return registry.prepare(repo, self.tools, candidate, "https://example.invalid/receipts.json",
                                        kwargs.pop("receipt_sha", registry.digest(receipt_bytes)), base / name, **kwargs)

            with patch.object(registry, "load_tools", return_value=(projection, receipts, package_gate)), \
                 patch.object(registry, "git", side_effect=git), \
                 patch.object(projection, "git", side_effect=git), \
                 patch.object(receipts, "git", side_effect=git), \
                 patch.object(registry, "run", side_effect=cargo), \
                 patch.object(registry, "download", side_effect=download), \
                 patch.object(registry.subprocess, "run", side_effect=probe):
                yield SimpleNamespace(base=base, repo=repo, prepare=prepare, state=state,
                                      projection=projection, gate=package_gate, receipts=receipts,
                                      committed=committed, receipt=receipt, registry_payload=registry_payload)

    def test_ci_and_publisher_rebuild_the_same_package_without_resolving_again(self):
        with self.fixture() as f:
            validated = f.prepare()
            bundle = f.base / "bundle/artifacts"
            f.state["calls"].clear()
            published = f.prepare("publisher", validated_bundle=bundle,
                                  validated_proof_sha256=validated["proof_sha256"])
            self.assertEqual(published["proof"], validated["proof"])
            self.assertFalse(any(call[1] == "generate-lockfile" for call in f.state["calls"]))
            self.assertEqual(published["crate"].read_bytes(), validated["crate"].read_bytes())
            with tarfile.open(published["crate"]) as archive:
                self.assertFalse(any(name.endswith(".cargo_vcs_info.json") for name in archive.getnames()))
            for name, expected in f.committed.items():
                self.assertEqual((f.repo / name).read_bytes(), expected)

    def test_missing_or_changed_trusted_receipt_pin_is_rejected_before_cargo(self):
        for pin in ("", "invalid", "0" * 64):
            with self.subTest(pin=pin), self.fixture() as f:
                with self.assertRaises(ValueError):
                    f.prepare(receipt_sha=pin)
                self.assertEqual(f.state["calls"], [])

    def test_receipt_commit_mismatch_is_not_accepted(self):
        with self.fixture() as f:
            document = json.loads(f.state["receipts"])
            document["receipts"][0]["git_sha"] = "d" * 40
            f.state["receipts"] = json.dumps(document).encode()
            with self.assertRaisesRegex(ValueError, "differs from locked Git SHA"):
                f.prepare(receipt_sha=registry.digest(f.state["receipts"]))
            self.assertEqual(f.state["calls"], [])

    def test_registry_archive_must_match_the_independent_receipt(self):
        with self.fixture() as f:
            f.state["archive"] += b"changed"
            with self.assertRaisesRegex(ValueError, "archive SHA-256"):
                f.prepare()
            self.assertEqual(f.state["calls"], [])

    def test_modified_and_dirty_source_fail_before_packaging(self):
        for dirty in (True, False):
            with self.subTest(dirty=dirty), self.fixture() as f:
                if dirty:
                    f.state["dirty"] = True
                else:
                    (f.repo / "Cargo.toml").write_text("modified source")
                with self.assertRaises(ValueError):
                    f.prepare()
                self.assertEqual(f.state["calls"], [])

    def test_vcs_fabrication_and_different_rebuild_are_rejected(self):
        for flag, message in (("fake_vcs", "manufacture Cargo VCS"), ("rebuild_mismatch", "rebuild differs")):
            with self.subTest(flag=flag), self.fixture() as f:
                f.state[flag] = True
                with self.assertRaisesRegex(ValueError, message):
                    f.prepare()
                self.assertFalse((f.base / "bundle/artifacts/registry-validation.json").exists())

    def test_validation_proof_lock_and_archive_tampering_are_rejected(self):
        for name in ("registry-validation.json", "registry.Cargo.lock", "zterm-0.5.0.crate"):
            with self.subTest(name=name), self.fixture() as f:
                validated = f.prepare()
                bundle = f.base / "bundle/artifacts"
                with (bundle / name).open("ab") as output:
                    output.write(b"modified")
                with self.assertRaises(ValueError):
                    f.prepare("publisher", validated_bundle=bundle,
                              validated_proof_sha256=validated["proof_sha256"])
                self.assertFalse((f.base / "publisher/artifacts/registry-validation.json").exists())

    def test_validation_proof_must_bind_the_same_source_and_dependency_receipts(self):
        for key, value in (("source_commit", "e" * 40), ("dependency_receipts_sha256", "f" * 64)):
            with self.subTest(key=key), self.fixture() as f:
                f.prepare()
                bundle = f.base / "bundle/artifacts"
                proof = bundle / "registry-validation.json"
                data = json.loads(proof.read_bytes())
                data[key] = value
                proof.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "trusted release inputs"):
                    f.prepare("publisher", validated_bundle=bundle,
                              validated_proof_sha256=registry.digest(proof.read_bytes()))

    def test_registry_lock_cannot_change_external_versions_checksums_or_graph(self):
        with self.fixture() as f:
            source = tomllib.loads(f.committed["Cargo.lock"].decode())
            source["package"].append({"name": "external", "version": "1.0.0", "source": registry.REGISTRY,
                                      "checksum": "d" * 64})
            source["package"][0]["dependencies"].append("external")
            snapshot = {"blobs": {"Cargo.lock": f.projection.render(source).encode()},
                        "package": {"name": "zterm", "version": "0.5.0"}}
            correct = copy.deepcopy(source)
            next(p for p in correct["package"] if p["name"] == "z64").update(
                source=registry.REGISTRY, checksum=f.receipt["archive_sha256"])
            registry.verify_registry_lock(f.projection.render(correct).encode(), snapshot, [f.receipt],
                                          f.projection, f.gate)
            for field, value in (("version", "1.0.1"), ("checksum", "e" * 64)):
                changed = copy.deepcopy(correct)
                next(p for p in changed["package"] if p["name"] == "external")[field] = value
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "committed dependency graph"):
                    registry.verify_registry_lock(f.projection.render(changed).encode(), snapshot, [f.receipt],
                                                  f.projection, f.gate)
            changed = copy.deepcopy(correct)
            changed["package"][0]["dependencies"].remove("external")
            with self.assertRaisesRegex(ValueError, "committed dependency graph"):
                registry.verify_registry_lock(f.projection.render(changed).encode(), snapshot, [f.receipt],
                                              f.projection, f.gate)

    def test_unmodified_pinned_tools_load_but_changed_tool_bytes_fail(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name, payload in self.tool_sources.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
            with patch.object(registry, "git", side_effect=self.tool_git):
                tuple(registry.load_tools(root))
                with (root / "scripts/release_projection.py").open("ab") as output:
                    output.write(b"\n# changed after checkout\n")
                with self.assertRaisesRegex(ValueError, "Shared tool differs"):
                    tuple(registry.load_tools(root))


if __name__ == "__main__":
    unittest.main()
