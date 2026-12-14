# macOS で SearXNG の editable install 用 `.pth` に `UF_HIDDEN` が付いて `No module named 'searx'` になる

**状態**: 検証待ち (2026-12-15 実装。Windows の隔離 venv で新規導入・editable からの入れ替え・`FILE_ATTRIBUTE_HIDDEN` 再現からの自動復旧・`site-packages/searx` 隠し属性下での通過・2 回目 setup の冪等性まで実測済み。macOS 実機は次のリリース後に確認)
**関連**: `scripts/searxng_install.py`、`tests/test_searxng_installation.py`、[../intent/searxng_installation.md](../intent/searxng_installation.md)

## 報告 (2026-12-15、Discord)

macOS / SAIVerse v0.3.38 / Python 3.13.17 の環境で、標準セットアップ済みの SearXNG 専用 venv (`scripts/.searxng-venv`) から `ModuleNotFoundError: No module named 'searx'` が発生した。

- editable install 用の `.pth` ファイルに macOS の `UF_HIDDEN` 属性が付き、Python が読み飛ばしていた。属性を外しても再び付くことがある。
- `PYTHONPATH` で SearXNG ソースを明示すると `import searx` は通ったが、その先の環境確認が `markdown_it` 読み込み付近で長時間停止した。

## 原因

1. **`.pth` 読み飛ばし (確認済み)**: CPython の `Lib/site.py` はセキュリティ対策 (CPython `gh-113659`) として、macOS の `UF_HIDDEN` (Windows の `FILE_ATTRIBUTE_HIDDEN`) が付いた `.pth` ファイルを無視する。ドット始まりディレクトリ (`scripts/.searxng-venv`) 内で `pip install -e` が生成した `__editable__.searxng-*.pth` に `UF_HIDDEN` が付くと、Python 3.13 では `searx` が import できなくなる (CPython `#148121` 相当)。
2. **属性の再付与と `markdown_it` 付近の停止 (仮説・報告者の追加情報待ち)**: SAIVerse フォルダが iCloud Drive 同期対象 (デスクトップ／書類フォルダ等) や他クラウド同期フォルダ配下にある場合、同期デーモンによる `UF_HIDDEN` の再付与と、venv 内の細かい `.py` ファイル読み込み時の同期待ちが同時に起こりうる。ただし配置先と停止時トレースは未確認。

## 対処 (2026-12-15)

`chflags nohidden` のような対症療法は属性が再付与されると再発するため、SearXNG の導入自体を `.pth` に依存しない方式へ切り替えた。

- `scripts/searxng_install.py` の導入手順を `pip install --no-build-isolation -e <source>` から `pip install --no-build-isolation --no-deps --force-reinstall <source>` に変更し、`site-packages/searx/` へ通常インストールする。既存の editable 導入に存在した `__editable__.searxng-*.pth` と finder も入れ替え時に削除される。ビルド生成物 `source/build/` は導入の前後で削除する。
- `install_identity()` の `installer_revision` を `2` → `3` に上げ、既存の editable 導入も次の `setup`・更新 (`update_engine.py` の `refresh_searxng`)・起動 (`run_searxng_server.sh` / `.ps1`) で自動的に通常インストールへ移行するようにした。
- `PROBE` を「`searx.__file__` がこの venv の `site-packages/searx/` に存在し、かつ `GIT_BRANCH` が固定コミットと一致する」検査に変更し、`probe_environment()` で `PYTHONPATH` を除外して呼び出し元の環境変数によるすり抜けを防いだ。

## こちらで直せない範囲

SAIVerse フォルダ自体が iCloud Drive 等のクラウド同期フォルダ配下にある場合、`.pth` 由来の `ModuleNotFoundError` は本修正で解消しても、venv 内ファイルの同期ロック待ち（`markdown_it` 読み込み停止など）や SQLite DB 破損リスクは残る。同期対象外のローカルフォルダへの移動が必要。

## 経緯

- 2026-12-15: Discord の報告を受けて原因を整理し、SearXNG を editable install から通常インストール (`installer_revision = 3`) へ切り替える修正を実装。
