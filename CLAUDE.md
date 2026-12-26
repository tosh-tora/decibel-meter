# CLAUDE.md

## プロジェクト概要

コンサートホールのスクリーン向けリアルタイム dB SPL 表示アプリ。  
単一 Python ファイル (`decibel_meter.py`) + pygame + sounddevice で構成。

## 起動・依存

```bash
pip install -r requirements.txt   # pygame, sounddevice, numpy
python decibel_meter.py
```

## アーキテクチャ

シングルウィンドウ（1280×800、リサイズ可）。Windows では `pygame.init()` 前に `_enable_dpi_awareness()` で DPI 対応を宣言し、表示スケール（125%/150% 等）による低解像度描画→拡大表示を防ぐ（最大化時も実ピクセルで描画）。  
全画面（main 画面の `F`）は `_toggle_fullscreen()` が SDL の `Window.set_fullscreen(True)` / `set_windowed()` で切り替える。`pygame.display.toggle_fullscreen()` は解像度を変えたり最大化中に最小化したりするので使わない。最大化中に全画面にすると SDL が Windows の「元に戻す」位置を画面全体で上書きするため、直前の位置を `State.normal_rect` に控え、解除後に `_window_normal_rect()` で書き戻す。`Window` は `State.window` に終了まで保持する（都度作って破棄すると、次のイベント取得でクラッシュする）。  
サイズ変更時は `_install_resize_redraw()` が SDL のイベント監視（`SDL_AddEventWatch`、ctypes 経由）で即座に `_render()` を呼ぶ。端をドラッグしている間は `pygame.event.get()` が戻らずメインループが描画できないため、縮小すると前の画面の左上（大きな数字）だけが残って見える。`_render()` は `pygame.event.get()` や `set_fullscreen()` の途中でも走るので、`state.lock` を持ったままイベント取得やウィンドウ操作をしない。  
`State` オブジェクトを `AudioEngine`（バックグラウンドスレッド）と描画ループ（メインスレッド）が `state.lock` で共有する。

```
AudioEngine._callback()  ─── state.lock ───┐
  ローカットHPF → RMS → dBFS → EMA → dB SPL │
  ノイズゲート判定                           │
  history deque 追記                        │
                                            ↓
main() ループ (30 fps)
  handle_key() → screen 遷移
  _render()（サイズ変更時にも呼ばれる）
  draw_operator() / draw_audience()
  _draw_overlay() (Tab オーバーレイ)
```

## 画面遷移

```
device_select
  ├─ calib_select (保存データあり)
  │    ├→ startup (選択した校正を使用)
  │    ├→ calib_step1 → calib_step2 → calib_confirm (更新)
  │    └→ calib_name → calib_step1 → calib_step2 → calib_confirm (新規)
  └─ calib_name → calib_step1 → calib_step2 → calib_confirm (保存データなし)
       → noise_setup → noise_measure → main

[R] (startup / noise_setup / main) → _reset_calib → calib_select（保存データなし: calib_name）
[R] (calib_step1/2 / calib_confirm) → 同じプロファイル名で calib_step1 からやり直し
```

- `device_select`: 起動時に必ず表示。`list_input_devices()` の一覧から ↑↓/クリックで選び、ASIO なら ←→ でチャンネル選択。Enter で `AudioEngine` を開いて calib_select（校正あり）/ calib_name（校正なし）へ。開けなければ `status_msg` にエラーを出して留まる。F5 で再スキャン（`_rescan_devices`）
- `calib_select`: ↑↓で保存済みプロファイルを選択し、Enter で使用、U で更新測定、N で名前を付けて新規測定、D で `device_select`。プロファイルは名前をキーに管理。入口への振り分けは `_goto_calib_entry`（使用中の `calib_name` にカーソルを合わせる）
- `calib_name`: 新規プロファイル名を入力して Enter で `calib_step1` へ。Esc で calib_select（保存データなし: device_select）に戻る。この画面では Q/Esc は終了キーにならない
- `startup`: 保存済み calibration を表示。Enter → `noise_setup`、S → `main`、R → `calib_select`（U で再校正）、D → `device_select`（calib_step1/2 でも D 可）。校正時のデバイス（`calibration.json` の `device`）が現在と違えば警告
- `calib_step1/2`: 騒音計の参照値を入力。raw_buf の平均値を使って回帰。`_begin_calibration` は入力が止まっていれば `audio.start()` して `raw_buf` を捨ててから始める
- `calib_confirm`: プレビュー確認後、現在の名前のプロファイルを `calibration.json` へ保存
- `noise_setup`: ローカット（先頭行）と暗騒音測定パラメータ（duration / percentile / margin）の設定
- `noise_measure`: 自動タイマー計測、完了で `main` へ遷移
- `main`: 計測画面（大型 dB 表示 + 折れ線グラフ）。`SPACE` で計測開始/停止、`U` で更新頻度パネル。**再開時**は履歴に切れ目マーカー `(t, None)` を挿入して折れ線を停止前とつなげず、最大/最小（`spl_max/min` とその `_t`）・`spl_sum/count` をリセットする

## 主要定数（変更が多い箇所）

| 定数 | 既定値 | 役割 |
|------|--------|------|
| `ALPHA` | 0.3 | EMA 平滑化係数（小さいほど滑らか） |
| `DISP_ALPHA_RISE` | 0.7 | 観客画面の表示値だけに使う上昇時の EMA 係数（下降時は `ALPHA`） |
| `HISTORY_SEC` | 60 | グラフ表示秒数 |
| `UPDATE_HZ` | 12.5 | グラフ更新レートの既定値（`rates["graph"]`） |
| `DISP_RISE_HZ` / `DISP_FALL_HZ` | 10.0 / 2.0 | 観客画面の数字・アイコン更新レートの既定値（上昇時 / 下降時。上昇時はインターバル内の最大値） |
| `LADDER_RISE_HZ` / `LADDER_FALL_HZ` | 20.0 / 12.5 | はしごマーカーの独立した目標値更新レートの既定値（上昇時 / 下降時） |
| `RATE_OPTIONS` / `RATE_ROWS` | 1〜30 Hz | 更新頻度パネルの選択肢 / 項目（キー・項目名・既定値） |
| `LADDER_RISE_DB_PER_SEC` | 360.0 | はしごマーカーの上昇速度上限 dB/s |
| `LADDER_FALL_SMOOTH` | 0.15 | はしごマーカーの下降時補間係数 |
| `LABEL_HYST_DB` | 2.0 | 騒音レベルラベルを下の段へ戻すのに必要な境界からの余裕 dB |
| `UPDATE_FLASH_SEC` | 0.8 | kids メーターの最大/最小 更新フラッシュの表示秒数 |
| `DB_MIN/MAX` | 30/120 | グラフ・はしごメーター共通の表示範囲（範囲外の値は上下端に張り付く） |
| `GRID_DBS` | 30〜120 の 10 dB 刻み | グラフ・はしごメーター共通の目盛り（`DB_MIN/MAX` から生成） |
| `DB_GRADIENT` | 40/65/85/105/120 dB | 音量を表す色（グラフ・はしご・アイコン・キャプション・最大/最小で共通）の連続グラデーション基準点（青→緑→黄→橙→赤、`db_color_smooth` で線形補間） |
| `NOISE_LABELS` | 境界 40/50/70/90/110 dB の6段階（大人・子ども同カテゴリ） | 騒音レベルラベル（上限dB, 大人ラベル, 大人アイコン, 子どもラベル, 子どもアイコン） |
| `LOWCUT_OPTIONS` | [0,50,63,80,100,125,160] | ローカットのカットオフ候補 Hz（0 = オフ） |

## キャリブレーション

- 2点: `dB_SPL = a * dB_raw + b`（`calib_from_two_points`）
- 1点: `a=1.0`, `b = spl_ref - raw_avg`（`calib_from_one_point`）
- 保存先: `calibration.json`（スクリプトと同階層）。トップレベルのキーがプロファイル名で、値に係数・デバイス・ローカットを保存。従来のフラットな単一データ形式も読み込み可能

## ローカットフィルタ

- ホールの空調ノイズ（低域ランブル）対策。`_callback` で RMS の前に 4次バターワース HPF（24 dB/oct）を掛ける。校正値・暗騒音・ゲートはすべてフィルタ後の信号基準
- `lowcut_sos(fc, sr)` が RBJ biquad 2段の係数を作り、`apply_sos()`（純 Python、scipy 非依存）がブロック間でフィルタ状態を引き継いで処理。`AudioEngine` は `(Hz, samplerate)` が変わったら係数を作り直し状態をリセット
- 設定は `State.lowcut_hz`。`noise_setup` の先頭行で ←→ 選択し、`calibration.json` の `lowcut` に即保存（起動時に復元）。校正時の値は `calib_lowcut` に残す
- 校正は 1 kHz / 440 Hz の純音で行う想定で、どのカットオフでもその帯域の減衰は 0.1 dB 未満。そのため `lowcut` と `calib_lowcut` の不一致は警告にせず、noise_setup / startup に `C_DIM` の参考表示だけ出す
- 125 / 160 Hz は低音楽器を削るため通常は使わない想定。Tab オーバーレイに `LOW-CUT` を表示

## 観客画面の表示ロジック

- **レイアウトはモード依存**（`kids = state.aud_mode == "kids"`、`content_r` = 非メーター領域の右端）:
  - **adult**: `top_h = H*0.58`。左＝統計列（`stat_col_w`）、中央＝大型数字、右＝単一イラスト（`right_w = W*0.36`）、下＝全幅グラフ
  - **kids**: `top_h = H*0.62`。右にウィンドウ縦いっぱい・幅広（`lad_col_w = W*0.30`）のはしごメーター、その左に大型アクティブアイコン（`icon_zone_w = W*0.24`）、中央に大型数字、下＝メーター左側だけのグラフ（幅 `content_r`）。遠方視認性のためメーターを大きく確保
- **表示モード**: `State.aud_mode`。`"kids"`（大人・子ども、**デフォルト**）/ `"adult"`（大人）を main 画面の `M` キーでトグル。Tab オーバーレイに現在モードを表示。大型数字・下部グラフは両モード共通。最大/最小は adult=左端の統計列、kids=右のはしごメーターに統合
- **数字色**: 固定の暖白色 `(255, 250, 200)`。音量を表す色（グラフ・アイコン・キャプション・はしご・両モードの最大/最小）はすべて `DB_GRADIENT`（`db_color_smooth`）に統一
- **グラフの着色**: `draw_graph` は線（3〜4px）と塗り（不透明度約15%）を白でレイヤーに描き、`_graph_gradient()`（各行をその高さの dB の色で塗った Surface、直近1枚をキャッシュ）を乗算する。線分の途中も高さどおりの色になる。縦が狭く目盛りの数字が重なるときは、線を残して数字だけ間引く
- **フォントスケール**: `_get_sysf(size, bold)` でキャッシュ。`num_pt = top_h * 0.66` を基準に、3桁+dB が中央帯幅（`band_w`）に収まるよう縮小クランプ。ウィンドウリサイズに追従
- **セッション統計**: `State.spl_max / spl_min / spl_sum / spl_count` に蓄積。adult モードのみ左端の列に最大（上）・最小（下）を表示（kids はメーターに統合）。`R` キーで `history.clear()` と同時にリセット。最大/最小が更新された時刻は `State.spl_max_t / spl_min_t`（`time.time()`）に記録し、kids メーターの更新フラッシュに使用
  - **サンプリング**: `spl_max/min` は表示値（`disp_spl`）と同じ `val_now` を**毎コールバック**で追跡（履歴サンプリング間隔だと隙間の瞬間ピークを取りこぼし「表示値 > max」が起きるため）。`spl_sum/count`（平均用）は履歴レート（`UPDATE_HZ`）で蓄積
- **最大/最小 更新フラッシュ（kids のみ）**: 値が更新されてから `UPDATE_FLASH_SEC` 秒間、数字の周りに値の色（`db_color_smooth`）で広がりながら消えるリング＋淡いハイライトを描画。音を出すたびに最大/最小が伸びたことが観客に伝わる
- **表示用の平滑化**: 打撃音のピークを出すため、`_ema_disp`（上昇時 `DISP_ALPHA_RISE`、下降時 `ALPHA`）から `meter_spl` を作り、数字・アイコン・はしごマーカー・最大/最小・グラフ履歴に使う（`nf_frozen` 中は直前値を保持）。校正・暗騒音・ゲートは `_ema_raw` / `current_spl` のまま。グラフ履歴には前回の記録以降の最大値（`_hist_peak`、計測開始時と `R` で初期化）を記録するので、瞬間音でもグラフの山が最大値と一致する
- **更新頻度の設定**: 実行中の値は `State.rates`（キーは `RATE_ROWS`）。main 画面の `U` で `_draw_rates_panel()` を左下に重ね、↑↓/←→/クリックで変更（即反映）、Backspace で既定値、U/Esc で閉じる（開いている間の Esc はアプリを終了しない）。変更のたびに `settings.json` へ保存し、起動時に `load_rates()` で復元（不正値は既定値）
  - 更新は音声ブロック（約21 ms）単位でしか起きないので、`_tick_time()` が1ブロック以内の遅れを繰り越さず、平均を設定値どおりに保つ
  - `HISTORY_MAX` は最大の選択肢でも `HISTORY_SEC` が収まる長さ。表示範囲は `draw_graph` が時刻で切る
- **表示スロットル**: `rates["disp_rise"]` / `rates["disp_fall"]` で `disp_spl` を上昇・下降別に更新。上昇ピークは `_disp_peak` で保持。はしごマーカーの目標値は `rates["ladder_rise"]` / `rates["ladder_fall"]` と独立したピーク・タイマーで更新し、`ladder_pos` は上昇時に `LADDER_RISE_DB_PER_SEC` で速度制限して素早く移動し、下降時は `LADDER_FALL_SMOOTH` で滑らかに戻す
- **騒音レベルラベル**: `noise_level_index(disp_spl, 直前の段)` が段 `State.label_idx` を決め（上の段へは境界で即切替、下の段へは境界を `LABEL_HYST_DB` 下回ってから。ちらつき防止）、`noise_label(label_idx, mode)` でモード別のラベル/アイコンを選択する。はしごのアクティブ段も `label_idx` を使う。`_draw_level_group()` で大型イラスト（adult: 高さ `top_h*0.5`、kids: `top_h*0.45`）+ キャプションを縦積み表示。アイコンは `icons/` の白ピクトグラム（基本 128×128、`jet.png` のみ横長）を `_get_icon(file, height, max_w)` で高さ×最大幅の枠に収めてキャッシュ読込し `BLEND_RGBA_MULT` で `db_color_smooth` にティント。キャプションは列幅を超える場合のみ縮小。画像がなければテキストのみ。`nf_frozen` 時は数字と同様に減光
- **はしご型たとえメーター（kids のみ）**: `draw_noise_ladder(surf, state, rect, spl, marker_spl)`。`rect` はウィンドウ縦いっぱいの幅広列。内部は左列（幅42%）＝最大/最小の数値ラベル、右側＝アイコン列＋dB目盛り。`NOISE_LABELS` 全6段の子どもアイコンを dB リニア軸（`DB_MIN`〜`DB_MAX`）上に縦積みし、目盛りは `GRID_DBS` の線と数字で（段の境界とは独立）、両端の数字は切れないよう内側に寄せる。アイコン・目盛り・ラベルのフォントは `rect` 高さ `h` に比例（縦を大きく取るほど大きく＝遠方視認性）。アクティブ段は `db_color_smooth` ティント+1.3倍（10 dB 幅の段は段の高さで頭打ち）、非アクティブ段は中明度グレー `(150,150,150)`（暗くしすぎない）。現在レベルのマーカーは独立して更新された `marker_spl` を目標に、`State.ladder_pos` で描画レート平滑追従。セッション `spl_min`〜`spl_max` を半透明レンジ帯＋上下端キャップ線＋左列の「最大／最小」数値ラベル（`db_color_smooth` 着色）で統合表示し、ダイナミクスレンジを可視化

## ノイズゲート

`nf_floor`（パーセンタイル計算）+ `nf_settings["margin"]` dB が閾値。  
`current_spl < threshold` のとき `nf_frozen = True`、観客画面の数字が暗くなり直前値を保持する（表示・グラフ履歴とも `meter_spl`）。

## オーディオ入力（WASAPI / ASIO）

- `SD_ENABLE_ASIO` を `import sounddevice` より前に設定する（ASIO 対応 DLL の読み込みに必要。sounddevice>=0.5.1）
- `list_input_devices()`: WASAPI / ASIO の入力デバイスだけを列挙し、WASAPI の既定入力を先頭に置く。`default_device_pos()` は ASIO の Fireface → WASAPI の既定入力の順で既定の選択を決める
- `AudioEngine._open_stream()`: device は必ず明示し、samplerate はデバイスの既定値にする
  - ASIO: `channels=1` + `AsioSettings(channel_selectors=[ch])`
  - WASAPI: ネイティブのチャンネル数で排他を試み、失敗したら共有で開く（`_callback` は先頭チャンネルだけを使う）
- 現在のモード（`state.input_mode`）とデバイス名（`state.device_label`）をオーバーレイに表示

## フォント

`meiryo,yu gothic,ms gothic` を優先して日本語表示。  
観客画面の数字・単位は `_get_sysf` で動的サイズ（「フォントスケール」参照）。

## ファイル構成

```
decibel_meter.py         # アプリ本体（全ロジック）
decibel_meter.bat        # GUI 起動用（.venv があればそれを、なければ PATH の pythonw を使う。Shift_JIS/CRLF）
requirements.txt         # 依存パッケージ
calibration.json         # 名前をキーにした複数キャリブレーション保存（自動生成）
settings.json            # 更新頻度の設定（自動生成、git 管理外）
specification.md         # 企画仕様書
icons/                   # 騒音レベルラベル用アイコン（白ピクトグラム PNG、同名差し替え可）
tools/generate_icons.py  # アイコンの生成スクリプト（python tools/generate_icons.py で icons/ を再生成）
tools/*_src.png          # 下絵から作るアイコンの元画像（白地に黒のシルエット）
```
