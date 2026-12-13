# dev-infra

複数のプロジェクトで開発環境や開発ルールを揃えるための共通設定集です。現在は Rust 向けの設定を提供しています。

- 開発ツールとコード整形・品質チェック
- GitHub Actions によるテストと依存関係の脆弱性チェック
- VS Code の開発設定
- AI コーディング支援用のルール

導入先のプロジェクトでは、Nix を使った開発環境の設定が必要です。環境の自動読み込みには direnv と nix-direnv を使用します。

導入済みプロジェクトの共通設定を更新するには、Linux（WSL を含む）で、プロジェクト直下の `sync.py` を実行します。Python 3、Nix、インターネット接続が必要です。

```sh
python3 sync.py
```

利用側で変更したファイルが競合すると、そのファイルは上書きされません。表示された内容を確認・調整してから再実行してください。

## Rust の依存更新

共有の `.cargo/config.toml` で [Cargo の cooldown](https://doc.rust-lang.org/cargo/reference/config.html#registryglobal-min-publish-age) を設定しています。公開日時がわかるレジストリ依存について、新しい依存解決から公開後7日未満の版を除外します。既存の `Cargo.lock` にある版はそのまま使えます。

従来の環境から移行するときは、導入先で `python3 sync.py` を実行した後、次のコマンドで動作を確認してください。

```sh
nix develop --no-update-lock-file --command cargo --version
nix develop --no-update-lock-file --command check-cargo-cooldown --resolve
```

`sync.py` が更新する Nix input は `dev-infra` だけです。導入先の `nixpkgs` が stable Rust 1.100 以上を提供していない場合は、`nix flake update nixpkgs` で更新し、`flake.lock` の差分を確認してください。

### 起動時の設定チェック

direnv と Codex の起動時に `check-cargo-cooldown` が設定を読み取ります。Cargo の実行や依存解決は行いません。Codex は `nix print-dev-env` で導入先の開発環境から検証コマンドを取得し、Bash ログイン後の環境を調べます。

- `PATH` の Cargo が共有の Nix 開発環境の実行ファイルを指していることを確認します。シンボリックリンクは使えます。rustup や独自のラッパーが優先されている場合は検証が止まります。
- `registry.global-min-publish-age` と `resolver.incompatible-publish-age` を、`flake.lock` で固定した dev-infra の共有設定と比較します。設定ファイルの値と、指定されている環境変数の値はそれぞれ一致する必要があります。期間は同じ長さでも表記が違えば不一致になります。
- 全レジストリに同じ期間を適用するため、レジストリごとの `min-publish-age` は禁止しています。カレントディレクトリとその祖先、`$CARGO_HOME`、そこから [`include`](https://doc.rust-lang.org/cargo/reference/config.html#include) された設定、環境変数が検査対象です。

### CI での動作確認

CI と dev-infra のテストは `check-cargo-cooldown --resolve` を実行します。設定チェックに続き、一時ディレクトリ内のレジストリでオフラインの依存解決を2回行います。共有設定がない場合は公開直後の最新版、適用した場合は期間を経過した版が選ばれることを確認します。プロジェクトの依存関係や通常の Cargo キャッシュは使いません。

## Git hook

clone ごとに一度だけ、リポジトリ直下で Git hook を有効化してください。コミット・プッシュ時のチェックに必要です。

```sh
git config --local core.hooksPath .githooks
```

ライセンス: [MIT](LICENSE)
