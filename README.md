# AIVIS Router

AivisSpeech Engine のシンプルなラッパー API です。  
少ないパラメータで音声合成を行い、結果を **MP3** 形式で返します。

## 主な機能

- **音声合成** — テキストを指定してMP3音声を取得
- **アクセント句取得** — テキストのアクセント句・ピッチ情報を返す（WebUIのピッチ曲線表示に使用）
- **スピーカープリセット** — スピーカーごとにパラメータを保存・自動適用
- **自動アンロード** — 最後の使用から10分経過したモデルは自動的にVRAMから解放
- **複数バックエンド対応** — 複数のAivisSpeechサーバーをラウンドロビンで使用可能
- **モデル管理** — `.aivmx` ファイルのインストール・アンインストール・強制アンロードをAPIで操作可能
- **ユーザー辞書** — 固有名詞や読み方を辞書登録して音声合成精度を向上
- **テキスト前処理** — 音声合成前にテキストを置換するルールを登録（英字固有名詞の誤読対策に有効）
- **発話履歴** — 全TTS合成を自動記録（SQLite）。話者・テキスト・パラメータをページネーション付きで参照可能

---

## 必要な環境

- Docker / Docker Compose
- AivisSpeech Engine（稼働中のサーバー）

---

## セットアップ

### 1. リポジトリをクローン

```bash
git clone git@github.com:hit1023/hit-aivis-router.git
cd hit-aivis-router
```

### 2. 環境変数を設定

`.env.example` をコピーして編集します。

```bash
cp .env.example .env
```

`.env` の設定項目：

| 変数名 | デフォルト値 | 説明 |
|--------|-------------|------|
| `TTS_PROVIDER` | `local` | 合成バックエンドの種別。`local` / `aivis_cloud` |
| `MP3_BITRATE` | `192k` | MP3の出力ビットレート |
| `HOST` | `0.0.0.0` | リッスンするホストアドレス |
| `PORT` | `8000` | リッスンするポート番号 |
| `SPEECH_HISTORY_DB` | `/data/speech_history.db` | 発話履歴SQLiteファイルのパス |

`TTS_PROVIDER=local`（AivisSpeech Engine）のとき：

| 変数名 | デフォルト値 | 説明 |
|--------|-------------|------|
| `AIVIS_BACKEND_URLS` | `http://localhost:10101` | AivisSpeech Engine のURL（複数の場合はカンマ区切り） |
| `MODEL_IDLE_TIMEOUT` | `600` | モデルの自動アンロードまでの秒数 |
| `ADMIN_TOKEN` | （空） | バックエンド管理 API 用トークン。空なら `/backends` は無効（403） |

複数バックエンドの例：
```env
AIVIS_BACKEND_URLS=http://192.168.123.103:10101,http://192.168.123.104:10101
```

`TTS_PROVIDER=aivis_cloud`（Aivis Cloud API）のとき：

| 変数名 | デフォルト値 | 説明 |
|--------|-------------|------|
| `AIVIS_CLOUD_API_KEY` | （必須） | [Aivis Hub](https://hub.aivis-project.com/) で発行するAPIキー |
| `AIVIS_CLOUD_API_URL` | `https://api.aivis-project.com` | 通常は変更不要 |
| `AIVIS_CLOUD_MODEL_UUIDS` | （空） | `/speakers` に載せるモデルUUID（カンマ区切り）。空なら人気順で自動取得 |
| `AIVIS_CLOUD_CATALOG_LIMIT` | `30` | 自動取得するモデル件数 |
| `AIVIS_CLOUD_USER_DICT_UUID` | （空） | ユーザー辞書UUID。空なら初回起動時に自動生成して `/data` に保存 |

### 台の追加・削除（バックエンド管理）

`ADMIN_TOKEN` を設定すると、WebUI の「🖥 バックエンド」タブ、または API から台を再起動なしで増減できます。
`/backends/status` 以外は `X-Admin-Token: <ADMIN_TOKEN>` ヘッダーが必要です。

| メソッド | パス | 内容 |
|---|---|---|
| GET | `/backends/status` | **認証不要**。台の番号・死活・応答時間・ロード済みモデル数・処理件数・直近の合成時間（URL は含まない。カウンタは再起動でリセット） |
| GET | `/backends` | 登録済みの台の URL・死活・応答時間・ロード済みモデル数 |
| POST | `/backends/test` | `{"url": ...}` の接続テスト（登録はしない） |
| POST | `/backends` | `{"url": ...}` を追加。接続・話者を確認し、足りないモデルは裏で自動導入、最初の台のユーザー辞書をコピー。完了までは「同期中」で振り分けに入らない |
| DELETE | `/backends?url=...` | 台を削除（最後の1台は不可） |

- **モデルの遅延同期**: 新しい台に不足モデルがあれば、`MODELS_SOURCE_DIR`（基準にする台の Models ディレクトリを `/models` に読み取り専用マウント）の `.aivmx` を裏で順に導入します。その間は `/backends/status` に `state: syncing`（モデル `sync_done/sync_total`、辞書 `words_state`/`words_total`）で出て、終わると自動で振り分けに加わります。失敗は `failed`（`DELETE /backends?url=` で取消）。同期中にルーターを再起動すると状態は消えるので、追加し直してください（導入済みモデルはスキップされます）。
- `MODELS_SOURCE_DIR` が未設定、または元ファイルが無い場合は、モデル不足の台の追加は拒否されます（422）。
- ユーザー辞書は、追加時に最初の台から新しい台へ（UUID を保ったまま）コピーします。以降の登録・更新・削除は全台に反映されます。
- 保存先は `/data/backends.json`。**保存後は `.env` の `AIVIS_BACKEND_URLS` より優先**されます（初回だけ初期値として使用）。
- 登録できるのは社内ネットワーク（プライベート/ループバックIP）の `http(s)://ホスト:ポート` のみ。
  グローバルIP・メタデータアドレス（169.254.x.x）・パス付きURLは拒否します。
- `TTS_PROVIDER=aivis_cloud` のときは台の編集はできません（501）。
- 外部公開している場合は、リバースプロキシ側でも `/backends` に認証や IP 制限を掛けることを推奨します。

---

### 起動時ウォームアップ（既定は無効）

既定では、モデルは**最初に使われたときに読み込み**、`MODEL_IDLE_TIMEOUT`（既定600秒）使われなければ自動で解放します。メモリの小さい台（CPUのみの8GB機など）で、全モデルが常駐してメモリを使い切るのを防ぐためです。そのぶん、冷えた台に最初のリクエストが当たると読み込みで数十秒かかります。

メモリ/VRAMに余裕のある台で初回の遅さを避けたいときは、`WARMUP_ON_START=true` にします。起動後に各台のモデルを1本ずつ（直列で）先に読み込み、`WARMUP_INTERVAL`（既定60秒）ごとに各台を見回って、エンジンの再起動などで冷えたモデルを温め直します。台の追加が完了した直後にも自動で温めます。

ウォームアップを有効にしていても、次のモデルは読み直しません（解放が打ち消されないようにするため）。
- アイドル時間で自動解放したモデル（次に実際に使われるまで）
- WebUIの「解放」で手動アンロードしたモデル

### マスター台

登録した台のうち1台を**マスター**にでき（既定は先頭の台）、辞書・モデルの基準になります。

- 単語の登録・更新・削除とモデルのインストールは**マスターに先に**行い、他の台が追従します（辞書は UUID を保ったまま反映）。
- `PUT /backends/master`（`{"url": "..."}`、`X-Admin-Token` 必須）で切り替えると、新しいマスターの辞書を他の台へ反映します。
- マスターは削除できません（別の台をマスターにしてから削除）。指定は `/data/backends.json` に保存されます。

## バックエンドの切り替えについて

`TTS_PROVIDER` を変えるだけで、AivisSpeech Engine（GPUが必要）と
Aivis Cloud API（従量課金・GPU不要）を行き来できます。
**`/speak` の入出力は変わらないため、このルーターを叩いている側のアプリは無変更で動きます。**

テキスト置換・話者プリセット・発話履歴・ユーザー辞書は、
どちらのバックエンドでも共通に効きます。

`aivis_cloud` を選んだ場合の制約：

| 機能 | 挙動 |
|------|------|
| モデルのインストール / アンインストール | 501（Cloud はモデルがサービス側に常設のため概念が無い） |
| モデルの強制アンロード / 自動アンロード | 何もしない（VRAM の概念が無いため） |
| `/audio_query`（アクセント句・ピッチ情報） | 501（Cloud に合成前のクエリ取得APIが無い。WebUIのピッチ曲線表示のみ使えなくなる） |
| スタイルIDの数値 | **`local` とは一致しない**（下記） |

### スタイルIDについての注意

Aivis Cloud API は話者ごとの `local_id`（0〜31）しか返さず、AivisSpeech Engine が
使っているグローバルなスタイルID（`855257952` のような値）を公開していません。
そのため `aivis_cloud` では、ルーターが「話者UUID + ローカルスタイルID」から
決定的にIDを導出しています。

**結果として、同じ声でも `local` と `aivis_cloud` ではスタイルIDの数値が変わります。**
切り替え後に古いIDで `/speak` を呼ばれた場合は、エラーにせずカタログ先頭の話者で
合成して会話が止まらないようにしています（警告ログは出ます）。
切り替えたら `/speakers` を見て、呼び出し側の話者設定を選び直してください。

### 3. 起動

```bash
docker compose up -d
```

または `run.sh` の対話メニューを使うと、起動・更新・ログ確認などをまとめて操作できます。

```bash
./run.sh
```

詳細は [運用ガイド](docs/operations.md) を参照してください。

---

## API エンドポイント

### 音声合成

```
POST /speak
```

**リクエスト例：**

```json
{
  "text": "こんにちは、元気ですか？",
  "speaker_id": 888753760,
  "speed": 1.0,
  "pitch": 0.0,
  "intonation": 1.0,
  "volume": 1.0
}
```

**パラメータ：**

| フィールド | 型 | 範囲 | 説明 |
|-----------|-----|------|------|
| `text` | string | — | 読み上げるテキスト |
| `speaker_id` | int | — | スタイルID（`/speakers` で確認） |
| `speed` | float | 0.5〜2.0 | 話速（デフォルト: 1.0） |
| `pitch` | float | -0.15〜0.15 | 音高（デフォルト: 0.0） |
| `intonation` | float | 0.0〜2.0 | 抑揚（デフォルト: 1.0） |
| `volume` | float | 0.0〜2.0 | 音量（デフォルト: 1.0） |
| `tempo_dynamics` | float | 0.0〜2.0 | 話す速さの緩急。大きいほど早口で生っぽい抑揚（デフォルト: 1.0） |
| `pause_length` | float\|null | 0.0〜 | 句読点などの無音時間（秒）。省略で自動 |
| `pause_length_scale` | float | 0.0〜 | 無音時間の倍率（デフォルト: 1.0） |

**レスポンス：** `audio/mpeg`（MP3バイナリ）

---

### スピーカー一覧

```
GET /speakers
```

利用可能なスピーカーとスタイルの一覧を返します。  
各スタイルの `id` を `/speak` の `speaker_id` として使用します。

---

### モデルのVRAMロード状態

```
GET /models
```

インストールされている音声モデルの一覧とVRAMロード状態を返します。

| フィールド | 説明 |
|-----------|------|
| `is_loaded: true` | VRAMにロード済み。即座に合成可能 |
| `is_loaded: false` | アンロード済み。次回リクエスト時に自動ロード |

---

### モデルをファイルからインストール

```
POST /models/install
```

`.aivmx` ファイルを `multipart/form-data` でアップロードします。

```bash
curl -X POST http://localhost:8000/models/install \
  -F "file=@my_model.aivmx"
```

- 複数バックエンドの場合は全台に順次インストール
- ファイルサイズによっては完了まで数分かかる場合があります

---

### モデルをアンインストール

```
DELETE /models/{aivm_uuid}/uninstall
```

指定したモデルを全バックエンドサーバーから完全に削除します。  
**この操作は取り消せません。** `aivm_uuid` は `GET /models` で確認できます。

---

### モデルを強制アンロード

```
POST /models/{aivm_uuid}/unload
```

指定したモデルをVRAMから強制アンロードします。  
次回の `/speak` リクエスト時に自動で再ロードされます。

---

### ユーザー辞書

```
GET    /user_dict                  # 登録単語の一覧取得
POST   /user_dict                  # 単語を追加
PUT    /user_dict/{word_uuid}      # 単語を更新
DELETE /user_dict/{word_uuid}      # 単語を削除
POST   /user_dict/import           # CSVファイルから一括インポート（UPSERT）
GET    /user_dict/compound_splits  # 複合語の表層形分割情報を取得
```

日本語の読み方・アクセントをAivisSpeechのMeCab辞書に登録します。  
**英字の単語はカタカナに変換されて保存されるため、英字固有名詞には後述のテキスト置換ルールを使用してください。**

#### CSVファイルからの一括インポート

`POST /user_dict/import` に UTF-8 CSV をアップロードして単語を一括登録できます。

**CSVフォーマット：**
```
表層形,読み,アクセント,品詞,優先度
東京スカイツリー,トウキョウスカイツリー,5,固有名詞,5
堀田創,ホッタハジメ,3,人名,7
新田|真剣佑,アラタ|マッケンユウ,1|3,人名,7
```

- `品詞` / `優先度` は省略可（デフォルト: 固有名詞 / 5）
- 複合語は `|` で各形態素を区切る（表層形・読み・アクセントの要素数を一致させること）
- 既存の同じ表層形の単語は上書き（UPSERT）

---

### テキスト置換ルール

```
GET    /text_replacements        # ルール一覧取得
POST   /text_replacements        # ルールを追加・更新
DELETE /text_replacements?src=〇〇  # ルールを削除
```

`/speak` に渡されたテキストを、AivisSpeechへ送る**前**に文字列置換します。  
英字の固有名詞をカタカナに変換するなど、MeCabの誤読を確実に防ぐのに有効です。

**追加例：**
```json
POST /text_replacements
{"src": "Mumon", "dst": "ミューモン"}
```

**単語辞書との違い：**

| | 単語辞書 | テキスト置換 |
|---|---|---|
| 対象 | 日本語の読み・アクセント調整 | 英字・記号など何でも |
| 英字の登録 | カタカナに変換されてしまう | そのまま登録できる |
| 確実性 | コンテキストにより効かない場合あり | 必ず効く |

ルールは `/data/text_replacements.json` に永続化されます。

---

### テキスト置換ルールの一括インポート

```
POST /text_replacements/import
```

`src@dst` 形式のテキストファイルを `multipart/form-data` でアップロードし、ルールを一括 UPSERT します。

```bash
curl -X POST http://localhost:8000/text_replacements/import \
  -F "file=@name.txt"
```

**ファイル形式：** 1行1ルール、`置換前@置換後`

```
Mumon@ミューモン
Claude@クロード
```

**レスポンス例：**
```json
{"inserted": 2, "updated": 1}
```

---

### 発話履歴

```
GET /history?page=1&per_page=20&speaker_id=888753760
```

記録されたTTS発話の一覧を返します。新しい順にページネーション。

| パラメータ | 型 | 説明 |
|-----------|-----|------|
| `page` | int | ページ番号（1始まり、デフォルト: 1） |
| `per_page` | int | 1ページあたりの件数（デフォルト: 20） |
| `speaker_id` | int\|null | 話者IDでフィルタリング（省略時は全話者） |

**レスポンス例：**
```json
{
  "total": 42,
  "page": 1,
  "per_page": 20,
  "items": [
    {
      "id": 42,
      "created_at": "2026-05-11T12:34:56",
      "speaker_id": 888753760,
      "speaker_name": "Anneli（ノーマル）",
      "original_text": "こんにちは",
      "processed_text": "こんにちは",
      "speed": 1.0,
      "pitch": 0.0,
      "intonation": 1.0,
      "volume": 1.0,
      "tempo_dynamics": 1.0,
      "pause_length": null,
      "pause_length_scale": 1.0
    }
  ]
}
```

履歴は `/speak` 実行後に非同期で記録され（`asyncio.create_task`）、TTS レスポンス速度に影響しません。

---

### アクセント句の取得

```
POST /audio_query?text=〇〇&speaker_id=〇〇
```

指定テキストのアクセント句・ピッチ情報を返します。WebUIのピッチ曲線表示に使用されます。

---

### スピーカープリセット

```
GET    /speaker_presets              # 全プリセット一覧
GET    /speaker_presets/{id}         # 特定スピーカーのプリセット取得
PUT    /speaker_presets/{id}         # プリセット保存
DELETE /speaker_presets/{id}         # プリセット削除
```

スピーカーごとに話速・音高・抑揚・音量・緩急・無音倍率を保存します。  
`/speak` でパラメータを省略した場合、自動的にプリセット値が適用されます。

---

### ヘルスチェック

```
GET /health
```

```json
{"status": "ok"}
```

---

## APIドキュメント

起動後、以下のURLでSwagger UIを確認できます。

```
http://localhost:8000/docs
```

ReDocはこちら：

```
http://localhost:8000/redoc
```

---

## アーキテクチャ

```
クライアント（hit-aivis-webui / デスクトップ版 / 自作アプリ ほか）
    │  POST /speak（MP3 が応答で返る。同期）  /speak_stream（文ごとに NDJSON）
    ▼
AIVIS Router (FastAPI)
    ├─ テキスト置換（TextReplacer） → スピーカープリセット適用
    ├─ 台の選択（BackendPool.pick）
    │     ① そのモデルの定位置の台（同じモデルを2台に載せない）
    │     ② 話者が分からなければ、セッションが前に成功した台 → ③ 順番
    │     ※ 不調な台は30秒退避。失敗したら別の台で1回だけやり直す
    ▼
┌──────────────────────────────────────────────┐
│ 台 #1  AivisSpeech Engine（GPU / CPU）          │  TTS_PROVIDER=local
│ 台 #2  AivisSpeech Engine                      │
│ ...                                            │
│ または Aivis Cloud API（GPU 不要・従量課金）      │  TTS_PROVIDER=aivis_cloud
└──────────────────────────────────────────────┘
    ▼
MP3（音声は pydub+ffmpeg で変換。デスクトップ版は libsndfile）＋ 発話履歴（SQLite）に記録
```

```
ルーターの周辺
  ├─ 見回り（60秒ごと）  各台のモデルのロード状態を把握し、冷えたモデルを定位置の台で温め直す
  ├─ 管理 API（/backends）  台の追加・削除・無効化・マスター切替（ADMIN_TOKEN）。追加時は不足モデルと辞書を自動で配る
  ├─ 読みチェック（/kana_verify・任意）  LLM（OpenAI互換API または claude -p）に読みを別途作らせ、エンジンの読みと照合。
  │                          モデル名が空なら無効（設定すれば有効。/speak の経路には入らない）。詳細は「LLM読み判定の設定」
  ├─ モデルインストール  ファイルと台ごとの状態を data/install_jobs に保存。再起動後に続きから再開、一時失敗は自動再試行
  │                          複数のアップロードは RabbitMQ（無ければルーター内）のキューで順番待ちし、1本ずつ処理
  ├─ イベント配信（EventBus）  進捗を Zenoh の pub/sub で流し、/events/install（SSE）でブラウザへ中継
  │                          Zenoh に繋がらなければプロセス内配信に切り替わる（デスクトップ版はプロセス内のみ）
  └─ data/（永続化）  backends.json / speaker_presets.json / text_replacements.json / speech_history.db / install_jobs/
```

- `BackendPool` — 複数バックエンドの管理。台の選択（モデルの定位置・セッション・順番）、不調な台の退避と別の台でのやり直し、台の追加・削除・無効化・マスター切替
- `ModelManager` — バックエンドごとのモデルロード状態とアイドルタイムアウトを管理
- `AivisClient` / `AivisCloudClient` — AivisSpeech Engine / Aivis Cloud API の HTTP クライアント
- `kana_checker` — 読みチェック。LLM（OpenAI互換API または `claude -p`）で単語の読みを作らせ、AivisSpeech の読みと比べる（任意。未設定なら無効）
- `TextReplacer` — 音声合成前テキスト前処理（最長マッチ優先の文字列置換）
- `SpeakerPresetManager` — 話者ごとの話速・音高などの既定値
- `SpeechHistory` — 発話履歴のSQLite非同期書き込み・ページネーション検索
- `EventBus` — 進捗イベントの配信（Zenoh の pub/sub と、`aivis/install/status` への問い合わせ）
- `InstallJobStore` — モデルインストールのジョブ（ファイルと台ごとの状態）の保存と、再起動後の再開
- `InstallQueue` — インストールの順番待ち（RabbitMQ。繋がらなければプロセス内キュー）。1本ずつ取り出して処理する
- `audio` — WAV → MP3 の変換（サーバー版は pydub+ffmpeg、デスクトップ版は libsndfile）

### Zenoh と キュー は何をしているか

名前が似た役割に見えますが、やっていることは別物です。

| | Zenoh（pub/sub） | キュー（順番待ち） |
|---|---|---|
| 役目 | 出来事を**知らせる**（掲示板・駅の放送） | 仕事を**順番にさばく**（窓口の整理券） |
| 届け先 | 見ている人みんな（1対多） | 1つの仕事は1回だけ処理される |
| 見ていないとき | 取りこぼす（後からは見られない） | 待つ。順番が来たら処理される |
| このシステムで | モデル導入の進捗を画面へ流す | 台に同時に届く合成の数を絞る（`/speak`）／モデル導入の順番待ち（RabbitMQ） |

**Zenoh（進捗のお知らせ）**
- ルーターが `aivis/install/<ジョブ>/start|node|resume|finish` に進捗を publish し、別の購読側が受けて SSE（`/events/install`）でブラウザへ中継します。
- `aivis/install/status` に問い合わせると、今のジョブの状態を1回で取れます（見ていなかった間の取りこぼしを補う口）。
- 音声データは通りません（TTS は Zenoh を使いません）。繋がらないときはプロセス内の配信に切り替わり、デスクトップ版には入っていません。
- 「途中で止まっても続きから再開」できるのは Zenoh のおかげではなく、ジョブの状態を `data/install_jobs` に保存しているからです。

**キュー（台ごとの同時実行の上限）**
- 非力な台（CPU 版など）に同時に何本も届くと、全部が遅くなってタイムアウトします。そこで台の手前で、`BACKEND_CONCURRENCY` の数だけ同時に合成し、超えた分は**先着順**で待たせます（既定 `0` = 制限なし = 従来どおり）。
- 待ちが `BACKEND_QUEUE_TIMEOUT`（既定60秒）を超えたら 503 + `Retry-After` で返します。台の不調とは扱わないので、退避も別の台での再試行もしません。
- 仕組みはルーター内のメモリだけ（`asyncio.Semaphore`）で、`/speak` は同期のまま MP3 を返します。台ごとの `inflight`（合成中）/ `waiting`（順番待ち）は `/backends/status` で見られます。
- 設計の詳細と、将来の Redis + arq（非同期ジョブ）の位置づけは [docs/queue-design.md](docs/queue-design.md)。

> スライド版は [docs/aivis-router-architecture.pptx](docs/aivis-router-architecture.pptx)（2026-11 改訂）。

---

## 更新履歴

### 2026-05 発話履歴・テキスト置換一括インポートの追加
- `GET /history` エンドポイントを追加（ページネーション・話者IDフィルタ対応）
- `/speak` 実行後に非同期でSQLiteへ記録（`asyncio.create_task` + `run_in_executor`）
- `POST /text_replacements/import` エンドポイントを追加（`src@dst` 形式ファイルを一括UPSERT）
- `SpeechHistory` モジュールを追加（`app/speech_history.py`）
- `SPEECH_HISTORY_DB` 環境変数でDBパスを設定可能

### 2026-05 アクセント句取得エンドポイントの追加・運用改善
- `POST /audio_query` エンドポイントを追加（WebUIのピッチ曲線表示用）
- `run.sh` に「更新 & 起動」（`git pull` → ビルド → 起動）をメニュー項目1に追加

### 2026-05 スピーカープリセット機能の追加
- `GET/PUT/DELETE /speaker_presets/{id}` エンドポイントを追加
- `/speak` でパラメータ省略時にプリセット値を自動適用
- プリセットは `/data/speaker_presets.json` に永続化

### 2026-05 モデルアンインストール機能の追加
- `DELETE /models/{aivm_uuid}/uninstall` エンドポイントを追加
- 全バックエンドから一括アンインストール・モデル状態を自動再同期
- WebUI の VRAMモニターに「🗑 削除」ボタンを追加（確認ダイアログ付き）

### 2026-05 音声パラメータの拡充（sbv2互換）
- `/speak` に `tempo_dynamics`（速さの緩急）、`pause_length`（無音秒数）、`pause_length_scale`（無音倍率）を追加
- WebUI にスライダーを追加し、リアルタイムcurlサンプルにも反映

### 2026-05 `.aivmx` モデルファイルのアップロード機能
- `POST /models/install` エンドポイントを追加（multipart/form-data）
- 複数バックエンドへの全台同時インストール
- WebUI の VRAMモニターにドラッグ＆ドロップ対応のアップロードゾーンを追加

### 2026-05 APIエンドポイントURLの環境変数化（WebUI）
- `AIVIS_API_URL` 環境変数でWebUIの接続先を設定可能に
- `docker-entrypoint.sh` でビルド済みHTMLにURLを注入する方式を採用

### 2026-05 スピーカーIDの表示（WebUI）
- VRAMモニターのモデル一覧にスタイルIDを表示
- `/speakers` と `/models` をクロス参照して表示

### 2026-05 テキスト置換ルールの自動シード機能
- コンテナ初回起動時に `name.txt` から置換ルールを自動インポート
- ボリュームが空の場合のみ動作（既存ルールは上書きしない）
- `docker-compose.yml` にボリューム名を明示し、ディレクトリ変更による再作成を防止

### 2025-05 テキスト前処理レイヤーの追加（MeCab誤読対策）
- `TextReplacer` クラスを新規追加（JSON永続化・最長マッチ優先）
- `/speak` 実行前にテキスト置換を適用するプリプロセスレイヤーを実装
- `GET/POST/DELETE /text_replacements` エンドポイントを追加
- `/data` ボリュームで置換ルールを永続化（`docker-compose.yml` にボリューム追加）
- **背景**: 英字の固有名詞（例: `Mumon`）はユーザー辞書が効かないケースがあるため、
  ルーター側で確実に変換する仕組みを追加

### 2025-05 ユーザー辞書機能の追加
- `GET/POST/PUT/DELETE /user_dict` エンドポイントを追加
- 複数バックエンドへの辞書同期（GET は1台目のみ、書き込みは全台）
- WebUI に「📖 単語辞書」タブを追加（アクセントビジュアライザー付き）

### 2025-05 WebUI の追加
- AivisWebUI（Nginx + 単一HTMLファイル）を新規追加
- 音声合成フォーム・スピーカー選択・パラメータ調整・VRAMロード状態表示

### 初期リリース
- FastAPI ベースのラッパー API
- MP3変換・複数バックエンド対応・モデル自動アンロード

## LLM読み判定の設定

読みチェックの「LLMで読みを確認」は OpenAI互換API(`/chat/completions`)を使います。設定は次のどちらか(設定画面の保存値が優先)。

- WebUI「設定」タブ → 「LLM読み判定」(要管理トークン)。`/data/llm_config.json`(権限600)に保存。APIキーは `GET /llm_config` で返しません。
- 環境変数 `LLM_API_URL` / `LLM_API_KEY` / `LLM_MODEL`

モデル名が空なら無効(`/kana_verify` は 503)。LLMには判定対象の単語のみ送信します。

### Claude Code ヘッドレス方式（クレジット節約設計）

方式に `claude_cli` を選ぶと、コンテナ内の `claude -p` で判定します（イメージに Claude Code を同梱）。トークン欄には `claude setup-token` の OAuth トークンを入れます（従量課金のAPIキーではなくサブスク枠を消費）。節約策: haiku・ツール/MCP/スキル/設定読込をすべて無効化・最小システムプロンプト・単語ごとの結果を `/data/kana_llm_cache.json` にキャッシュ（同じ単語は再問い合わせしない）・複数単語を1回の呼び出しに集約。


## モデルインストール（順番待ち・途中再開・自動再試行・進捗配信）

`POST /models/install` は即座に `202` を返し、インストールは裏で全台へ並列に進みます。

### 続けて何本でも預けられる（順番待ち・RabbitMQ）

- 別のインストールの途中でもアップロードを受け付けます。応答は `state: queued` と `position`（何番目か）で、前のものが終わり次第**1本ずつ**進みます（以前は終わるまで `409` で断っていました）。
- 順番待ちは `INSTALL_QUEUE_MAX`（既定5本）まで。超えたら `429`。待っている間もファイルは `data/install_jobs/` に置くので、1本数百 MB × 本数ぶんのディスクを使います。
- 自分が送ったジョブの状態は `GET /models/install/jobs/{job_id}`、順番待ちの一覧は `GET /models/install/status` の `queue`。
- 順番待ちのものは `DELETE /models/install/jobs/{job_id}` で取り消せます（ファイルはすぐ消します。実行中のものは取り消せません＝`409`）。Web UI の「インストールの順番待ち」欄からも取り消せます。
- 順番待ちの仕組みは **RabbitMQ**（`RABBITMQ_URL`）。耐久キュー `aivis.install`（`RABBITMQ_QUEUE`）にジョブ ID だけを積み、ルーターが1本ずつ取り出して、全台に入れ終わってから受領確認(ack)します。途中でルーターが落ちても、メッセージは RabbitMQ に残って続きから処理されます。
- `RABBITMQ_URL` が空・繋がらないときは、ルーター内のキューで同じように順番待ちします（機能は落ちません）。どちらでも「何をどこまでやったか」はディスクのジョブが正で、起動時に途中・順番待ちのジョブを積み直します。同じジョブの合図が2回届いても二重には動きません。
- RabbitMQ は**ルーターと同じホストの中だけ**で使います（インターネットに公開しません。ブラウザは今までどおりルーターの API とだけ話します）。設定例:

```bash
# RabbitMQ 側（例: 同じホストの rabbitmq コンテナ。5672 はホスト内からだけ届くように公開する）
docker exec <rabbitmqコンテナ> rabbitmqctl add_vhost aivis
docker exec <rabbitmqコンテナ> rabbitmqctl add_user aivis '<パスワード>'
docker exec <rabbitmqコンテナ> rabbitmqctl set_permissions -p aivis aivis '^aivis\..*' '^aivis\..*' '^aivis\..*'

# ルーター側の .env（docker-compose.yml で host.docker.internal をホストに向けてある）
RABBITMQ_URL=amqp://aivis:<パスワード>@host.docker.internal:5672/aivis
```
- 他のアプリと同じ RabbitMQ を共用して構いません。vhost（上の例の `aivis`）を分けておけば、キューが混ざりません。
- RabbitMQ 4.3 以降のクラシックキューは受領確認(ack)の時間切れを適用しないので、長いインストールでも途中で配り直されません。古い版などで配り直されたときも、処理中のジョブは二重に動かさず、そのまま最後まで進めます。


### 途中で止まっても続きから再開する

- 受け取ったファイルと、台ごとの状態（pending / running / retrying / done / failed）を `data/install_jobs/<job>/` に保存します（`INSTALL_JOBS_DIR`）。
- ルーターが再起動（デプロイ・メモリ不足・強制終了）しても、起動時に**まだ済んでいない台だけ**へ同じファイルを送り直します。済んでいる台には送りません。
- 台への送信が一時的に失敗したとき（接続できない・タイムアウト・5xx）は、5秒→15秒と待ちを延ばして自動でやり直します（`INSTALL_MAX_ATTEMPTS`＝3回、`INSTALL_RETRY_BASE`＝5秒）。4xx（ファイルの不備など）はやり直しません。
- 無効にしてある台は1回だけ試し、失敗してもジョブを失敗扱いにしません（落ちていることが多いため）。
- すべての台が済んだらファイルは消します。失敗した台が残ったときだけ、24時間ファイルを残し、`POST /models/install/retry` で失敗した台だけやり直せます（`GET /models/install/status` の `retryable` が true のとき）。
- Web UI は、ページを開き直しても進行中のインストールへ自動で再接続します。

### 進捗を配信する（Zenoh + SSE）

進捗は Zenoh の pub/sub で流れ、`GET /events/install`（SSE）でブラウザへ中継されます。

- key expression: `aivis/install/<job>/queued`（順番待ちに入った。`position` 付き）/ `cancelled`（順番待ちを取り消した）/ `start` / `node`（台ごとの `started`・`retry`・`done`・`failed`、試行回数 `attempt`、エラー `error`）/ `resume`（再起動後の再開。残りの台 `pending` 付き）/ `finish`
- `aivis/install/status` への**問い合わせ**（queryable）に、いまのジョブの状態（JSON）を返します。購読していなくても、1回の問い合わせで現状が分かります
- `docker-compose.yml` の `zenoh` サービス（eclipse/zenoh）に、ルーターが client として接続します（`ZENOH_ENDPOINT`、既定 `tcp/zenoh:7447`）
- `ZENOH_ENDPOINT` を空にするか Zenoh に繋がらないときは、プロセス内の配信にフォールバックします（機能は落ちません。問い合わせの口は使えなくなります）
- 状態の確認だけなら HTTP の `GET /models/install/status`

別のクライアントから購読・問い合わせして試すには:

```bash
pip install eclipse-zenoh
python3 -c "
import zenoh, time
s = zenoh.open(zenoh.Config.from_json5('{\"mode\":\"client\",\"connect\":{\"endpoints\":[\"tcp/<ルーターを動かすサーバーのIP>:7447\"]}}'))
s.declare_subscriber('aivis/install/**', lambda x: print(x.key_expr, x.payload.to_string()))
for r in s.get('aivis/install/status', timeout=3): print('status:', r.ok.payload.to_string())
time.sleep(600)"
```
（ホストから繋ぐ場合は compose の zenoh に `ports: ["7447:7447"]` を足してください。Zenoh 自体に認証は付けていないので、LAN の中だけに公開してください）


## 不調な台の自動回避（/speak）

- 台の選択は順番交代のままですが、**合成に失敗した台は30秒間、振り分けから外します**（接続不可・タイムアウト・5xx のとき。リクエスト側の不備(4xx)や話者未登録では外しません）
- `/speak` が台の不調で失敗したときは、**別の元気な台で1回だけやり直します**（`X-Backend` ヘッダーで実際に応答した台が分かります）
- 全台が退避中のときは、従来どおり順番に試します
- 状態確認（`/backends/status`）で応答が戻った台は、退避を即解除します

## 台の選び方（/speak）
**同じモデルを2台以上のメモリに載せない**ことを最優先にします（RAM の無駄を避ける）。
1. **そのモデルの定位置の台**を使います。すでにロード済みの台があればそこ。どこにも無ければ、ロード済みモデルが最も少ない台（同数なら登録順）に載せます。ルーターは各台のロード状態を 60 秒ごとの見回りと合成のたびに更新して把握します。
2. 見回りのウォームアップも同じルールで、**定位置の台にだけ**モデルを載せます。すでに重複して載っている分は、60 秒ごとの見回りで定位置以外から降ろします。
3. 定位置の台が使えない（無効化・不調で退避中）間は、他の台が代わりに受けます（一時的に重複して載ります。アイドルのアンロードで解消）。
4. 話者が分からない場合のみ、セッション（`X-Session-Id`、無ければ接続元 IP）が前に成功した台、無ければ通常のラウンドロビンです。

トレードオフ: 同じ話者への要求は 1 台に集まります。複数の話者を使えば台に分散します。

## 文ごとの逐次返却（/speak_stream）

CPU 合成は長文だと数秒かかるので、`POST /speak_stream` は文ごとに合成し、できた文から NDJSON（1 行 1 JSON）で返します。
`/speak` と同じ本文に `max_len`（既定 60）を足せます。各行は `{"i","n","text","backend","audio"(MP3 の base64)}`、失敗時は `{"error"}` の行で終わります。
文の区切りは `app/splitter.py`（`。！？`・改行、短い断片は次へ連結、長い文は読点で分割）。合成は同じ台で順番に行うので「1 モデル 1 ノード」は崩れません。
利用側の例は `hit-aivis-webui`（Generate）。

---

## ライセンス

このリポジトリのコードは [MIT License](LICENSE) です。

- 音声合成は [AivisSpeech Engine](https://github.com/Aivis-Project/AivisSpeech-Engine)（LGPL-3.0）が行います。このリポジトリには含まれていません。
- 音声モデルは [Aivis Hub](https://hub.aivis-project.com/) で配布されており、モデルごとの利用規約・ライセンスに従ってください。
- MP3 への変換は、サーバー版（Docker）では ffmpeg（pydub 経由）、デスクトップ版では libsndfile（soundfile、LGPL-2.1）で行います（`MP3_ENCODER`）。デスクトップ版には ffmpeg を同梱しません。詳細は [aivis-desktop の THIRD_PARTY_NOTICES.md](https://github.com/hit1023/aivis-desktop/blob/main/THIRD_PARTY_NOTICES.md) を参照してください。
