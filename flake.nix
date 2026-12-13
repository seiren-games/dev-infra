{
  description = "Development infrastructure shared files";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  };

  outputs =
    { nixpkgs, ... }:
    let
      rustDevEnvironmentModule = import ./rust/nix/modules/dev-environment.nix;

      # nixpkgs-unstable no longer supports x86_64-darwin. Consumers using a
      # compatible nixpkgs revision can still evaluate the shared Rust module.
      systems = [
        "aarch64-darwin"
        "aarch64-linux"
        "x86_64-linux"
      ];

      forAllSystems =
        f:
        nixpkgs.lib.genAttrs systems (
          system:
          f {
            pkgs = import nixpkgs { inherit system; };
          }
        );

      evalRustDevEnvironment =
        pkgs:
        nixpkgs.lib.evalModules {
          specialArgs = { inherit pkgs; };
          modules = [
            rustDevEnvironmentModule
          ];
        };
    in
    {
      lib = {
        rustDevEnvironmentModule = rustDevEnvironmentModule;
      };

      checks = forAllSystems (
        { pkgs }:
        let
          rustDevEnvironment = evalRustDevEnvironment pkgs;
          rustDevEnvironmentPackage = rustDevEnvironment.config.devInfra.rust.devEnvironment.package;
          rustDevEnvironmentShell = rustDevEnvironment.config.devInfra.rust.devEnvironment.devShell;
        in
        {
          git-hooks = pkgs.runCommand "git-hooks-check" { nativeBuildInputs = [ pkgs.shellcheck ]; } ''
            shellcheck ${./.githooks/pre-commit} ${./scripts/check-staged}
            test -x ${./.githooks/pre-commit}
            test -x ${./scripts/check-staged}
            touch "$out"
          '';

          rust-dev-environment = rustDevEnvironmentShell;

          rust-cli-tools =
            pkgs.runCommand "rust-cli-tools-check"
              {
                nativeBuildInputs = [ rustDevEnvironmentPackage ];
              }
              ''
                cargo-audit --version \
                  | grep -Fx 'cargo-audit ${pkgs.cargo-audit.version}'
                cargo --version | grep -E '^cargo [0-9]+\.[0-9]+\.[0-9]+ '
                test "$(cargo --version | cut -d ' ' -f2)" = "$(rustc --version | cut -d ' ' -f2)"
                cargo clippy --version
                cargo fmt --version
                tombi --version \
                  | grep -F 'tombi ${pkgs.tombi.version} '
                touch "$out"
              '';

          rust-envrc = pkgs.runCommand "rust-envrc-check" { nativeBuildInputs = [ pkgs.shellcheck ]; } ''
            shellcheck ${./rust/.envrc}
            shellcheck ${./rust/scripts/check-rust-toolchain-freshness}
            touch "$out"
          '';

          rust-toolchain-freshness =
            pkgs.runCommand "rust-toolchain-freshness-check"
              {
                nativeBuildInputs = [ rustDevEnvironmentPackage ];
              }
              ''
                cat > manifests.txt <<'EOF'
                static.rust-lang.org/dist/2026-05-28/channel-rust-1.96.0.toml
                static.rust-lang.org/dist/2026-06-30/channel-rust-1.96.1.toml
                static.rust-lang.org/dist/2026-07-09/channel-rust-1.97.0.toml
                static.rust-lang.org/dist/2026-07-16/channel-rust-1.97.1.toml
                static.rust-lang.org/dist/2026-08-20/channel-rust-1.98.0.toml
                EOF

                check_freshness() {
                  check-rust-toolchain-freshness \
                    --manifest-list manifests.txt \
                    --current-date "$1" \
                    --rustc-version "$2"
                }

                # The 30-day boundary is inclusive: 1.97.0 becomes required on August 8.
                check_freshness 2026-08-07 1.96.1
                if check_freshness 2026-08-08 1.96.1; then
                  echo "rustc 1.96.1 must be rejected after the 1.97.0 grace period" >&2
                  exit 1
                fi
                check_freshness 2026-08-08 1.97.0

                # A new release must not reset the requirement for older releases.
                if check_freshness 2026-08-21 1.96.1; then
                  echo "a fresh 1.98.0 release must not make rustc 1.96.1 acceptable" >&2
                  exit 1
                fi
                check_freshness 2026-08-21 1.97.1

                # Patch releases become mandatory independently after their own grace period.
                if check_freshness 2026-08-15 1.97.0; then
                  echo "rustc 1.97.0 must be rejected after the 1.97.1 grace period" >&2
                  exit 1
                fi
                check_freshness 2026-08-15 1.97.1

                if check-rust-toolchain-freshness \
                  --manifest-list manifests.txt \
                  --current-date invalid \
                  --rustc-version 1.97.1; then
                  echo "an invalid current date must be rejected" >&2
                  exit 1
                fi

                touch "$out"
              '';

          rust-min-publish-age =
            pkgs.runCommand "rust-min-publish-age-check"
              {
                nativeBuildInputs = [ rustDevEnvironmentPackage ];
              }
              ''
                cd ${./rust}
                check-cargo-cooldown --resolve
                touch "$out"
              '';
        }
        // nixpkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          rust-python-tests =
            pkgs.runCommand "rust-python-tests"
              {
                nativeBuildInputs = [
                  rustDevEnvironmentPackage
                  pkgs.git
                ];
                DEV_INFRA_TEST_ROOT = ./.;
                DEV_INFRA_TEST_BASH = "${pkgs.bash}/bin/bash";
                DEV_INFRA_TEST_TOMBI = "${pkgs.tombi}/bin/tombi";
              }
              ''
                python3 -B -m unittest discover -s ${./tests} -p 'test_*.py' -v
                touch "$out"
              '';
        }
      );

      devShells = forAllSystems (
        { pkgs }:
        {
          default = pkgs.mkShell {
            packages = [
              pkgs.git
              pkgs.gitleaks
              pkgs.tombi
            ];
          };

          rust-dev-environment = (evalRustDevEnvironment pkgs).config.devInfra.rust.devEnvironment.devShell;
        }
      );
    };
}
