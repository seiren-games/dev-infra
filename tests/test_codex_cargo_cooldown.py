"""Test SessionStart handling and cooldown detection with real Cargo."""

import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest

TEST_ROOT = Path(os.environ["DEV_INFRA_TEST_ROOT"])
HOOK = TEST_ROOT / "rust/scripts/codex-cargo-cooldown.py"
CONFIG = TEST_ROOT / "rust/.codex/config.toml"
POLICY_PATH = TEST_ROOT / "rust/.cargo/config.toml"
BASH = os.environ["DEV_INFRA_TEST_BASH"]


class SessionStartTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="cooldown-hook-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "rust project"
        self.project.mkdir()
        (self.project / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        self.original_files = list(self.project.iterdir())
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.call_log = self.root / "cargo-call.json"
        # The fake resolver supplies outcomes only; the real resolver is checked
        # separately. It never reports a version or implements cooldown logic.
        cargo = self.bin / "cargo"
        cargo.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "pathlib.Path(os.environ['PROBE_TEST_CALL_LOG']).write_text(json.dumps(args))\n"
            "if os.environ.get('PROBE_TEST_FAIL'):\n"
            "    print('private diagnostic must not leak', file=sys.stderr)\n"
            "    sys.exit(101)\n"
            "version = os.environ.get('PROBE_TEST_VERSION', '1.0.0')\n"
            "pathlib.Path(os.environ['CARGO_RESOLVER_LOCKFILE_PATH']).write_text('version = 4\\n[[package]]\\n'\n"
            "    'name = \"codex-cooldown-probe-dependency\"\\nversion = \"' + version + '\"\\n')\n"
        )
        cargo.chmod(0o755)
        shell = self.bin / "bash"
        shell.write_text(
            f"#!{BASH}\n"
            "if [[ -n ${PROBE_TEST_LOGIN_VERSION:-} ]]; then\n"
            '  export PROBE_TEST_VERSION="$PROBE_TEST_LOGIN_VERSION"\n'
            "fi\n"
            f'exec {shlex.quote(BASH)} --noprofile --norc "$@"\n'
        )
        shell.chmod(0o755)
        self.env = dict(
            os.environ,
            CARGO_HOME=str(self.root / "cargo home"),
            PATH=str(self.bin),
            SHELL=str(shell),
            PROBE_TEST_CALL_LOG=str(self.call_log),
        )

    def hook(self, cwd=None, **env):
        result = subprocess.run(
            [sys.executable, HOOK],
            input=json.dumps(
                {"hook_event_name": "SessionStart", "cwd": str(cwd or self.project)}
            ),
            env=self.env | env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private diagnostic", result.stdout)
        return json.loads(result.stdout)

    def test_success_does_not_depend_on_cargo_version(self):
        output = self.hook()
        self.assertNotIn("continue", output)
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "SessionStart")
        arguments = json.loads(self.call_log.read_text())
        self.assertIn("--offline", arguments)
        self.assertFalse(
            any("min-publish-age" in arg or arg.startswith("-Z") for arg in arguments)
        )
        manifest = Path(arguments[arguments.index("--manifest-path") + 1])
        self.assertFalse(manifest.exists(), "probe files should be cleaned up")
        self.assertEqual(list(self.project.iterdir()), self.original_files)

    def test_recent_version_is_an_explicit_stop_request(self):
        output = self.hook(PROBE_TEST_VERSION="1.0.1")
        self.assertIs(output["continue"], False)
        self.assertIn("cooldown", output["systemMessage"])
        self.assertTrue(output["stopReason"])

    def test_environment_after_login_is_checked(self):
        output = self.hook(PROBE_TEST_LOGIN_VERSION="1.0.1")
        self.assertIs(output["continue"], False)

    def test_login_accepts_toml_11_but_stops_on_an_included_override(self):
        home = Path(self.env["CARGO_HOME"])
        home.mkdir()
        (home / "config.toml").write_text(
            'include = ["settings.toml"]\n[env]\nFOO = { value = "bar", }\n'
        )
        settings = home / "settings.toml"
        settings.write_text(
            '[registries.company]\nindex = "https://example.org/index"\n'
        )
        self.assertNotIn("continue", self.hook())
        self.call_log.unlink()
        settings.write_text('[registries.company]\nmin-publish-age = "0"\n')
        self.assertIs(self.hook()["continue"], False)
        self.assertFalse(self.call_log.exists())

    def test_resolver_failure_cannot_pass_as_cooldown(self):
        self.assertIs(self.hook(PROBE_TEST_FAIL="1")["continue"], False)

    def test_missing_cargo_cannot_pass(self):
        (self.bin / "cargo").unlink()
        self.assertIs(self.hook()["continue"], False)

    def test_subdirectory_of_rust_project_is_checked(self):
        subdirectory = self.project / "src"
        subdirectory.mkdir()
        self.assertIs(
            self.hook(subdirectory, PROBE_TEST_VERSION="1.0.1")["continue"], False
        )

    def test_shared_hook_checks_even_before_a_manifest_is_created(self):
        self.assertIs(
            self.hook(self.root, PROBE_TEST_VERSION="1.0.1")["continue"], False
        )

    def test_shared_command_finds_script_from_a_subdirectory_with_spaces(self):
        with Path(CONFIG).open("rb") as config:
            command = tomllib.load(config)["hooks"]["SessionStart"][0]["hooks"][0][
                "command"
            ]
        scripts = self.project / "scripts"
        scripts.mkdir()
        (scripts / "codex-cargo-cooldown.py").write_bytes(Path(HOOK).read_bytes())
        (self.project / ".cargo").mkdir()
        (self.project / ".cargo/config.toml").write_bytes(POLICY_PATH.read_bytes())
        (self.bin / "python3").symlink_to(sys.executable)
        git = self.bin / "git"
        git.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "assert sys.argv[1:] == ['rev-parse', '--show-toplevel']\n"
            "print(os.environ['PROBE_TEST_PROJECT_ROOT'])\n"
        )
        git.chmod(0o755)
        subdirectory = self.project / "nested directory"
        subdirectory.mkdir()
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", command],
            cwd=subdirectory,
            env=self.env | {"PROBE_TEST_PROJECT_ROOT": str(self.project)},
            input=json.dumps(
                {"cwd": str(subdirectory), "hook_event_name": "SessionStart"}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("continue", json.loads(result.stdout))
        self.assertTrue(self.call_log.exists())

    def test_missing_working_directory_is_reported(self):
        self.assertIs(self.hook(self.root / "missing")["continue"], False)


class CooldownIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="cooldown-integration-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "project"
        self.home = self.root / "cargo home"
        self.home.mkdir()
        self.config = self.project / ".cargo/config.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(POLICY_PATH.read_bytes())

    def probe(self, **environment):
        return subprocess.run(
            [sys.executable, HOOK, "--probe"],
            cwd=self.project,
            env=dict(os.environ, CARGO_HOME=str(self.home)) | environment,
            capture_output=True,
            text=True,
        )

    def test_real_cargo_selects_recent_fixture_when_cooldown_is_disabled(self):
        # A malformed recent index entry could otherwise make the probe falsely
        # pass. Resolve the actual fixtures with a real Cargo and no cooldown.
        self.config.write_text(
            '[registry]\nglobal-min-publish-age = "0"\n'
            '[resolver]\nincompatible-publish-age = "allow"\n'
        )
        result = self.probe()
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "cooldown 期間内の検証用パッケージを除外しませんでした", result.stderr
        )

    def test_effective_cooldown_policy(self):
        policy = Path(POLICY_PATH).read_text()
        redirected = self.project / "Cargo.lock"
        redirected.write_text("untouched")
        cases = [
            ("shared policy", policy, {}, 0),
            (
                "shortened cooldown",
                policy.replace('"7 days"', '"6 days"'),
                {},
                1,
            ),
            ("zero duration", policy.replace('"7 days"', '"0"'), {}, 1),
            ("allow policy", policy.replace('"deny"', '"allow"'), {}, 1),
            ("no policy", "", {}, 1),
            (
                "environment allow",
                policy,
                {"CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE": "allow"},
                1,
            ),
            (
                "environment zero",
                policy,
                {"CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE": "0"},
                1,
            ),
        ]
        for label, content, overrides, expected_status in cases:
            with self.subTest(policy=label):
                self.config.write_text(content)
                result = self.probe(
                    CARGO_RESOLVER_LOCKFILE_PATH=str(redirected), **overrides
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)
                if expected_status:
                    # A resolver error is not proof that a disabled policy was detected.
                    self.assertIn(
                        "cooldown 期間内の検証用パッケージを除外しませんでした",
                        result.stderr,
                    )
                self.assertEqual(redirected.read_text(), "untouched")

    def test_per_registry_overrides_are_rejected(self):
        policy = POLICY_PATH.read_text()
        for extra, overrides in (
            ('\n[registries.other]\nmin-publish-age = "0"\n', {}),
            ("", {"CARGO_REGISTRIES_OTHER_MIN_PUBLISH_AGE": "0"}),
        ):
            with self.subTest(extra=extra, overrides=overrides):
                self.config.write_text(policy + extra)
                result = self.probe(**overrides)
                self.assertEqual(result.returncode, 1)
                self.assertIn("registry 個別", result.stderr)

    def test_nested_overrides_in_ancestor_and_home_configs(self):
        ancestor = self.root / ".cargo"
        ancestor.mkdir()
        for directory in (ancestor, self.home):
            with self.subTest(directory=directory):
                (directory / "config.toml").write_text('include = ["parts/a.toml"]\n')
                parts = directory / "parts"
                parts.mkdir()
                (parts / "a.toml").write_text(
                    'include = [{ path = "../company.toml", optional = true }]\n'
                )
                result = self.probe()
                self.assertEqual(result.returncode, 0, result.stderr)
                company = directory / "company.toml"
                company.write_text(
                    '[env]\nFOO = { value = "bar", }\n'
                    '[registries.company]\nmin-publish-age = "0"\n'
                )
                result = self.probe()
                self.assertEqual(result.returncode, 1)
                self.assertIn("registry 個別", result.stderr)
                company.unlink()

    def test_invalid_home_includes_fail_closed(self):
        for contents in (
            'include = ["missing.toml"]',
            'include = ["./config.toml"]',
            'include = [{ path = "invalid.toml", optional = true }]',
        ):
            with self.subTest(contents=contents):
                (self.home / "invalid.toml").write_text("invalid = [")
                (self.home / "config.toml").write_text(contents)
                result = self.probe()
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)

    def test_busy_cache_does_not_block_or_discard_cargo_home_config(self):
        self.config.unlink()
        (self.home / "config.toml").write_text(
            'include = ["../policy.toml"]\n[env]\nFOO = { value = "bar", }\n'
        )
        (self.root / "policy.toml").write_bytes(POLICY_PATH.read_bytes())
        with (self.home / ".package-cache").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.probe()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            {p.name for p in self.home.iterdir()}, {"config.toml", ".package-cache"}
        )

    def test_cargo_keeps_config_precedence_with_an_isolated_cache(self):
        (self.home / "config.toml").write_text(
            '[registries.ignored]\nmin-publish-age = "0"\n'
        )
        (self.home / "config").write_text(
            'include = ["policy.toml"]\n[registry]\nglobal-min-publish-age = "0"\n'
        )
        (self.home / "policy.toml").write_bytes(POLICY_PATH.read_bytes())
        result = self.probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.config.unlink()
        result = self.probe()
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "cooldown 期間内の検証用パッケージを除外しませんでした", result.stderr
        )
        (self.home / "config").write_text('include = ["policy.toml"]\n')
        result = self.probe()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cargo_home_already_discovered_from_cwd_is_only_loaded_once(self):
        alias = self.root / "alias"
        alias.symlink_to(self.config.parent)
        self.config.write_text('include = ["../policy.toml"]\n')
        (self.project / "policy.toml").write_bytes(POLICY_PATH.read_bytes())
        # Loading the same config via the alias would read the wrong include.
        (self.root / "policy.toml").write_text(
            'registries.company.min-publish-age = "0"\n'
        )
        result = self.probe(CARGO_HOME=str(alias))
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
