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
nix develop --no-update-lock-file --command check-cargo-cooldown
```

`sync.py` が更新する Nix input は `dev-infra` だけです。導入先の `nixpkgs` が stable Rust 1.100 以上を提供していない場合は、`nix flake update nixpkgs` で更新し、`flake.lock` の差分を確認してください。

全レジストリに同じ期間を適用するため、`check-cargo-cooldown` はレジストリごとの `min-publish-age` を検出すると失敗します。環境変数、親ディレクトリや `$CARGO_HOME` の設定、そこから [`include`](https://doc.rust-lang.org/cargo/reference/config.html#include) されたファイルも検査します。

Codex の起動時には Bash ログイン後の Cargo でも同じ検証が走ります。共有の Nix 開発環境には [TOML 1.1 対応の Python](https://docs.python.org/3.15/library/tomllib.html) が含まれます。Nix 内でのみ成功する場合は、Codex 起動時の `python3` が 3.15 以上か、ログイン後の `PATH` で意図した Cargo が選ばれるかを確認してください。

## Git hook

clone ごとに一度だけ、リポジトリ直下で Git hook を有効化してください。コミット・プッシュ時のチェックに必要です。

```sh
git config --local core.hooksPath .githooks
```

ライセンス: [MIT](LICENSE)
