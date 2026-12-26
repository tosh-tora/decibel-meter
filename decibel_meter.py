#!/usr/bin/env python3
"""
Decibel Meter — Concert Hall Sound Level Display

2-point calibration: dB_SPL = a * dB_raw + b
Calibration is saved to calibration.json and reloaded on next startup.

Controls (Operator window):
  ↑↓ ←→  — select input device / ASIO channel (device select screen)
  D      — change input device (startup / calibration screens)
  Space  — start / stop measurement
  R      — re-run calibration
  F      — toggle fullscreen on audience window
  Q/Esc  — quit
"""

import json
import os
import math
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import pygame
from pygame._sdl2.video import Window

# sounddevice は import 時に PortAudio を初期化し、この変数が立っていないと
# ASIO 対応版 DLL を読まない（ASIO デバイスが一覧に出なくなる）。import より前に置くこと。
os.environ.setdefault("SD_ENABLE_ASIO", "1")
import sounddevice as sd   # type: ignore[import-untyped]

# ─────────────────────────────────────────────────────────────
#  Constants
# ─────────────────────────────────────────────────────────────
BLOCK_SIZE    = 1024          # ~21–23 ms per callback (44.1/48 kHz)
ALPHA         = 0.3           # EMA smoothing factor
DISP_ALPHA_RISE = 0.7         # 観客画面の表示値だけに使う上昇時の EMA 係数（下降時は ALPHA）
HISTORY_SEC   = 60
# 更新頻度の既定値 (Hz)。実行中の値は State.rates（main 画面の [U] で変更、settings.json に保存）
UPDATE_HZ     = 12.5          # graph data rate
DISP_RISE_HZ  = 10.0          # audience number/icon refresh rate while rising
DISP_FALL_HZ  = 2.0           # audience number/icon refresh rate while falling
LADDER_RISE_HZ = 20.0         # ladder marker target refresh rate while rising
LADDER_FALL_HZ = 12.5         # ladder marker target refresh rate while falling
RATE_OPTIONS  = [1.0, 2.0, 3.0, 4.0, 5.0, 8.0, 10.0, 12.5, 15.0, 20.0, 30.0]   # 選択肢 (Hz)
RATE_ROWS = [                 # (State.rates のキー, 画面の項目名, 既定値)
    ("disp_rise",   "数字・アイコン（上昇時）", DISP_RISE_HZ),
    ("disp_fall",   "数字・アイコン（下降時）", DISP_FALL_HZ),
    ("ladder_rise", "メーターの▶（上昇時）",    LADDER_RISE_HZ),
    ("ladder_fall", "メーターの▶（下降時）",    LADDER_FALL_HZ),
    ("graph",       "グラフ",                   UPDATE_HZ),
]
TICK_SLACK_SEC = 0.025        # 約1ブロック分。これ以内の遅れは次の更新間隔で取り戻す
LADDER_FALL_SMOOTH = 0.15     # marker interpolation factor while falling
LADDER_RISE_DB_PER_SEC = 360.0  # maximum marker rise speed (dB/s)
LABEL_HYST_DB = 2.0           # 騒音レベルラベルを下の段へ戻すのに必要な境界からの余裕 dB
UPDATE_FLASH_SEC = 0.8        # 最大/最小 更新フラッシュの表示秒数
HISTORY_MAX   = int((HISTORY_SEC + 5) * max(RATE_OPTIONS))   # どの更新頻度でも全期間が収まる長さ（再開マーカー分の余裕込み）
RAW_BUF_MAX   = int(3 * UPDATE_HZ)   # 3 s window for calibration snapshot

CALIB_FILE    = Path(__file__).parent / "calibration.json"
SETTINGS_FILE = Path(__file__).parent / "settings.json"


def _tick_time(last_update, now, interval):
    """更新時刻として記録する値を返す。

    更新は音声ブロック（約21 ms）単位でしか起きない。now をそのまま記録すると端数の
    遅れが毎回積み重なって設定値より遅くなるため、1ブロック以内の遅れは繰り越さない。
    """
    due = last_update + interval
    return due if now - due < TICK_SLACK_SEC else now


def _rate_limited_level(value, displayed, peak, last_update, now, rise_hz, fall_hz):
    peak = max(peak, value)
    rising = peak > displayed
    if not rising and value >= displayed:
        return displayed, peak, last_update
    rate_hz = rise_hz if rising else fall_hz
    if now - last_update >= 1.0 / rate_hz:
        displayed = peak if rising else value
        peak = value
        last_update = _tick_time(last_update, now, 1.0 / rate_hz)
    return displayed, peak, last_update


# ローカット（空調ノイズ対策の HPF）のカットオフ候補 Hz。0 = オフ
LOWCUT_OPTIONS = [0, 50, 63, 80, 100, 125, 160]

# Colors
BG         = (10, 10, 10)
C_TEXT     = (210, 210, 210)
C_DIM      = (90,  90,  90)
C_ACCENT   = (240, 192, 64)
C_OK       = (76,  219, 110)
C_WARN     = (255, 140, 0)
C_ERR      = (255,  60,  60)

# 音量を表す色（グラフ・はしご・アイコン・最大/最小で共通）の連続グラデーション（遠くから見える明るめの色）
DB_GRADIENT = [
    # (dB, color) — 青 → 緑 → 黄 → 橙 → 赤 を線形補間
    (40,  (100, 185, 255)),   # bright blue
    (65,  (90,  235, 130)),   # bright green
    (85,  (255, 230,  80)),   # bright yellow
    (105, (255, 160,  60)),   # bright orange
    (120, (255,  85,  85)),   # bright red
]

DB_MIN, DB_MAX = 30, 120        # グラフ・はしごメーター共通の表示範囲（issue #32）
GRID_DBS   = list(range(DB_MIN, DB_MAX + 1, 10))

ICON_DIR = Path(__file__).parent / "icons"

NOISE_LABELS = [
    # (上限dB, 大人ラベル, 大人アイコン, 子どもラベル, 子どもアイコン)
    # 境界は 40/50/70/90/110 dB（issue #22, #32）。大人・子どもで同じカテゴリ
    (40,  "ひそひそ声",   "whisper.png",      "ひそひそごえ",   "whisper.png"),
    (50,  "静かな部屋",   "library.png",      "しずかなおへや", "library.png"),
    (70,  "話し声",       "conversation.png", "はなしごえ",     "conversation.png"),
    (90,  "セミの鳴き声", "cicada.png",       "せみのなきごえ", "cicada.png"),
    (110, "工事現場",     "construction.png", "こうじげんば",   "construction.png"),
    (999, "ジェット機",   "jet.png",          "ひこうき",       "jet.png"),
]


def default_rates():
    return {key: hz for key, _, hz in RATE_ROWS}


# ─────────────────────────────────────────────────────────────
#  State  (shared between audio thread and render thread)
# ─────────────────────────────────────────────────────────────
class State:
    def __init__(self):
        self.lock = threading.Lock()

        # audio
        self._ema_raw    = -60.0       # internal EMA accumulator
        self._ema_disp   = -60.0       # EMA for the audience display (fast attack)
        self.current_raw = -60.0       # smoothed dBFS (for calibration display)
        self.current_spl =  0.0        # calibrated dB SPL
        self.raw_buf     = deque(maxlen=40)   # last ~3 s of raw values

        # graph
        self.history          = deque(maxlen=HISTORY_MAX)
        self._last_hist_t     = 0.0
        self._hist_peak       = None   # max meter_spl since the last history sample
        self.running          = False

        # display throttle (audience big number)
        self.meter_spl        = 0.0    # fast-attack SPL fed to the display (held while frozen)
        self.disp_spl         = 0.0    # rate-limited SPL shown on screen
        self.label_idx        = 0      # NOISE_LABELS index for disp_spl (with hysteresis)
        self._last_disp_t     = 0.0
        self._disp_peak       = 0.0    # peak accumulator within each display interval
        self.ladder_spl       = 0.0    # independently rate-limited ladder marker target
        self._last_ladder_t   = 0.0
        self._ladder_peak     = 0.0

        # calibration
        self.calib  = None             # {"a": float, "b": float} or None
        self.calibrations = {}         # calibration name -> calibration data
        self.calib_name = ""
        self.calib_cursor = 0
        self.screen = "device_select"  # device_select | calib_select | calib_name | startup
                                       # calib_step1
                                       # calib_step2 | calib_confirm | noise_setup
                                       # noise_measure | main
        self.calib_pts  = []           # list of (raw_avg, spl_ref) tuples
        self.input_str  = ""           # text input buffer
        self.confirm_calib = None      # pending calib before save

        # noise gate
        self.nf_settings  = {"duration": 10, "percentile": 10, "margin": 5}
        self.nf_floor     = None       # measured noise floor dB SPL
        self.nf_buf       = []         # SPL samples collected during measurement
        self.nf_measuring = False      # currently measuring?
        self.nf_start_t   = 0.0        # measurement start time
        self.nf_cursor    = 0          # selected row in noise_setup (0=lowcut, 1-3=nf_settings)
        self.nf_frozen    = False      # gate is currently holding display
        self.nf_frozen_val = 0.0       # last SPL value before freeze

        # session stats (reset when history is cleared)
        self.spl_max   = None    # max recorded dB SPL this session
        self.spl_min   = None    # min recorded dB SPL this session
        self.spl_max_t = 0.0     # time.time() when spl_max last updated (更新フラッシュ用)
        self.spl_min_t = 0.0     # time.time() when spl_min last updated
        self.spl_sum   = 0.0
        self.spl_count = 0

        # UI misc
        self.aud_mode       = "kids"   # audience view mode: "kids" (大人・子ども) | "adult" (大人)
        self.ladder_pos     = 0.0      # smoothed marker dB on the noise ladder (render thread only)
        self._ladder_update_t = time.monotonic()
        self.fullscreen     = False
        self.window         = None   # 全画面切替用の Window。イベントから参照されるので終了まで保持する
        self.normal_rect    = None   # 最大化中に全画面にしたときの「元に戻す」位置（_window_normal_rect の値）
        self.rates          = default_rates()   # 更新頻度 Hz（RATE_ROWS のキー）
        self.show_rates     = False    # U: 更新頻度の設定パネル
        self.rate_cursor    = 0
        self.show_overlay   = False    # Tab: operator overlay on audience view
        self.status_msg     = ""       # one-line status for operator panel

        # input device
        self.devices      = []         # list_input_devices() の結果
        self.dev_cursor   = 0          # device_select で選択中の行
        self.asio_channel = 0          # ASIO 入力チャンネル（0 始まり）
        self.input_mode   = ""         # "ASIO" | "WASAPI 排他" | "WASAPI 共有" | ""（停止中）
        self.device_label = ""         # 開いているデバイスの表示名（校正ファイルにも保存）
        self.lowcut_hz    = 0          # ローカットのカットオフ Hz（LOWCUT_OPTIONS の値、0 = オフ）


# ─────────────────────────────────────────────────────────────
#  Audio Engine
# ─────────────────────────────────────────────────────────────
def list_input_devices():
    """選択画面に出す入力デバイス（WASAPI / ASIO のみ）を列挙する。

    MME / DirectSound / WDM-KS は同じ物理デバイスの重複なので出さない。
    WASAPI の既定入力を先頭に置く（Fireface が無いときの既定値になる）。
    """
    devs = []
    for api in sd.query_hostapis():
        kind = {"Windows WASAPI": "WASAPI", "ASIO": "ASIO"}.get(api["name"])
        if kind is None:
            continue
        for idx in api["devices"]:
            d = sd.query_devices(idx)
            if d["max_input_channels"] < 1:
                continue
            devs.append({
                "index":      idx,
                "api":        kind,
                "name":       d["name"],
                "channels":   d["max_input_channels"],
                "samplerate": d["default_samplerate"],
                "is_default": kind == "WASAPI" and idx == api["default_input_device"],
            })
    devs.sort(key=lambda d: not d["is_default"])   # stable: 既定入力だけ先頭へ
    return devs


def default_device_pos(devs):
    """既定の選択位置: ASIO の Fireface → WASAPI 既定入力 → 先頭。"""
    for i, d in enumerate(devs):
        if d["api"] == "ASIO" and "fireface" in d["name"].lower():
            return i
    for i, d in enumerate(devs):
        if d["is_default"]:
            return i
    return 0


def device_label(dev, channel):
    label = f"[{dev['api']}] {dev['name']}"
    if dev["api"] == "ASIO":
        label += f" ch{channel + 1}"
    return label


def lowcut_sos(fc, sr):
    """4次バターワース HPF（24 dB/oct）を biquad 2段で返す。[(b0, b1, b2, a1, a2), ...]

    RBJ Audio EQ Cookbook の HPF を、4次バターワースの極に対応する Q で2段重ねる。
    """
    w0 = 2.0 * math.pi * fc / sr
    cw, sw = math.cos(w0), math.sin(w0)
    sos = []
    for q in (0.5411961, 1.3065630):
        alpha = sw / (2.0 * q)
        a0 = 1.0 + alpha
        b0 = (1.0 + cw) / 2.0 / a0
        sos.append((b0, -2.0 * b0, b0, -2.0 * cw / a0, (1.0 - alpha) / a0))
    return sos


def apply_sos(x, sos, zi):
    """biquad 列を Direct Form II transposed で掛ける。zi（段ごとの [z1, z2]）は更新して
    次ブロックへ引き継ぐ。scipy に依存しないための純 Python 実装（1024 サンプルで ~1–2 ms）。"""
    y = x.tolist()
    for (b0, b1, b2, a1, a2), z in zip(sos, zi):
        z1, z2 = z
        for i, v in enumerate(y):
            out = b0 * v + z1
            z1 = b1 * v - a1 * out + z2
            z2 = b2 * v - a2 * out
            y[i] = out
        z[0], z[1] = z1, z2
    return np.asarray(y, dtype=np.float64)


class AudioEngine:
    def __init__(self, state: State):
        self.state  = state
        self.stream = None
        self.dev     = None    # list_input_devices() の要素。start() 前に設定する
        self.channel = 0       # ASIO 入力チャンネル（0 始まり）
        # ローカットフィルタ。設定（Hz, samplerate）が変わったら係数を作り直し状態をリセット
        self._sos     = None
        self._zi      = None
        self._sos_key = None

    def start(self):
        if self.stream:
            return
        self._open_stream()
        try:
            self.stream.start()
        except Exception:
            self.stream.close()
            self.stream = None
            raise

    def _open_stream(self):
        """選択デバイスを開く。失敗時は例外を呼び出し側へ投げる。

        samplerate はデバイスの既定値を使う。WASAPI 共有モードはミックス形式以外の
        レートでは開けず、ASIO はドライバ側で設定中のレートに従う必要があるため。
        device は必ず明示する。未指定だと既定ホスト API（多くは MME）のデバイスに
        WasapiSettings を渡すことになり、排他モードが常に失敗する。
        WASAPI はデバイスのネイティブのチャンネル数で開く（マイク配列などは channels=1 だと
        排他・共有とも拒否される）。_callback は先頭チャンネルだけを使う。
        """
        dev = self.dev
        self._sos_key = None   # 新しいストリームではフィルタ状態を作り直す
        common = dict(
            device=dev["index"],
            samplerate=dev["samplerate"],
            blocksize=BLOCK_SIZE,
            dtype="float32",
            callback=self._callback,
        )
        if dev["api"] == "ASIO":
            self.stream = sd.InputStream(
                channels=1,
                extra_settings=sd.AsioSettings(channel_selectors=[self.channel]), **common)
            mode = "ASIO"
        else:
            # WASAPI 排他モードでは Windows のノイズ抑制・エコーキャンセル等が
            # バイパスされるためキャリブレーション精度が向上する。
            # 他アプリがマイクを占有している場合などは共有モードで動作する。
            try:
                self.stream = sd.InputStream(
                    channels=dev["channels"],
                    extra_settings=sd.WasapiSettings(exclusive=True), **common)
                mode = "WASAPI 排他"
            except Exception:
                self.stream = sd.InputStream(channels=dev["channels"], **common)
                mode = "WASAPI 共有"
        with self.state.lock:
            self.state.input_mode   = mode
            self.state.device_label = device_label(dev, self.channel)
            self.state.status_msg   = ""

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
            with self.state.lock:
                self.state.input_mode = ""

    def _callback(self, indata, frames, time_info, status):
        x = indata[:, 0]
        hz = self.state.lowcut_hz
        if hz:
            key = (hz, self.dev["samplerate"])
            if key != self._sos_key:
                self._sos     = lowcut_sos(*key)
                self._zi      = [[0.0, 0.0] for _ in self._sos]
                self._sos_key = key
            x = apply_sos(x, self._sos, self._zi)
        else:
            self._sos_key = None
        rms = float(np.sqrt(np.mean(x ** 2)))
        if rms < 1e-9:
            return
        raw = 20.0 * math.log10(rms)
        now = time.time()

        with self.state.lock:
            s = self.state
            s._ema_raw  = ALPHA * raw + (1 - ALPHA) * s._ema_raw
            smoothed    = s._ema_raw
            s.current_raw = smoothed
            s.raw_buf.append(smoothed)
            # 表示専用の平滑化。校正・暗騒音・ゲートは _ema_raw 側を使う
            alpha_d     = DISP_ALPHA_RISE if raw > s._ema_disp else ALPHA
            s._ema_disp = alpha_d * raw + (1 - alpha_d) * s._ema_disp

            if s.calib:
                a, b = s.calib["a"], s.calib["b"]
                s.current_spl = a * smoothed + b
                meter_now     = a * s._ema_disp + b
            else:
                s.current_spl = smoothed
                meter_now     = s._ema_disp

            # noise floor measurement
            if s.nf_measuring:
                s.nf_buf.append(s.current_spl)
                if now - s.nf_start_t >= s.nf_settings["duration"]:
                    arr = sorted(s.nf_buf)
                    idx = max(0, int(len(arr) * s.nf_settings["percentile"] / 100) - 1)
                    s.nf_floor = arr[idx]
                    s.nf_measuring = False
                    s.screen = "main"

            # noise gate
            if s.nf_floor is not None:
                threshold = s.nf_floor + s.nf_settings["margin"]
                if s.current_spl < threshold:
                    s.nf_frozen = True
                else:
                    s.nf_frozen = False
                    s.nf_frozen_val = s.current_spl
            else:
                s.nf_frozen = False
                s.nf_frozen_val = s.current_spl

            # Keep rising peaks responsive while limiting falling-level updates.
            if not s.nf_frozen:
                s.meter_spl = meter_now
            val_now = s.meter_spl
            s.disp_spl, s._disp_peak, s._last_disp_t = _rate_limited_level(
                val_now, s.disp_spl, s._disp_peak, s._last_disp_t, now,
                s.rates["disp_rise"], s.rates["disp_fall"])
            s.label_idx = noise_level_index(s.disp_spl, s.label_idx)
            s.ladder_spl, s._ladder_peak, s._last_ladder_t = _rate_limited_level(
                val_now, s.ladder_spl, s._ladder_peak, s._last_ladder_t, now,
                s.rates["ladder_rise"], s.rates["ladder_fall"])

            # 最大/最小は毎コールバック（表示ピークと同じ val_now）で追跡する。
            # 履歴サンプリング間隔（1/rates["graph"]）でのみ更新すると、その隙間に出た
            # 瞬間ピークが表示値に反映されても max に拾われず取りこぼす。
            if s.running:
                if s.spl_max is None or val_now > s.spl_max:
                    s.spl_max = val_now
                    s.spl_max_t = now
                if s.spl_min is None or val_now < s.spl_min:
                    s.spl_min = val_now
                    s.spl_min_t = now
                # グラフも同じ値を使い、記録間隔の隙間に出たピークを落とさない
                if s._hist_peak is None or val_now > s._hist_peak:
                    s._hist_peak = val_now

            hist_dt = 1.0 / s.rates["graph"]
            if s.running and (now - s._last_hist_t) >= hist_dt:
                val = s.nf_frozen_val if s.nf_frozen else s.current_spl
                s.history.append((now, s._hist_peak))
                s._hist_peak   = None
                s._last_hist_t = _tick_time(s._last_hist_t, now, hist_dt)
                s.spl_sum   += val
                s.spl_count += 1


# ─────────────────────────────────────────────────────────────
#  Calibration helpers
# ─────────────────────────────────────────────────────────────
def calib_from_two_points(p1, p2):
    raw1, spl1 = p1
    raw2, spl2 = p2
    if abs(raw2 - raw1) < 1e-6:
        return None
    a = (spl2 - spl1) / (raw2 - raw1)
    b = spl1 - a * raw1
    return {"a": round(a, 4), "b": round(b, 4)}


def calib_from_one_point(raw, spl):
    return {"a": 1.0, "b": round(spl - raw, 4)}


def lowcut_str(hz):
    return f"{hz} Hz" if hz else "オフ"


def save_calibrations(calibrations):
    with open(CALIB_FILE, "w", encoding="utf-8") as f:
        json.dump(calibrations, f, indent=2, ensure_ascii=False)


def _is_valid_calibration(calibration):
    if not isinstance(calibration, dict):
        return False
    a, b = calibration.get("a"), calibration.get("b")
    if (not isinstance(a, (int, float)) or isinstance(a, bool)
            or not isinstance(b, (int, float)) or isinstance(b, bool)):
        return False
    try:
        return math.isfinite(float(a)) and math.isfinite(float(b))
    except OverflowError:
        return False


def load_calibrations():
    if not CALIB_FILE.exists():
        return {}
    try:
        with open(CALIB_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}

    if not isinstance(data, dict):
        return {}
    if _is_valid_calibration(data):
        # Migrate the former single-profile format in memory.
        name = data.get("device") or "Default"
        return {str(name): data}
    return {
        name: calibration
        for name, calibration in data.items()
        if isinstance(name, str) and name and _is_valid_calibration(calibration)
    }


def load_rates():
    """settings.json の更新頻度を読む。無い・壊れている・選択肢に無い値は既定値にする。"""
    rates = default_rates()
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)["rates"]
        for key in rates:
            if saved.get(key) in RATE_OPTIONS:
                rates[key] = float(saved[key])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return rates


def save_rates(rates):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({"rates": rates}, f, ensure_ascii=False, indent=2)


# ─────────────────────────────────────────────────────────────
#  Drawing helpers
# ─────────────────────────────────────────────────────────────
SIZE_CACHE_MAX = 64      # フォント / アイコンのキャッシュ件数の上限（超えたら _render で空にする）
_FONT_CACHE: dict = {}
_FONT_NAMES = "meiryo,yu gothic,ms gothic,segoe ui,arial"


def _get_sysf(size: int, bold: bool = False) -> pygame.font.Font:
    """Return a cached SysFont at the given size."""
    key = (size, bold)
    if key not in _FONT_CACHE:
        _FONT_CACHE[key] = pygame.font.SysFont(_FONT_NAMES, size, bold=bold)
    return _FONT_CACHE[key]


def draw_text(surf, text, font, color, x, y, anchor="topleft"):
    img  = font.render(text, True, color)
    rect = img.get_rect(**{anchor: (x, y)})
    surf.blit(img, rect)
    return rect


def db_color_smooth(db):
    """DB_GRADIENT を線形補間した色を返す（音量を表す色はすべてこれを使う）。"""
    pts = DB_GRADIENT
    if db <= pts[0][0]:
        return pts[0][1]
    for (d0, c0), (d1, c1) in zip(pts, pts[1:]):
        if db < d1:
            t = (db - d0) / (d1 - d0)
            return tuple(int(a + (b - a) * t) for a, b in zip(c0, c1))
    return pts[-1][1]


def noise_level_index(db, prev):
    """Return the NOISE_LABELS index for db, given the previously shown index.

    上の段へは境界に達したらすぐ切り替え、下の段へは境界を LABEL_HYST_DB 下回って
    から戻す（境界付近でアイコンがちらつくのを防ぐ）。
    """
    last = len(NOISE_LABELS) - 1
    idx  = prev
    while idx < last and db >= NOISE_LABELS[idx][0]:
        idx += 1
    while idx > 0 and db < NOISE_LABELS[idx - 1][0] - LABEL_HYST_DB:
        idx -= 1
    return idx


def noise_label(idx, mode="adult"):
    """Return (label, icon_filename) for the given NOISE_LABELS index and display mode."""
    entry = NOISE_LABELS[idx]
    if mode == "kids":
        return entry[3], entry[4]
    return entry[1], entry[2]


_ICON_CACHE: dict = {}


def _get_icon(filename: str, height: int, max_w: int | None = None):
    """Return the icon scaled to fit *height* × *max_w* (aspect kept), or None if unavailable.

    横長のアイコン（jet.png）は高さの限られた枠でも横に伸びて大きく見えるが、
    max_w を渡さないと隣の数字やレイアウト列にはみ出す。
    """
    key = (filename, height, max_w)
    if key not in _ICON_CACHE:
        surf = None
        try:
            img = pygame.image.load(str(ICON_DIR / filename)).convert_alpha()
            iw, ih = img.get_size()
            fit = height / ih
            if max_w is not None:
                fit = min(fit, max_w / iw)
            surf = pygame.transform.smoothscale(
                img, (max(1, int(iw * fit)), max(1, int(ih * fit))))
        except Exception:
            pass  # 画像なし・読込失敗はテキストのみ表示
        _ICON_CACHE[key] = surf
    return _ICON_CACHE[key]


_graph_grad = (None, None)   # (key, Surface) 直近の1枚だけ保持


def _graph_gradient(w, h, plot_top, plot_h):
    """各行をその高さの dB の色で塗った不透明 Surface を返す（グラフの着色用）。"""
    global _graph_grad
    key = (w, h, plot_top, plot_h)
    if _graph_grad[0] != key:
        grad = pygame.Surface((w, h), pygame.SRCALPHA)
        for y in range(h):
            db = DB_MIN + (plot_top + plot_h - y) / plot_h * (DB_MAX - DB_MIN)
            grad.fill((*db_color_smooth(db), 255), (0, y, w, 1))
        _graph_grad = (key, grad)
    return _graph_grad[1]


def draw_graph(surf, history, area: pygame.Rect, font_s):
    """Draw the HISTORY_SEC-second dB SPL history graph inside *area*.

    線と塗りは、はしごメーターと同じ配色で高さ（dB）ごとに色を付ける。
    """
    PAD_L, PAD_R, PAD_T, PAD_B = 46, 14, 10, 24
    gx = area.left + PAD_L
    gy = area.top  + PAD_T
    gW = area.width  - PAD_L - PAD_R
    gH = area.height - PAD_T - PAD_B
    if gW <= 0 or gH <= 0:      # 極端に小さいウィンドウ
        return

    # y-axis grid & labels（縦が狭くて数字が重なるときは数字だけ間引く）
    row_h  = gH * (GRID_DBS[1] - GRID_DBS[0]) / (DB_MAX - DB_MIN)
    lbl_ev = max(1, math.ceil(font_s.get_height() / row_h))
    for i, g in enumerate(GRID_DBS):
        y = gy + gH - int((g - DB_MIN) / (DB_MAX - DB_MIN) * gH)
        pygame.draw.line(surf, (38, 38, 38), (gx, y), (gx + gW, y))
        if i % lbl_ev == 0:
            draw_text(surf, str(g), font_s, (100, 100, 100), gx - 4, y, anchor="midright")

    if len(history) < 2:
        return

    now  = time.time()
    span = float(HISTORY_SEC)

    def tx(t):  return gx + int(gW * max(0.0, 1.0 - (now - t) / span))
    def ty(db):                 # 範囲外の値は上下端に張り付ける
        db = max(DB_MIN, min(DB_MAX, db))
        return gy + gH - int((db - DB_MIN) / (DB_MAX - DB_MIN) * gH)

    # 折れ線を切れ目マーカー（db=None、計測再開時に挿入）で区切り、
    # 計測終了→再開をまたぐ点を線でつながない
    segments = []
    seg = []
    for t, db in history:
        if db is None:
            if len(seg) >= 1:
                segments.append(seg)
            seg = []
        elif now - t <= span:
            seg.append((tx(t), ty(db)))
    if seg:
        segments.append(seg)

    if not any(len(s) >= 2 for s in segments):
        return

    # x-axis time labels
    for sec in range(30, HISTORY_SEC + 1, 30):
        x = tx(now - sec)
        if gx <= x <= gx + gW:
            pygame.draw.line(surf, (38, 38, 38), (x, gy), (x, gy + gH))
            draw_text(surf, f"-{sec}s", font_s, (90, 90, 90), x, gy + gH + 3, anchor="midtop")

    # filled area + stroke（セグメントごとに独立して描画）
    # 白で描いてから縦グラデーションを乗算し、線分の途中も高さどおりの色にする
    layer   = pygame.Surface(area.size, pygame.SRCALPHA)
    floor_y = gy + gH - area.top
    line_w  = max(3, min(4, area.height // 100))   # 遠くからも色が分かる太さ
    shifted = [[(x - area.left, y - area.top) for x, y in pts]
               for pts in segments if len(pts) >= 2]
    for pts in shifted:
        pygame.draw.polygon(layer, (255, 255, 255, 38),
                            pts + [(pts[-1][0], floor_y), (pts[0][0], floor_y)])
    for pts in shifted:
        pygame.draw.lines(layer, (255, 255, 255, 255), False, pts, line_w)
    layer.blit(_graph_gradient(area.width, area.height, PAD_T, gH), (0, 0),
               special_flags=pygame.BLEND_RGBA_MULT)
    surf.blit(layer, area.topleft)


# ─────────────────────────────────────────────────────────────
#  Screen: Operator window
# ─────────────────────────────────────────────────────────────
DEV_LIST_TOP = 118     # device_select の一覧の上端 y
DEV_ROW_H    = 38
DEV_FOOTER_H = 170     # 一覧の下に確保する高さ（チャンネル欄・操作説明・ステータス）
CALIB_LIST_TOP = 118
CALIB_ROW_H    = 38


def _dev_visible_range(state: State, H: int):
    """一覧の表示範囲 (first, count)。行数が画面に収まらないときは選択行を追ってスクロールする。"""
    n = len(state.devices)
    rows = max(1, (H - DEV_LIST_TOP - DEV_FOOTER_H) // DEV_ROW_H)
    if n <= rows:
        return 0, n
    first = min(max(0, state.dev_cursor - rows // 2), n - rows)
    return first, rows


def _dev_row_rect(i_visible: int, W: int) -> pygame.Rect:
    return pygame.Rect(36, DEV_LIST_TOP + i_visible * DEV_ROW_H, W - 72, DEV_ROW_H - 4)


def _calib_visible_range(state: State, H: int):
    names = list(state.calibrations)
    rows = max(1, (H - CALIB_LIST_TOP - 150) // CALIB_ROW_H)
    if len(names) <= rows:
        return names, 0, len(names)
    first = min(max(0, state.calib_cursor - rows // 2), len(names) - rows)
    return names, first, rows


def draw_operator(surf, state: State, fonts):
    W, H = surf.get_size()
    surf.fill((14, 14, 14))

    f_title  = fonts["title"]
    f_body   = fonts["body"]
    f_small  = fonts["small"]
    f_mono   = fonts["mono"]

    def line(text, x, y, color=C_TEXT, font=None):
        return draw_text(surf, text, font or f_body, color, x, y)

    scr = state.screen

    # ── Header ──────────────────────────────────────────────
    draw_text(surf, "DECIBEL METER", f_title, C_ACCENT, W // 2, 20, anchor="midtop")
    pygame.draw.line(surf, (40, 40, 40), (20, 56), (W - 20, 56), 1)

    y = 70

    # ── Input device select ──────────────────────────────────
    if scr == "device_select":
        draw_text(surf, "入力デバイス選択", f_title, C_ACCENT, 40, y)
        y = DEV_LIST_TOP
        devs = state.devices
        if not devs:
            line("WASAPI / ASIO の入力デバイスが見つかりません", 40, y, C_ERR)
            y += DEV_ROW_H
        else:
            first, count = _dev_visible_range(state, H)
            for vi in range(count):
                i = first + vi
                d = devs[i]
                sel = (i == state.dev_cursor)
                fg = C_ACCENT if sel else C_TEXT
                r = _dev_row_rect(vi, W)
                if sel:
                    pygame.draw.rect(surf, (28, 28, 28), r, border_radius=6)
                    pygame.draw.rect(surf, C_ACCENT, r, 1, border_radius=6)
                text = f"{'▶ ' if sel else '  '}[{d['api']}] {d['name']}"
                if d["is_default"]:
                    text += "（既定）"
                draw_text(surf, text, f_body, fg, r.left + 12, r.centery, anchor="midleft")
                draw_text(surf, f"{d['channels']}ch  {d['samplerate'] / 1000:g}kHz", f_small,
                          C_DIM, r.right - 12, r.centery, anchor="midright")
            if count < len(devs):
                draw_text(surf, f"{first + 1}-{first + count} / {len(devs)}", f_small, C_DIM,
                          W - 40, DEV_LIST_TOP - 6, anchor="bottomright")
            y = DEV_LIST_TOP + count * DEV_ROW_H

        y += 14
        dev = devs[state.dev_cursor] if devs else None
        if dev and dev["api"] == "ASIO":
            draw_text(surf, f"入力チャンネル:  ◀  {state.asio_channel + 1}  ▶   / {dev['channels']}",
                      f_body, C_ACCENT, 40, y)
        else:
            draw_text(surf, "入力チャンネル:  —（ASIO のみ選択可）", f_body, C_DIM, 40, y)
        y += 44

        line("[↑↓ / クリック] デバイス   [←→] チャンネル", 40, y, C_DIM)
        y += 26
        line("[Enter] 決定   [F5] 再スキャン", 40, y, C_OK)

    elif scr == "calib_select":
        draw_text(surf, "キャリブレーション選択", f_title, C_ACCENT, 40, y)
        names, first, count = _calib_visible_range(state, H)
        if not names:
            draw_text(surf, "保存済みデータがありません", f_body, C_DIM, 40, CALIB_LIST_TOP)
        for vi in range(count):
            i = first + vi
            name = names[i]
            calibration = state.calibrations[name]
            row_y = CALIB_LIST_TOP + vi * CALIB_ROW_H
            row = pygame.Rect(36, row_y, W - 72, CALIB_ROW_H - 4)
            selected = i == state.calib_cursor
            fg = C_ACCENT if selected else C_TEXT
            if selected:
                pygame.draw.rect(surf, (28, 28, 28), row, border_radius=6)
                pygame.draw.rect(surf, C_ACCENT, row, 1, border_radius=6)
            draw_text(surf, f"{'▶ ' if selected else '  '}{name}", f_body, fg,
                      row.left + 12, row.centery, anchor="midleft")
            draw_text(surf, f"a={calibration['a']:.4f}  b={calibration['b']:.4f}",
                      f_mono, C_DIM, row.right - 12, row.centery, anchor="midright")
        if count < len(names):
            draw_text(surf, f"{first + 1}-{first + count} / {len(names)}", f_small, C_DIM,
                      W - 40, CALIB_LIST_TOP - 6, anchor="bottomright")

        y = min(H - 98, CALIB_LIST_TOP + count * CALIB_ROW_H + 20)
        line("[↑↓] 選択   [Enter] 使用   [U] 選択データを更新   [N] 新規作成",
             40, y, C_OK)
        line("[D] 入力デバイスを変更", 40, y + 28, C_DIM)

    elif scr == "calib_name":
        draw_text(surf, "新しいキャリブレーション", f_title, C_ACCENT, 40, y)
        y += 50
        line("保存名を入力してください（この名前が calibration.json のキーになります）",
             40, y, C_TEXT)
        y += 42
        box_rect = pygame.Rect(40, y, min(W - 80, 600), 48)
        pygame.draw.rect(surf, (28, 28, 28), box_rect, border_radius=6)
        pygame.draw.rect(surf, C_ACCENT, box_rect, 1, border_radius=6)
        draw_text(surf, state.input_str + "_", f_mono, C_TEXT,
                  box_rect.left + 12, box_rect.centery, anchor="midleft")
        y += 68
        line("[Enter] 名前を確定して校正測定を開始   [Backspace] 1文字削除",
             40, y, C_OK)
        back = "キャリブレーション選択" if state.calibrations else "入力デバイス選択"
        line(f"[Esc] {back}に戻る", 40, y + 28, C_DIM)

    # ── Calibration screens ──────────────────────────────────
    elif scr == "startup":
        calib = state.calib
        draw_text(surf, f"「{state.calib_name}」を読み込みました", f_body, C_OK,
                  W // 2, y, anchor="midtop")
        y += 32
        draw_text(surf, f"  a = {calib['a']:.4f}   b = {calib['b']:.4f}", f_mono, C_DIM, W // 2, y, anchor="midtop")
        y += 28
        draw_text(surf, f"入力: {state.device_label}（{state.input_mode}）", f_small, C_DIM,
                  W // 2, y, anchor="midtop")
        y += 22
        # 校正値は入力経路（デバイス・チャンネル・ゲイン）ごとに異なる
        calib_dev = calib.get("device")
        if calib_dev != state.device_label:
            src = calib_dev or "不明"
            draw_text(surf, f"※ 別のデバイスで校正された値です（校正時: {src}）  [R] → [U] で再校正",
                      f_small, C_WARN, W // 2, y, anchor="midtop")
        y += 22
        # 校正時のローカット差は通常影響しない（純音で校正するため）ので参考表示に留める
        lc_str = f"ローカット: {lowcut_str(state.lowcut_hz)}"
        cal_lc = calib.get("calib_lowcut")
        if cal_lc is not None and cal_lc != state.lowcut_hz:
            lc_str += f"（校正時: {lowcut_str(cal_lc)}）"
        draw_text(surf, lc_str, f_small, C_DIM, W // 2, y, anchor="midtop")
        y += 26

        raw  = state.current_raw
        spl  = state.current_spl
        draw_text(surf, f"現在の入力:  {raw:+.1f} dBFS  →  {spl:.1f} dB SPL", f_mono, C_TEXT, W // 2, y, anchor="midtop")
        y += 60

        line("[Enter] 暗騒音測定へ進む", 40, y, C_OK)
        y += 26
        line("[S]  スキップしてスタート", 40, y, C_DIM)
        y += 26
        line("[R]  キャリブレーション選択へ（[U] で再校正）", 40, y, C_DIM)
        y += 26
        line("[D]  入力デバイスを変更", 40, y, C_DIM)

    elif scr in ("calib_step1", "calib_step2"):
        step = 1 if scr == "calib_step1" else 2
        draw_text(surf, f"STEP {step} / 2", f_title, C_ACCENT, 40, y)
        y += 38

        if step == 1:
            desc = "静かな音を出してください（pp の弱音、呼吸音など）"
        else:
            desc = "大きな音を出してください（ff の強奏、手拍子など）"
            if state.calib_pts:
                r0, s0 = state.calib_pts[0]
                draw_text(surf, f"STEP1完了: raw={r0:+.1f}  →  {s0} dB SPL  ✓",
                          f_small, C_OK, 40, y)
                y += 26

        line(desc, 40, y, C_TEXT)
        y += 36

        raw = state.current_raw
        color_raw = C_OK if abs(raw - (state.raw_buf[-1] if state.raw_buf else raw)) < 1.0 else C_WARN
        draw_text(surf, f"マイク入力:  {raw:+.1f} dBFS", f_mono, color_raw, 40, y)
        y += 36

        line("騒音計の値を入力して Enter:", 40, y, C_DIM)
        y += 28

        # input box
        box_rect = pygame.Rect(40, y, 200, 44)
        pygame.draw.rect(surf, (28, 28, 28), box_rect, border_radius=6)
        pygame.draw.rect(surf, C_ACCENT, box_rect, 1, border_radius=6)
        disp = state.input_str + "_"
        draw_text(surf, disp, f_mono, C_TEXT, box_rect.left + 12, box_rect.centery, anchor="midleft")
        draw_text(surf, "dB SPL", f_body, C_DIM, box_rect.right + 10, box_rect.centery, anchor="midleft")
        y += 64

        line("[Enter] 確定", 40, y, C_OK)
        y += 26
        if step == 2:
            line("[S] 1点のみで確定（精度低）", 40, y, C_DIM)
            y += 26
        line("[R] 最初からやり直し", 40, y, C_DIM)
        y += 26
        line(f"[D] 入力デバイスを変更（現在: {state.device_label}）", 40, y, C_DIM)
        y += 26
        line(f"ローカット: {lowcut_str(state.lowcut_hz)}（暗騒音設定画面で変更）", 40, y, C_DIM)

    elif scr == "calib_confirm":
        c = state.confirm_calib
        draw_text(surf, "キャリブレーション完了", f_title, C_OK, 40, y)
        y += 40
        draw_text(surf, f"a = {c['a']:.4f}   b = {c['b']:.4f}", f_mono, C_TEXT, 40, y)
        y += 30
        for i, (r, s) in enumerate(state.calib_pts, 1):
            draw_text(surf, f"  点{i}: raw={r:+.1f} dBFS  →  {s} dB SPL", f_small, C_DIM, 40, y)
            y += 22
        y += 16

        raw = state.current_raw
        spl_preview = c["a"] * raw + c["b"]
        draw_text(surf, f"現在のプレビュー:  {spl_preview:.1f} dB SPL", f_mono, C_ACCENT, 40, y)
        y += 42

        line("[Enter / S] 保存して次へ（暗騒音測定）", 40, y, C_OK)
        y += 26
        line("[R] 同じ名前で最初から測り直し", 40, y, C_DIM)

    elif scr == "noise_setup":
        draw_text(surf, "暗騒音 測定設定", f_title, C_ACCENT, 40, y)
        y += 10
        draw_text(surf, "ホールが静かな状態で実施してください", f_small, C_DIM, 40, y + 30)
        y += 60

        ns = state.nf_settings
        ROWS = [
            ("ローカット",     lowcut_str(state.lowcut_hz)),
            ("計測時間",       f"{ns['duration']} 秒"),
            ("パーセンタイル", f"{ns['percentile']} "),
            ("マージン",       f"{ns['margin']} dB"),
        ]

        for i, (label, val) in enumerate(ROWS):
            sel  = (i == state.nf_cursor)
            fg   = C_ACCENT if sel else C_TEXT
            bg_r = pygame.Rect(36, y - 4, W - 72, 36)
            if sel:
                pygame.draw.rect(surf, (28, 28, 28), bg_r, border_radius=6)
                pygame.draw.rect(surf, C_ACCENT, bg_r, 1, border_radius=6)
            cursor_mark = "▶ " if sel else "  "
            # 枠の縦中央に揃える（ラベル・値・矢印で anchor を統一）
            cy = bg_r.centery
            draw_text(surf, f"{cursor_mark}{label}", f_body, fg, 48, cy, anchor="midleft")
            draw_text(surf, val, f_mono, fg, W - 100, cy, anchor="midright")
            draw_text(surf, f"← →", f_small, C_DIM if not sel else C_ACCENT,
                      W - 48, cy, anchor="midright")
            y += 42
            if i == 0:
                # 校正は純音（1 kHz / 440 Hz）で行うので校正時のフィルタ差は通常影響しない。参考表示のみ
                cal_lc = (state.calib or {}).get("calib_lowcut")
                if cal_lc is not None and cal_lc != state.lowcut_hz:
                    draw_text(surf, f"（参考）校正時のローカット: {lowcut_str(cal_lc)}",
                              f_small, C_DIM, 64, y - 6)
                    y += 18

        y += 16
        line("[Enter] 測定開始", 40, y, C_OK);   y += 26
        line("[S] スキップ（ノイズゲートなし）", 40, y, C_DIM); y += 26
        line("[R] キャリブレーション選択へ戻る", 40, y, C_DIM)

    elif scr == "noise_measure":
        draw_text(surf, "暗騒音 計測中", f_title, C_ACCENT, 40, y)
        y += 50

        dur     = state.nf_settings["duration"]
        elapsed = min(time.time() - state.nf_start_t, dur) if state.nf_measuring else dur
        remain  = max(0.0, dur - elapsed)

        # progress bar
        bar_rect = pygame.Rect(40, y, W - 80, 28)
        pygame.draw.rect(surf, (28, 28, 28), bar_rect, border_radius=6)
        fill_w = int(bar_rect.width * elapsed / dur)
        if fill_w > 0:
            pygame.draw.rect(surf, C_ACCENT,
                             pygame.Rect(bar_rect.left, bar_rect.top, fill_w, bar_rect.height),
                             border_radius=6)
        draw_text(surf, f"{remain:.1f} 秒", f_body, C_TEXT,
                  bar_rect.centerx, bar_rect.centery, anchor="center")
        y += 48

        draw_text(surf, f"現在: {state.current_spl:.1f} dB SPL", f_mono, C_TEXT, 40, y)
        y += 28
        draw_text(surf, f"サンプル数: {len(state.nf_buf)}", f_small, C_DIM, 40, y)
        y += 42

        line("[S] キャンセル（ノイズゲートなし）", 40, y, C_DIM)

    # ── Main screen ──────────────────────────────────────────
    elif scr == "main":
        spl = state.current_spl
        db_str = f"{max(0, min(140, round(spl)))}"
        color = db_color_smooth(spl)

        # big number
        draw_text(surf, db_str + " dB SPL", fonts["large"], color, W // 2, y, anchor="midtop")
        y += fonts["large"].get_height() + 10

        c = state.calib
        if c:
            draw_text(surf, f"calib: a={c['a']:.3f}  b={c['b']:.3f}", f_mono, (50, 50, 50),
                      W // 2, y, anchor="midtop")
        y += 28

        # status
        if state.running:
            status, sc = "● 計測中", C_OK
        else:
            status, sc = "⏸ 停止中", C_ERR
        draw_text(surf, status, f_body, sc, W // 2, y, anchor="midtop")
        y += 50

        pygame.draw.line(surf, (35, 35, 35), (20, y), (W - 20, y), 1)
        y += 12

        keys = [
            ("[SPACE] 開始 / 停止", C_TEXT),
            ("[N]  暗騒音再測定", C_DIM),
            ("[R]  キャリブレーション選択へ", C_DIM),
            ("[F]  観客画面フルスクリーン切替", C_DIM),
            ("[Q / Esc]  終了", C_DIM),
        ]
        for k, kc in keys:
            draw_text(surf, k, f_small, kc, 40, y)
            y += 22

    if state.status_msg:
        draw_text(surf, state.status_msg, f_small, C_WARN, 40, H - 16, anchor="bottomleft")


# ─────────────────────────────────────────────────────────────
#  Screen: Audience window
# ─────────────────────────────────────────────────────────────
def _draw_level_group(surf, cx, top_h, icon_file, text, color, icon_h, cap_w, lbl_pt):
    """大型アイコン + キャプションを縦積みで cx 中心に描く（観客画面 両モード共用）。"""
    icon  = _get_icon(icon_file, icon_h, max_w=cap_w)
    f_lbl = _get_sysf(lbl_pt, bold=True)
    lbl_surf = f_lbl.render(text, True, color)
    if lbl_surf.get_width() > cap_w:
        f_lbl = _get_sysf(max(14, int(lbl_pt * cap_w / lbl_surf.get_width())), bold=True)
        lbl_surf = f_lbl.render(text, True, color)

    gap_i   = int(top_h * 0.05)
    group_h = (icon.get_height() + gap_i if icon else 0) + lbl_surf.get_height()
    gy      = (top_h - group_h) // 2
    if icon:
        tinted = icon.copy()
        tinted.fill((*color, 255), special_flags=pygame.BLEND_RGBA_MULT)
        surf.blit(tinted, tinted.get_rect(centerx=cx, top=gy))
        gy += icon.get_height() + gap_i
    surf.blit(lbl_surf, lbl_surf.get_rect(centerx=cx, top=gy))


def draw_noise_ladder(surf, state: State, rect: pygame.Rect, spl, marker_spl):
    """はしご型たとえメーター（大人・子どもモード）。

    NOISE_LABELS 全6段の小アイコンを dB リニア軸上に縦積みし、現在レベルの
    マーカーとセッション最大/最小（レンジ帯＋数値ラベル）を統合表示する。
    """
    x0, y0, w, h = rect

    def ty(db):
        db = max(DB_MIN, min(DB_MAX, db))
        return y0 + h - int((db - DB_MIN) / (DB_MAX - DB_MIN) * h)

    lw     = int(w * 0.40)             # 左列: 最大/最小の数値ラベル（詰めて icon 側に幅を回す）
    lad_x  = x0 + lw                   # はしご本体（アイコン・帯・目盛り）の左端
    lad_w  = w - lw
    icx    = lad_x + int(lad_w * 0.32) # icon column center（右の dB 数字と重ならないよう左に寄せる）
    row_r  = lad_x + int(lad_w * 0.58) # boundary line right edge（大きい dB 数字の余白を確保）
    band_w = row_r - lad_x             # 網掛け帯・最大/最小キャップ線はメーターの線幅に合わせる

    has_stats = (state.spl_count > 0 and
                 state.spl_max is not None and state.spl_min is not None)

    # session min–max range band (behind everything)
    if has_stats:
        by0, by1 = ty(state.spl_max), ty(state.spl_min)
        band = pygame.Surface((band_w, max(2, by1 - by0)), pygame.SRCALPHA)
        band.fill((255, 250, 200, 42))
        surf.blit(band, (lad_x, by0))

    # 10 dB 刻みの目盛り線 + dB 数字（アイコンに線が重ならないよう先に描く）
    f_tick = _get_sysf(max(16, int(h * 0.0675)))
    for g in GRID_DBS:
        yb = ty(g)
        pygame.draw.line(surf, (70, 70, 70), (lad_x, yb), (row_r, yb), 1)
        tick = f_tick.render(str(g), True, (150, 150, 150))
        ink  = tick.get_bounding_rect()  # 余白を除いた文字の範囲
        # 両端の数字は画面外に切れないよう、文字がメーターの上下端に収まる位置へ寄せる
        top  = max(y0 - ink.top, min(y0 + h - ink.bottom, yb - tick.get_height() // 2))
        surf.blit(tick, tick.get_rect(topright=(x0 + w, top)))

    # rung icons（1.5倍サイズ、間隔は詰める）
    base_ih = max(22, int(h * 0.1125))
    lo = DB_MIN
    for i, entry in enumerate(NOISE_LABELS):
        hi = min(entry[0], DB_MAX)
        active = (i == state.label_idx)

        color = db_color_smooth(spl) if active else (150, 150, 150)
        if active and state.nf_frozen:
            color = tuple(max(0, c - 80) for c in color)

        band_px = max(1, ty(lo) - ty(hi))          # 狭い帯（10dB刻み）でアイコンが被らないようクランプ
        want_ih = int(base_ih * 1.3) if active else base_ih
        # 幅は帯の内側まで。横長のアイコンは左に寄せ、右の dB 数字に触れないようにする
        icon = _get_icon(entry[4], max(10, min(want_ih, band_px - 4)),
                         max_w=band_w - 4)
        if icon:
            tinted = icon.copy()
            tinted.fill((*color, 255), special_flags=pygame.BLEND_RGBA_MULT)
            irect  = tinted.get_rect(center=(icx, (ty(lo) + ty(hi)) // 2))
            irect.right = min(irect.right, row_r - 2)
            surf.blit(tinted, irect)
        lo = hi

    # 最大 / 最小: レンジ帯の上下端にキャップ線 + 左列に数値のみ表示
    #   凡例（"max ~ min"）は各値に追随させず、メーター上部に固定表示して
    #   数字・メーター本体との重なりを避ける
    if has_stats:
        f_legend = _get_sysf(max(13, int(h * 0.032)))
        legend = f_legend.render("max ~ min", True, (170, 168, 150))
        surf.blit(legend, legend.get_rect(topright=(lad_x - 6, y0)))

        f_mm_val = _get_sysf(max(22, int(h * 0.090)), bold=True)
        now_t = time.time()
        for val, upd_t in [(state.spl_max, state.spl_max_t),
                           (state.spl_min, state.spl_min_t)]:
            yv  = ty(val)
            col = db_color_smooth(val)
            pygame.draw.line(surf, col, (lad_x, yv), (row_r, yv), 3)
            vs = f_mm_val.render(str(round(val)), True, col)
            by = max(y0 + legend.get_height() + 4,
                     min(y0 + h - vs.get_height(), yv - vs.get_height() // 2))
            rx = lad_x - 6
            nrect = vs.get_rect(topright=(rx, by))

            # 更新フラッシュ: 直近 UPDATE_FLASH_SEC 以内に値が更新されたら
            # 数字の周りに広がって消えるリング＋淡いハイライトを重ねる
            age = now_t - upd_t
            if 0.0 <= age < UPDATE_FLASH_SEC:
                prog  = age / UPDATE_FLASH_SEC          # 0→1
                fade  = 1.0 - prog
                grow  = int(nrect.height * 0.55 * prog)
                fr    = nrect.inflate(int(nrect.height * 0.5) + grow * 2,
                                      int(nrect.height * 0.35) + grow * 2)
                fx = pygame.Surface((fr.width, fr.height), pygame.SRCALPHA)
                lr = fx.get_rect()
                pygame.draw.rect(fx, (*col, int(60 * fade)), lr, border_radius=10)
                pygame.draw.rect(fx, (*col, int(230 * fade)), lr,
                                 width=max(2, int(h * 0.007)), border_radius=10)
                surf.blit(fx, fr.topleft)

            surf.blit(vs, nrect)
            pygame.draw.line(surf, col, (rx + 3, yv), (lad_x, yv), 1)

    # Move upward at a bounded speed to avoid snapping on large level changes.
    marker_delta = marker_spl - state.ladder_pos
    if marker_delta > 0:
        now = time.monotonic()
        dt = min(now - state._ladder_update_t, 1.0 / 30.0)
        state._ladder_update_t = now
        state.ladder_pos += min(marker_delta, LADDER_RISE_DB_PER_SEC * dt)
    else:
        state._ladder_update_t = time.monotonic()
        state.ladder_pos += marker_delta * LADDER_FALL_SMOOTH
    my  = ty(state.ladder_pos)
    mcol = (255, 250, 200)
    if state.nf_frozen:
        mcol = tuple(max(0, c - 80) for c in mcol)
    tri = max(13, int(h * 0.036))           # marker scales with meter height
    lwd = max(3, int(h * 0.008))
    pygame.draw.line(surf, mcol, (lad_x, my), (row_r, my), lwd)
    pygame.draw.polygon(surf, mcol, [(lad_x + 3, my), (lad_x - tri - 4, my - tri),
                                     (lad_x - tri - 4, my + tri)])


def draw_audience(surf, state: State, fonts):
    W, H = surf.get_size()
    surf.fill(BG)

    scr = state.screen
    if scr != "main":
        msg = "準備中..." if scr != "startup" else "キャリブレーション中..."
        draw_text(surf, msg, fonts["body"], C_DIM, W // 2, H // 2, anchor="center")
        return

    # ── Layout (mode-dependent) ──────────────────────────────
    #   kids: 右に縦いっぱいの幅広はしごメーター、グラフはその左側だけに配置
    #   adult: 従来レイアウト（左=統計、右=単一イラスト、下=全幅グラフ）
    kids  = (state.aud_mode == "kids")
    top_h = int(H * (0.62 if kids else 0.58))

    if kids:
        lad_col_w   = int(W * 0.30)                  # full-height ladder column (right)
        icon_zone_w = int(W * 0.24)                  # big active icon + caption
        content_r   = W - lad_col_w                  # right edge of the non-ladder area
        stat_col_w  = 0
        num_left, num_right = 20, content_r - icon_zone_w
    else:
        right_w     = int(W * 0.36)                  # right column for the large illustration
        right_cx    = W - right_w // 2               # horizontal center of the illustration column
        content_r   = W
        stat_col_w  = int(W * 0.13)                  # far-left column reserved for max/min
        num_left, num_right = stat_col_w, W - right_w

    num_cx = (num_left + num_right) // 2              # number centered in the middle band
    band_w = num_right - num_left - 20

    # Number sized to the top area, then clamped so a 3-digit value still fits the band.
    num_pt   = max(60, int(top_h * 0.66))
    ref_w    = _get_sysf(num_pt, bold=True).size("888")[0] \
               + 6 + _get_sysf(max(24, int(num_pt * 0.30))).size("dB")[0]
    if ref_w > band_w:
        num_pt = max(48, int(num_pt * band_w / ref_w))

    unit_pt  = max(24, int(num_pt * 0.30))
    stat_pt  = max(18, int(num_pt * 0.30))
    slbl_pt  = max(12, int(num_pt * 0.13))
    hint_pt  = max(14, int(num_pt * 0.11))
    rec_pt   = max(10, hint_pt // 2)
    lbl_pt   = max(18, int(top_h * 0.12))            # illustration caption

    f_num  = _get_sysf(num_pt,  bold=True)
    f_unit = _get_sysf(unit_pt)
    f_stat = _get_sysf(stat_pt, bold=True)
    f_slbl = _get_sysf(slbl_pt)
    f_hint = _get_sysf(hint_pt)

    # ── Big dB number (middle band, shifted left) ────────────
    spl    = state.disp_spl          # rate-limited for readability
    db_str = str(max(0, min(140, round(spl))))
    color  = (255, 250, 200)         # warm white — visible in dark hall
    if state.nf_frozen:
        color = tuple(max(0, c - 80) for c in color)

    num_surf  = f_num.render(db_str, True, color)
    # unit brighter (warm off-white) so it's legible from the back rows
    unit_col  = (150, 148, 120) if state.nf_frozen else (215, 210, 170)
    unit_surf = f_unit.render("dB", True, unit_col)

    combo_w = num_surf.get_width() + 6 + unit_surf.get_width()
    num_x   = num_cx - combo_w // 2
    num_y   = (top_h - num_surf.get_height()) // 2 + 10
    surf.blit(num_surf, (num_x, num_y))
    surf.blit(unit_surf, (num_x + num_surf.get_width() + 6,
                          num_y + num_surf.get_height() - unit_surf.get_height()))

    # ── Right column: noise-level display (mode-dependent) ───
    lbl_text, lbl_icon = noise_label(state.label_idx, state.aud_mode)
    lbl_color = db_color_smooth(spl)
    if state.nf_frozen:
        lbl_color = tuple(max(0, c - 80) for c in lbl_color)

    if kids:
        # 右=ウィンドウ縦いっぱいのはしごメーター（最大/最小統合）、その左=大型アクティブアイコン
        ladder_rect = pygame.Rect(content_r + 4, 8, lad_col_w - 12, H - 16)
        draw_noise_ladder(surf, state, ladder_rect, spl, state.ladder_spl)

        big_cx = content_r - icon_zone_w // 2
        _draw_level_group(surf, big_cx, top_h, lbl_icon, lbl_text, lbl_color,
                          icon_h=int(top_h * 0.46),
                          cap_w=icon_zone_w - 12, lbl_pt=lbl_pt)
    else:
        # 大人モード: 単一の大型イラスト + キャプション（従来仕様）
        _draw_level_group(surf, right_cx, top_h, lbl_icon, lbl_text, lbl_color,
                          icon_h=int(top_h * 0.50),
                          cap_w=right_w - 24, lbl_pt=lbl_pt)

    # ── Session stats: far left (最大 top, 最小 bottom) ──────
    #   kids モードは右のはしごメーターに最大/最小を統合するため左列は出さない
    if state.spl_count > 0 and not kids:
        left_cx = max(stat_col_w // 2, 44)
        margin  = max(12, int(top_h * 0.05))

        for label, val, anchor_bottom in [("最大", state.spl_max, False),
                                           ("最小", state.spl_min, True)]:
            ls = f_slbl.render(label, True, (215, 212, 195))   # bright: readable from a distance
            vs = f_stat.render(str(round(val)), True, db_color_smooth(val))
            block_h = ls.get_height() + 2 + vs.get_height()
            ty = (top_h - margin - block_h) if anchor_bottom else margin
            surf.blit(ls, ls.get_rect(centerx=left_cx, top=ty))
            surf.blit(vs, vs.get_rect(centerx=left_cx, top=ty + ls.get_height() + 2))

    # ── status / start hint ──────────────────────────────────
    if not state.running:
        hint = f_hint.render("SPACE で計測開始", True, (80, 80, 80))
        surf.blit(hint, hint.get_rect(center=(num_cx, top_h - hint_pt - 4)))
    else:
        dot = _get_sysf(rec_pt).render("● REC", True, C_ERR)
        surf.blit(dot, dot.get_rect(midright=(content_r - 16, top_h - rec_pt - 4)))

    # ── divider ──────────────────────────────────────────────
    pygame.draw.line(surf, (40, 40, 40), (30, top_h), (content_r - 20, top_h), 1)

    # ── Graph (bottom, left of the ladder in kids mode) ──────
    graph_rect = pygame.Rect(0, top_h + 4, content_r, H - top_h - 4)
    draw_graph(surf, state.history, graph_rect, fonts["small"])


# ─────────────────────────────────────────────────────────────
#  Key handling
# ─────────────────────────────────────────────────────────────
def handle_key(event, state: State, audio: AudioEngine):
    key = event.key
    scr = state.screen

    # 設定パネルを開いている間の Esc は終了ではなくパネルを閉じる
    if key == pygame.K_ESCAPE and scr == "main" and state.show_rates:
        state.show_rates = False
        return True

    # ── Global keys ──────────────────────────────────────────
    # 名前入力中は Q を文字として、Esc を「戻る」として扱う
    if key in (pygame.K_q, pygame.K_ESCAPE) and scr != "calib_name":
        return False   # signal quit

    # ── Input device select ──────────────────────────────────
    if scr == "device_select":
        n = len(state.devices)
        if key == pygame.K_UP and n:
            _set_dev_cursor(state, state.dev_cursor - 1)
        elif key == pygame.K_DOWN and n:
            _set_dev_cursor(state, state.dev_cursor + 1)
        elif key in (pygame.K_LEFT, pygame.K_RIGHT) and n:
            dev = state.devices[state.dev_cursor]
            if dev["api"] == "ASIO":
                step = 1 if key == pygame.K_RIGHT else -1
                state.asio_channel = min(dev["channels"] - 1, max(0, state.asio_channel + step))
        elif key == pygame.K_F5:
            _rescan_devices(state)
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            _open_selected_device(state, audio)
        return True

    # ── Calibration profile selection ────────────────────────
    if scr == "calib_select":
        names = list(state.calibrations)
        if key == pygame.K_UP and names:
            state.calib_cursor = (state.calib_cursor - 1) % len(names)
        elif key == pygame.K_DOWN and names:
            state.calib_cursor = (state.calib_cursor + 1) % len(names)
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER) and names:
            _use_calibration(state, names[state.calib_cursor])
        elif key == pygame.K_u and names:
            name = names[state.calib_cursor]
            lowcut = state.calibrations[name].get("lowcut")
            if lowcut in LOWCUT_OPTIONS:
                state.lowcut_hz = lowcut
            _begin_calibration(state, audio, name)
        elif key == pygame.K_n:
            state.input_str = ""
            state.screen = "calib_name"
        elif key == pygame.K_d:
            audio.stop()
            _rescan_devices(state)
            state.screen = "device_select"
        return True

    # ── New calibration name input ───────────────────────────
    if scr == "calib_name":
        if key == pygame.K_ESCAPE:
            state.input_str = ""
            state.status_msg = ""
            if state.calibrations:
                state.screen = "calib_select"
            else:
                audio.stop()
                _rescan_devices(state)
                state.screen = "device_select"
        elif key == pygame.K_BACKSPACE:
            state.input_str = state.input_str[:-1]
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            name = state.input_str.strip()
            if not name:
                state.status_msg = "キャリブレーション名を入力してください"
            elif name in state.calibrations:
                state.status_msg = "同じ名前が既にあります。既存データの更新は [U] を選択してください"
            else:
                _begin_calibration(state, audio, name)
        elif event.unicode and event.unicode.isprintable() and len(state.input_str) < 48:
            state.input_str += event.unicode
        return True

    # ── Calibration text input ───────────────────────────────
    if scr in ("calib_step1", "calib_step2", "startup"):
        if scr in ("calib_step1", "calib_step2"):
            if key == pygame.K_BACKSPACE:
                state.input_str = state.input_str[:-1]
                return True
            if event.unicode.isdigit():
                if len(state.input_str) < 3:
                    state.input_str += event.unicode
                return True

        if key == pygame.K_RETURN or key == pygame.K_KP_ENTER:
            if scr == "startup":
                state.screen = "noise_setup"
                audio.start()
                return True

            # parse input
            try:
                spl_ref = float(state.input_str)
            except ValueError:
                state.status_msg = "数値を入力してください"
                return True

            if not (20.0 <= spl_ref <= 140.0):
                state.status_msg = "20〜140 の範囲で入力してください"
                return True

            raw_avg = float(np.mean(list(state.raw_buf))) if state.raw_buf else state.current_raw
            state.input_str = ""

            if scr == "calib_step1":
                state.calib_pts = [(raw_avg, spl_ref)]
                state.screen = "calib_step2"

            elif scr == "calib_step2":
                state.calib_pts.append((raw_avg, spl_ref))
                c = calib_from_two_points(state.calib_pts[0], state.calib_pts[1])
                if c is None:
                    state.status_msg = "2点の音量差が小さすぎます。異なる音量で測り直してください"
                    state.screen = "calib_step1"
                    state.calib_pts = []
                else:
                    state.confirm_calib = c
                    state.screen = "calib_confirm"
            return True

        if key == pygame.K_r:
            if scr == "startup":
                _reset_calib(state)
            else:
                # 測定途中のやり直しは同じプロファイル名のまま step1 へ
                _begin_calibration(state, audio, state.calib_name)
            return True

        if key == pygame.K_d:
            audio.stop()
            _rescan_devices(state)
            state.screen = "device_select"
            return True

        # S = skip (1-point or direct jump)
        if key == pygame.K_s:
            if scr == "startup":
                state.screen = "main"
                audio.start()
                return True
            if scr == "calib_step2" and state.calib_pts:
                raw_avg = float(np.mean(list(state.raw_buf))) if state.raw_buf else state.current_raw
                try:
                    spl_ref = float(state.input_str) if state.input_str else None
                except ValueError:
                    spl_ref = None
                if spl_ref is None:
                    spl_ref = state.calib_pts[0][1]   # re-use step1 ref as fallback
                c = calib_from_one_point(state.calib_pts[0][0], state.calib_pts[0][1])
                state.confirm_calib = c
                state.calib_pts.append((raw_avg, spl_ref))
                state.screen = "calib_confirm"
            return True

    elif scr == "calib_confirm":
        if key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_s):
            # 校正値は入力経路ごとに異なるので、どのデバイスで取った値かを残す。
            # lowcut は現在の設定、calib_lowcut は校正時の設定（参考表示用）
            state.calib = dict(state.confirm_calib, device=state.device_label,
                               lowcut=state.lowcut_hz, calib_lowcut=state.lowcut_hz)
            state.calibrations[state.calib_name] = state.calib
            try:
                save_calibrations(state.calibrations)
            except OSError as e:
                state.status_msg = f"キャリブレーションを保存できません: {e}"
            else:
                state.status_msg = ""
                state.screen = "noise_setup"
                audio.start()
        elif key == pygame.K_r:
            _begin_calibration(state, audio, state.calib_name)
        return True

    elif scr == "noise_setup":
        ROWS = ["lowcut", "duration", "percentile", "margin"]
        LIMITS = {"duration": (3, 60, 1), "percentile": (5, 50, 5), "margin": (0, 20, 1)}
        right = key in (pygame.K_RIGHT, pygame.K_EQUALS, pygame.K_PLUS)
        left  = key in (pygame.K_LEFT, pygame.K_MINUS)
        if key == pygame.K_UP:
            state.nf_cursor = (state.nf_cursor - 1) % len(ROWS)
        elif key == pygame.K_DOWN:
            state.nf_cursor = (state.nf_cursor + 1) % len(ROWS)
        elif ROWS[state.nf_cursor] == "lowcut" and (right or left):
            i = LOWCUT_OPTIONS.index(state.lowcut_hz) + (1 if right else -1)
            state.lowcut_hz = LOWCUT_OPTIONS[max(0, min(len(LOWCUT_OPTIONS) - 1, i))]
            if state.calib:
                state.calib["lowcut"] = state.lowcut_hz
                state.calibrations[state.calib_name] = state.calib
                try:
                    save_calibrations(state.calibrations)
                except OSError as e:
                    state.status_msg = f"キャリブレーションを保存できません: {e}"
        elif right:
            k = ROWS[state.nf_cursor]
            lo, hi, step = LIMITS[k]
            state.nf_settings[k] = min(hi, state.nf_settings[k] + step)
        elif left:
            k = ROWS[state.nf_cursor]
            lo, hi, step = LIMITS[k]
            state.nf_settings[k] = max(lo, state.nf_settings[k] - step)
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            _start_nf_measure(state)
        elif key == pygame.K_s:
            state.nf_floor = None
            state.screen = "main"
        elif key == pygame.K_r:
            _reset_calib(state)
        return True

    elif scr == "noise_measure":
        if key == pygame.K_s:
            state.nf_measuring = False
            state.nf_floor = None
            state.screen = "main"
        return True

    elif scr == "main":
        if key == pygame.K_SPACE:
            with state.lock:
                state.running = not state.running
                if state.running:
                    # 計測開始: 直前の履歴と折れ線をつなげず、統計をリセット
                    if state.history:
                        state.history.append((time.time(), None))  # 折れ線の切れ目マーカー
                    state._hist_peak = None
                    state.spl_max = None
                    state.spl_min = None
                    state.spl_max_t = 0.0
                    state.spl_min_t = 0.0
                    state.spl_sum = 0.0
                    state.spl_count = 0

        elif key == pygame.K_n:
            state.screen = "noise_setup"

        elif key == pygame.K_r:
            state.running = False
            state.history.clear()
            state._hist_peak = None
            state.spl_max = None
            state.spl_min = None
            state.spl_sum = 0.0
            state.spl_count = 0
            audio.stop()
            _reset_calib(state)

        elif key == pygame.K_f:
            _toggle_fullscreen(state)

        elif key == pygame.K_m:
            state.aud_mode = "adult" if state.aud_mode == "kids" else "kids"

        elif key == pygame.K_TAB:
            state.show_overlay = not state.show_overlay

        elif key == pygame.K_u:
            state.show_rates = not state.show_rates

        elif state.show_rates:
            if key == pygame.K_UP:
                state.rate_cursor = (state.rate_cursor - 1) % len(RATE_ROWS)
            elif key == pygame.K_DOWN:
                state.rate_cursor = (state.rate_cursor + 1) % len(RATE_ROWS)
            elif key in (pygame.K_RIGHT, pygame.K_LEFT):
                _step_rate(state, 1 if key == pygame.K_RIGHT else -1)
            elif key == pygame.K_BACKSPACE:
                _set_rates(state, default_rates())

    return True


def _set_rates(state: State, rates):
    """更新頻度を反映して保存する。"""
    state.rates = rates
    try:
        save_rates(rates)
    except OSError as e:
        state.status_msg = f"更新頻度を保存できません: {e}"
    else:
        state.status_msg = ""


def _step_rate(state: State, step: int):
    """選択中の項目を RATE_OPTIONS の隣の値に変える。"""
    key = RATE_ROWS[state.rate_cursor][0]
    i = RATE_OPTIONS.index(state.rates[key]) + step
    if 0 <= i < len(RATE_OPTIONS):
        _set_rates(state, dict(state.rates, **{key: RATE_OPTIONS[i]}))


def _reset_calib(state: State):
    state.calib_pts = []
    state.confirm_calib = None
    state.input_str = ""
    state.calib = None
    state.nf_floor = None
    state.nf_frozen = False
    state.status_msg = ""
    _goto_calib_entry(state)


def _goto_calib_entry(state: State):
    """保存済みプロファイルがあれば calib_select、なければ calib_name へ。"""
    state.input_str = ""
    if state.calibrations:
        names = list(state.calibrations)
        if state.calib_name in names:
            # 直前に使っていた（新規作成した）プロファイルにカーソルを合わせる
            state.calib_cursor = names.index(state.calib_name)
        else:
            state.calib_cursor = min(state.calib_cursor, len(names) - 1)
        state.screen = "calib_select"
    else:
        state.screen = "calib_name"


def _begin_calibration(state: State, audio: AudioEngine, name: str):
    # main の [R] などで入力が止まっていると raw_buf が更新されず、
    # 停止前の古い値で校正してしまうため、ここで入力を再開する
    if audio.stream is None:
        try:
            audio.start()
        except Exception as e:
            state.status_msg = f"入力デバイスを開けません: {e}"
            return
        with state.lock:
            state.raw_buf.clear()
    state.calib_name = name
    state.calib = None
    state.calib_pts = []
    state.confirm_calib = None
    state.input_str = ""
    state.status_msg = ""
    state.nf_floor = None
    state.nf_frozen = False
    state.screen = "calib_step1"


def _use_calibration(state: State, name: str):
    state.calib_name = name
    state.calib = dict(state.calibrations[name])
    lowcut = state.calib.get("lowcut")
    if lowcut in LOWCUT_OPTIONS:
        state.lowcut_hz = lowcut
    state.status_msg = ""
    state.screen = "startup"


def _set_dev_cursor(state: State, pos: int):
    n = len(state.devices)
    if not n:
        return
    state.dev_cursor = pos % n
    dev = state.devices[state.dev_cursor]
    state.asio_channel = min(state.asio_channel, max(0, dev["channels"] - 1))


def _rescan_devices(state: State):
    """デバイス一覧を取り直す（Fireface を後から接続した場合など）。

    PortAudio はデバイス一覧を初期化時にしか読まないため、開いているストリームが
    無い状態で再初期化する（呼び出し側で audio.stop() 済みであること）。
    """
    prev = state.devices[state.dev_cursor] if state.devices else None
    try:
        sd._terminate()
        sd._initialize()
        state.devices = list_input_devices()
    except Exception as e:
        state.status_msg = f"デバイス一覧の取得に失敗: {e}"
        return
    # 直前に選んでいたデバイスが残っていればそれを選び直す
    pos = None
    if prev:
        pos = next((i for i, d in enumerate(state.devices)
                    if (d["api"], d["name"]) == (prev["api"], prev["name"])), None)
    state.dev_cursor = default_device_pos(state.devices) if pos is None else pos
    _set_dev_cursor(state, state.dev_cursor)


def _open_selected_device(state: State, audio: AudioEngine):
    if not state.devices:
        state.status_msg = "入力デバイスがありません（接続して F5 で再スキャン）"
        return
    dev = state.devices[state.dev_cursor]
    audio.stop()
    audio.dev = dev
    audio.channel = state.asio_channel if dev["api"] == "ASIO" else 0
    try:
        audio.start()
    except Exception as e:
        # 開けなければ落とさず選択画面に留まり、別デバイスを選べるようにする
        state.status_msg = f"入力デバイスを開けません: {e}"
        return
    _goto_calib_entry(state)


def _start_nf_measure(state: State):
    state.nf_buf      = []
    state.nf_measuring = True
    state.nf_start_t  = time.time()
    state.screen      = "noise_measure"


# ─────────────────────────────────────────────────────────────
#  Main
# ─────────────────────────────────────────────────────────────
def _window_normal_rect(rect=None):
    """最大化を「元に戻す」ときの位置 (left, top, right, bottom) を返す。rect を渡すとその値に書き換える。

    最大化中だけを対象とし、それ以外（通常・スナップ中、Windows 以外、取得失敗）は何もせず None。"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                    ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                    ("rcNormalPosition", wintypes.RECT)]

    user32 = ctypes.windll.user32
    hwnd = wintypes.HWND(pygame.display.get_wm_info()["window"])
    wp = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT))
    SW_SHOWMAXIMIZED = 3
    if not user32.GetWindowPlacement(hwnd, ctypes.byref(wp)) or wp.showCmd != SW_SHOWMAXIMIZED:
        return None
    if rect is not None:
        wp.rcNormalPosition = wintypes.RECT(*rect)
        user32.SetWindowPlacement(hwnd, ctypes.byref(wp))
    rc = wp.rcNormalPosition
    return rc.left, rc.top, rc.right, rc.bottom


def _toggle_fullscreen(state: State):
    """タイトルバーのない全画面表示を切り替える。

    pygame.display.toggle_fullscreen() は画面の解像度を変えたり、最大化中に最小化したりする。
    SDL のデスクトップ全画面なら解像度はそのままで、解除時に元のサイズ・位置・最大化状態へ戻る。
    ただし最大化中に全画面にすると、SDL が Windows の「元に戻す」位置を画面全体で上書きし、
    解除後に「元に戻す」を押しても元のサイズにならない。そのため位置を控えておき、解除後に書き戻す。"""
    if state.fullscreen:
        state.window.set_windowed()
        if state.normal_rect:
            _window_normal_rect(state.normal_rect)
    else:
        state.normal_rect = _window_normal_rect()
        state.window.set_fullscreen(True)   # True = デスクトップ解像度のまま
    state.fullscreen = not state.fullscreen


def _enable_dpi_awareness():
    """Windows の表示スケール（125%/150% など）で、DPI 非対応アプリとして
    低解像度で描画→拡大表示されるのを防ぐ。pygame.init() より前に呼ぶ。
    これでウィンドウサイズ・最大化時の解像度が実ピクセルになる。"""
    if os.name != "nt":
        return
    os.environ.setdefault("SDL_WINDOWS_DPI_AWARENESS", "permonitorv2")
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # Per-monitor (Win 8.1+)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()        # System DPI (Vista+)
    except Exception:
        pass


def _render(screen, state: State, fonts):
    """現在の画面を1フレーム描いて表示する。"""
    # ウィンドウサイズごとに増えるので、リサイズを繰り返しても溜まり続けないようにする
    for cache in (_FONT_CACHE, _ICON_CACHE):
        if len(cache) > SIZE_CACHE_MAX:
            cache.clear()

    with state.lock:
        if state.screen == "main":
            draw_audience(screen, state, fonts)
            if state.show_overlay:
                _draw_overlay(screen, state, fonts)
            if state.show_rates:
                _draw_rates_panel(screen, state, fonts)
        else:
            draw_operator(screen, state, fonts)

    pygame.display.flip()


def _install_resize_redraw(redraw):
    """ウィンドウサイズが変わった時点で redraw() を呼ぶようにし、解除用の関数を返す。

    ウィンドウの端をドラッグしている間は pygame.event.get() が戻らず、メインループは描画できない。
    その間 Windows は前の画面の左上を等倍のまま残すので、縮小すると大きな数字だけが見えてしまう。
    pygame には通知を受ける API がないため、SDL の SDL_AddEventWatch を直接使う。
    使えない環境では何もしない（メインループの描画だけになる）。"""
    if os.name != "nt":
        return lambda: None

    import ctypes
    SDL_WINDOWEVENT = 0x200
    SDL_WINDOWEVENT_SIZE_CHANGED = 6

    class WindowEvent(ctypes.Structure):     # SDL_WindowEvent の先頭部分
        _fields_ = [("type", ctypes.c_uint32), ("timestamp", ctypes.c_uint32),
                    ("windowID", ctypes.c_uint32), ("event", ctypes.c_uint8)]

    drawing = False

    @ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(WindowEvent))
    def on_event(_userdata, ev):
        nonlocal drawing
        if (ev.contents.type == SDL_WINDOWEVENT
                and ev.contents.event == SDL_WINDOWEVENT_SIZE_CHANGED and not drawing):
            drawing = True
            try:
                redraw()
            finally:
                drawing = False
        return 0

    try:
        # pygame が読み込み済みの SDL2.dll と同じものを使う
        sdl = ctypes.CDLL(str(Path(pygame.__file__).parent / "SDL2.dll"))
        for fn in (sdl.SDL_AddEventWatch, sdl.SDL_DelEventWatch):
            fn.argtypes = [type(on_event), ctypes.c_void_p]
            fn.restype  = None
        sdl.SDL_AddEventWatch(on_event, None)
    except (OSError, AttributeError):
        return lambda: None
    return lambda: sdl.SDL_DelEventWatch(on_event, None)


def main():
    _enable_dpi_awareness()
    pygame.init()

    # ── Fonts ────────────────────────────────────────────────
    def sf(names, size, bold=False):
        return pygame.font.SysFont(names, size, bold=bold)

    FONT_NAMES = "meiryo,yu gothic,ms gothic,segoe ui,arial"
    MONO_NAMES = "meiryo,ms gothic,consolas,courier new"

    fonts = {
        "title":    sf(FONT_NAMES, 22, bold=True),
        "large":    sf(FONT_NAMES, 72, bold=True),
        "body":     sf(FONT_NAMES, 18),
        "small":    sf(FONT_NAMES, 14),
        "mono":     sf(MONO_NAMES, 16),
    }

    # ── Single window ────────────────────────────────────────
    screen = pygame.display.set_mode((1280, 800), pygame.RESIZABLE)
    pygame.display.set_caption("Decibel Meter")

    # ── State & Audio ─────────────────────────────────────────
    state = State()
    state.window = Window.from_display_module()
    audio = AudioEngine(state)

    # 校正ファイルを先に読み、デバイス選択の決定後に startup / calib_step1 へ進む。
    # 音声はデバイス確定時に開始する（校正画面のライブ入力表示に使う）。
    state.calibrations = load_calibrations()
    state.rates = load_rates()
    state.devices = list_input_devices()
    _set_dev_cursor(state, default_device_pos(state.devices))
    state.screen  = "device_select"

    remove_resize_redraw = _install_resize_redraw(lambda: _render(screen, state, fonts))

    # ── Main loop ─────────────────────────────────────────────
    clock = pygame.time.Clock()
    running = True

    while running:
        # Events
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
                break
            if event.type == pygame.KEYDOWN:
                if not handle_key(event, state, audio):
                    running = False
                    break
            if event.type == pygame.MOUSEBUTTONDOWN and state.screen == "device_select":
                _handle_device_click(event, state, screen.get_size())
            elif event.type == pygame.MOUSEBUTTONDOWN and state.screen == "main" and state.show_rates:
                _handle_rates_click(event, state, screen.get_size())

        if not running:
            break

        _render(screen, state, fonts)
        clock.tick(30)

    # Cleanup
    remove_resize_redraw()
    audio.stop()
    pygame.quit()


def _handle_device_click(event, state: State, size):
    W, H = size
    if event.button == 4:        # wheel up
        _set_dev_cursor(state, state.dev_cursor - 1)
    elif event.button == 5:      # wheel down
        _set_dev_cursor(state, state.dev_cursor + 1)
    elif event.button == 1:
        first, count = _dev_visible_range(state, H)
        for vi in range(count):
            if _dev_row_rect(vi, W).collidepoint(event.pos):
                _set_dev_cursor(state, first + vi)
                break


RATES_W, RATES_ROW_H = 440, 28


def _rates_layout(H: int):
    """更新頻度パネルの (外枠, [(行, ◀, ▶), ...])。グラフ左下の古い側に重ね、数字とメーターを隠さない。"""
    h = 40 + len(RATE_ROWS) * RATES_ROW_H + 56
    panel = pygame.Rect(16, H - h - 12, RATES_W, h)
    rows = []
    for i in range(len(RATE_ROWS)):
        row = pygame.Rect(panel.left + 8, panel.top + 38 + i * RATES_ROW_H,
                          panel.width - 16, RATES_ROW_H - 2)
        rows.append((row, pygame.Rect(row.right - 138, row.top, 30, row.height),
                     pygame.Rect(row.right - 34, row.top, 30, row.height)))
    return panel, rows


def _draw_rates_panel(surf, state: State, fonts):
    """更新頻度の設定パネル（U で開閉）。計測画面に重ね、変更の効果をその場で確認できる。"""
    f = fonts["small"]
    panel, rows = _rates_layout(surf.get_height())
    bg = pygame.Surface(panel.size, pygame.SRCALPHA)
    bg.fill((10, 10, 10, 235))
    surf.blit(bg, panel)
    pygame.draw.rect(surf, (90, 90, 90), panel, 1)
    draw_text(surf, "更新頻度（大きいほど速い）", f, C_ACCENT, panel.left + 14, panel.top + 10)

    for i, ((key, label, default), (row, left, right)) in enumerate(zip(RATE_ROWS, rows)):
        sel = (i == state.rate_cursor)
        fg  = C_ACCENT if sel else C_TEXT
        hz  = state.rates[key]
        if sel:
            pygame.draw.rect(surf, (34, 34, 34), row, border_radius=4)
            pygame.draw.rect(surf, C_ACCENT, row, 1, border_radius=4)
        draw_text(surf, label, f, fg, row.left + 10, row.centery, anchor="midleft")
        if hz != default:
            draw_text(surf, f"既定 {default:g}", f, C_DIM, left.left - 6, row.centery, anchor="midright")
        draw_text(surf, "◀", f, fg if hz > RATE_OPTIONS[0] else (60, 60, 60), *left.center, anchor="center")
        draw_text(surf, "▶", f, fg if hz < RATE_OPTIONS[-1] else (60, 60, 60), *right.center, anchor="center")
        draw_text(surf, f"{hz:g} Hz", f, fg, (left.right + right.left) // 2, row.centery, anchor="center")

    y = rows[-1][0].bottom + 8
    draw_text(surf, "[↑↓] 項目  [←→ / クリック] 変更  [Backspace] すべて既定値", f, C_DIM, panel.left + 14, y)
    if state.status_msg:
        draw_text(surf, state.status_msg, f, C_WARN, panel.left + 14, y + 20)
    else:
        draw_text(surf, "[U / Esc] 閉じる（変更は自動で保存）", f, C_DIM, panel.left + 14, y + 20)


def _handle_rates_click(event, state: State, size):
    if event.button != 1:
        return
    for i, (row, left, right) in enumerate(_rates_layout(size[1])[1]):
        if row.collidepoint(event.pos):
            state.rate_cursor = i
            if left.collidepoint(event.pos):
                _step_rate(state, -1)
            elif right.collidepoint(event.pos):
                _step_rate(state, 1)
            return


def _draw_overlay(surf, state: State, fonts):
    """Semi-transparent operator info panel (Tab to toggle)."""
    W, H = surf.get_size()
    panel_w, panel_h = 380, 320
    panel = pygame.Surface((panel_w, panel_h), pygame.SRCALPHA)
    panel.fill((10, 10, 10, 210))

    f = fonts["small"]
    fm = fonts["mono"]
    nf = state.nf_floor
    threshold = f"{nf + state.nf_settings['margin']:.1f}" if nf is not None else "---"
    gate_str  = f"GATE {threshold} dB {'🔇' if state.nf_frozen else '  '}" if nf is not None else "GATE  off"

    mode_str = state.input_mode or "停止"
    # 共有モードは Windows の音声処理（ノイズ抑制等）が掛かるので注意色
    mode_col = (100, 200, 100) if state.input_mode in ("ASIO", "WASAPI 排他") else (200, 140, 60)
    dev_str  = state.device_label
    if len(dev_str) > 30:
        dev_str = dev_str[:29] + "…"

    aud_mode_str = "大人・子ども" if state.aud_mode == "kids" else "大人"
    lines = [
        ("OPERATOR",                              (240, 192, 64)),
        (f"RAW  {state.current_raw:+.1f} dBFS",  (160, 160, 160)),
        (f"SPL  {state.current_spl:.1f} dB",      (210, 210, 210)),
        (gate_str,                                (100, 180, 100) if not state.nf_frozen else (180, 100, 100)),
        (f"LOW-CUT {state.lowcut_hz} Hz" if state.lowcut_hz else "LOW-CUT off", (160, 160, 160)),
        (f"MIC  {mode_str}",                      mode_col),
        (f"     {dev_str}",                       (120, 120, 120)),
        (f"VIEW {aud_mode_str}モード",            (160, 160, 160)),
        ("",                                      (0, 0, 0)),
        ("[SPACE] 開始/停止  [N] 暗騒音測定",      (100, 100, 100)),
        ("[F] フルスクリーン  [Tab] この画面",      (100, 100, 100)),
        ("[M] 表示モード切替  [U] 更新頻度",        (100, 100, 100)),
    ]
    if state.calib:
        c = state.calib
        lines.insert(4, (f"calib a={c['a']:.3f}  b={c['b']:.3f}", (70, 70, 70)))

    y = 10
    for text, color in lines:
        img = fm.render(text, True, color) if text else None
        if img:
            panel.blit(img, (12, y))
        y += 22

    pygame.draw.rect(panel, (60, 60, 60), panel.get_rect(), 1)
    surf.blit(panel, (W - panel_w - 16, 16))


if __name__ == "__main__":
    main()
