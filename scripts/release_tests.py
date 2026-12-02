"""Exercise release decisions with local files and mocked external operations."""
from contextlib import contextmanager, chdir, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bump_version as bump
import publish_release as publish


class VersionTests(unittest.TestCase):
    def test_stable_bumps(self):
        expected = {"none": "0.5.0", "patch": "0.5.1", "minor": "0.6.0", "major": "1.0.0"}
        for kind, version in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(bump.next_version("0.5.0", kind), version)

    def test_invalid_version_or_bump_is_rejected(self):
        for version in ("v0.5.0", "0.2", "00.5.0", "0.5.0-rc.1"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                bump.next_version(version, "patch")
        with self.assertRaises(ValueError):
            bump.next_version("0.5.0", "release")

    def test_only_package_version_changes(self):
        source = '[package]\nname = "zterm"\nversion = "0.5.0"\n[dependencies]\nexample = { version = "0.5.0" }\n'
        expected = source.replace('version = "0.5.0"\n', 'version = "0.5.1"\n', 1)
        self.assertEqual(bump.replace_package_version(source, "0.5.1"), expected)

    def test_missing_or_duplicate_package_version_is_rejected(self):
        for source in ('[dependencies]\na = "1"\n', '[package]\nname = "zterm"\n',
                       '[package]\nversion = "1.0.0"\nversion = "2.0.0"\n'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                bump.replace_package_version(source, "0.5.1")


    def test_version_bump_populates_cache_before_changing_manifest(self):
        with TemporaryDirectory() as directory, chdir(directory):
            original = '[package]\nname = "zterm"\nversion = "0.5.0"\n'
            Path("Cargo.toml").write_text(original)
            Path("Cargo.lock").write_text('version = 4\n[[package]]\nname = "zterm"\nversion = "0.5.0"\n')
            calls = []

            def cargo(command, **kwargs):
                calls.append(command)
                if command == ["cargo", "fetch", "--locked"]:
                    self.assertEqual(Path("Cargo.toml").read_text(), original)
                elif command == ["cargo", "generate-lockfile", "--offline"]:
                    self.assertEqual(calls[0], ["cargo", "fetch", "--locked"])
                    Path("Cargo.lock").write_text('version = 4\n[[package]]\nname = "zterm"\nversion = "0.5.1"\n')
                else:
                    raise AssertionError(command)

            with patch("sys.argv", ["bump_version.py", "patch"]), \
                 patch.object(bump.subprocess, "run", side_effect=cargo), \
                 patch.object(bump.os, "environ", {}), redirect_stdout(io.StringIO()):
                bump.main()
            self.assertIn('version = "0.5.1"', Path("Cargo.toml").read_text())
            self.assertEqual(len(calls), 2)

    def test_fetch_failure_keeps_manifest_and_lockfile_unchanged(self):
        with TemporaryDirectory() as directory, chdir(directory):
            original = '[package]\nname = "zterm"\nversion = "0.5.0"\n'
            lock = 'version = 4\n[[package]]\nname = "zterm"\nversion = "0.5.0"\n'
            Path("Cargo.toml").write_text(original)
            Path("Cargo.lock").write_text(lock)
            failure = bump.subprocess.CalledProcessError(101, ["cargo", "fetch", "--locked"])
            with patch("sys.argv", ["bump_version.py", "patch"]), \
                 patch.object(bump.subprocess, "run", side_effect=failure), \
                 patch.object(bump.os, "environ", {}):
                with self.assertRaises(bump.subprocess.CalledProcessError):
                    bump.main()
            self.assertEqual(Path("Cargo.toml").read_text(), original)
            self.assertEqual(Path("Cargo.lock").read_text(), lock)

class RegistryTests(unittest.TestCase):
    def test_correct_sparse_index_and_version(self):
        checksum = "a" * 64
        body = json.dumps({"vers": "0.5.0", "cksum": checksum, "yanked": False}).encode()
        with patch.object(publish, "read_url", return_value=body) as read:
            self.assertEqual(publish.registry_checksum("0.5.0"), checksum)
            read.assert_called_once_with("https://index.crates.io/zt/er/zterm")

    def test_missing_version_is_unpublished(self):
        for body in (None, b'{"vers":"0.1.1","cksum":"unused"}'):
            with self.subTest(body=body), patch.object(publish, "read_url", return_value=body):
                self.assertIsNone(publish.registry_checksum("0.5.0"))

    def test_invalid_existing_record_is_rejected(self):
        good = {"vers": "0.5.0", "cksum": "a" * 64, "yanked": False}
        bodies = [
            json.dumps({**good, "yanked": True}).encode(),
            json.dumps({**good, "cksum": "invalid"}).encode(),
            (json.dumps(good) + "\n" + json.dumps(good)).encode(),
        ]
        for body in bodies:
            with self.subTest(body=body), patch.object(publish, "read_url", return_value=body):
                with self.assertRaises(ValueError):
                    publish.registry_checksum("0.5.0")


class PublishTests(unittest.TestCase):
    def test_missing_credentials_stop_before_projection_or_publication(self):
        for environment in ({}, {"CARGO_REGISTRY_TOKEN": "fixture-token"}):
            with self.subTest(environment=environment), patch.dict(publish.os.environ, environment, clear=True), \
                 patch.object(publish.registry_release, "prepare") as prepare, \
                 patch.object(publish, "run") as run:
                with self.assertRaisesRegex(ValueError, "required for publication"):
                    publish.main()
                prepare.assert_not_called()
                run.assert_not_called()

    @contextmanager
    def candidate(self, registry, *, tag_exists=False, tag_matches=True,
                  package_matches=True, dirty=False):
        candidate = "a" * 40
        events = []
        with TemporaryDirectory() as directory, chdir(directory):
            Path("Cargo.toml").write_text('[package]\nname = "zterm"\nversion = "0.5.0"\n')
            source = Path(directory) / "registry/source"
            source.mkdir(parents=True)
            (source / "Cargo.lock").write_bytes(b"fixture registry lock")
            target = Path(directory) / "registry/build"
            crate = target / "package/zterm-0.5.0.crate"
            crate.parent.mkdir(parents=True)
            crate.write_bytes(b"fixture verified by the mocked projection boundary")
            checksum = hashlib.sha256(crate.read_bytes()).hexdigest()
            staged = {"source": source, "target": target, "crate": crate,
                      "proof_path": Path(directory) / "registry-validation.json",
                      "registry_lock": source / "Cargo.lock",
                      "proof": {"sha256": checksum,
                                "registry_lock_sha256": hashlib.sha256((source / "Cargo.lock").read_bytes()).hexdigest()}}
            environment = {
                "VERSION": "0.5.0", "CANDIDATE_SHA": candidate,
                "GITHUB_REPOSITORY": "LIghtJUNction/zterm",
                "CARGO_REGISTRY_TOKEN": "mocked-without-reading-environment",
                "GH_TOKEN": "mocked-without-reading-environment",
                "PROJECT_Z_TOOLS": "/fixture/pinned-tools",
                "DEPENDENCY_RECEIPTS_URL": "https://example.invalid/dependencies.json",
                "DEPENDENCY_RECEIPTS_SHA256": "c" * 64,
                "REGISTRY_STAGE_OUTPUT": str(Path(directory) / "registry"),
                "VALIDATED_BUNDLE": "/fixture/validated-bundle",
                "VALIDATED_PROOF_SHA256": "d" * 64,
            }

            def prepare(repo, tools, commit, url, receipt_sha, destination, **kwargs):
                self.assertEqual(commit, candidate)
                self.assertEqual(receipt_sha, environment["DEPENDENCY_RECEIPTS_SHA256"])
                self.assertEqual(kwargs, {"validated_bundle": environment["VALIDATED_BUNDLE"],
                                         "validated_proof_sha256": environment["VALIDATED_PROOF_SHA256"]})
                if not package_matches or dirty:
                    raise ValueError("Fixture projection rejected modified or dirty source")
                events.append(("projection-verified",))
                return staged

            def output(*command):
                if command == ("git", "rev-parse", "HEAD"):
                    return candidate
                if command == ("git", "status", "--porcelain"):
                    return ""
                if command == ("git", "rev-parse", "refs/tags/v0.5.0^{}"):
                    return candidate if tag_matches else "b" * 40
                raise AssertionError(command)

            def run(*command):
                events.append(command)

            def process(command, **kwargs):
                if command[:2] == ["git", "show-ref"]:
                    events.append(tuple(command))
                    return SimpleNamespace(returncode=0 if tag_exists else 1)
                if command[:2] == ["cargo", "publish"]:
                    self.assertEqual(command, ["cargo", "publish", "--locked", "--registry", "crates-io",
                                               "--target-dir", str(target)])
                    self.assertEqual(kwargs["cwd"], source)
                    self.assertEqual(kwargs["env"]["RUSTUP_TOOLCHAIN"], "1.100.0")
                    events.append(("cargo", "publish", "--locked"))
                    return SimpleNamespace(returncode=0)
                raise AssertionError(command)

            answers = iter(registry)
            def registry_checksum(version):
                self.assertEqual(version, "0.5.0")
                answer = next(answers)
                events.append(("registry", answer))
                return checksum if answer == "matching" else answer

            with patch.object(publish, "require_environment", side_effect=environment.__getitem__), \
                 patch.object(publish, "output", side_effect=output), \
                 patch.object(publish, "run", side_effect=run), \
                 patch.object(publish.registry_release, "prepare", side_effect=prepare), \
                 patch.object(publish.subprocess, "run", side_effect=process), \
                 patch.object(publish, "registry_checksum", side_effect=registry_checksum), \
                 patch.object(publish, "finish_github_release",
                              side_effect=lambda *args: events.append(("github-release",))), \
                 patch.object(publish.time, "sleep"), redirect_stdout(io.StringIO()):
                yield events

    def test_registry_confirmation_precedes_public_tag_and_release(self):
        with self.candidate([None, "matching"]) as events:
            publish.main()
        push = events.index(("git", "push", "origin", "refs/tags/v0.5.0"))
        self.assertLess(events.index(("registry", "matching")), push)
        self.assertLess(push, events.index(("github-release",)))
        self.assertIn(("python3", "tools/check_package.py"), events)
        self.assertLess(events.index(("projection-verified",)), events.index(("cargo", "publish", "--locked")))
        self.assertIn(("cargo", "publish", "--locked"), events)

    def test_matching_existing_version_resumes_without_republishing(self):
        with self.candidate(["matching"], tag_exists=True) as events:
            publish.main()
        self.assertNotIn(("cargo", "publish", "--locked"), events)
        self.assertFalse(any(event[:2] == ("git", "tag") for event in events))
        self.assertIn(("github-release",), events)

    def test_mismatched_registry_or_tag_stops_before_publication(self):
        cases = [(["b" * 64], {}), ([None], {"tag_exists": True, "tag_matches": False})]
        for registry, options in cases:
            with self.subTest(options=options), self.candidate(registry, **options) as events:
                with self.assertRaises(ValueError):
                    publish.main()
            self.assertNotIn(("cargo", "publish", "--locked"), events)
            self.assertNotIn(("git", "push", "origin", "refs/tags/v0.5.0"), events)
            self.assertNotIn(("github-release",), events)

    def test_package_identity_must_match_clean_candidate(self):
        for options in ({"package_matches": False}, {"dirty": True}):
            with self.subTest(options=options), self.candidate([], **options) as events:
                with self.assertRaises(ValueError):
                    publish.main()
            self.assertNotIn(("cargo", "publish", "--locked"), events)
            self.assertNotIn(("github-release",), events)

    def test_unconfirmed_registry_leaves_tag_unpublished(self):
        with self.candidate([None] * 13) as events:
            with self.assertRaises(RuntimeError):
                publish.main()
        self.assertNotIn(("git", "push", "origin", "refs/tags/v0.5.0"), events)
        self.assertNotIn(("github-release",), events)


class ReleaseAssetTests(unittest.TestCase):
    @contextmanager
    def assets(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = [root / name for name in ("zterm-0.5.0.crate", "registry-validation.json", "registry.Cargo.lock")]
            for index, path in enumerate(files):
                path.write_text("release fixture " + str(index))
            assets = [{"name": path.name, "state": "uploaded", "size": path.stat().st_size,
                       "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()} for path in files]
            record = {"assets": assets, "draft": False, "tag_name": "v0.5.0", "html_url": "fixture://release"}
            args = ("v0.5.0", "0.5.0", files[0], assets[0]["digest"].removeprefix("sha256:"), files[1], files[2])
            with redirect_stdout(io.StringIO()):
                yield record, args

    def test_matching_crate_and_evidence_resume_without_uploads(self):
        with self.assets() as (record, args), patch.object(publish, "release_record", return_value=record), \
             patch.object(publish, "run") as run:
            publish.finish_github_release(*args)
            run.assert_not_called()

    def test_mismatched_existing_source_proof_is_not_overwritten(self):
        with self.assets() as (record, args), patch.object(publish, "release_record", return_value=record), \
             patch.object(publish, "run") as run:
            record["assets"][1]["digest"] = "sha256:" + "f" * 64
            with self.assertRaisesRegex(ValueError, "differs from the validated candidate"):
                publish.finish_github_release(*args)
            run.assert_not_called()

    def test_missing_evidence_is_added_and_read_back(self):
        with self.assets() as (complete, args):
            partial = {**complete, "assets": complete["assets"][:1]}
            with patch.object(publish, "release_record", side_effect=[partial, complete]), \
                 patch.object(publish, "run") as run:
                publish.finish_github_release(*args)
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                self.assertEqual(call.args[:3], ("gh", "release", "upload"))
                self.assertNotIn("--clobber", call.args)


if __name__ == "__main__":
    unittest.main()
