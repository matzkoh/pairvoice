# pairvoice の開発

使う側の説明は [README](README.md)。開発の決まりごと（不変条件と落とし穴）は [AGENTS.md](AGENTS.md) にある。Claude Code は v2.1.277 以降でこの指示を読み込む。個人用の指示を置いている場合は、ルートの `CLAUDE.local.md` を `AGENTS.local.md` にリネームする。

## 構成

| 部分 | 場所 | 中身 |
| --- | --- | --- |
| 常駐サーバー | `src/pairvoice/` | Python / FastAPI。接続先は `pairvoice url`。要約（mlx-lm）と音声合成（mlx-audio / Irodori-TTS）、プロンプト・辞書・スタイル・声の読み書き |
| studio | `studio/` | React 19 + Vite の画面。ビルドした `dist` を常駐サーバーが根（`/`）で配り、画面は同じオリジンで `/api` の下を呼ぶ |
| 読み上げフック | `plugin/` | Claude Code プラグイン（フックと、要約を改善する `tune` スキル）。マーケットプレイスはリポジトリ直下の `.claude-plugin/marketplace.json` |
| メニューバー | `src/pairvoice/menubar.py` | 常駐サーバーの子として起きる |

## 手元で動かす

常駐は、利用者と同じ形（uv tool）で入れた wheel で動かす。
wheel でしか起きない壊れ方（同梱物の漏れ、依存の抜け）に、ふだん使いの中で気づけるようにするためである。

```bash
(cd studio && pnpm install && pnpm build)   # uv sync より先に。studio/dist が無いと uv sync が失敗する
uv sync
rm -rf dist && (cd studio && pnpm build) && uv build --wheel
uv tool install --reinstall dist/pairvoice-*.whl
pairvoice install                 # 初回だけ。LaunchAgent を tool 側の Python に向ける
```

LaunchAgent は tool 側の Python を指すので、リポジトリのコードを変えても常駐サーバーには効かない。
反映するときは、wheel のビルドと `uv tool install --reinstall` をやり直す。
入れ直したあとの立て直し方は、変えた場所で選ぶ。
サーバーを立て直すとモデルを読み込み直すので、要らないときは避ける。

| 変えた場所 | 立て直すもの |
| --- | --- |
| `studio/` だけ | 要らない（入れ直した wheel の `dist` を次の読み込みから配る。開いているタブは再読み込みする） |
| `src/pairvoice/` | `pairvoice restart`（モデルを読み込み直す） |
| `prompt.txt`・口調、辞書 | 要らない（サーバーが読み上げのたびに読む） |

作業ツリーのコードをその場で動かしたいときは、メニューの「pairvoice を終了」で常駐を止めてから手で起動する（同じポートを取り合うので同時には動かせない）。

```bash
uv run pairvoice serve            # Ctrl-C でメニューバーごと降りる
launchctl kickstart gui/$(id -u)/local.pairvoice   # 常駐に戻す

# studio の画面を開発する（http://127.0.0.1:17493/。`/api` は `uv run pairvoice url` の接続先へ proxy する）
(cd studio && pnpm dev)
```

プラグインは、clone したディレクトリをそのままマーケットプレイスとして入れられる
（`claude plugin marketplace add <clone のパス>`）。この場合キャッシュに写されず作業ツリーから読まれるので、
ブランチを切り替えるとふだんの読み上げのフックも変わる。

## テスト

```bash
uv run pytest                                   # 実モデルは載らない
uv run ruff check && uv run ruff format --check && uv run ty check
cd studio && pnpm test && pnpm typecheck && pnpm lint && pnpm format:check
```

雑音除去の移植を確かめるときは、公式の `inworld-voice-isolation` を別の環境で動かす。
同じ 48 kHz モノラルの float32 波形をオフライン v1 と `VoiceIsolator.enhance` に渡し、
出力長、最大絶対誤差、波形の RMS 誤差を比べる。8 秒を超える入力では末尾の重ね合わせも比較する。
品質の比較には雑音を足す前の声を基準とした SI-SDR を使い、時間はモデルのロードを除いて測る。

## 形式検証

状態遷移と純関数の性質は、例を並べるテストでなく形式検証で確かめる。

```bash
uv run python verify/check.py                   # Python。数分かかる
cd studio && pnpm verify                        # studio。Dafny 4.x が要る（brew install dafny）
```

- **Python（`verify/specs/`）**: 実コードを呼ぶ関数の docstring に `post:` を書き、CrossHair が記号実行ですべての経路を辿る。
  引数は有限の候補（番号・真偽値）か長さに上限のある文字列に絞り、「Confirmed over all paths」まで網羅させる。
  時間は整数秒で渡す（壁時計の値に小数秒を足すと丸まり、期限ちょうどの判定が揺れる）
- **studio（`studio/verify/`）**: 関数の先頭に `//@ verify` と `//@ ensures` を書き、LemmaScript が Dafny に写して証明する。
  対象のファイルは `studio/LemmaScript-files.txt` に足す。注釈を変えたら `pnpm exec lsc regen --backend=dafny <file>` で
  `verify/` の `.dfy` に取り込む。補題は `.dfy` に書き足すだけにする（生成した行を書き換えると `lsc check` が落ちる）。
  `.dfy` を消して作り直すと補題が消える
- **テストに残すもの**: 入出力・非同期・スレッド、浮動小数の信号処理、正規表現と Unicode の判定、決まった文言の表、
  証明の外にある性質（`filter` の並び順など）。LemmaScript が写せない書き方（null を含む文字列テンプレート、交差型、
  オブジェクトのフィールドの書き換え）を含む関数は、型を字句の union にする程度で済まなければテストのままにする

## 公開用のビルド

```bash
(cd studio && pnpm build) && uv build
```

wheel には studio（ビルド済みの `dist` を含む）・`examples/` を同梱する（`pyproject.toml` の
`force-include`）。`dist` は git で追跡しないので、ビルドを忘れると wheel のビルドが失敗する。

こもった声を直す向き（`src/pairvoice/muffle/<合成モデル>.npy`）は合成モデルごとに作る。合成モデルを
替えたら `uv run python scripts/muffle_direction.py` で作り直す（無いモデルでは直す操作が出ない）。

## 要約の評価（`pairvoice eval`）

```bash
pairvoice eval                                      # 使用中の prompt.txt に使用中の声の口調を足して、同梱のケースで評価
pairvoice eval --voice 元気な声 --tone 候補.txt     # 別の声で、口調の候補を評価
pairvoice eval --prompt 候補.txt --reviews --out 結果.jsonl
pairvoice eval --model mlx-community/<モデル>       # 別のモデルをこのプロセスに読み込んで評価
```

`src/pairvoice/checker.py` が次の7つの規則で判定し、`evaluation.py` が集計する。同梱のケースは
`src/pairvoice/eval_cases.tsv`。`--reviews` は studio のレビュー（アーカイブしたものを除く）をケースに加える。

1. 句点・感嘆符・疑問符が1〜2個（二文まで）
2. コード識別子（ファイル名・関数名・パスなど）を含まない
3. 命令・急かし口調を含まない
4. 名詞・形容詞に直接「ね」を付けて終わらない
5. 10〜45文字程度で、絵文字を含まない
6. 一人称（俺・僕など）を含まない
7. です・ます調の文末を含まない（`config.toml` の `[eval] style = "casual"` のときだけ判定する）

改善の作業は利用者のエージェントがプラグインの `tune` スキルに沿って行い、pairvoice は測る道具だけを持つ。

## データの置き場所を変える

`PAIRVOICE_DATA_ROOT` で置き場を変えられる。シェルに設定してから `pairvoice install` を実行し直す
（launchd から起きる常駐サーバーにはシェルの環境変数が届かないので、LaunchAgent に焼き込む）。
`config.toml` で `tts.output_dir` を明示している場合は、その親もデータの置き場所に揃える（ずれていると
`install` が警告する。片方だけだと studio の再生が黙って失敗する）。

## 詳しい状態の見方

`pairvoice status` は常駐サーバーの `/api/health` をそのまま表示する。

| 項目 | 意味 |
| --- | --- |
| `llm.state` / `tts.state` | `unloaded` / `downloading` / `loading` / `loaded` / `failed` / `misconfigured` |
| `tts.profile` | 使用中の声のプロファイル（まだ一度も読み上げていなければ `null`） |
| `mute` | ミュート中か、その理由（`manual` / `microphone` / `audio_output`）と期限 |
| `playback` | 鳴っているか（`playing`）、順番待ちの数（`waiting`）、いまの設定で合成しながら鳴らすか（`streaming`） |
| `dropped_recent` | 直近で後続に追い越されて捨てた要約の数。3件以上ならキューが詰まっている |
| `config_stale` | 設定ファイルが変わったのに当てられていない（書き間違いで読めない、または再起動待ち。理由はログ） |
| `version` / `plugin` | 常駐サーバーのバージョンと、最後に来たフックが名乗ったバージョン（`mismatch` なら食い違い。0.6.0 までのフックは名乗らないので、古い道筋を叩いたことで見分ける） |

ログは、常駐サーバーが `~/Library/Logs/pairvoice.log`、フックが `~/Library/Logs/speak-summary.log`。
常駐サーバーのログは `serve --log-file` が 10MB × 3世代で回しながら書き、成功した `/api/health` は書かない。
合成しながら鳴らした読み上げは、1件ごとに「最初の波形まで」と「合成の完了まで」の秒数を書く。2つが同じなら、その読み上げは合成し終わってから鳴っている。
メニューバーの警告は `~/Library/Logs/pairvoice-menubar.log` に同じく回しながら書く。
logging を通らない出力（落ちたときの Traceback、ネイティブ層の出力）は、launchd が `~/Library/Logs/pairvoice.stderr.log` に書く。
フックのログの `SKIP (...)` の理由は [plugin/README.md](plugin/README.md) にまとめてある。
