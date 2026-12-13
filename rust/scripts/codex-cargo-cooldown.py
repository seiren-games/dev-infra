#!/usr/bin/env python3
# このファイルは https://github.com/seiren-games/dev-infra で管理されています。様々なリポジトリで共有することが目的のファイルです。
"""Check Cargo's effective cooldown without changing the project or its policy."""

from collections.abc import Iterator
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

REGISTRY_OVERRIDE = "registry 個別の min-publish-age は設定できません。"
COOLDOWN_KEYS = (
    ("registry", "global-min-publish-age"),
    ("resolver", "incompatible-publish-age"),
)


def included_files(path: Path, includes: object) -> Iterator[Path]:
    invalid = f"Cargo の include 設定が不正です。({path})"
    if not isinstance(includes, list):
        raise ValueError(invalid)
    for entry in includes:
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError(invalid)
        # Like Cargo, normalize '..' relative to the including file without
        # resolving symlinks. An absolute include keeps its own location.
        child = Path(os.path.abspath(path.parent / entry["path"]))
        if child.suffix != ".toml" or not isinstance(
            entry.get("optional", False), bool
        ):
            raise ValueError(invalid)
        if entry.get("optional") is True and not child.exists():
            continue
        yield child


def read_cooldown(path: Path, seen: set[Path]) -> dict[str, str]:
    if path in seen:
        raise ValueError(f"Cargo の include が循環または重複しています。({path})")
    seen.add(path)
    document = tomllib.loads(path.read_text(encoding="utf-8-sig"))

    # A crates.io resolution cannot detect overrides for other registries.
    registries = document.get("registries", {})
    if not isinstance(registries, dict):
        raise ValueError(f"Cargo の registries 設定が不正です。({path})")
    for entry in registries.values():
        if not isinstance(entry, dict):
            raise ValueError(f"Cargo の registry 設定が不正です。({path})")
        if "min-publish-age" in entry:
            raise RuntimeError(f"{REGISTRY_OVERRIDE} ({path})")

    # For these two scalar settings, later includes take precedence, and
    # the including file takes precedence over all of its includes.
    settings: dict[str, str] = {}
    for child in included_files(path, document.get("include", [])):
        settings.update(read_cooldown(child, seen))
    for table, key in COOLDOWN_KEYS:
        values = document.get(table, {})
        if not isinstance(values, dict) or (
            key in values and not isinstance(values[key], str)
        ):
            raise ValueError(f"Cargo の {table}.{key} 設定が不正です。({path})")
        if key in values:
            settings[f"{table}.{key}"] = values[key]
    return settings


def config_file(directory: Path) -> Path | None:
    # Cargo prefers the extensionless file when both names exist.
    for name in ("config", "config.toml"):
        path = directory / name
        if path.exists():
            return path
    return None


def check_settings(policy: Path, cargo: Path) -> None:
    # Never execute the PATH entry to establish its own identity.
    selected = shutil.which("cargo")
    if not selected or not cargo.samefile(selected):
        raise RuntimeError("PATH の Cargo が共有の Nix 開発環境のものと一致しません。")

    for key in os.environ:
        # Stable Cargo also honors these test overrides for its clock and
        # the directory where it stops looking for ancestor configs.
        if key in ("__CARGO_TEST_INVOCATION_TIME", "__CARGO_TEST_ROOT"):
            raise RuntimeError(f"Cargo のテスト用環境変数 {key} を解除してください。")
        if key.startswith("CARGO_REGISTRIES_") and key.endswith("_MIN_PUBLISH_AGE"):
            raise RuntimeError(f"{REGISTRY_OVERRIDE} ({key})")

    cwd = Path.cwd()
    directories = [parent / ".cargo" for parent in (cwd, *cwd.parents)]
    original = Path(
        os.path.abspath(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    )
    if original.resolve() not in {directory.resolve() for directory in directories}:
        directories.append(original)

    # Only these two scalar keys need precedence. No Cargo invocation or
    # temporary copy of the user's configuration is needed at startup.
    settings: dict[str, str] = {}
    for directory in reversed(directories):
        if path := config_file(directory):
            settings.update(read_cooldown(path, set()))

    with policy.open("rb") as file:
        expected = tomllib.load(file)
    for table, key in COOLDOWN_KEYS:
        name = f"{table}.{key}"
        value = expected[table][key]
        if settings.get(name) != value:
            raise RuntimeError(f"{name} が共有設定の {value!r} と一致しません。")
        variable = "CARGO_" + name.upper().replace(".", "_").replace("-", "_")
        if os.environ.get(variable, value) != value:
            raise RuntimeError(f"{variable} が共有設定の {value!r} と一致しません。")


def check_resolver(policy: Path, cargo: Path) -> None:
    """CI only. Resolve the same offline fixture with and without the locked policy."""
    with policy.open("rb") as file:
        age = tomllib.load(file)["registry"]["global-min-publish-age"]
    days, unit = age.split()
    if unit != "days" or int(days) < 1:
        raise ValueError("共有の cooldown は正の整数と days で指定してください。")

    with tempfile.TemporaryDirectory(prefix="cargo-cooldown-") as directory:
        root = Path(directory)
        registry = root / "registry"
        index = registry / "index/co/ol/cooldown-test"
        index.parent.mkdir(parents=True)
        now = datetime.datetime.now(datetime.timezone.utc)
        with index.open("w") as file:
            for version, published in (
                ("1.0.0", now - datetime.timedelta(days=int(days))),
                ("1.0.1", now),
            ):
                entry = {
                    "name": index.name,
                    "vers": version,
                    "deps": [],
                    "cksum": "0" * 64,
                    "features": {},
                    "yanked": False,
                    "pubtime": published.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                print(json.dumps(entry), file=file)
        manifest = root / "Cargo.toml"
        manifest.write_text(
            '[package]\nname = "probe"\nversion = "0.0.0"\nedition = "2021"\n'
            '[lib]\npath = "lib.rs"\n[workspace]\n[dependencies]\ncooldown-test = "1"\n'
        )
        (root / "lib.rs").touch()
        # Start in the Nix store, outside the project and TMPDIR hierarchy.
        # Both runs have a fresh lockfile and no ambient Cargo configuration.
        for enabled, expected in ((False, "1.0.1"), (True, "1.0.0")):
            lockfile = root / expected / "Cargo.lock"
            lockfile.parent.mkdir()
            result = subprocess.run(
                [
                    cargo,
                    "generate-lockfile",
                    "--offline",
                    "--manifest-path",
                    manifest,
                    "--config",
                    'source.crates-io.replace-with="probe"',
                    "--config",
                    f"source.probe.local-registry={json.dumps(str(registry), ensure_ascii=False)}",
                    *(["--config", policy] if enabled else []),
                ],
                cwd=policy.parent,
                env={
                    "HOME": str(root),
                    "CARGO_HOME": str(root / "home"),
                    "CARGO_RESOLVER_LOCKFILE_PATH": str(lockfile),
                    "PATH": str(cargo.parent),
                },
                capture_output=True,
                timeout=15,
                check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    f"検証用パッケージの依存解決に失敗しました (exit {result.returncode})。"
                )
            with lockfile.open("rb") as file:
                packages = tomllib.load(file)["package"]
            versions = [p["version"] for p in packages if p["name"] == index.name]
            if versions != [expected]:
                raise RuntimeError(
                    f"Cargo の動作検証で {index.name} {expected} が選択されませんでした。"
                )


def locked_checker() -> str:
    # Look up CI's program in the locked shell without running its shellHook
    # or replacing the login shell's Cargo, config or environment.
    result = subprocess.run(
        ["nix", "print-dev-env", "--json", "--no-update-lock-file", ".#default"],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("プロジェクトの Nix 開発環境を取得できませんでした。")
    path = json.loads(result.stdout)["variables"]["PATH"]["value"]
    checker = shutil.which("check-cargo-cooldown", path=path)
    if not checker or not os.path.isabs(checker):
        raise RuntimeError(
            "Nix 開発環境の check-cargo-cooldown を取得できませんでした。"
        )
    return checker


def session_start() -> dict:
    event = json.load(sys.stdin)
    cwd = Path(event["cwd"])
    if not cwd.is_absolute() or not cwd.is_dir():
        raise ValueError("SessionStart の cwd が有効な絶対パスではありません。")
    shell = os.environ["SHELL"]
    if not Path(shell).is_absolute() or Path(shell).name != "bash":
        raise ValueError("この cooldown 検証は Bash ログインシェルを対象としています。")
    result = subprocess.run(
        [
            shell,
            "-lc",
            'cd -- "$1" && [[ $(type -t cargo) == file ]] && exec "$2"',
            "codex-cargo-cooldown",
            str(cwd),
            locked_checker(),
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            "ログインシェルで Cargo の cooldown 設定を確認できませんでした。"
            "共有の Nix 開発環境の Cargo が選択されているか確認し、解決するまで依存追加・更新を実行しないでください。"
        )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                "Bash ログイン後の Cargo と cooldown 設定が共有の Nix 開発環境と一致しました。"
            ),
        }
    }


CHECK_ERRORS = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)


def main() -> int:
    if sys.argv[1:2] == ["--check"]:
        try:
            if len(sys.argv) < 4 or sys.argv[4:] not in ([], ["--resolve"]):
                raise ValueError("usage: check-cargo-cooldown [--resolve]")
            policy, cargo = Path(sys.argv[2]), Path(sys.argv[3])
            check_settings(policy, cargo)
            if sys.argv[4:]:
                check_resolver(policy, cargo)
        except CHECK_ERRORS as error:
            print(f"Cargo cooldown: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        if sys.argv[1:]:
            raise ValueError("設定の確認には check-cargo-cooldown を使ってください。")
        output = session_start()
    except CHECK_ERRORS as error:
        message = f"Cargo cooldown: {error}"
        output = {
            "continue": False,
            "stopReason": message,
            "systemMessage": message,
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": message,
            },
        }
    # SessionStart uses structured output on success to communicate a stop;
    # a bare nonzero exit is merely a failed hook, not a reliable stop request.
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
