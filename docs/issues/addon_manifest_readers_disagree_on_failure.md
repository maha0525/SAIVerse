# 同じ `addon.json` が、画面や機能によって「読めた」「読めない」と別々に判定される

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の U4)

## 何が食い違っているか

アドオンの説明書きのファイル `expansion_data/<アドオン名>/addon.json` を読む処理が、11 か所に別々に書かれている。違うのは二点である。

- **ファイルの中身の何を確かめるか。** 確かめる型 (Pydantic のモデル) が 2 種類あり、必須の項目が違う。確かめずに辞書のまま読む場所もある。
- **ファイルが無いときや壊れているときに、何を返すか。**

| 場所 | 何に使うか | 中身の確かめ | 無い・壊れているとき |
|---|---|---|---|
| `api/routes/addon.py` の `_load_manifest` | アドオンの設定の画面の一覧と詳細 | `api/routes/addon.py` の `AddonManifest`。必須は `name` だけ。`params_schema` の各項目に `key`・`label`・`type` を求める | `None` を返す。一覧からはそのアドオンが黙って消え、詳細は「addon.json not found」(404) になる |
| `api/routes/addon.py` の `_get_file_param_schema` | 設定のファイルの欄 (アップロード) | 確かめない (辞書のまま読む) | 無ければ 404、壊れていれば 500 |
| `api/routes/addon_catalog.py` の `_read_installed_manifest` | 導入済みのアドオンの一覧 (カタログの画面) | `saiverse/addon_manifest.py` の `AddonManifest`。必須は `name` (小文字の英字で始まる形)・`display_name`・`version`。`params_schema` などは見ない | `None` を返す。一覧から黙って消える |
| `saiverse/addon_installer.py` の `_read_manifest` と `_read_manifest_at_commit` | 導入・更新・削除 | `saiverse/addon_manifest.py` の `AddonManifest` | 例外 (`AddonManifestError`) を出し、導入と更新は止まる。削除 (`uninstall`) だけは例外を受け止め、`uninstall` の手順を飛ばしてフォルダだけを消す |
| `scripts/addon_install.py` の `inspect` | コマンドラインでの確かめ | `saiverse/addon_manifest.py` の `AddonManifest` | エラーを表示して終わる |
| `saiverse/addon_config.py` の `_load_manifest_defaults` | 設定の既定値 | 確かめない | 空の辞書を返す。既定値が一つも無い扱いになる。ログは警告 1 行だけで、原因 (例外の中身) は残さない |
| `saiverse/addon_loader.py` の `_load_addon_manifest` | サーバー側の hook (`server_hooks`) の登録 | 確かめない | 空の辞書を返す。hook が一つも登録されない |
| `saiverse/oauth/handler.py` の `_load_addon_manifest` | OAuth の接続 | 確かめない | 例外 (`OAuthFlowNotFoundError` か `OAuthError`) を出す |
| `saiverse/addon_context.py` の `addon_display_name` | アドオンの表示名 | 確かめない | アドオン名 (フォルダ名) をそのまま返す |
| `sea/head_pipeline/sections/spell_list.py` の `_collect_manifests` | ペルソナに見せるスペルの一覧の、アドオンの名前と説明 | 確かめない | 名前と説明を空にして続ける |

## 利用者やペルソナから見て、何が起きるか

公式のアドオンのように、`addon.json` がどちらの型の確かめも通る場合は、何も起きない。食い違いが表に出るのは、`addon.json` が片方の型だけを通る場合と、壊れている場合である。

- **`version` か `display_name` が無い `addon.json`。** アドオンの設定の画面には出て、設定も変えられる。カタログの画面の導入済みの一覧には出ず、更新は `AddonManifestError` で止まる。削除は、アドオンが書いた後始末の手順 (`uninstall` の手順) を飛ばして、フォルダだけを消す。利用者から見ると、「設定の画面にはあるのに、カタログでは入っていないことになっている」状態になる。
- **`params_schema` の一項目に `label` が無い `addon.json`。** カタログの画面では導入済みとして出る。アドオンの設定の画面の一覧からは黙って消える。一方で、そのアドオンの hook の登録と既定値の読み込みは、辞書のまま読むので普通に動く。利用者から見ると、「動いているのに、設定の画面に出てこない」状態になる。
- **JSON として壊れた `addon.json`** (手で直している途中など)。設定の画面とカタログの画面からは黙って消え、既定値は空になり、hook は登録されず、OAuth の接続はエラーになり、ペルソナのスペルの一覧では名前と説明が空になる。どの画面にも「`addon.json` が読めない」とは表示されない。

アドオンを自分で作っている人が、上のどれかの状態に入ると、原因が `addon.json` にあると気づくまでに時間がかかる可能性がある。いま公開しているアドオンで、片方の型だけを通るものがあるかは確かめていない。

## 揃え方の選択肢

1. **読み込みと確かめを一つの関数にまとめ、「読めない」の理由を返す。** 例えば `saiverse/addon_manifest.py` に、ファイルを読んで、無いのか、JSON として壊れているのか、どの項目が足りないのかを返す関数を置く。11 か所はそれを呼び、読めなかったときの扱い (画面に出さない、止める、空で続ける) だけを各場所で決める。どの画面でも同じアドオンが同じ判定になる。
2. 1 に加えて、**必須の項目を一つの型にそろえる。** 二つの `AddonManifest` を一つにまとめ、`name`・`display_name`・`version` を必須にし、`params_schema` なども同じ型で確かめる。片方の画面だけに出る状態がなくなる。既存のアドオンのうち、今まで設定の画面だけで通っていたもの (`version` が無いものなど) は、どの画面にも出なくなる。
3. 1 に加えて、**読めなかったアドオンを、設定の画面とカタログの画面に「読めない」と表示する。** 黙って消える代わりに、何が足りないかを利用者に見せる。

推奨は 1 と 3 を合わせたもの。読めない理由がどの画面でも同じになり、黙って消える代わりに理由が見える。2 は、既存のアドオンが画面から消える可能性があるので、公開しているアドオンが全部両方の型を通るかを先に確かめてから決めるのがよい。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 上の表の 11 か所の、中身の確かめと、無い・壊れているときの動きは、表のとおりである。
- 二つの `AddonManifest` は別の型で、`api/routes/addon.py` のほうは必須が `name` だけ、`saiverse/addon_manifest.py` のほうは `name`・`display_name`・`version` が必須で、`name` の形も確かめる。
- `saiverse/addon_manifest.py` の `AddonManifest` の説明書きには、`params_schema` などは扱わず、`addon_loader.py` は辞書のまま読む、と書かれている。

確かめていないこと:

- 公開しているアドオン (カタログに載っているもの) と、まはーの手元のアドオンの `addon.json` が、両方の型を通るか。
- `addon_loader.py` で `addon.json` が空の辞書として読まれたとき、それまで登録されていた hook がどうなるか (外されるのか、残るのか)。
- `saiverse/addon_installer.py` の、導入の途中のアドオンを数える処理 (`addon.json` があるかを見るだけの所) など、ファイルの有無だけを見る場所は、上の 11 か所に数えていない。
