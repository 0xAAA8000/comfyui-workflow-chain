# ComfyUI Workflow Chain

複数のワークフローを **1本のチェーンとして順番に実行** し、前のワークフローが出力した
ファイル（画像・動画）を次のワークフローの読み込みノードへ自動で差し込む拡張です。

例）`顔スワップ.json` → `FlashVSR 4倍.json` を続けて流し、1本目が書き出した mp4 を
2本目の `Load Video` に自動でセットする。

---

## 導入

このフォルダを `ComfyUI/custom_nodes/` に置いて **ComfyUI を再起動** するだけです
（依存ライブラリの追加は不要。ComfyUI 本体の HTTP API しか使いません）。

起動ログに次の行が出れば有効です。

```
[workflow_chain] ルートを登録しました (/workflow_chain/...)
```

---

## 使い方（GUI）

1. 画面右下の **⛓ Workflow Chain** ボタン（またはサイドバーの Workflow Chain タブ）でパネルを開く。
2. キャンバスで **1本目のワークフローを開いた状態** にして
   「**＋ 現在のワークフローをステップに追加**」を押す。
3. キャンバスで2本目のワークフローを開き、同じボタンでステップ2として追加する。
4. ステップ2の「**＋ 入力リンクを追加**」を押し、受け渡しを設定する。
   - **入力元**: どのステップの、どの出力ノードの、何番目のファイルか
   - **差し込み先**: このステップのどのノードのどの入力に入れるか
   - **値の渡し方**: 通常は「自動」でOK（下の表を参照）
5. チェーン名を入れて「**保存**」（`ComfyUI/user/default/workflow_chains/<名前>.json`）。
6. 「**▶ 実行**」でステップ1から順に実行。進捗・出力ファイル・ログがパネルに出ます。

ステップは ComfyUI の通常のキューに順番に投入されるので、実行中の様子は
ComfyUI の画面でそのまま見られます。ブラウザを閉じても実行は続きます
（開き直すと進行中のチェーンを自動で拾い直します）。

### ステップ操作

| ボタン | 内容 |
| --- | --- |
| 開く | そのステップのワークフローをキャンバスに読み込む（編集用） |
| 取込み直す | 現在のキャンバスの内容でそのステップを上書きする |
| ↑ ↓ | 実行順の入れ替え |
| チェックボックス | そのステップを一時的に無効化（スキップ） |

編集したら「取込み直す」→「保存」を忘れずに。

---

## 入力リンクの「値の渡し方」

| モード | 実際に渡す値 | 使いどころ |
| --- | --- | --- |
| **自動** | 下の2つを入力の型から判定 | 基本はこれ |
| output を直接参照 | `foo_00001_.png [output]` | `Load Image` / `Load Video (Upload)` など、ファイル選択式のノード |
| input へコピー | 出力を `input/wfchain_02_foo.png` にコピーして名前を渡す | 上の形式を受け付けない読み込みノード向けの保険 |
| 絶対パス | `C:\...\ComfyUI\output\foo.mp4` | `Load Video (Path)` などパス文字列を取るノード |

「差し込み先」のプルダウンには、ファイル系と判断できた入力だけが並びます。
目的のノードが出てこないときは「**すべての入力を候補に出す**」にチェックを入れると
そのステップの全ウィジェットが選べます。

### 出力の選び方

- **出力ノード**: 空（自動）ならそのステップの最初のファイル出力を使います。
  複数の Save ノードがある場合はノードを明示してください。
- **キー**: 空（自動）でOK。明示するなら画像は `images`、VideoHelperSuite の
  動画は `gifs` です。
- **番号**: 同じノードが複数ファイルを出したときの何番目か。`-1` で最後の1つ。
  VHS の `Video Combine` は中間ファイルも返すことがあるので、迷ったら `-1` が安全です。

---

## CLI（ブラウザなしで実行）

ComfyUI が起動している状態で:

```bat
python_embeded\python.exe ComfyUI\custom_nodes\comfyui-workflow-chain\run_chain.py --list
python_embeded\python.exe ComfyUI\custom_nodes\comfyui-workflow-chain\run_chain.py --chain マイチェーン
```

主なオプション:

| オプション | 内容 |
| --- | --- |
| `--chain <名前>` | 保存済みチェーンを実行 |
| `--file <path.json>` | チェーン定義ファイルを直接実行 |
| `--server <URL>` | 対象の ComfyUI（既定 `http://127.0.0.1:8188`）。別マシンも可 |
| `--continue-on-error` | 失敗しても次のステップへ進む |

正常終了で終了コード 0、失敗で 1 を返すので、バッチファイルからも使えます。

---

## チェーン定義 JSON

`ComfyUI/user/default/workflow_chains/<名前>.json`

```jsonc
{
  "name": "faceswap_then_upscale",
  "continue_on_error": false,
  "steps": [
    {
      "id": "a",                    // ステップの識別子（リンクの参照先）
      "title": "顔スワップ",
      "enabled": true,
      "prompt": { /* API 形式のワークフロー */ },
      "workflow": { /* UI 形式（「開く」用、実行には未使用） */ },
      "links": []
    },
    {
      "id": "b",
      "title": "FlashVSR 4倍",
      "enabled": true,
      "prompt": { /* ... */ },
      "links": [
        {
          "from_step": "a",
          "from_node": "58",        // "" なら自動
          "from_key": "gifs",       // "" なら自動
          "from_index": -1,         // -1 で最後のファイル
          "to_node": "12",
          "to_input": "video",
          "mode": "auto"            // auto / annotated / copy_to_input / absolute
        }
      ]
    }
  ]
}
```

`overrides` を書けば、実行時に任意のウィジェットを差し替えることもできます。

```jsonc
"overrides": [ { "node": "31", "input": "seed", "value": 12345 } ]
```

---

## 動作の仕組みと制限

- 各ステップは ComfyUI の `/prompt` に投入され、`/history` で完了を待ってから次へ進みます。
  ステップの境界でモデルは通常どおり解放されるため、1本の巨大ワークフローにするより
  VRAM 的には有利です。
- ステップの実行結果は「保存されたファイル」を介して受け渡します。
  latent やテンソルをメモリ上で直接渡すことはできません
  （ComfyUI のプロンプトが1回で完結するため）。
- 差し替えられるのはウィジェット値だけです。他ノードから線が来ている入力は対象外です。
- チェーンは同時に1本だけ実行されます（`/workflow_chain/run` は実行中なら 409 を返します）。
- 出力を `input` へコピーするモードでは `wfchain_<ステップ番号>_<元の名前>` で上書き保存するため、
  `input` フォルダが際限なく増えることはありません。

## HTTP API

| メソッド | パス | 内容 |
| --- | --- | --- |
| GET | `/workflow_chain/chains` | チェーン一覧 |
| GET/POST/DELETE | `/workflow_chain/chains/{name}` | 読み込み / 保存 / 削除 |
| POST | `/workflow_chain/analyze` | API 形式ワークフローの出力ノード・ファイル入力を解析 |
| POST | `/workflow_chain/run` | `{"name": ...}` または `{"chain": {...}}` で実行開始 |
| GET | `/workflow_chain/runs` `/workflow_chain/runs/{id}` | 実行状況 |
| POST | `/workflow_chain/runs/{id}/cancel` | 中断 |
