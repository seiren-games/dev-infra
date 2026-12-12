# このファイルを各リポジトリに配置する必要はありません。

{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.devInfra.rust.devEnvironment;

  # Cargo accepts TOML 1.1. Use the same tomllib for the check and SessionStart.
  python = if lib.versionAtLeast pkgs.python3.version "3.15" then pkgs.python3 else pkgs.python315;

  # Read the expected duration from the locked dev-infra input, while Cargo
  # resolves with the consuming project's configuration and environment.
  cargoCooldownCheck = pkgs.writeShellScriptBin "check-cargo-cooldown" ''
    exec ${python}/bin/python3 ${../..}/scripts/codex-cargo-cooldown.py --probe
  '';

  rustToolchainFreshnessCheck = pkgs.writeShellApplication {
    name = "check-rust-toolchain-freshness";
    runtimeInputs = with pkgs; [
      coreutils
      curl
    ];
    text = builtins.readFile ../../scripts/check-rust-toolchain-freshness;
  };

  # Stable Cargo supports min-publish-age from 1.100. Some nixpkgs revisions
  # ship that toolchain while still defaulting to 1.99.
  rustPackages =
    if lib.versionAtLeast pkgs.cargo.version "1.100" then
      pkgs.rustPackages
    else
      pkgs.rustPackages_1_100 or (throw "Update nixpkgs to provide stable Rust 1.100 or newer");

  sharedPackages = [
    rustPackages.cargo
    rustPackages.clippy
    rustPackages.rustc
    rustPackages.rustfmt
    pkgs.cargo-audit
    pkgs.cargo-cross
    python
    pkgs.tombi
    cargoCooldownCheck
    rustToolchainFreshnessCheck
  ];
in
{
  options.devInfra.rust.devEnvironment = {
    packages = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = [ ];
      description = ''
        Additional tool packages exposed by the shared Rust development environment.
      '';
    };

    package = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      description = ''
        Internal combined PATH used by the shared Rust development shell.
      '';
    };

    devShell = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      description = ''
        Project-scoped development shell with the stable Rust toolchain.
      '';
    };
  };

  config.devInfra.rust.devEnvironment = {
    package = pkgs.buildEnv {
      name = "dev-infra-rust-dev-environment";
      paths = sharedPackages ++ cfg.packages;
    };

    devShell = pkgs.mkShell {
      name = "dev-infra-rust-dev-environment";
      packages = [ cfg.package ];
    };
  };
}
