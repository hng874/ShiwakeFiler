# -*- coding: utf-8 -*-
"""
ShiwakeCutter（シワケカッター） v1.1 — 動画の範囲カット＆分割ツール
  ・再エンコードなし（一瞬で終わり、画質も落ちない）
  ・削除範囲（I→O）を除いて1ファイルに書き出す
  ・分割点（S）／ファイル内のチャプターで複数ファイルに分ける
  ・出力名: 元名_cut.拡張子 / 元名_01_チャプター名.拡張子 … 元ファイルは残す
  単体起動: python shiwake_cutter.py [動画ファイル]
  ShiwakeFiler からは、動画を選んで E キー
必要: pip install PySide6 av
"""

import bisect
import os
import re
from pathlib import Path

import av

EPS = 1e-3
MIN_PART = 0.05      # これより短いパートは捨てる
SNAP_TOL = 0.1


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ 調査
def _start_offset(c) -> float:
    return c.start_time / av.time_base if c.start_time else 0.0


def probe(path: str, want_keyframes=False, cancel=lambda: False) -> dict:
    """{'duration', 'chapters': [(秒, タイトル)], 'keyframes': [秒...], 'has_video'}"""
    with av.open(path) as c:
        t0 = _start_offset(c)
        dur = c.duration / av.time_base if c.duration else 0.0
        chapters = []
        try:
            for ch in c.chapters():
                tb = ch["time_base"]
                start = float(ch["start"] * tb) - t0
                title = (ch.get("metadata") or {}).get("title", "")
                chapters.append((max(0.0, start), title))
        except Exception:
            pass
        vs = next((s for s in c.streams.video), None)
        kf = []
        if want_keyframes and vs is not None:
            for i, pkt in enumerate(c.demux(vs)):
                if i % 500 == 0 and cancel():
                    raise Cancelled()
                if pkt.is_keyframe and pkt.pts is not None:
                    kf.append(float(pkt.pts * vs.time_base) - t0)
            kf = sorted(set(round(x, 6) for x in kf))
            if not dur and kf:
                dur = kf[-1]
    return {"duration": dur, "chapters": sorted(chapters), "keyframes": kf,
            "has_video": vs is not None}


def snap(t: float, keyframes: list) -> float:
    """t 以前で一番近いキーフレーム（再エンコードなしで切れる位置）"""
    if keyframes is None:
        return max(0.0, t)
    if hasattr(keyframes, "snap"):          # KeyframeFinder（必要な所だけ調べる）
        return keyframes.snap(t)
    if not keyframes:
        return max(0.0, t)
    # わずかに後ろ（0.1秒以内）のキーフレームは同じ位置とみなす
    i = bisect.bisect_right(keyframes, t + SNAP_TOL) - 1
    return keyframes[i] if i >= 0 else 0.0


class KeyframeFinder:
    """
    キーフレームを「必要な位置の周りだけ」調べる。
    以前はファイル全体を読んで一覧を作っていたが、大きいファイルやNAS上のファイルで
    時間がかかり、再生も止まってしまうため、印を付けた位置の近くだけを読む方式にした。
    """

    def __init__(self, path: str):
        self.path = path
        self.c = None
        self.vs = None
        self.t0 = 0.0
        self.cache = {}
        self.seen = set()          # 見つけたキーフレーム（タイムラインの目盛り用）
        self.broken = False

    def _open(self):
        if self.c is None and not self.broken:
            try:
                self.c = av.open(self.path)
                self.vs = next((s for s in self.c.streams.video), None)
                self.t0 = _start_offset(self.c)
                if self.vs is None:
                    self.broken = True
            except Exception:
                self.broken = True
        return not self.broken

    def close(self):
        if self.c is not None:
            try:
                self.c.close()
            except Exception:
                pass
        self.c = None

    def _scan(self, start, stop_after, limit=20000):
        """start 付近のキーフレームから読み、キーフレームの時刻を順に返す（stop_after を超えたら止める）"""
        vs, tb = self.vs, self.vs.time_base
        self.c.seek(int((max(0.0, start) + self.t0) / tb), stream=vs, backward=True, any_frame=False)
        for n, pkt in enumerate(self.c.demux(vs)):
            if n > limit or pkt.pts is None:
                if n > limit:
                    return
                continue
            pt = float(pkt.pts * tb) - self.t0
            if pkt.is_keyframe:
                self.seen.add(round(pt, 3))
                yield pt
                if pt > stop_after:
                    return

    def snap(self, t: float) -> float:
        """t 以前で一番近いキーフレーム（0.1秒以内なら後ろのものも可）"""
        key = round(t, 3)
        if key in self.cache:
            return self.cache[key]
        res = max(0.0, t)
        if self._open():
            target = t + SNAP_TOL
            try:
                for back in (0.0, 3.0, 15.0, 60.0, 300.0):
                    last = None
                    for k in self._scan(target - back, target):
                        if k <= target:
                            last = k
                    if last is not None:
                        res = max(0.0, last)
                        break
                else:
                    res = 0.0
            except Exception:
                res = max(0.0, t)
        self.cache[key] = res
        return res

    def next_after(self, t: float):
        if not self._open():
            return None
        try:
            for k in self._scan(t, t + 0.05):
                if k > t + 0.05:
                    return k
        except Exception:
            pass
        return None

    def prev_before(self, t: float):
        return self.snap(max(0.0, t - 0.15 - SNAP_TOL)) if t > 0.1 else 0.0


# ------------------------------------------------------------------ 計画
def merge_ranges(ranges, duration):
    rs = sorted((max(0.0, a), min(duration, b)) for a, b in ranges if b > a)
    out = []
    for a, b in rs:
        if out and a <= out[-1][1] + EPS:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def plan(duration, cuts, splits, keyframes):
    """
    戻り値: [ {'segments': [(開始, 終了)...], 'start': パート開始位置} ... ]
    残す区間の「開始」と分割点はキーフレームに合わせる（終わりはどこでもよい）
    """
    cuts = merge_ranges(cuts, duration)
    # 残す区間 = 削除範囲の補集合（開始をキーフレームへ）
    kept, pos = [], 0.0
    for a, b in cuts:
        if a - pos > MIN_PART:
            kept.append((pos, a))
        pos = b
    if duration - pos > MIN_PART:          # 末尾のわずかな残りは捨てる
        kept.append((pos, duration))
    snapped = []
    for a, b in kept:
        a2 = snap(a, keyframes)
        if snapped and a2 <= snapped[-1][1] + EPS:
            # キーフレーム間隔より短い削除は効かない → 前の区間とつなぐ
            snapped[-1] = (snapped[-1][0], b)
        else:
            snapped.append((a2, b))

    bounds = sorted(set([0.0] + [snap(s, keyframes) for s in splits if 0 < s < duration] + [duration]))
    parts = []
    for p0, p1 in zip(bounds, bounds[1:]):
        segs = []
        for a, b in snapped:
            x, y = max(a, p0), min(b, p1)
            if y - x > MIN_PART:
                segs.append((x, y))
        if segs and sum(y - x for x, y in segs) > MIN_PART:
            parts.append({"segments": segs, "start": p0})
    return parts


# ------------------------------------------------------------------ 書き出し
def export(src: str, segments, dst: str, progress=lambda done, total: None,
           cancel=lambda: False):
    """segments を順につないで dst に書き出す（ストリームコピー）"""
    total = sum(b - a for a, b in segments) or 1.0
    inp = av.open(src)
    out = av.open(dst, "w")
    ok = False
    try:
        t0 = _start_offset(inp)
        smap = {}
        for s in inp.streams:
            if s.type not in ("video", "audio", "subtitle"):
                continue
            try:
                smap[s.index] = out.add_stream_from_template(s)
            except Exception:
                pass
        if not smap:
            raise RuntimeError("書き出せるストリームがありません")
        src_streams = [s for s in inp.streams if s.index in smap]
        vs = next((s for s in src_streams if s.type == "video"), None)
        last_dts = {}
        out_t = 0.0
        done_time = 0.0

        for a, b in segments:
            if vs is not None:
                inp.seek(int((a + t0) / vs.time_base), stream=vs, backward=True, any_frame=False)
            else:
                inp.seek(int((a + t0) * av.time_base), backward=True)
            delta = out_t - a - t0           # 元の時刻 → 出力の時刻 のずれ（秒）
            waiting_key = vs is not None
            finished = set()
            for n, pkt in enumerate(inp.demux(src_streams)):
                if n % 200 == 0 and cancel():
                    raise Cancelled()
                if pkt.dts is None and pkt.pts is None:
                    continue
                st = pkt.stream
                if st.index in finished:
                    continue
                tb = st.time_base
                tp = float((pkt.pts if pkt.pts is not None else pkt.dts) * tb) - t0
                td = float((pkt.dts if pkt.dts is not None else pkt.pts) * tb) - t0
                if td >= b - EPS:
                    finished.add(st.index)
                    if len(finished) == len(src_streams):
                        break
                    continue
                if st is vs:
                    if waiting_key:
                        if not pkt.is_keyframe or tp < a - 0.5:
                            continue
                        waiting_key = False
                elif tp < a - EPS:
                    continue
                shift = int(round(delta / float(tb)))
                if pkt.pts is not None:
                    pkt.pts += shift
                if pkt.dts is not None:
                    pkt.dts += shift
                elif pkt.pts is not None:
                    # MKVなどでdtsが空のパケット → 直前の続きにする
                    prev = last_dts.get(st.index)
                    pkt.dts = pkt.pts if prev is None else min(pkt.pts, prev + 1)
                if pkt.dts is not None:
                    prev = last_dts.get(st.index)
                    if prev is not None and pkt.dts <= prev:
                        pkt.dts = prev + 1
                    if pkt.pts is not None and pkt.pts < pkt.dts:
                        pkt.pts = pkt.dts
                    last_dts[st.index] = pkt.dts
                pkt.stream = smap[st.index]
                out.mux(pkt)
                if st is vs or vs is None:
                    progress(done_time + max(0.0, min(tp - a, b - a)), total)
            out_t += b - a
            done_time += b - a
            progress(done_time, total)
        ok = True
    finally:
        try:
            out.close()
        except Exception:
            ok = False
        inp.close()
        if not ok:
            try:
                os.remove(dst)
            except OSError:
                pass


# ------------------------------------------------------------------ 名前
BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(s: str, limit=60) -> str:
    s = BAD.sub("_", s).strip().strip(".")
    return s[:limit]


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    i = 2
    while True:
        q = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not q.exists():
            return q
        i += 1


def output_names(src: Path, parts, titles: dict) -> list:
    """
    1ファイル  : 元名_cut.拡張子
    分割       : 元名_01.拡張子 / チャプター名があれば 元名_01_タイトル.拡張子
    titles = {パート開始位置(秒): タイトル}
    """
    if len(parts) == 1:
        return [unique_path(src.with_name(f"{src.stem}_cut{src.suffix}"))]
    width = max(2, len(str(len(parts))))
    names = []
    for i, part in enumerate(parts, 1):
        title = ""
        for t, name in titles.items():
            if abs(t - part["start"]) < 0.15 and name:
                title = "_" + safe_name(name)
                break
        names.append(unique_path(src.with_name(f"{src.stem}_{i:0{width}d}{title}{src.suffix}")))
    return names


# ====================================================================== 画面
from PySide6.QtCore import Qt, QUrl, QThread, Signal, QSize, QRectF, QPointF
from PySide6.QtGui import QPainter, QColor, QPen, QKeySequence, QShortcut, QFont, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QFileDialog, QMessageBox, QProgressDialog, QSplitter,
    QSizePolicy, QAbstractItemView,
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget

APP_NAME = "ShiwakeCutter"


def install_error_dialog():
    """思わぬエラーを画面に出し、ログにも残す（exe版では黒い画面が出ないため）"""
    import sys
    import tempfile
    import time as _time
    import traceback
    log = Path(tempfile.gettempdir()) / "ShiwakeFiler_error.log"

    def hook(et, ev, tb):
        msg = "".join(traceback.format_exception(et, ev, tb))
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"===== {_time.strftime('%Y-%m-%d %H:%M:%S')} =====\n{msg}\n")
        except OSError:
            pass
        try:
            QMessageBox.critical(None, "エラー",
                                 f"思わぬエラーが起きました。\n記録: {log}\n\n{msg[-1500:]}")
        except Exception:
            pass
    sys.excepthook = hook


def fmt_t(sec: float) -> str:
    sec = max(0.0, sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:04.1f}" if h >= 1 else f"{int(m):02d}:{s:04.1f}"


class ProbeWorker(QThread):
    done = Signal(int, dict)
    failed = Signal(int, str)

    def __init__(self, gen, path):
        super().__init__()
        self.gen, self.path = gen, path

    def run(self):
        try:
            self.done.emit(self.gen, probe(self.path, cancel=self.isInterruptionRequested))
        except Cancelled:
            pass
        except Exception as e:
            self.failed.emit(self.gen, str(e))


class ExportWorker(QThread):
    progress = Signal(int, str)          # 0-1000, ファイル名
    done = Signal(list, list, bool)      # 作ったファイル, エラー, 中止

    def __init__(self, src, jobs):
        super().__init__()
        self.src, self.jobs = src, jobs   # [(segments, Path)]

    def run(self):
        made, errors, cancelled = [], [], False
        n = len(self.jobs)
        for i, (segs, dst) in enumerate(self.jobs):
            if self.isInterruptionRequested():
                cancelled = True
                break

            def prog(d, t, i=i, name=dst.name):
                self.progress.emit(int((i + min(1.0, d / t)) / n * 1000), name)
            try:
                export(self.src, segs, str(dst), progress=prog, cancel=self.isInterruptionRequested)
                made.append(str(dst))
            except Cancelled:
                cancelled = True
                break
            except Exception as e:
                errors.append(f"{dst.name}: {e}")
        self.done.emit(made, errors, cancelled)


class Timeline(QWidget):
    """削除範囲（赤）・分割点（黄）・キーフレーム（目盛り）・再生位置（白）を描く。クリック/ドラッグでシーク"""
    seekRequested = Signal(float)

    def __init__(self):
        super().__init__()
        self.duration = 0.0
        self.pos = 0.0
        self.cuts = []
        self.splits = []          # [(実際の位置, 番号)]
        self.pending_in = None
        self.keyframes = []
        self.setMinimumHeight(64)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        return QSize(600, 64)

    def _x(self, t):
        w = self.width() - 16
        return 8 + (t / self.duration * w if self.duration else 0)

    def _t(self, x):
        w = self.width() - 16
        return max(0.0, min(self.duration, (x - 8) / w * self.duration)) if self.duration else 0.0

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        bar = QRectF(8, 14, self.width() - 16, h - 30)
        p.fillRect(self.rect(), QColor(30, 30, 30))
        p.fillRect(bar, QColor(70, 110, 160))
        if not self.duration:
            return
        # 削除範囲
        for a, b in self.cuts:
            p.fillRect(QRectF(self._x(a), bar.top(), max(2, self._x(b) - self._x(a)), bar.height()),
                       QColor(200, 50, 50, 220))
        # 削除開始だけ打った状態
        if self.pending_in is not None:
            x = self._x(self.pending_in)
            p.fillRect(QRectF(x, bar.top(), max(2, self._x(self.pos) - x), bar.height()),
                       QColor(200, 50, 50, 90))
            p.setPen(QPen(QColor(255, 120, 120), 2))
            p.drawLine(QPointF(x, 4), QPointF(x, h - 4))
        # キーフレーム目盛り
        if 0 < len(self.keyframes) <= 3000:
            p.setPen(QPen(QColor(160, 160, 160), 1))
            for k in self.keyframes:
                x = self._x(k)
                p.drawLine(QPointF(x, h - 14), QPointF(x, h - 9))
        # 分割点
        f = QFont(self.font())
        f.setPointSizeF(max(7.0, f.pointSizeF() * 0.85))
        p.setFont(f)
        for t, label in self.splits:
            x = self._x(t)
            p.setPen(QPen(QColor(255, 210, 0), 2))
            p.drawLine(QPointF(x, 2), QPointF(x, h - 16))
            p.drawText(QPointF(x + 3, 11), str(label))
        # 再生位置
        x = self._x(self.pos)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255))
        p.drawPolygon(QPolygonF([QPointF(x - 5, 0), QPointF(x + 5, 0), QPointF(x, 7)]))
        p.setPen(QPen(QColor(255, 255, 255), 2))
        p.drawLine(QPointF(x, 6), QPointF(x, h - 16))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.seekRequested.emit(self._t(e.position().x()))

    def mouseMoveEvent(self, e):
        if e.buttons() & Qt.LeftButton:
            self.seekRequested.emit(self._t(e.position().x()))


class CutterWindow(QMainWindow):
    exported = Signal(list)       # 作ったファイルのパス

    HELP = ("I:削除の開始  O:削除の終わり（Iなしなら先頭から）  S:分割点  Delete:一覧で選んだ印を消す  "
            "Space/P:再生  ←→:1秒（Shift 5秒）  , . :前/次のキーフレーム  Home/End:先頭/末尾  Ctrl+E:書き出し")

    def __init__(self, path=None):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1300, 820)
        self.src = None
        self.info = None
        self.gen = 0
        self.probe_worker = None
        self.export_worker = None
        self.cuts = []
        self.splits = []          # [(秒, タイトル)]
        self.pending_in = None
        self.finder = None

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.6)
        self.player.setAudioOutput(self.audio)
        self.video = QVideoWidget()
        self.video.setMinimumSize(480, 270)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self.on_position)
        self.player.durationChanged.connect(lambda d: self.refresh())
        self.player.playbackStateChanged.connect(
            lambda s: self.btn_play.setText("❚❚" if s == QMediaPlayer.PlayingState else "▶"))

        self.lbl_file = QLabel("動画ファイルを開いてください（ドラッグ＆ドロップも可）")
        btn_open = QPushButton("開く…")
        btn_open.clicked.connect(self.choose_file)
        top = QHBoxLayout()
        top.addWidget(btn_open)
        top.addWidget(self.lbl_file, 1)

        self.timeline = Timeline()
        self.timeline.seekRequested.connect(lambda t: self.player.setPosition(int(t * 1000)))

        def btn(text, slot, tip=""):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(slot)
            return b
        self.btn_play = btn("▶", self.toggle_play)
        self.btn_play.setFixedWidth(40)
        self.lbl_time = QLabel("00:00.0 / 00:00.0")
        self.lbl_time.setMinimumWidth(170)
        ctl = QHBoxLayout()
        ctl.addWidget(self.btn_play)
        ctl.addWidget(self.lbl_time)
        ctl.addSpacing(12)
        ctl.addWidget(btn("[I] 削除の開始", self.mark_in))
        ctl.addWidget(btn("[O] 削除の終わり", self.mark_out))
        ctl.addWidget(btn("[S] 分割点", self.add_split))
        ctl.addWidget(btn("印をすべて消す", self.clear_marks))
        ctl.addStretch(1)
        self.btn_export = btn("書き出し", self.do_export)
        self.btn_export.setMinimumWidth(200)
        self.btn_export.setStyleSheet("font-weight:bold;")
        ctl.addWidget(self.btn_export)

        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.itemClicked.connect(self.on_list_click)
        self.list.setFocusPolicy(Qt.ClickFocus)
        self.lbl_plan = QLabel("")
        self.lbl_plan.setWordWrap(True)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.addWidget(QLabel("印の一覧（クリックでその位置へ）"))
        rv.addWidget(self.list, 1)
        rv.addWidget(self.lbl_plan)

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(self.video, 1)
        lv.addWidget(self.timeline)
        lv.addLayout(ctl)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([950, 350])

        note = QLabel("※ 再エンコードなしで書き出すので一瞬で終わり、画質も落ちません。"
                      "その代わり、削除の終わり・分割点は直前のキーフレーム（印の近くに出る目盛り）に合わせて調整されます。"
                      "元のファイルはそのまま残ります。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#888;")

        central = QWidget()
        cv = QVBoxLayout(central)
        cv.addLayout(top)
        cv.addWidget(split, 1)
        cv.addWidget(note)
        self.setCentralWidget(central)
        self.statusBar().showMessage(self.HELP)
        self.setAcceptDrops(True)

        keys = {
            "I": self.mark_in, "O": self.mark_out, "S": self.add_split,
            "Space": self.toggle_play, "P": self.toggle_play,
            "Left": lambda: self.seek_rel(-1), "Right": lambda: self.seek_rel(1),
            "Shift+Left": lambda: self.seek_rel(-5), "Shift+Right": lambda: self.seek_rel(5),
            ",": lambda: self.jump_key(-1), ".": lambda: self.jump_key(1),
            "Home": lambda: self.player.setPosition(0),
            "End": lambda: self.player.setPosition(max(0, self.player.duration() - 1)),
            "Delete": self.delete_selected, "Backspace": self.delete_selected,
            "Ctrl+E": self.do_export, "Ctrl+O": self.choose_file, "Escape": self.cancel_pending,
        }
        for k, fn in keys.items():
            QShortcut(QKeySequence(k), self, fn)

        self.refresh()
        if path:
            self.load(path)

    # ------------------------------------------------------------ ファイル
    def choose_file(self):
        start = str(Path(self.src).parent) if self.src else ""
        f, _ = QFileDialog.getOpenFileName(self, "動画を開く", start)
        if f:
            self.load(f)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        p = e.mimeData().urls()[0].toLocalFile()
        if Path(p).is_file():
            self.load(p)

    def load(self, path):
        if self.cuts and self.src and self.src != str(path):
            if QMessageBox.question(self, APP_NAME, "付けた印は消えます。別の動画を開きますか？") != QMessageBox.Yes:
                return
        self.stop_probe()
        if self.finder:
            self.finder.close()
        self.src = str(path)
        self.finder = KeyframeFinder(self.src)
        self.info = None
        self.cuts, self.splits, self.pending_in = [], [], None
        self.gen += 1
        name = Path(path).name
        self.setWindowTitle(f"{APP_NAME} - {name}")
        self.lbl_file.setText(str(path))
        self.player.setSource(QUrl.fromLocalFile(self.src))
        self.player.pause()
        self.lbl_plan.setText("動画を調べています…")
        w = ProbeWorker(self.gen, self.src)
        w.done.connect(self.on_probe)
        w.failed.connect(lambda g, msg: g == self.gen and self.lbl_plan.setText(f"調べられませんでした: {msg}"))
        self.probe_worker = w
        w.start()
        self.refresh()

    def stop_probe(self):
        if self.probe_worker and self.probe_worker.isRunning():
            self.probe_worker.requestInterruption()
            self.probe_worker.wait(5000)
        self.probe_worker = None

    def on_probe(self, gen, info):
        if gen != self.gen:
            return
        self.info = info
        # ファイルに入っているチャプターを分割点として読み込む（先頭0秒のものは名前だけ使う）
        for t, title in info["chapters"]:
            self.splits.append((t, title or ""))
        self.refresh()

    # ------------------------------------------------------------ 再生
    def pos(self) -> float:
        return self.player.position() / 1000.0

    def duration(self) -> float:
        if self.info and self.info["duration"]:
            return self.info["duration"]
        return self.player.duration() / 1000.0

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def seek_rel(self, sec):
        d = self.duration()
        self.player.setPosition(int(max(0.0, min(d, self.pos() + sec)) * 1000))

    def jump_key(self, direction):
        if not self.finder:
            return
        t = self.pos()
        target = self.finder.next_after(t) if direction > 0 else self.finder.prev_before(t)
        if target is None:
            return
        self.player.pause()
        self.player.setPosition(int(target * 1000))
        self.refresh()

    def on_position(self, ms):
        self.timeline.pos = ms / 1000.0
        self.lbl_time.setText(f"{fmt_t(ms / 1000.0)} / {fmt_t(self.duration())}")
        self.timeline.update()

    # ------------------------------------------------------------ 印
    def mark_in(self):
        if not self.src:
            return
        self.pending_in = self.pos()
        self.statusBar().showMessage(f"削除の開始 {fmt_t(self.pending_in)}　→ 終わりの位置で O", 5000)
        self.refresh()

    def mark_out(self):
        if not self.src:
            return
        t = self.pos()
        a = self.pending_in if self.pending_in is not None else 0.0
        if t <= a + 0.05:
            self.statusBar().showMessage("削除の終わりは、開始より後ろにしてください", 4000)
            return
        if t >= self.duration() - 0.3:      # 末尾付近なら最後まで
            t = self.duration()
        self.cuts.append((a, t))
        self.cuts = merge_ranges(self.cuts, self.duration() or t)
        self.pending_in = None
        self.refresh()

    def add_split(self):
        if not self.src:
            return
        t = self.pos()
        if t < 0.2 or any(abs(t - s) < 0.2 for s, _ in self.splits):
            return
        self.splits.append((t, ""))
        self.refresh()

    def cancel_pending(self):
        if self.pending_in is not None:
            self.pending_in = None
            self.refresh()

    def clear_marks(self):
        if (self.cuts or self.splits) and QMessageBox.question(
                self, APP_NAME, "削除範囲と分割点（読み込んだチャプターも含む）をすべて消しますか？") != QMessageBox.Yes:
            return
        self.cuts, self.splits, self.pending_in = [], [], None
        self.refresh()

    def delete_selected(self):
        items = self.list.selectedItems()
        if not items:
            self.cancel_pending()
            return
        kill_c = {it.data(Qt.UserRole)[1] for it in items if it.data(Qt.UserRole)[0] == "cut"}
        kill_s = {it.data(Qt.UserRole)[1] for it in items if it.data(Qt.UserRole)[0] == "split"}
        self.cuts = [c for i, c in enumerate(self.cuts) if i not in kill_c]
        self.splits = [s for i, s in enumerate(self.splits) if i not in kill_s]
        self.refresh()

    def on_list_click(self, item):
        kind, i = item.data(Qt.UserRole)
        t = self.cuts[i][0] if kind == "cut" else self.splits[i][0]
        self.player.setPosition(int(t * 1000))

    # ------------------------------------------------------------ 表示更新
    def current_plan(self):
        if not self.info:
            return []
        splits = [t for t, _ in self.splits if t > 0.1]
        return plan(self.duration(), self.cuts, splits, self.finder)

    def refresh(self):
        d = self.duration()
        kf = self.finder if (self.info and self.finder) else None
        self.splits.sort()
        self.timeline.duration = d
        self.timeline.cuts = list(self.cuts)
        self.timeline.pending_in = self.pending_in
        self.timeline.keyframes = sorted(kf.seen) if kf else []
        real_splits = [snap(t, kf) for t, _ in self.splits if t > 0.1]
        self.timeline.splits = [(t, f"{i + 2}") for i, t in enumerate(sorted(real_splits))]
        self.timeline.update()

        sel = {tuple(it.data(Qt.UserRole)) for it in self.list.selectedItems()}
        self.list.clear()
        rows = []
        for i, (a, b) in enumerate(self.cuts):
            txt = f"✂ 削除  {fmt_t(a)} – {fmt_t(b)}"
            rb = snap(b, kf) if kf and b < d - 0.05 else b
            if abs(rb - b) > 0.15:
                txt += f"（実際は {fmt_t(rb)} まで削除）"
            rows.append((a, txt, ("cut", i)))
        for i, (t, title) in enumerate(self.splits):
            if t <= 0.1:
                txt = f"◆ 先頭チャプター  {title}" if title else "◆ 先頭"
            else:
                txt = f"｜ 分割  {fmt_t(t)}" + (f"  「{title}」" if title else "")
                rt = snap(t, kf) if kf else t
                if abs(rt - t) > 0.15:
                    txt += f"（実際は {fmt_t(rt)}）"
            rows.append((t, txt, ("split", i)))
        for t, txt, key in sorted(rows, key=lambda r: r[0]):
            it = QListWidgetItem(txt)
            it.setData(Qt.UserRole, key)
            self.list.addItem(it)
            if key in sel:
                it.setSelected(True)

        parts = self.current_plan()
        if not self.src:
            self.btn_export.setEnabled(False)
            self.btn_export.setText("書き出し")
            return
        if not self.info:
            self.btn_export.setEnabled(False)
            self.btn_export.setText("書き出し（解析中…）")
            return
        total = sum(b - a for p in parts for a, b in p["segments"])
        self.btn_export.setEnabled(bool(parts) and bool(self.cuts or len(parts) > 1))
        if len(parts) > 1:
            self.btn_export.setText(f"書き出し（{len(parts)}ファイルに分割）")
        else:
            self.btn_export.setText("書き出し（1ファイル）")
        msg = f"書き出し後の長さ: {fmt_t(total)}（元 {fmt_t(d)}）"
        if not self.cuts and len(parts) <= 1:
            msg = "削除範囲（I→O）か分割点（S）を付けると書き出せます"
        if self.pending_in is not None:
            msg += f"\n削除の開始 {fmt_t(self.pending_in)} を打ちました。終わりの位置で O（Escで取り消し）"
        self.lbl_plan.setText(msg)

    # ------------------------------------------------------------ 書き出し
    def do_export(self):
        if not self.btn_export.isEnabled() or self.export_worker is not None:
            return
        parts = self.current_plan()
        if not parts:
            return
        kf = self.finder
        titles = {}
        for t, title in self.splits:
            if title:
                titles[0.0 if t <= 0.1 else snap(t, kf)] = title
        names = output_names(Path(self.src), parts, titles)
        listing = "\n".join(n.name for n in names[:12]) + ("\n…" if len(names) > 12 else "")
        if QMessageBox.question(self, "書き出し",
                                f"次の{len(names)}ファイルを作ります（元のファイルは残ります）:\n\n{listing}") != QMessageBox.Yes:
            return
        self.player.pause()
        dlg = QProgressDialog("書き出し中…", "中止", 0, 1000, self)
        dlg.setWindowTitle("書き出し")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(200)
        dlg.setMinimumWidth(460)
        w = ExportWorker(self.src, [(p["segments"], n) for p, n in zip(parts, names)])
        self.export_worker = w

        def on_prog(v, name):
            dlg.setValue(v)
            dlg.setLabelText(f"書き出し中: {name}")

        def on_done(made, errors, cancelled):
            dlg.reset()
            dlg.close()
            w.wait()
            self.export_worker = None
            if made:
                self.exported.emit(made)
            if errors:
                QMessageBox.warning(self, "書き出し", "失敗したもの:\n" + "\n".join(errors))
            elif cancelled:
                self.statusBar().showMessage("書き出しを中止しました", 5000)
            else:
                self.statusBar().showMessage(f"書き出し完了: {len(made)}ファイル", 8000)
                QMessageBox.information(self, "書き出し", "できました:\n\n" +
                                        "\n".join(Path(m).name for m in made[:12]))
        w.progress.connect(on_prog)
        w.done.connect(on_done)
        dlg.canceled.connect(w.requestInterruption)
        w.start()

    def closeEvent(self, e):
        if self.export_worker is not None:
            QMessageBox.information(self, APP_NAME, "書き出し中です。終わるか中止してから閉じてください。")
            e.ignore()
            return
        if self.cuts and QMessageBox.question(self, APP_NAME, "付けた印は保存されません。閉じますか？") != QMessageBox.Yes:
            e.ignore()
            return
        self.stop_probe()
        if self.finder:
            self.finder.close()
        self.player.stop()
        self.player.setSource(QUrl())
        super().closeEvent(e)


def main():
    import sys
    app = QApplication(sys.argv)
    install_error_dialog()
    # ShiwakeFiler と同じ表示設定（文字の大きさ・フォント）を使う
    from PySide6.QtCore import QSettings
    st = QSettings("ShiwakeFiler", "ShiwakeFiler")
    f = app.font()
    if st.value("ui_font_family", ""):
        f.setFamily(str(st.value("ui_font_family")))
    try:
        size = float(st.value("ui_font_size", 0) or 0)
    except (TypeError, ValueError):
        size = 0
    if size > 0:
        f.setPointSizeF(size)
    app.setFont(f)
    w = CutterWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
