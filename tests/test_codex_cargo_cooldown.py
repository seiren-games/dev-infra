"""Test SessionStart handling and cooldown detection with real Cargo."""

import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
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


def mock_nix(directory: Path) -> None:
    # The build sandbox has no Nix daemon. Return the real checker that Nix
    # built from dev-infra, keeping it off the login shell's PATH.
    checker = shutil.which("check-cargo-cooldown")
    if checker is None:
        raise RuntimeError("Run the tests in the Rust development environment.")
    shell = {"variables": {"PATH": {"value": str(Path(checker).parent)}}}
    nix = directory / "nix"
    nix.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "assert sys.argv[1] == 'print-dev-env' and '--no-update-lock-file' in sys.argv\n"
        f"print({json.dumps(shell)!r})\n"
    )
    nix.chmod(0o755)


class SessionStartTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="cooldown-hook-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "rust project"
        self.project.mkdir()
        (self.project / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
        (self.project / ".cargo").mkdir()
        (self.project / ".cargo/config.toml").write_bytes(POLICY_PATH.read_bytes())
        self.hook_path = self.project / "scripts" / HOOK.name
        self.hook_path.parent.mkdir()
        shutil.copyfile(HOOK, self.hook_path)
        self.original_files = set(self.project.iterdir())
        self.bin = self.root / "bin"
        self.bin.mkdir()
        mock_nix(self.bin)
        (self.bin / "cargo").symlink_to(shutil.which("cargo"))
        shell = self.bin / "bash"
        shell.write_text(
            f"#!{BASH}\n"
            "if [[ -n ${PROBE_TEST_LOGIN_AGE:-} ]]; then\n"
            '  export CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE="$PROBE_TEST_LOGIN_AGE"\n'
            "fi\n"
            f'exec {shlex.quote(BASH)} --noprofile --norc "$@"\n'
        )
        shell.chmod(0o755)
        self.env = dict(
            os.environ,
            CARGO_HOME=str(self.root / "cargo home"),
            PATH=str(self.bin),
            SHELL=str(shell),
        )

    def hook(self, cwd=None, **env):
        result = subprocess.run(
            [sys.executable, self.hook_path],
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

    def test_success_leaves_project_and_cache_untouched(self):
        output = self.hook()
        self.assertNotIn("continue", output)
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(set(self.project.iterdir()), self.original_files)
        self.assertFalse(Path(self.env["CARGO_HOME"]).exists())

    def test_synced_hook_uses_the_locked_policy_as_its_reference(self):
        config = self.project / ".cargo/config.toml"
        config.write_text(POLICY_PATH.read_text().replace("7 days", "6 days"))
        output = self.hook()
        self.assertIs(output["continue"], False)
        self.assertIn("cooldown", output["systemMessage"])
        self.assertTrue(output["stopReason"])

    def test_environment_after_login_is_checked(self):
        output = self.hook(PROBE_TEST_LOGIN_AGE="0")
        self.assertIs(output["continue"], False)

    def test_cargo_clock_and_config_search_overrides_stop_the_session(self):
        for name, value in (
            ("__CARGO_TEST_INVOCATION_TIME", "2099-01-01T00:00:00Z"),
            ("__CARGO_TEST_ROOT", str(self.project)),
        ):
            with self.subTest(name=name):
                self.assertIs(self.hook(**{name: value})["continue"], False)

    def test_shell_function_cannot_mask_the_locked_cargo(self):
        output = self.hook(**{"BASH_FUNC_cargo%%": "() { return 0; }"})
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
        settings.write_text('[registries.company]\nmin-publish-age = "0"\n')
        self.assertIs(self.hook()["continue"], False)

    def test_invalid_age_stops_session_without_disclosing_the_value(self):
        output = self.hook(CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE="private diagnostic")
        self.assertIs(output["continue"], False)

    def test_missing_cargo_cannot_pass(self):
        (self.bin / "cargo").unlink()
        self.assertIs(self.hook()["continue"], False)

    def test_missing_locked_checker_stops_the_session(self):
        (self.bin / "nix").unlink()
        self.assertIs(self.hook()["continue"], False)

    def test_subdirectory_of_rust_project_is_checked(self):
        subdirectory = self.project / "src"
        subdirectory.mkdir()
        self.assertNotIn("continue", self.hook(subdirectory))
        (subdirectory / ".cargo").mkdir()
        (subdirectory / ".cargo/config.toml").write_text(
            'registry.global-min-publish-age = "0"\n'
        )
        self.assertIs(self.hook(subdirectory)["continue"], False)

    def test_shared_hook_checks_even_before_a_manifest_is_created(self):
        self.assertIs(self.hook(self.root)["continue"], False)
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_bytes(POLICY_PATH.read_bytes())
        self.assertNotIn("continue", self.hook(self.root))

    def test_shared_command_finds_script_from_a_subdirectory_with_spaces(self):
        with Path(CONFIG).open("rb") as config:
            command = tomllib.load(config)["hooks"]["SessionStart"][0]["hooks"][0][
                "command"
            ]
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

    def check(self, *args, **environment):
        return subprocess.run(
            ["check-cargo-cooldown", *args],
            cwd=self.project,
            env=dict(os.environ, CARGO_HOME=str(self.home)) | environment,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_settings_and_environment_must_match_the_locked_policy(self):
        policy = POLICY_PATH.read_text()
        for content, overrides in (
            (policy.replace("7 days", "6 days"), {}),
            (policy.replace('"deny"', '"allow"'), {}),
            ("", {}),
            (policy, {"CARGO_RESOLVER_INCOMPATIBLE_PUBLISH_AGE": "allow"}),
            (policy, {"CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE": "604770 seconds"}),
            (policy, {"CARGO_REGISTRY_GLOBAL_MIN_PUBLISH_AGE": "0"}),
        ):
            with self.subTest(content=content, overrides=overrides):
                self.config.write_text(content)
                for args in ((), ("--resolve",)):
                    result = self.check(*args, **overrides)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("共有設定", result.stderr)

    def test_only_resolver_mode_executes_cargo(self):
        # Supply a recording executable as both the Nix and PATH binary.
        cargo = self.root / "cargo"
        marker = self.root / "called"
        cargo.write_text(
            f"#!{BASH}\necho called > {shlex.quote(str(marker))}\nexit 101\n"
        )
        cargo.chmod(0o755)
        command = [sys.executable, HOOK, "--check", POLICY_PATH, cargo]
        env = dict(os.environ, PATH=str(self.root), CARGO_HOME=str(self.home))
        for args in ([], ["--resolve"]):
            result = subprocess.run(
                command + args,
                env=env,
                cwd=self.project,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, int(bool(args)), result.stderr)
            self.assertEqual(marker.exists(), bool(args))

    def test_untrusted_cargo_is_never_executed(self):
        cargo = self.root / "cargo"
        marker = self.root / "called"
        cargo.write_text(f"#!{BASH}\necho called > {shlex.quote(str(marker))}\n")
        cargo.chmod(0o755)
        for args in ((), ("--resolve",)):
            result = self.check(*args, PATH=f"{self.root}:{os.environ['PATH']}")
            self.assertEqual(result.returncode, 1)
            self.assertIn("PATH の Cargo", result.stderr)
            self.assertFalse(marker.exists())

    def test_real_resolver_uses_only_the_fixture_and_private_lockfiles(self):
        lockfile = self.project / "Cargo.lock"
        lockfile.write_text("untouched")
        self.config.write_text(
            POLICY_PATH.read_text()
            + '\n[patch.crates-io]\nremote = { git = "https://example.invalid/other" }\n'
        )
        (self.home / "config.toml").write_text(
            '[patch.crates-io]\nother = { path = "other" }\n'
        )
        with (self.home / ".package-cache").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for args in ((), ("--resolve",)):
                result = self.check(
                    *args,
                    TMPDIR=str(self.project),
                    CARGO_RESOLVER_LOCKFILE_PATH=str(lockfile),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lockfile.read_text(), "untouched")
        self.assertEqual(
            {p.name for p in self.home.iterdir()}, {"config.toml", ".package-cache"}
        )

    def test_per_registry_overrides_are_rejected(self):
        policy = POLICY_PATH.read_text()
        for extra, overrides in (
            ('\n[registries.other]\nmin-publish-age = "0"\n', {}),
            ("", {"CARGO_REGISTRIES_OTHER_MIN_PUBLISH_AGE": "0"}),
        ):
            with self.subTest(extra=extra, overrides=overrides):
                self.config.write_text(policy + extra)
                result = self.check(**overrides)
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
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
                company = directory / "company.toml"
                company.write_text(
                    '[env]\nFOO = { value = "bar", }\n'
                    '[registries.company]\nmin-publish-age = "0"\n'
                )
                result = self.check()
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
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)

    def test_extensionless_config_and_project_precedence(self):
        (self.home / "config.toml").write_text(
            '[registries.ignored]\nmin-publish-age = "0"\n'
        )
        (self.home / "config").write_text(
            'include = ["policy.toml"]\n[registry]\nglobal-min-publish-age = "0"\n'
        )
        (self.home / "policy.toml").write_bytes(POLICY_PATH.read_bytes())
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.config.unlink()
        result = self.check()
        self.assertEqual(result.returncode, 1)
        (self.home / "config").write_text('include = ["policy.toml"]\n')
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_settings_are_merged_per_key_in_cargo_order(self):
        (self.home / "config.toml").write_text(
            'registry.global-min-publish-age = "0"\nresolver.incompatible-publish-age = "allow"\n'
        )
        ancestor = self.root / ".cargo"
        ancestor.mkdir()
        (ancestor / "config.toml").write_text(
            'resolver.incompatible-publish-age = "deny"\n'
        )
        (self.config.parent / "disabled.toml").write_text(
            'registry.global-min-publish-age = "0"\n'
        )
        (self.config.parent / "enabled.toml").write_text(
            'registry.global-min-publish-age = "7 days"\n'
        )
        for first, last, expected in (
            ("disabled", "enabled", 0),
            ("enabled", "disabled", 1),
        ):
            with self.subTest(last=last):
                self.config.write_text(f'include = ["{first}.toml", "{last}.toml"]\n')
                result = self.check()
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_cargo_home_already_discovered_from_cwd_is_only_loaded_once(self):
        alias = self.root / "alias"
        alias.symlink_to(self.config.parent)
        self.config.write_text('include = ["../policy.toml"]\n')
        (self.project / "policy.toml").write_bytes(POLICY_PATH.read_bytes())
        # Loading the same config via the alias would read the wrong include.
        (self.root / "policy.toml").write_text(
            'registries.company.min-publish-age = "0"\n'
        )
        result = self.check(CARGO_HOME=str(alias))
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
