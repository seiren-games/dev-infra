#!/usr/bin/env python3
# このファイルは https://github.com/seiren-games/dev-infra で管理されています。様々なリポジトリで共有することが目的のファイルです。
"""Check Cargo's effective cooldown without changing the project or its policy."""

from collections.abc import Iterator
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

DEPENDENCY = "codex-cooldown-probe-dependency"
OLD_VERSION = "1.0.0"
NEW_VERSION = "1.0.1"
REGISTRY_OVERRIDE = "registry 個別の min-publish-age は設定できません。"


def configured_age() -> datetime.timedelta:
    # Read the managed policy beside this script, independent of Cargo's cwd.
    policy = Path(__file__).resolve().parents[1] / ".cargo/config.toml"
    with policy.open("rb") as file:
        age = tomllib.load(file)["registry"]["global-min-publish-age"]
    days, unit = age.split()
    if unit != "days" or int(days) < 1:
        raise ValueError("共有の cooldown は正の整数と days で指定してください。")
    return datetime.timedelta(days=int(days))


def create_probe(root: Path) -> Path:
    registry = root / "registry"
    index = registry / "index" / DEPENDENCY[:2] / DEPENDENCY[2:4] / DEPENDENCY
    index.parent.mkdir(parents=True)
    # Only the index is needed for lockfile generation. Bracket the configured
    # cutoff with a minute of slack for the subprocess timeout and rounding.
    cutoff = datetime.datetime.now(datetime.timezone.utc) - configured_age()
    entries = []
    for version, published in (
        (OLD_VERSION, cutoff),
        (NEW_VERSION, cutoff + datetime.timedelta(minutes=1)),
    ):
        entries.append(
            json.dumps(
                {
                    "name": DEPENDENCY,
                    "vers": version,
                    "deps": [],
                    "cksum": "0" * 64,
                    "features": {},
                    "yanked": False,
                    "pubtime": published.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
        )
    index.write_text("\n".join(entries) + "\n")
    (root / "Cargo.toml").write_text(
        '[package]\nname = "codex-cooldown-probe"\nversion = "0.0.0"\n'
        'edition = "2021"\n[workspace]\n[dependencies]\n'
        f'{DEPENDENCY} = "1"\n'
    )
    (root / "src").mkdir()
    (root / "src/lib.rs").touch()
    return registry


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
        if child.suffix != ".toml":
            raise ValueError(invalid)
        if entry.get("optional") is True and not child.exists():
            continue
        yield child


def checked_config_files(directory: Path) -> set[Path]:
    # Cargo prefers the extensionless file when both names exist.
    config = directory / "config"
    if not config.exists():
        config = directory / "config.toml"
    if not config.exists():
        return set()

    files: set[Path] = set()
    pending = [config]
    while pending:
        path = pending.pop()
        if path in files:
            # Visit each file once. Cargo diagnoses cycles when merging.
            continue
        files.add(path)
        document = tomllib.loads(path.read_text(encoding="utf-8-sig"))

        # A crates.io resolution cannot detect overrides for other registries.
        # Any definition is forbidden, so no config merging is needed here.
        registries = document.get("registries", {})
        if not isinstance(registries, dict):
            raise ValueError(f"Cargo の registries 設定が不正です。({path})")
        for entry in registries.values():
            if not isinstance(entry, dict):
                raise ValueError(f"Cargo の registry 設定が不正です。({path})")
            if "min-publish-age" in entry:
                raise RuntimeError(f"{REGISTRY_OVERRIDE} ({path})")

        pending.extend(included_files(path, document.get("include", [])))
    return files


def prepare_cargo_home(root: Path) -> Path:
    for key in os.environ:
        if key.startswith("CARGO_REGISTRIES_") and key.endswith("_MIN_PUBLISH_AGE"):
            raise RuntimeError(f"{REGISTRY_OVERRIDE} ({key})")

    cwd = Path.cwd()
    directories = [parent / ".cargo" for parent in (cwd, *cwd.parents)]
    for directory in directories:
        checked_config_files(directory)

    # Cargo still discovers ancestor configs from cwd. Do not load the same
    # directory a second time at Cargo-home priority.
    home = Path(os.path.abspath(os.environ.get("CARGO_HOME") or Path.home() / ".cargo"))
    if home.resolve() in {directory.resolve() for directory in directories}:
        return root

    # Give Cargo a private cache and lock. Mirror only the config files at
    # their original relative locations, including paths above CARGO_HOME.
    # Cargo itself still merges includes, project config and environment.
    files = checked_config_files(home)
    if not files:
        return root
    for path in files:
        link = root / path.relative_to(path.anchor)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(path)
    return root / home.relative_to(home.anchor)


def check_cooldown() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-cargo-cooldown-") as directory:
        root = Path(directory)
        home = prepare_cargo_home(root / "home")
        registry = create_probe(root)
        # Keep the session cwd: Cargo loads its configuration from cwd, even
        # when --manifest-path points elsewhere. Keep the lockfile inside the
        # probe even if the project normally redirects it elsewhere.
        lockfile = root / "lock" / "Cargo.lock"
        lockfile.parent.mkdir()
        result = subprocess.run(
            [
                "cargo",
                "generate-lockfile",
                "--offline",
                "--manifest-path",
                str(root / "Cargo.toml"),
                "--config",
                'source.crates-io.replace-with="codex-cooldown-probe"',
                "--config",
                f"source.codex-cooldown-probe.local-registry={json.dumps(str(registry))}",
            ],
            env=dict(
                os.environ,
                CARGO_HOME=str(home),
                CARGO_RESOLVER_LOCKFILE_PATH=str(lockfile),
            ),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            # Do not forward arbitrary Cargo config/credential diagnostics into
            # model context. A failed command is never counted as a passing probe.
            raise RuntimeError(
                f"Cargo の cooldown 検証用の依存解決に失敗しました (exit {result.returncode})。"
            )
        with lockfile.open("rb") as file:
            packages = tomllib.load(file)["package"]
        selected = [p["version"] for p in packages if p["name"] == DEPENDENCY]
        if selected != [OLD_VERSION]:
            raise RuntimeError(
                "Cargo が cooldown 期間内の検証用パッケージを除外しませんでした。"
                "Nix 開発環境の Cargo と .cargo/config.toml を確認してください。"
            )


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
            'cd -- "$1" && exec "$2" "$3" --probe',
            "codex-cargo-cooldown",
            str(cwd),
            sys.executable,
            str(Path(__file__).resolve()),
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            "ログインシェルで Cargo の cooldown の有効性を確認できませんでした。"
            "PATH と cooldown 設定を修正するまで依存追加・更新を実行しないでください。"
        )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                "Bash ログイン後の Cargo で、cooldown 期間内の検証用パッケージが"
                "新しい依存解決から除外されることを確認しました。"
                "これは起動時の crates.io 用 cooldown の動作確認です。"
            ),
        }
    }


def main() -> int:
    if sys.argv[1:] == ["--probe"]:
        try:
            check_cooldown()
        except (
            OSError,
            ValueError,
            KeyError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as error:
            print(f"Cargo cooldown: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        if sys.argv[1:]:
            raise ValueError(
                "引数は不要です。単独の動作確認には --probe を使ってください。"
            )
        output = session_start()
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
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
