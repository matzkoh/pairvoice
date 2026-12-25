# pairvoice

**Claude Code や Codex の返事を、ひと言の日本語にして読み上げる。**

https://github.com/user-attachments/assets/b3312ddb-032b-4756-ae3b-ee9a5835bfc6

（音が出ます。Apple Silicon の Mac で動き、入れ方は[はじめかた](#はじめかた)にある）

Claude Code に長い作業を任せて別の画面を見ていると、とうに終わって入力を待っていたことに、あとから気づく。
返事をそのまま読み上げれば済みそうに思える。
ところが返事にはコミットのハッシュやテストの件数が混ざっていて、耳で聞いても何が起きたのか分からない。

> 入力: Task 2 実装完了（`45f2238`、135 passed）。レビュアーが走っている。<br>
> 読み上げ: 「実装が終わり、テストはすべて通っています。いまレビューを待っています。」

pairvoice は、返事をこのように2文ほどの日本語に縮めてから読む。
画面から目を離していても、いま何が終わって次に何をするのかが耳で分かる。

## できること

- **識別子を読まない。** ファイル名や関数名はそのまま読まず、何をしたのかに言い換える
- **手元だけで動く。** 要約（mlx-lm）と音声合成（Irodori-TTS）を Apple Silicon の上で動かし、返事の中身を外に送らない。その分メモリを使う（下の「動作要件」を参照）
- **並列のセッションでも混ざらない。** 読み上げは順番待ちの列に入り、重ならずに1つずつ鳴る。声をプロジェクトごとに変えれば、どのセッションの話かが声で分かる
- **会議中や動画・音楽の再生中は黙る。** マイクが使われている間と、ほかのアプリが音を出している間は自動でミュートする。メニューバーから時間を区切ってミュートもできる
- **頭の外から聴こえる。** ヘッドホンで声が頭の中に貼りつかないよう、正面の少し離れたところに置き、部屋の響きを足して鳴らす（メニューバーで切れる）
- **声を選べる。** 声の描写（「落ち着いた低い声。ゆっくり話す。」など）から声を作るか、手持ちの音声を取り込んで使う
- **読み方を育てられる。** ブラウザの画面（studio）で、読み上げの履歴に 👍👎 を付け、要約の指示や読み替えの辞書を直せる

日本語話者向けのツールで、要約の指示も読み辞書も音声合成のモデルも、日本語を前提にしている。

## しくみ

```
Claude Code / Codex ──（プラグインのフック）──▶ 常駐サーバー ──▶ 要約 ──▶ 音声合成 ──▶ 再生
                                          │
                                          └─ studio（ブラウザ）で指示と辞書と声を育てる
```

Claude Code や Codex に入れるプラグインが返事を受け取り、手元で常駐するサーバーに要約と音声合成を頼んで再生する。
サーバーは `127.0.0.1` にだけ待ち受ける。

API に認証は無い。ブラウザで開いた外部のページ（別のポートで動くローカルのページを含む）からの要求は断るが、同じ Mac で `127.0.0.1` に繋げるプロセスは誰でも API を使える。読み上げの記録には Claude Code や Codex の返事がそのまま残る。Mac を自分ひとりで使い、信頼できないアプリを入れない前提で使う。次の場合は使わない。

- 同じ Mac に別のユーザーアカウントがある。その人は API で記録を読め、pairvoice が止まっている間にポートを取れば返事を受け取れる
- サンドボックスのアプリなど、ファイルは読めないがネットワークには繋げるアプリを信頼していない。そのアプリも API で記録を読める

## はじめかた

**1. 必要なものをそろえる**

- Apple Silicon の Mac（ユニファイドメモリ 32GB 以上を推奨。下の「動作要件」を参照）
- [uv](https://docs.astral.sh/uv/)、`jq`（`brew install jq`）

**2. 入れる**

```bash
uv tool install pairvoice
pairvoice install
pairvoice warmup
```

`pairvoice` が見つからないと言われたら、`uv tool update-shell` を実行して端末を開き直す（uv を Homebrew で入れたときなど、`~/.local/bin` に PATH が通っていない）。

`pairvoice install` は、常駐サーバーをログイン時に起きるよう登録し、要約の指示と読み辞書の雛形を置く。
メニューバーにアイコンが出る。

`pairvoice warmup` は、モデルをダウンロード（初回だけ、約 14GB）して読み込み、終わるまで待つ。
終わる前に来た Claude Code や Codex の返事は読み上げない。

**3. 使うエージェントにプラグインを入れる**

Claude Code では次を実行して起動し直す。

```
/plugin marketplace add matzkoh/pairvoice
/plugin install pairvoice@pairvoice
```

Codex ではターミナルで次を実行する。

```bash
codex plugin marketplace add matzkoh/pairvoice
codex plugin add pairvoice@pairvoice
```

Codex の新しいセッションで `/hooks` を開き、pairvoice の `UserPromptSubmit` と `Stop` を確認して信頼する。プロンプトを送るとモデルを準備し、ターンが終わると最終回答を読み上げる。

モデルの準備の進み具合は `pairvoice status` で見られる。

## 動作要件

- macOS（Apple Silicon）
- メモリ: 既定のモデル（要約 `gemma-4-e4b-it-8bit`、音声合成 `Irodori-TTS-v5-Small-PDD-4step`）を両方載せると、MLX は常駐で約 11.1GB、短文の生成中に最大約 12.2GB を使う（48GB の機種で実測）。
  どちらも10分使わなければ自動で解放する。
  メモリが少ないときは、下の「設定」で要約のモデルを小さくできる
- モデルは同梱しない。初回に Hugging Face から手元へダウンロードする。各モデルのライセンスはそれぞれの配布元に従う
  - 要約: [Gemma 4](https://huggingface.co/google/gemma-4-E4B-it)（[Gemma Terms of Use](https://ai.google.dev/gemma/terms)）
  - 音声合成: [DeNA が蒸留した Irodori-TTS v5](https://huggingface.co/dena-ai/Irodori-TTS-v5-Small-PDD-4step) と [MLX 版の音声コーデック](https://huggingface.co/mlx-community/Irodori-TTS-v5-Small-fp16/tree/main/dacvae)（MIT）

## 読み上げた内容の扱い

返事の中身は外に出ないが、手元には残る。

- 返事の全文と要約は、手元のデータの置き場所（`~/Library/Application Support/pairvoice/`）の `corpus.jsonl` に書きためる。
  studio のレビューと要約の指示の改善に使う。
  作業の中身がそのまま入るので、要らなくなったら消す
- 外と通信するのは、モデルの初回ダウンロードだけ

## 声を変える

読み上げの声は**プロファイル**（参照音声と声の描写の組）で決まる。
studio の「プロファイル」画面で、

- 声の描写から候補をいくつか合成し、気に入ったものを選んで保存する
- 「声質ガチャ」でランダムに新しい声を作り、気に入った声を保存する
- 2つの声を聞き比べて近い方を選ぶのを繰り返し、望みの声に絞り込む（声を言葉で描写しなくてよい）
- 作った2つの声をスライダーで混ぜ、間の声を作る（API なら `POST /api/profiles/mix`）
- 手持ちの wav（数秒〜十数秒）を取り込む
- 雑多な音声・動画のファイル（長い・形式がばらばら・BGM が乗っている）から作る

のどれかで作り、「使う」で切り替える。

「声質ガチャ」は Irodori-TTS v5 PDD の4ステップ版と2ステップ版で使える。初回に [Plat の Sref モデル](https://huggingface.co/spaces/p1atdev/Irodori-TTS-v5-Small-Sref-Demo)（約103 MB）をダウンロードする。
声のシードを空欄にして「声を引く」と、既定で3つの声を聴き比べられる。「この番号を使う」で同じ声に別の文を読ませられる。
API では `POST /api/synthesize` に `text` と `sref_seed`（0〜999999999 の整数）を渡し、`POST /api/profiles/sref` に `name` と同じ `sref_seed` を渡して保存する。
声を決める `sref_seed` と読み方を変える `sampler.rng_seed` は別々に指定できる。

作り方で声の持ち方が決まり、良し悪しが分かれる。

- **声をそのまま保存**（声の描写から・声質ガチャ・2択・混ぜる・素材から）: 聞いた声を合成モデル用の表現のまま残すので、音が落ちない。
  合成モデルを替えると、一緒に残した参照音声から写した近い声で読む（studio のプロファイルに出る）
- **参照音声から写す**（wav の取り込み）: 読むたびに参照音声から声を写すので、合成モデルを替えても読める。
  写すぶん、もとの音とわずかに違う声になる

声の描写から作る声（2択・混ぜる声を含む）は、作るたびに一定の割合で、上の帯域が欠けた、こもった音になる。
2択では素材に加え、A・B と「見つけた声」も再生前に調べる。混ぜた後にこもった音は、配合を保って読み方の乱数だけ変え、初回を含めて3回まで試す。
保存した声がこもっていれば studio の一覧に「こもり」と出て、
「こもりを取る」で強さ（弱め・標準・強め）を選んで前後を聴き比べ、こもりを取った声を別の声として保存できる
（元の声は残る）。同じ人の声のままだが、強いほど少し変わる。API なら、その声1つを重み1で混ぜて
`POST /api/synthesize` の `unmuffle` で試聴し、同じ値を `POST /api/profiles/mix` の `unmuffle` に渡す。
API なら、声の描写を渡すだけで1回でプロファイルにできる（`POST /api/profiles/design`）。
何も作らなくても、最初の読み上げのときに既定の声が1つ作られる。

雑多なファイルから作るとき（studio の「素材から作る」、API なら `POST /api/profiles/curate`）は、ファイルをまとめて話者を分け、いちばん多く話す人の声から BGM や雑音の少ない区間を合わせて 26〜28 秒ほど選び、雑音と部屋の響きを除いてつなぐ。
ファイルをまたいでも同じ人は同じ人とみなす（全体で4人まで）。
どのファイルのどの区間を使ったかが返るので、聞いて違和感があれば素材を変えて作り直す。
ファイルの読み込みに [ffmpeg](https://ffmpeg.org/)（`brew install ffmpeg`）を使い、話者分離（[Sortformer](https://huggingface.co/mlx-community/diar_streaming_sortformer_4spk-v2.1-fp16)）、雑音除去（[Inworld Voice Isolator v1](https://huggingface.co/inworld/voice-isolator) のオフライン版、Apache-2.0）、残響除去（[anvuew/dereverb_mel_band_roformer](https://huggingface.co/anvuew/dereverb_mel_band_roformer) のモノラル版、GPL-3.0、約 0.9GB）のモデルを初めて使うときにダウンロードする。
響きを除かないなら、設定の `[curate]` に `dereverb_model = ""` と書く。

```bash
# 日本語の名前は URL に符号化して渡す（--url-query が符号化する。そのまま書くと 400 になる）
curl -s "$(pairvoice url)/api/profiles/curate" --url-query 'name=対談の声' \
  -F files=@対談.m4a -F files=@配信.mp4
```
切り替えは次の読み上げから効き、再起動は要らない。

声ごとに、要約の**口調**（口調の指示と入出力の例）も持てる。
キャラクターの声を作ったら、studio の「プロファイル」画面でその声の口調を書く。
要約の指示は、どの声でも共通の部分（`prompt.txt`）の後ろに、読み上げる声の口調を足して組む。
口調を書いていない声は「既定の口調」で読む。

作った声をいくつか束ねて、**ランダム**のプロファイルにもできる（studio の「プロファイル」画面の「ランダムに選ぶ」、API なら `POST /api/profiles/random`）。
ほかのプロファイルと同じく使用中にも `voice` にもでき、読み上げのたびにメンバーから1つを選んで、その声の caption と口調で読む。
ランダムのプロファイルもメンバーにでき、たどって行き着く声すべてから等しく選ぶ（入れ子の声が多いほど当たりやすい。入れ子の側の選び方は使わない。自分に戻る入れ子にはできない）。
選び方を**シャッフル**（API なら `"order": "shuffle"`）にすると、混ぜた順に全員を一巡するまで同じ声を選ばない。
Claude Code の読み上げでは、同じセッションの間は最初に選んだ声で読み続ける（シャッフルなら、並行して動くセッション同士が別の声になる）。
API でも、`/speak`・`/llm`・`/narrate` に同じ `group` を渡せば同じ声を選び続ける。

### 声とスタイルを読み上げごとに選ぶ

使用中の声とは別に、読み上げ1回ごとに声とスタイル（話し方）を選べる。

- **声**（`voice`）: プロファイルの名前か ID。同じ名前が複数あれば、いちばん新しく作ったものが選ばれる
- **スタイル**（`style`）: studio の「スタイル」画面で作る、caption とサンプラーの組の名前。プロファイルの caption の代わりに使う。v5 の caption は、声を新しく作るときは声質を、保存した声で読むときは速さや感情などの話し方を指定する

v5 は文中のタグで演技を指定できる。たとえば `準備できました。[pause]<slow>始めましょう。</slow>` と書くと、間を置き、後半をゆっくり読む。
タグの中は読み辞書で置き換えない。タグを含む文は `split_sentences = true` でも、タグの途中で切れないよう全文を一度に合成する。

```bash
curl -s "$(pairvoice url)/api/speak" -H 'Content-Type: application/json' \
  -d '{"text": "テスト", "voice": "落ち着いた声", "style": "ささやき"}'
pairvoice say --voice 落ち着いた声 --style ささやき "テスト"
```

`caption` はスタイルより優先する。鳴らさずに wav だけ作る `/api/synthesize` は、ミュートを見ず、`sampler` も受け付ける。
作った wav は `/api/transcribe` に本文で送ると聞き取った文が返るので、原稿と比べて読み違いを確かめられる（聞き取りのモデルは初めて使うときに読み込む）。
選べる名前は `GET /api/profiles` と `GET /api/styles` で引ける。
API はすべて `/api` の下にあり、エンドポイントと項目は、常駐サーバーが動いている間 `$(pairvoice url)/docs` で引ける。
studio の画面でできること（プロンプト・辞書・スタイル・声の編集、読み上げのレビュー）と、CLI でできること（再起動・終了・studio の起動・`eval`）も、同じ API で行える。
Claude Code の読み上げでは、環境変数 `PAIRVOICE_VOICE` と `PAIRVOICE_STYLE` で選ぶ（プロジェクトの `.claude/settings.json` の `env` に書けば、プロジェクトごとに変えられる）。

## 読み方を育てる

要約は、いつも思いどおりに縮まるとは限らない。
識別子を読み上げてしまったり、知りたかった結果を落としたりすることがある。
読み上げの履歴に印を付けておくと、それを材料に要約の指示と辞書を直せる。

studio は常駐サーバーが根（`/`）で配っている。メニューの「studio を開く」か `pairvoice studio` で開く。

| 画面 | できること |
| --- | --- |
| レビュー | 読み上げの履歴を聞き直し、👍👎 と「こう読んでほしかった」を残す |
| プロンプト | 要約の指示を直す。共通の部分（`prompt.txt`）と、口調を持たない声が使う既定の口調を分けて書く。前の版に戻せる |
| 辞書 | 読み間違える言葉を、読み方に置き換える |
| 声 | 声の描写とサンプラーを変えて試聴し、気に入った描写を使用中の声に当てる |
| プロファイル | 声を作る、取り込む、切り替える。声ごとの要約の口調を書く |

要約の指示の改善は、Claude Code で `/pairvoice:tune` を実行して頼む。
レビューを材料に改善案を作り、`pairvoice eval` で今の指示と比べてから提案する。当てるかは人が決める。

## 使い方

メニューバーのアイコンから、読み上げを止める、ミュート（15分、30分、60分）、頭の外で鳴らすかの切り替え、studio を開く、再起動、終了ができる。
同じことはコマンドでもできる。

| コマンド | すること |
| --- | --- |
| `pairvoice status` | 状態（モデル、ミュート、声）を表示する |
| `pairvoice mute 30m` / `unmute` | 30分ミュートする（1〜480分）／解除する |
| `pairvoice say "テスト"` | 読み上げてみる（ミュート中でも鳴る。`--voice` `--style` `--caption` で声とスタイルを選ぶ） |
| `pairvoice stop` | 鳴っている読み上げと、順番待ちの読み上げを止める |
| `pairvoice warmup` | モデルを読み込み、終わるまで待つ（初回はダウンロードも） |
| `pairvoice restart` | 常駐サーバーを再起動する |
| `pairvoice studio` | studio をブラウザで開く |
| `pairvoice url` | 常駐サーバーの接続先（`http://127.0.0.1:<port>`）を出す。スクリプトからは `curl "$(pairvoice url)/api/health"` のように使う |
| `pairvoice config` | 設定ファイルの場所と、既定値を含めたすべての項目の値を出す |
| `pairvoice eval` | 要約の指示やモデルを規則で採点する（`--reviews` でレビューも使う、`--model` で別のモデルを試す） |

「終了」で止めたサーバーは、ログインし直すか `launchctl kickstart gui/$(id -u)/local.pairvoice` で戻る。

## ミュート

手動のミュート（期限付き）と、自動の条件のどちらかが当てはまれば黙る。
自動の条件は、マイクの使用中（会議アプリを問わない）と、ほかのアプリが音を出している間（YouTube や Spotify の再生中など）。
ほかのアプリの音は鳴らす直前まで確かめ、通知音のように5秒以内に止めば、止んだ後に読み上げる。
読み上げている最中も見張る。ミュートやマイクが入ったらその場で止め、ほかのアプリが音を出したら音量を下げ、5秒続いたら止める。

## 頭の外で鳴らす

既定で入っている。鳴らす直前にモノラルの読み上げを2ch にし、声を正面に置いて、壁からの反射と残響を足す。
左右の耳に届く音がずれることで、ヘッドホンでも声が頭の外から聴こえる。
スピーカーで聴くなら、メニューバーの「頭の外で鳴らす」を外す（`config.toml` の `[playback] spatial = "off"` と同じ）。
保存する wav はモノラルのままなので、studio・聞き取り・記録は影響を受けない。

## 合成しながら鳴らす

既定で入っている。読み上げは、全部を合成し終わる前に鳴り始める。
音声合成のモデルは、全文の音のもと（潜在表現）を一度に作ってから、2秒ずつ波形に解いていく。
音のもとができるまでは待ち、そこから先は、波形に解けた所から鳴らす。
文を分けて別々に合成するのではないので、文の間の抑揚はつながったままになる。
頼んでから音が出るまでは、30〜40字の読み上げで 0.2〜0.3 秒（2〜3割）短くなる（M4 Pro、本体のスピーカーでの実測）。
音を出す用意も合成している間に済ませるので、用意に時間がかかる出力先（Bluetooth のヘッドホンなど）では、その分も短くなる。

次のときは、合成し終わってから鳴らす。

- その声で初めて読むとき。音量をそろえる倍率を1回目の合成で測り、2回目からはそれを使う（常駐サーバーを起動し直すと測り直す）
- 1〜2秒の短い読み上げと、頭の切り方が合成し終わるまで決まらなかったとき
- 「耳元で動かす」を選んでいるときと、`[tts] split_sentences = true` のとき

合成し終わってから鳴らす動きに戻すなら、`config.toml` に `[playback] streaming = false` と書く。
保存する wav は、どちらでも同じになる。

## 設定

`~/.config/pairvoice/config.toml`。
無くても既定値で動く。
保存すると常駐サーバーが数秒のうちに読み直す。`port`、`[tts] output_dir`、モデル名を変えたときは、常駐サーバーが自分で再起動する。
書き間違いで読めないときは、前の設定のまま動き続け、`~/Library/Logs/pairvoice.log` に理由が出る。
Claude Code からはプラグインの `config` スキルで頼める。

| 表 | よく触る項目 |
| --- | --- |
| （最上位） | `port`（常駐サーバーが待ち受けるポート） |
| `[llm]` | `model`（要約のモデル） |
| `[tts]` | `model`（音声合成のモデル）、`output_max_age_days`（合成した wav を消すまでの日数。既定 7、0 で消さない）、`split_sentences`（読み上げを文ごとに合成し、できた文から鳴らす。鳴り始めは早くなるが文の間の抑揚がつながらない。既定 false） |
| `[tts.profile]` | 最初の声を作るときだけ使う。`ref_audio`（取り込む wav）、`caption`（声の描写） |
| `[stt]` | `model`（`/api/transcribe` の聞き取りのモデル。既定は whisper-large-v3-turbo）、`language`（モデルに渡す言語。既定 `ja`） |
| `[curate]` | `diarize_model`（`/api/profiles/curate` の話者分離のモデル）、`dereverb_model`（残響除去のモデル。空にすると響きを除かない） |
| `[tts.sampler]` | 音声合成の細かい調整。studio の「声」画面で試して、表示される設定を写す |
| `[mute]` | `auto_microphone`（既定 true）、`auto_audio_output`（既定 true）、`audio_output_wait_seconds`（既定 5）、`microphone_ignore_processes` / `audio_output_ignore_processes`（自動ミュートで見ないプロセス名。マイクを切ったまま入っている通話など。名前は `GET /api/mute` の `processes` で分かる） |
| `[playback]` | `volume`（既定 1.0）、`duck_volume`（ほかのアプリの音が鳴っている間の音量。既定 0.3）、`max_wait_seconds`（順番待ちがこれを超えたら捨てる。既定 60）、`spatial`（`"outside"` で頭の外で鳴らす、`"off"` でそのまま鳴らす。既定 `"outside"`）、`streaming`（合成しながら鳴らす。`false` で合成し終わってから鳴らす。既定 true） |
| `[eval]` | `style = "casual"` で、`pairvoice eval` がです/ます調を違反にする（タメ口に育てるとき） |

音声合成は DeNA の4ステップ版が既定。[2ステップ版](https://huggingface.co/dena-ai/Irodori-TTS-v5-Small-PDD-2step)を使うには、次のように書く。

```toml
[tts]
model = "dena-ai/Irodori-TTS-v5-Small-PDD-2step"
```

どちらもステップ数は固定で、調整できるのは `duration_scale`（長さの倍率）、`seconds`（秒数を固定）、`rng_seed`（乱数の種）の3項目。
旧版の `num_steps` や CFG の指定は残しておいても効かない。旧版の声は保存済みの参照音声から写すので、声質が少し変わることがある。
従来の合成に戻すには `model = "mlx-community/Irodori-TTS-v4.1-Small-8bit"` を指定する。

メモリが少ない機種では、要約のモデルを小さくすると要約側のピークが約 8GB から約 4.7GB に下がる。
ただしコード識別子をそのまま読み上げやすく、既定のモデルより崩れやすい。

```toml
[llm]
model = "mlx-community/gemma-4-e4b-it-4bit"
```

## 更新する

新しいバージョンが PyPI に出ると、メニューバーのアイコンの右上に点が付く（常駐サーバーが1日1回確かめる）。待たずに確かめるなら、メニューの「アップデートを確認」を押す。
変わったところはメニューの「変更点を見る」（[リリースノート](https://github.com/matzkoh/pairvoice/releases)）で読める。
メニューの「pairvoice X.Y.Z に更新する」か、次のコマンドで上げる。

```bash
pairvoice update
```

常駐サーバーとプラグインは別々に更新されるので、両方を上げて常駐サーバーを再起動する。
バージョンがずれると API の道筋が合わず、読み上げが止まる（メニューバーに「バージョンが違う」と出る）。
プラグインの更新は、Claude Code を起動し直すと効く。

`pairvoice update` は、次を順に行うのと同じ。

```bash
uv tool install pairvoice@latest && pairvoice restart
claude plugin marketplace update pairvoice
claude plugin update pairvoice@pairvoice
```

Codex のプラグインは `codex plugin marketplace upgrade pairvoice` で配布元を更新し、`codex plugin add pairvoice@pairvoice` で入れ直す。

## うまく鳴らないとき

- **何も鳴らない**: `pairvoice status` を見る
  - `mute.active` が `true` ならミュート中（`mute.reason` が `microphone` なら会議中の自動ミュート）
  - `state` が `downloading` / `loading` ならモデルの準備中。初回は時間がかかる
  - `state` が `failed` / `misconfigured` なら、`~/Library/Logs/pairvoice.log` を見る
  - サーバーが起動しては落ちるなら、落ちたときの出力が `~/Library/Logs/pairvoice.stderr.log` に残る
  - サーバーに届かなければ、メニューの「再起動」かログインし直しで戻す
- **サーバーは元気なのに鳴らない**: `~/Library/Logs/speak-summary.log` を見る。
  何も書かれていなければプラグインが読まれていないので、Claude Code を起動し直す。
  書かれていれば理由が `SKIP (...)` に出る（一覧は [plugin/README.md](https://github.com/matzkoh/pairvoice/blob/main/plugin/README.md)）
- **更新したら鳴らなくなった**: 常駐サーバーとプラグインのバージョンがずれている。「更新する」の手順で両方を上げる
- **設定を変えたのに効かない**: `~/Library/Logs/pairvoice.log` に「設定ファイルを読めない」と出ていれば、書き間違いを直して保存し直す
- **辞書を直したのに効かない**: studio の「保存」を押すまでは書き換わらない

## やめるとき

Claude Code では `/plugin uninstall pairvoice@pairvoice`、Codex では `codex plugin remove pairvoice@pairvoice` で外す。常駐サーバーも外すときは次を実行する。

```bash
pairvoice uninstall          # 常駐の登録を外す
uv tool uninstall pairvoice
```

要約の指示、辞書、声、読み上げの記録は `~/Library/Application Support/pairvoice/` に残る。
要らなければ消す。

## 開発に参加する

手元での動かし方、テスト、評価ハーネスは [DEVELOPMENT.md](https://github.com/matzkoh/pairvoice/blob/main/DEVELOPMENT.md) にある。

## ライセンス

[MIT](https://github.com/matzkoh/pairvoice/blob/main/LICENSE)
