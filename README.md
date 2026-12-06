# Linino Matrix Clock

Linino ONE と MAX7219 8x32 LED マトリクスで作る高性能 LED マトリクス時計。

Linux 側（AR9331 / OpenWrt）が「何を出すか」を決め、MCU（ATmega32u4）が描画エンジンとして MAX7219 を約 140fps・8 段階の明るさで駆動する二層構成。
Linux の計算力（NTP 時刻・フォント・天気・設定・Web）と MCU のリアルタイム性を両方使う。

> **ステータス: 開発初期（0.x）。** Linino ONE + MAX7219 8x32（FC-16 タイプ）の実機で、表示・向き・Linux→MCU 通信・フォールバック時計の動作を確認済み。

## 特長

- **MCU 描画エンジン（ファーム v3）**: MCU が約 140fps で描画する
  - **8 段階の明るさ（擬似グレースケール）**: 1:2:4 の時間で 3 枚のビットプレーンを切り替え、中間の明るさを出す
  - **フェードと残光**: 1 ドットずつ「ふわっと点いて、余韻を残して消える」（コロンの点滅もやわらかく）
  - **サブピクセル移動**: 切り替えが 1 ドット未満の単位でなめらかに動く。スクロールは MCU の時計で 1 ドットずつ、残光なしでくっきり（補間は設定でオン）
  - **Linux の負担減**: Linux は内容が変わったときだけ送る（ループ 10fps、CPU 約 18% → 約 9%）
- **ローリング数字**: 桁が変わるとき縦にスライドするアニメーション（350ms、変わった桁だけ MCU が動かす）
- **画面切り替えエフェクト**: 時計・日付/天気・メッセージ・タイマー・アラームが切り替わるたびに 9 種類から毎回ちがう効果で切り替え（フェード / 落下 / ブラウン管 / スキャン / ディゾルブ / カーテン / 横・上・下スライド）。Web 画面で固定・長さ変更も可
- **HH:MM:SS 全高表示**: 8 ドット高の数字で時・分・秒まで表示（時分は幅 4、秒は幅 3）。`clock.seconds` を `bar` / `dot` / `none` にすると HH:MM + 最下段の秒バー表示
- **日付と天気のスクロール**: 毎分 30 秒に日付と天気を流す（例: `Sun 12/06  19°C Cloudy 21/12 30%` = 現在気温・天気・最高/最低・降水確率）。天気は Open-Meteo から 15 分ごとに取得
- **ネットワーク監視**: 1 分ごとにルーター・インターネット（1.1.1.1 / 8.8.8.8）への ping、DNS、Wi-Fi 電波強度を記録。インターネットが 2 回続けて落ちたら右上のドットが点滅し `NET DOWN`、戻ったら `NET OK (down N min)` を流す
- **メッセージ表示**: `/tmp/matrix-clock.msg` に書いた文字列を 1 回スクロール（`ssh linino 'echo HELLO > /tmp/matrix-clock.msg'`）
- **時報**: 59 分 57・58・59 秒に「ピッ」、00 秒ちょうどに「ポーン」（NICT に合わせた時計で数 ms 以内）。ブザーがなくても秒の数字の点滅と光の線で知らせる。夜は音だけ止める・30 分にも鳴らすも設定できる
- **しゃべる（ファーム v4 + スピーカー）**: MCU の PWM（D6）で音を出す。時報は「午後3時をお知らせします」（ずんだもん）と予告してからサイン波のピッ・ピッ・ピッ・ポーン。時刻と天気の読み上げも（「ただいま 午後3時25分です」「今日の天気は 雨、最高気温 12度 …」）。声は PC の VOICEVOX で一度だけ作って本体に入れるので、本体はネットなしでもしゃべる
- **タイマー / ポモドーロ / アラーム**: カウントダウン（`T 05:00`）、ポモドーロ（作業 W / 休憩 B を自動で切り替え）、曜日指定の毎日アラーム。鳴ると表示が反転点滅し、ブザー（任意）も鳴る
- **Web 画面（スマホ対応）**: `http://linino.local:8080/` でパネルのライブ表示、メッセージ送信、タイマー・ポモドーロ・アラーム、表示・明るさ・ブザー・天気の設定、時刻のずれとネットワークのグラフ
- **通知 API**: `curl "http://linino.local:8080/api/msg?text=BUILD%20OK"` でパネルに流せる（CI・Home Assistant などから）
- **LAN 向け NTP サーバー**: NICT に同期した本体の時計を家の中に配信（`sh linux/ntp-server.sh`）。PC などの時刻合わせ先にできる
- **起動時に IP 表示**
- **時刻精度の監視**: 10 分ごとに NICT（日本標準時）へ NTP で問い合わせ、本体の時計とのずれを評価して記録（NICT が応答しないときは予備サーバーへ）
- **明るさ制御**: 昼夜スケジュール、または A0 の光センサー（CdS）で自動調光
- **フォールバック時計**: Linux 側が止まっても MCU が最後の時刻同期から時計を表示し続ける（3 秒で切替）
- **PC から直接駆動**: MCU は USB シリアルでも同じプロトコルを受けるので、Linux なしでも PC から表示できる
- **ターミナルシミュレータ**: ハードウェアなしで表示を確認できる

## 構成

```mermaid
flowchart LR
  subgraph AR9331["AR9331 (Linux / OpenWrt)"]
    D["matrix_clock.py<br/>画面の内容・スケジュール・明るさ<br/>変化したときだけ送信"]
  end
  subgraph MCU["ATmega32u4"]
    F["firmware（描画エンジン）<br/>切り替え・フェード・スクロール ~140fps<br/>8 段階ビットプレーン・フォールバック時計"]
  end
  M["MAX7219 x4<br/>8x32 LED"]
  PC["PC (開発用)"]
  D -- "/dev/ttyATH0 ⇔ Serial1<br/>約 250000 baud" --> F
  PC -. "USB CDC (同じプロトコル)" .-> F
  F -- "ソフト SPI 約 1.5MHz" --> M
  L["CdS (A0, 任意)"] --> F
```

MCU 側の Serial1 は 250000 baud（lininoIO と同じ）。Linux 側は `/dev/ttyATH0` を 230400 で開くが、このボードのカーネルでは実際に約 250000 で動く（標準の `mcuio` も同じ組み合わせ）。

lininoIO（標準の MCU ファーム）では Linux から GPIO を 1 回操作するのに数 ms かかるため、MAX7219 のフレーム転送には向かない。
このプロジェクトでは MCU に専用ファームを書き、Linux とは UART でフレーム単位にやり取りする。

| 項目 | 値 |
|---|---|
| フレーム | 32 バイト（1 列 1 バイト、bit0 = 最上段） |
| 1 フレームの転送 | 37 バイト ≈ 1.5ms @250000 baud |
| MCU の描画 | 約 143fps（1 周期 = 基準 1ms × 7）。どの切り替え効果・スクロール中でも 140fps 前後（1 フレーム最大約 7ms） |
| 明るさの段階 | 8（デューティ 0, 1/7 … 7/7。ガンマ 2.2 で見た目が等間隔になるよう割り当て）× MAX7219 の 16 段階の全体輝度 |
| MCU ファーム | Flash 18KB / 28KB、RAM 1.9KB / 2.5KB |

### MCU 描画エンジンのしくみ

- **ビットプレーン**: 各ドットの明るさ（0–7）を 3 枚の 1 ビット画像に分け、タイマー割り込みで「プレーン 2 → 0 → 2 → 1」を 2:1:2:2 の時間で切り替える（いちばん明るいプレーンを 2 回に分けて、ちらつきを抑える）。全点灯・全消灯だけの画面では書き込みが発生しない
- **パイプライン（1 フレーム）**: 内容（静止画 or スクロール窓）→ 切り替え効果 → フェード（点灯・消灯の速さを制限）→ ガンマ変換 → ビットプレーン
- **割り込み**: MAX7219 への書き込みは割り込み内で行い、割り込み中も UART 受信を止めない（250kbaud を取りこぼさない）。ピンの切り替えは PINx への書き込みで 1 命令・アトミック
- **Linux との分担**: Linux は画面が変わる瞬間に `TRANS`（効果・長さ・対象の列）と新しい内容を送り、スクロールは文字の窓（64 列）と速度を送る。MCU はその間を自分の時計で補間する
- 古いファーム（v2 以前）がつながっているときや `engine.mode` が `off` のときは、従来どおり Linux が 30fps で描画する

## ハードウェア

- Linino ONE
- MAX7219 8x32 ドットマトリクス（8x8 x 4 連結、FC-16 タイプ）
- （任意）CdS + 10kΩ の分圧で A0 へ
- （任意）圧電ブザーを D5 と GND の間へ（アラーム・タイマー用。設定で `buzzer.enabled` を true に）
- （任意）スピーカー: D6 → RC フィルター → 小型アンプ（PAM8403 モジュールなど）→ スピーカー（設定で `speaker.enabled` を true に。下の「音声」を参照）

既定は拡張基板（Uno 形のピン配置）の D10 / D11 / D13 につなぐ配線:

| MAX7219 | Linino ONE / 拡張基板 |
|---|---|
| VCC | 5V |
| GND | GND |
| DIN | D11 |
| CS (LOAD) | D10 |
| CLK | D13 |

ATmega32u4 では D11 / D13 はハードウェア SPI ではないので、ファームがソフトウェア SPI（約 1MHz）で駆動する（`MC_DIN_PIN` / `MC_CLK_PIN`）。
本体の `MOSI` / `SCK` ピンに直接つなぐ場合は、`platformio.ini` から `-DMC_DIN_PIN` と `-DMC_CLK_PIN` の 2 行を消すとハードウェア SPI（`MC_SPI_HZ`、既定 1MHz）になる。
D13 は基板の LED とつながっているので、表示中は LED がかすかに光る。

全点灯や崩れた図形が出るときは、配線（DIN と CLK の取り違え、DOUT 側への接続、VCC が 3.3V）か SPI の速さを疑う。

8x32 を最大輝度で全点灯すると 1A 近く流れることがある。USB 給電では明るさを抑える（既定は昼 6 / 夜 0）。

## セットアップ

> [!WARNING]
> MCU に専用ファームを書くと、標準の lininoIO（Linux から GPIO/ADC/PWM を使う仕組み）は消える。
> 元に戻すには lininoIO ファームを書き戻す（[Xenoah/linino-one](https://github.com/Xenoah/linino-one) の `restore_original.py` など）。

### 1. MCU ファーム

```
cd firmware
pio run -t upload
```

PlatformIO のボードは `one`（Linino One）。`platformio.ini` の `build_flags` でモジュール数・CS ピン・向きを変えられる。

### 2. Linux 側（SSH で本体へ）

```
sh linux/install.sh          # ssh ホスト名の既定は "linino"
```

`/usr/lib/matrix-clock/` に配置し、`/etc/init.d/matrix-clock` で自動起動する。設定は `/etc/matrix-clock.json`。
標準の `mcuio` サービス（と `linino-cc` があればそれも）を停止・無効化する。戻すときは `sh linux/uninstall.sh`。

### 3. 向きの確認

モジュールの並びや上下左右が合わないときはテストパターンを出す（`--test 3` は明るさ 8 段階のグラデーション）:

```
ssh linino '/etc/init.d/matrix-clock stop; python /usr/lib/matrix-clock/matrix_clock.py --test 0'
```

左から `1 2 3 4` が正しい向き（鏡文字でない）で表示されれば正しい。ずれていたら `firmware/platformio.ini` の次を調整して書き直す。

| フラグ | 意味 |
|---|---|
| `MC_DIN_ON_RIGHT` | 1 = DIN 側のモジュールが右端 |
| `MC_DIG_ROWS` | 1 = MAX7219 の digit レジスタが行（0 なら列） |
| `MC_REV_COLS` | 各モジュール内で左右反転 |
| `MC_REV_ROWS` | 各モジュール内で上下反転 |

## 設定（`/etc/matrix-clock.json`）

`linux/matrix-clock.json` が既定値。主な項目:

| キー | 既定 | 説明 |
|---|---|---|
| `fps` | 30 | Linux が描画するときのフレームレート（古いファーム、またはエンジン無効時） |
| `engine.mode` | `auto` | `auto` = ファーム v3 以降なら MCU が描画、`off` = Linux が 2 値で描画 |
| `engine.gray` | true | 8 段階の明るさ（false で 2 値。フェードやサブピクセル移動もカクっとした見た目になる） |
| `engine.fade_in` / `fade_out` | 40 / 160 | ドットが点く / 消えるまでの時間（ms、0 で即時）。消える方を長くすると残光になる |
| `engine.scroll_subpixel` | false | スクロールを 1 ドット未満の単位で補間する（なめらかだが文字がにじむ）。スクロール中の文字には残光をかけない |
| `engine.slot_us` | 1000 | ビットプレーンの基準時間（µs、600–4000）。1 周期はこの 7 倍 |
| `engine.linux_fps` | 10 | エンジン使用中の Linux のループ回数 |
| `clock.hour24` / `leading_zero` | true / true | 24 時間表記・先頭 0 |
| `clock.colon` | `blink` | `blink` / `on` |
| `clock.seconds` | `digits` | `digits` = HH:MM:SS を全高で表示。`bar` / `dot` / `none` = HH:MM（5x7）+ 最下段の秒表示 |
| `clock.roll_ms` | 350 | 数字のローリング時間（0 で無効） |
| `date.enabled` / `at_second` / `format` | true / 30 / `%a %m/%d` | 日付スクロール |
| `scroll_speed` | 28 | スクロール速度（px/秒） |
| `brightness.day` / `night` | 6 / 0 | 0–15 |
| `brightness.night_from` / `night_to` | 22:00 / 07:00 | 夜間 |
| `brightness.ldr.enabled` | false | A0 の光センサーで自動調光（`dark`/`bright` は ADC 値） |
| `weather.latitude` / `longitude` / `name` | 東京 | 天気を取る場所（Web 画面で地名を検索して選べる） |
| `weather.enabled` | true | 天気の取得と表示 |
| `netmon.enabled` / `targets` | true / 1.1.1.1, 8.8.8.8 | ネットワーク監視（停止・復旧は `/tmp/matrix-clock/net.log`） |
| `web.port` / `token` | 8080 / なし | Web 画面と API |
| `chime.enabled` / `sound` | true / `pips` | 時報。`pips` = ピッ・ピッ・ピッ・ポーン（440Hz × 3 + 880Hz 1 秒、スピーカーでは 2 秒で減衰）、`single` = ポーンだけ、`none` = 音なし（音はブザーかスピーカーが有効なときだけ） |
| `chime.voice` | true | スピーカーで「午後3時をお知らせします」と予告してからピッ（音声クリップが入っているとき） |
| `chime.visual` / `half_hour` | true / false | 光で知らせる（ピッで秒が点滅、正時に光の線）/ 30 分にも短く鳴らす |
| `chime.quiet_from` / `quiet_to` | 22:00 / 07:00 | 音を鳴らさない時間（光はそのまま） |
| `speaker.enabled` / `volume` | false / 70 | D6 のスピーカー（ファーム v4 以降）。有効にすると時報・アラーム・タイマーの音もスピーカーから鳴る。音量 0–100 |
| `speaker.voice_dir` | なし（`/usr/lib/matrix-clock/voice`） | 音声クリップの置き場所 |
| `transition.style` / `ms` | `random` / 600 | 画面切り替えの効果（`random` / `none` / `fade` / `gravity` / `crt` / `scan` / `dissolve` / `curtain` / `push_left` / `slide_up` / `slide_down`）と長さ |
| `ntp_check.enabled` / `interval` | true / 600 | 時刻精度の監視と間隔（秒） |
| `ntp_check.primary` / `backup` | `ntp.nict.jp` / mfeed・Cloudflare・Google | 問い合わせ先。primary が全滅したら backup を順に使う |
| `ntp_check.log` | `/tmp/matrix-clock/ntp.log` | 1 回 1 行の記録（RAM 上なので再起動で消える） |

## Web 画面と API

ブラウザで `http://linino.local:8080/` を開く（ポート 80 は LuCI が使っている）。

- パネルのライブ表示（0.5 秒ごと）と、パネルに流すメッセージ
- タイマー・ポモドーロ・アラームの操作。鳴っているときは「止める」「スヌーズ」
- 表示（秒の出し方・コロン・日付・切り替え効果）、MCU 描画エンジン（階調・フェード時間）、明るさ（昼夜・手動固定・光センサー）、ブザー、スピーカー（音量・時刻/天気の読み上げ）。保存すると `/etc/matrix-clock.json` に書き込む
- 天気の場所: 地名で検索して候補から選び「保存」（緯度・経度の直接入力、この端末の位置も可）
- 記録: NICT とのずれ（±遅延/2 の帯つき）、ルーター / インターネットの応答時間、Wi-Fi 電波強度のグラフ（1 時間〜7 日）と表

| API | 内容 |
|---|---|
| `GET /api/status` | 時刻・タイマー・天気・ネットワーク・NTP・MCU の状態 |
| `GET /api/frame` | 今の表示（32 バイトの 16 進） |
| `GET /api/ntp` / `GET /api/net` | 記録（グラフ用） |
| `GET /api/settings` / `POST /api/settings` | 設定の取得 / 変更（`{"clock.seconds": "bar"}` のような平らなキー） |
| `POST /api/cmd` | `{"cmd": "timer", "args": {"seconds": 300}}`（`pomodoro` / `pause` / `resume` / `cancel` / `dismiss` / `snooze` / `beep` / `chime` / `msg` / `say`（`{"what": "time"}` か `"weather"`）/ `hush`） |
| `GET /api/msg?text=...` | 文字列を流す（POST で `{"text": ...}` も可） |
| `GET /api/geocode?q=...` | 地名検索（天気の場所選び用、Open-Meteo） |

LAN 内の誰でも操作できる。制限したいときは設定に `"web": {"token": "好きな文字列"}` を入れると、`?token=...` か `X-Token` ヘッダーが必要になる（Web 画面は `http://linino.local:8080/?token=...` で開く）。
Web 画面を開いている間はライブ表示の取得で CPU 使用率が上がる。ライブ表示は Linux が決めた内容（2 値）で、MCU のフェードや切り替え効果は映らない。

## タイマー・アラームの操作

Web 画面のほか、SSH からも操作できる（実行中のデーモンに `/tmp/matrix-clock.cmd` 経由で渡す）。

```
ssh linino 'python /usr/lib/matrix-clock/matrix_clock.py --cmd "timer 300 TEA"'   # 5 分タイマー
ssh linino 'python /usr/lib/matrix-clock/matrix_clock.py --cmd "pomodoro 25 5"'   # 作業 25 分 / 休憩 5 分
```

| コマンド | 内容 |
|---|---|
| `timer <秒> [ラベル]` | カウントダウン（1 時間以上は H:MM:SS 表示） |
| `pomodoro [作業] [休憩] [長休憩] [何回ごと]` | 既定 25 / 5 / 15 / 4 分 |
| `pause` / `resume` / `cancel` | 一時停止 / 再開 / 中止 |
| `dismiss` / `snooze [分]` | 鳴っているのを止める / スヌーズ |
| `beep` | ブザー（スピーカー有効ならスピーカー）のテスト |
| `chime` | 時報を今すぐ流す（テスト。スピーカーなら予告の声から） |
| `say time` / `say weather` | 時刻 / 天気を読み上げる（スピーカー） |
| `hush` | 読み上げを止める |
| `msg <文字列>` | 文字列を 1 回スクロール |

アラームは設定ファイルの `alarms`（例: `[{"time": "07:30", "days": ["mon","tue","wed","thu","fri"], "label": "WAKE UP"}]`）か Web 画面で設定する。

## 音声（スピーカーとずんだもん）

ファーム v4 は D6（Timer4 の OC4D）から 46.9kHz の 10bit PWM で音を出す。Linux から μ-law 11kHz の音声を流し込むか、MCU 自身がサイン波を鳴らす（時報のピッ・ポーン）。

### 配線

```
D6 ──[3.3kΩ]──┬──[1µF]──→ アンプの入力（L か R）
              │
            [10nF]
              │
GND ──────────┴──────────→ アンプの GND
```

- 3.3kΩ と 10nF で約 4.8kHz のローパス（PWM の搬送波を落とす）。1µF は直流カット
- 出力は最大 5V p-p あるので、アンプのボリュームはかなり絞って使う（PAM8403 モジュールなどはボリューム付きが便利）
- アンプは 5V と GND から給電。スピーカーは 4–8Ω、1–3W 程度

`speaker.enabled` を true にすると（Web 画面の「スピーカー」）、時報・アラーム・タイマーの音がスピーカーのサイン波になる。

### 声を作る（PC で 1 回だけ）

時刻・気温・天気などの言葉を 170 個の短いクリップとして録っておき、本体がつなげてしゃべる。本体は録音を再生するだけなので、ネットも PC もいらない。

1. PC で [VOICEVOX](https://voicevox.hiroshiba.jp/) を起動する（エンジンが `127.0.0.1:50021` で待ち受ける）
2. クリップを作る（既定はずんだもん ノーマル。約 1.8MB、全部で 170 秒ほど）
   ```
   python tools/make_voice.py                 # → linux/voice/
   python tools/make_voice.py --list          # 話者 ID の一覧
   python tools/make_voice.py --speaker 2     # 四国めたん など
   ```
3. `sh linux/install.sh` で本体へ入れる（`linux/voice/` があれば一緒に送る）

声のクリップはリポジトリには入れていない。使うときは VOICEVOX とキャラクターの利用規約に従い、公開する場合は「VOICEVOX:ずんだもん」のようにクレジットを書く（[ずんだもん](https://voicevox.hiroshiba.jp/product/zundamon/)）。

しゃべる内容: 時報の予告「午後3時をお知らせします」（正午は「正午を…」）、`say time` で「ただいま 午後3時25分です」、`say weather` で「今日の天気は 雨、今の気温は 8度、最高気温 12度、最低気温 3度、降水確率 30パーセントです」。

### 音が出ないとき

- Linino の GND がアンプの**入力 GND（⊥）**につながっているか（電源 GND と入力 GND が基板上で分かれているモジュールもある）。指で触ると「ブーン」と鳴るのに D6 の音が出ないときは、まずここ
- MCU は D6 の実際のレベルを読み返している。音を鳴らしている間に `GET /api/status` の `mcu.d6_duty` が約 50 なら D6 から PWM は出ている（0 = Low のまま・GND とショート、100 = High のまま、255 = 無音）
- アンプのボリュームを半分ほどにして、アンプの入力（L）に指で触れる。「ブーン」と鳴ればアンプとスピーカーは大丈夫
- GND 側のコンデンサが 10nF（103）、アンプへ直列のほうが 1µF（105）になっているか（逆だと音がほとんど消える）
- スピーカーの − が GND につながっていないか（PAM8403 は BTL なので出力ショートになり、保護で止まる）

### しくみ

- 無音が 0.1 秒続くと PWM の搬送波を止めて D6 をハイインピーダンスにする（搬送波が D 級アンプとうなって「キュイー」と鳴るのを防ぐ。フィルターのコンデンサが中点の電圧を保つので、止めるときも始めるときも「ボツッ」とは鳴らない）
- MCU: 11027Hz のタイマー割り込みで 512 バイトのリングバッファから 1 サンプルずつ PWM に出す。バッファが空になれば無音、またはサイン波（TONE）を作る
- Linux: デーモンとは別のプロセス（`python -m matrixclock.audio`、リアルタイム優先度）が MCU の再生速度ぴったりに 48 サンプルずつ送る。先読みは約 36ms で、本体側の数十 ms の遅れでは途切れない
- 実測: 15 秒の読み上げを描画の負荷をかけながら 4 回流して、途切れ・取りこぼし 0。CPU は再生中だけ約 15%

## LAN 向け NTP サーバー

```
sh linux/ntp-server.sh            # 有効化（ssh ホスト名の既定は linino）
sh linux/ntp-server.sh linino off # OpenWrt の既定（クライアントのみ・pool.ntp.org）に戻す
```

OpenWrt の busybox `ntpd` を `ntp.nict.jp`（予備: mfeed、OpenWrt pool）に同期させ、`-l` で LAN に UDP 123 番で時刻を配る（stratum 2）。
状態は Web 画面の「NTP サーバー」に出る。Windows の同期先にするには管理者の PowerShell で:

```
w32tm /config /manualpeerlist:"linino.local,0x8" /syncfromflags:manual /update
Restart-Service w32time
w32tm /resync /force
```

元に戻すには `w32tm /config /manualpeerlist:"time.windows.com,0x8" /syncfromflags:manual /update` のあと同じく再起動・再同期。

## 時刻精度の監視（NICT）

時計デーモンが 10 分ごとに `ntp.nict.jp` へ SNTP で問い合わせる（起動 30 秒後に初回）。
1 回につき 4 回測って往復遅延が最小のものを採用し、次を記録する。時計の補正は OpenWrt の `ntpd` に任せ、ここでは測るだけ。

| 項目 | 意味 |
|---|---|
| offset | サーバー時刻 − 本体時刻（+ なら本体が遅れている）。真の値は ±delay/2 の範囲 |
| delay | ネットワーク往復時間 |
| jitter | 4 回の測定のばらつき |
| drift | 前回からの進み（+）・遅れ（−）の速さ [ppm] |
| 評価 | excellent ≤ 10ms < good ≤ 50ms < fair ≤ 200ms < poor |

```
ssh linino 'tail /tmp/matrix-clock/ntp.log'                                   # 記録
ssh linino 'python /usr/lib/matrix-clock/matrix_clock.py --ntp-report'         # 1h / 24h / 全体の統計
ssh linino 'python /usr/lib/matrix-clock/matrix_clock.py --ntp-check'          # 今すぐ 1 回測る
```

```
2026-12-06 13:55:28  excellent offset    -8.03 ms (+-20.1)  delay  40.25 ms  jitter  2.30 ms  st1  ntp.nict.jp 133.243.238.243
```

## 開発

```
# ターミナルシミュレータ（ハードウェア不要）
python linux/matrix_clock.py --port sim --config none
python linux/matrix_clock.py --port sim --config none --fake-time "2026-12-06 23:59:55"

# PC から USB 経由で表示（MCU に firmware を書いた状態。Windows なら COMx）
python linux/matrix_clock.py --port COM19 --config none

# テスト（Python 2.7 / 3）
python -m unittest discover -s linux/tests
```

## プロトコル

`A5 5A <cmd> <len> <payload...> <crc8>`（CRC-8, 多項式 0x07, 初期値 0。対象は cmd・len・payload）

| cmd | 方向 | payload | 内容 |
|---|---|---|---|
| `0x01` FRAME | → MCU | 32 バイト | フレーム表示 |
| `0x02` BRIGHT | → MCU | 1 バイト（0–15） | 明るさ |
| `0x03` TIME | → MCU | uint32 LE（0 時からの秒） | フォールバック時計用の時刻同期 |
| `0x04` PING | → MCU | なし | `STATUS` を返す |
| `0x05` TEST | → MCU | 1 バイト（0=並び確認, 1=全点灯, 2=市松, 3=グラデーション） | テストパターン |
| `0x06` POWER | → MCU | 1 バイト（0/1） | 表示 OFF/ON |
| `0x07` BUZZ | → MCU | uint16 LE 周波数 Hz（0 で停止）, uint16 LE 長さ ms | ブザー（`MC_BUZZER_PIN`、既定 D5） |
| `0x08` GRAY | → MCU | 128 バイト（1 ドット 4 bit、列 x は 4x〜4x+3 バイト、下位 4 bit が偶数行） | 16 段階の静止画（v3） |
| `0x09` FX | → MCU | uint8 階調 on/off, uint16 点灯 ms, uint16 消灯 ms, uint16 基準 µs, uint8 フラグ（bit0 = サブピクセルスクロール） | エンジン設定（v3） |
| `0x0A` TRANS | → MCU | uint8 効果, uint16 ms, uint8 行マスク, [4 バイト 列マスク] | 今の表示から次に届く内容へ切り替える（v3）。効果: 1 fade, 2 slide_up, 3 slide_down, 4 push_left, 5 dissolve, 6 scan, 7 gravity, 8 crt, 9 curtain |
| `0x0B` SCROLL | → MCU | int16 速度（px/秒 × 16）, uint16 位置（1/256 px）, 最大 64 列 | 画面の列 x に窓の列 x + 位置 + 速度 × 経過時間 を表示（v3） |
| `0x0C` AUDIO | → MCU | μ-law 8bit のサンプル（最大 255。空 = 停止してバッファを捨てる） | スピーカーの再生バッファへ（v4、11027Hz。入りきらないパケットはまるごと捨てる） |
| `0x0D` TONE | → MCU | uint16 周波数 Hz, uint16 長さ ms, uint8 音量（0–255）, uint8 フラグ（bit0 = 減衰） | スピーカーでサイン波（v4。再生バッファが空のとき鳴る） |
| `0x84` STATUS | ← MCU | 24 バイト | fw 版, モジュール数, A0 値, 受信フレーム数, CRC エラー数, 稼働秒（下位 16bit）, 描画 fps, 階調 on/off, 直近 1 秒で最も遅いフレームの描画時間 µs, 再生バッファが空になった回数, 捨てた音声パケット数, 未使用のスタック（バイト）, 直近 1 秒の再生中に D6 を読んで High だった割合 %（約 50。0 や 100 なら配線を疑う。255 = 無音で PWM 停止中） |

## ロードマップ

- [x] MAX7219 実機での表示確認と向きの既定値調整
- [x] Web 設定画面と通知 API
- [x] 8 ドット高の大きい数字フォント（HH:MM:SS）
- [ ] 表示レイアウトの追加（曜日・気温など）
- [x] 天気・気温（Open-Meteo を HTTP で取得）
- [x] ネットワーク監視
- [x] タイマー・ポモドーロ・アラーム（ブザー対応）
- [x] LAN 向け NTP サーバー
- [ ] NTP 未同期時の表示
- [x] MCU 描画エンジン（8 段階の明るさ・フェード・140fps の切り替えとスクロール）
- [x] スピーカー（PWM 音声・サイン波の時報・ずんだもんの読み上げ）

## ライセンス

[MIT](LICENSE)
