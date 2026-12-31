#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# CrispASR 转写工作室 (crispasr_studio.py)
# =========================================================
# 在 crispasr_gui 的参数体系基础上, 实现"边转写边听边改"的一体化流程:
#   1. 后台逐段流式转写: 调用 crispasr.exe, 用 --flush-after 1 让 SRT 每段实时刷到
#      stdout, 主线程边解析边把"带时间戳的分段"追加到表格, 无需等整段完成。
#   2. 边转边播放: 内置 QtMultimedia 播放器, 音频加载后即可随时播放/暂停/拖动,
#      与转写线程互不阻塞。
#   3. 实时修正文本: 表格"文本"列可直接编辑, 改动即时记录, 可导出修订后的
#      SRT / TXT / JSON。
#   4. 点击语句自动播放对应音频: 单击(或双击)任一分段行, 播放器跳转到该段起始时间
#      并播放到段尾自动暂停; 可勾选"循环本段"反复听改。进度播放时自动高亮当前句。
#
# 适用环境: Windows 7 (SP1) + Python 3.8.x + PyQt5==5.15.2 (含 QtMultimedia 模块,
#   需安装对应 PyQt5 自带 multimedia; Linux/macOS 亦可运行)。crispasr.exe 在 PATH
#   或用界面顶部"程序路径"指定。
#
# 依赖安装:
#   pip install "PyQt5==5.15.2" "PyQt5-sip==12.8.1"
#
# 说明: 本软件只驱动 crispasr.exe 的既有能力, 所有音频/文本处理都在本机完成,不联网。

import os
import re
import sys
import json
import time
import subprocess
import shlex
import hashlib
import shutil

from PyQt5 import QtCore, QtGui, QtWidgets

# QtMultimedia 在不同平台/包版本下可能缺失, 缺失时降级为"可转写可编辑但无播放"。
try:
    from PyQt5.QtMultimedia import QMediaPlayer, QMediaContent
    HAS_MEDIA = True
except Exception:
    HAS_MEDIA = False

APP_TITLE = 'CrispASR语音转写'
SETTINGS_NAME = 'studio_settings.json'
APP_EXE = 'crispasr.exe'

# 高频可选项 (完整参数请用 crispasr_gui; 这里覆盖一次带时间戳转写所需)

GPU_BACKENDS = ['auto','cpu','vulkan','cuda','metal','cann']
LANGS = ['auto', 'zh', 'en', 'ja', 'ko', 'de', 'fr', 'es', 'ru', 'it', 'pt',
         'nl', 'pl', 'tr', 'ar', 'hi', 'vi', 'th', 'id', 'uk', 'yue']
VAD_MODELS = ['disable','auto', 'silero', 'firered', 'marblenet', 'webrtc', 'whisper-vad']

AUDIO_EXT = ('.wav', '.mp3', '.m4a', '.mp4', '.flac', '.ogg', '.opus', '.aac',
             '.wma', '.webm', '.mkv', '.mov', '.mpga')

#解析srt文件中的字幕
SRT_TIME = re.compile(
    r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)')

#逐行解析crispasr命令行输出中的文本
#如：[00:00:00.000 --> 00:00:11.000]  这1988年以来投票项就必须是透明的。
# 【修改】兼容点号与逗号毫秒, 提高对两种输出格式的鲁棒性。
LOG_SRT = re.compile(
    r'\[(\d+):(\d+):(\d+)[.,](\d+)\s*-->\s*(\d+):(\d+):(\d+)[.,](\d+)\]\s*(.*)')


# ---------------------------------------------------------------- 流式 SRT 解析
class SrtStreamParser(object):
    # 把 crispasr 逐行刷出的 SRT 文本增量解析成"已闭合的分段"。
    # 一个 cue = 序号行 + 时间行 + 若干文本行 + 空行(结束)。
    # 只在遇到空行(段结束)时产出, 保证 start/end/text 都齐全才交给界面。

    def __init__(self):
        self._idx = None
        self._times = None
        self._lines = []
        self._pending = ''
        self.in_cue = False      # 当前是否处于一个 cue 内部(已见序号/时间行)

    def feed(self, line):
        # 返回本行触发产出的分段列表(通常为 0 或 1 个)。
        out = []
        s = line.rstrip('\r\n')
        if SRT_TIME.search(s):
            m = SRT_TIME.search(s)
            # 时间行 = 新 cue 开始: 先结束上一段(用旧的 _times/_lines),
            # 再记录本段时间戳。顺序绝不能反, 否则本段时间戳会被 _flush 立即清空。
            out += self._flush()
            self._times = self._to_ms(m)
            if self._idx is None:
                self._idx = 1
            self.in_cue = True
            return out
        stripped = s.strip()
        if not stripped:
            # 空行 = 当前 cue 结束
            out += self._flush()
            self.in_cue = False
            return out
        if not self.in_cue and stripped.isdigit():
            # 序号行: 一个 cue 的第一个非空行
            out += self._flush()
            self._idx = int(stripped)
            self.in_cue = True
            return out
        # 文本行
        self._lines.append(stripped)
        return out

    def feed_all(self, text):
        out = []
        for ln in text.split('\n'):
            out += self.feed(ln)
        return out

    def finish(self):
        # 收尾: 处理末尾无空行的最后一段。
        return self._flush()

    def _flush(self):
        out = []
        if self._times is not None and self._lines:
            text = ' '.join(self._lines).strip()
            if text:
                out.append({
                    'start': self._times[0],
                    'end': self._times[1],
                    'text': text,
                    'idx': self._idx,
                })
        self._times = None
        self._lines = []
        return out

    @staticmethod
    def _to_ms(m):
        def g(h, mi, s, ms):
            # 确保毫秒部分补齐为3位
            ms_str = ms.ljust(3, '0')[:3]
            return ((int(h) * 60 + int(mi)) * 60 + int(s)) * 1000 + int(ms_str)
        return (g(m.group(1), m.group(2), m.group(3), m.group(4)),
                g(m.group(5), m.group(6), m.group(7), m.group(8)))

# ---------------------------------------------------------------- VAD参数设置
class OptionsDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("VAD参数设置")
        self.resize(400, 300)

        # 定义默认值
        self.defaults = {
            'vt': 0.50,
            'vspd': 250,
            'vsd': 100,
            'vmsd': 3600.0,  # 用3600秒代替FLT_MAX，实际使用中可根据后端调整
            'vp': 30,
            'vo': 0.10
        }

        self.init_ui()

    def init_ui(self):
        layout = QtWidgets.QVBoxLayout(self)
        form_layout = QtWidgets.QFormLayout()

        # 1. VAD Threshold (-vt)
        self.spin_vt = QtWidgets.QDoubleSpinBox()
        self.spin_vt.setRange(0.0, 1.0)
        self.spin_vt.setSingleStep(0.05)
        self.spin_vt.setValue(self.defaults['vt'])
        self.spin_vt.setDecimals(2)
        form_layout.addRow("-vt (Threshold [0.0-1.0]):", self.spin_vt)

        # 2. Min Speech Duration ms (-vspd)
        self.spin_vspd = QtWidgets.QSpinBox()
        self.spin_vspd.setRange(0, 10000)
        self.spin_vspd.setSingleStep(50)
        self.spin_vspd.setValue(self.defaults['vspd'])
        form_layout.addRow("-vspd (Min Speech ms):", self.spin_vspd)

        # 3. Min Silence Duration ms (-vsd)
        self.spin_vsd = QtWidgets.QSpinBox()
        self.spin_vsd.setRange(0, 10000)
        self.spin_vsd.setSingleStep(10)
        self.spin_vsd.setValue(self.defaults['vsd'])
        form_layout.addRow("-vsd (Min Silence ms):", self.spin_vsd)

        # 4. Max Speech Duration s (-vmsd)
        self.spin_vmsd = QtWidgets.QDoubleSpinBox()
        self.spin_vmsd.setRange(0, 86400) # 最大24小时
        self.spin_vmsd.setSingleStep(1.0)
        self.spin_vmsd.setValue(self.defaults['vmsd'])
        self.spin_vmsd.setSpecialValueText("Infinity (Max)")
        form_layout.addRow("-vmsd (Max Speech s):", self.spin_vmsd)

        # 5. Speech Pad ms (-vp)
        self.spin_vp = QtWidgets.QSpinBox()
        self.spin_vp.setRange(0, 1000)
        self.spin_vp.setSingleStep(10)
        self.spin_vp.setValue(self.defaults['vp'])
        form_layout.addRow("-vp (Speech Pad ms):", self.spin_vp)

        # 6. Samples Overlap s (-vo)
        self.spin_vo = QtWidgets.QDoubleSpinBox()
        self.spin_vo.setRange(0.0, 5.0)
        self.spin_vo.setSingleStep(0.05)
        self.spin_vo.setValue(self.defaults['vo'])
        self.spin_vo.setDecimals(2)
        form_layout.addRow("-vo (Overlap s):", self.spin_vo)

        layout.addLayout(form_layout)

        # 按钮盒
        button_box = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def get_options(self):
        """
        生成命令行参数字符串
        返回格式: "-vt 0.50 -vspd 250 ..."
        """
        options = []

        # 获取值
        vt = self.spin_vt.value()
        vspd = self.spin_vspd.value()
        vsd = self.spin_vsd.value()
        vmsd = self.spin_vmsd.value()
        vp = self.spin_vp.value()
        vo = self.spin_vo.value()

        # 构建参数列表
        options.append(f"-vt {vt:.2f}")
        options.append(f"-vspd {vspd}")
        options.append(f"-vsd {vsd}")
        if vmsd >= 3600:
            options.append(f"-vmsd {vmsd:.1f}")
        else:
            options.append(f"-vmsd {vmsd:.1f}")
        options.append(f"-vp {vp}")
        options.append(f"-vo {vo:.2f}")

        return " ".join(options)

# ---------------------------------------------------------------- 后台转写线程
class Worker(QtCore.QObject):
    # 在独立线程里跑 crispasr, 逐行回传 stdout; 不阻塞界面。
    line = QtCore.pyqtSignal(str)
    log = QtCore.pyqtSignal(str)
    finished = QtCore.pyqtSignal(int)

    def __init__(self, exe, args, cwd):
        super(Worker, self).__init__()
        self.exe = exe
        self.args = args
        self.cwd = cwd
        self.proc = None
        self._kill = False

    @QtCore.pyqtSlot()
    def run(self):
        try:
            self.proc = subprocess.Popen(
                [self.exe] + list(self.args),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=self.cwd, bufsize=1, universal_newlines=True,
                encoding='utf-8', errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception as exc:
            self.log.emit('[启动失败] ' + str(exc))
            self.finished.emit(-1)
            return
        for raw in iter(self.proc.stdout.readline, ''):
            if self._kill:
                break
            self.line.emit(raw.rstrip('\r\n'))
        try:
            self.proc.stdout.close()
        except Exception:
            pass
        code = self.proc.wait()
        self.finished.emit(code)

    def stop(self):
        self._kill = True
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    self.proc.kill()
            except Exception:
                pass


# ---------------------------------------------------------------- 播放器
class Player(QtCore.QObject):
    # 封装 QMediaPlayer: 播放/暂停/停止/seek, 以及"播放到某时间点自动暂停"。
    positionChanged = QtCore.pyqtSignal(int)   # ms
    durationChanged = QtCore.pyqtSignal(int)   # ms
    stateChanged = QtCore.pyqtSignal(str)      # playing / paused / stopped
    error = QtCore.pyqtSignal(str)

    def __init__(self, parent=None):
        super(Player, self).__init__(parent)
        self.available = HAS_MEDIA
        self.media = None
        self.stop_at = -1          # 负数表示不设边界(播放到文件尾)
        self.loop_seg = False      # 循环当前段
        self._seg_start = 0
        self._seg_end = 0
        self.path = None
        if not self.available:
            self.error.emit('QtMultimedia 不可用: 已加载音频可转写/编辑, 但无法播放。')
            return
        self.media = QMediaPlayer()
        self.media.positionChanged.connect(self._on_pos)
        self.media.durationChanged.connect(self._on_dur)
        self.media.stateChanged.connect(self._on_state)
        try:
            self.media.error.connect(
                lambda e, msg='': self.error.emit('播放错误: ' + str(msg or e)))
        except Exception:
            pass

    def load(self, path):
        if not self.available:
            return
        self.path = path
        url = QtCore.QUrl.fromLocalFile(path)
        self.media.setMedia(QMediaContent(url))

    def play(self, start_ms=None, end_ms=None):
        if not self.available or self.media is None:
            return
        if start_ms is not None:
            self.media.setPosition(int(start_ms))
            self._seg_start = int(start_ms)
        if end_ms is not None:
            self.stop_at = int(end_ms)
            self._seg_end = int(end_ms)
        else:
            self.stop_at = -1
        self.media.play()

    def resume(self):
        if self.available and self.media is not None:
            self.media.play()

    def pause(self):
        if self.available and self.media is not None:
            self.media.pause()

    def stop(self):
        self.stop_at = -1
        if self.available and self.media is not None:
            self.media.stop()

    def seek(self, ms):
        if self.available and self.media is not None:
            self.media.setPosition(int(ms))
            self.stop_at = -1

    def set_volume(self, v):
        if self.available and self.media is not None:
            self.media.setVolume(int(v))

    def _on_pos(self, pos):
        if self.stop_at >= 0 and pos >= self.stop_at:
            if self.loop_seg:
                self.media.setPosition(self._seg_start)
                self.media.play()
            else:
                self.stop_at = -1
        self.positionChanged.emit(pos)

    def _on_dur(self, dur):
        self.durationChanged.emit(dur)

    def _on_state(self, st):
        if not self.available:
            return
        if st == QMediaPlayer.PlayingState:
            self.stateChanged.emit('playing')
        elif st == QMediaPlayer.PausedState:
            self.stateChanged.emit('paused')
        else:
            self.stateChanged.emit('stopped')

    def state(self):
        if self.available and self.media is not None:
            return self.media.state()
        return QMediaPlayer.StoppedState

    def position(self):
        if self.available and self.media is not None:
            return self.media.position()
        return 0


# ---------------------------------------------------------------- 主窗口
class Studio(QtWidgets.QMainWindow):

    def __init__(self):
        super(Studio, self).__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1280, 820)
        self.worker = None
        self.thread = None
        self.segments = []           # dict 列表, 与表格行一一对应
        self.current_audio = None    # 正在转写/播放的原始音频路径
        self.play_path = None        # 交给播放器的(可能是临时)路径
        self._seg_durations = {}     # audio path -> ms (从播放获取)
        self._rows_playing = -1
        self._hl_row = -1
        self._closing = False
        self._temp_files = set()     # 记录临时文件以便清理

        # 【修改】常驻 SRT 流式解析器: 用于解析标准 SRT 块输出。
        self._srt_parser = SrtStreamParser()

        # player 必须在构建 UI 之前实例化: _build_player 里音量条
        # 直接引用 self.player.set_volume(非 lambda), 若延后创建会 AttributeError。
        self.player = Player(self)
        self._build_ui()
        if self.player.available:
            self.player.positionChanged.connect(self._on_position)
            self.player.durationChanged.connect(self.slider.setMaximum)
        self._restore_settings()

    # ---------------------------------------------------- UI 构建
    def _build_ui(self):
        central = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        root.addWidget(splitter, 1)
        splitter.addWidget(self._build_left())
        splitter.addWidget(self._build_center())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 5)
        splitter.setSizes([360, 880])

        self.setCentralWidget(central)

        self.statusBar().showMessage('就绪: 添加音频 -> 设置参数 -> 开始转写。')

    def _build_left(self):
        box = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)

        # 音频列表
        v.addWidget(QtWidgets.QLabel('音频队列:'))
        self.files = QtWidgets.QListWidget()
        self.files.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.files.itemClicked.connect(self._on_file_selected)
        self.files.setAcceptDrops(True)
        self.files.installEventFilter(self)
        self.files.setMinimumHeight(120)
        v.addWidget(self.files, 2)

        #文件相关操作按键
        box2 = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(box2)
        h.setContentsMargins(0, 0, 0, 0)

        btn_open = QtWidgets.QPushButton('添加音频...')
        btn_open.clicked.connect(self._add_audio)
        h.addWidget(btn_open)
        btn_remove = QtWidgets.QPushButton('移除选中')
        btn_remove.clicked.connect(self._remove_selected)
        h.addWidget(btn_remove)
        btn_clear = QtWidgets.QPushButton('全部清除')
        btn_clear.clicked.connect(self._clear)
        h.addWidget(btn_clear)

        v.addWidget(box2)

        # 参数面板
        grp = QtWidgets.QGroupBox('转写设置')
        g = QtWidgets.QGridLayout(grp)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(4)

        self.model = QtWidgets.QLineEdit('')
        self.model.setPlaceholderText('模型文件名/路径')
        self.lang = QtWidgets.QComboBox()
        self.lang.addItems(LANGS)

        self.backend = QtWidgets.QComboBox()
        self.backend.addItems(GPU_BACKENDS)
        self.nthreads = QtWidgets.QComboBox()
        self.nthreads.addItems(['1','2','4','8','16'])
        self.nthreads.setCurrentText('4')

        self.vad_model = QtWidgets.QComboBox()
        self.vad_model.addItems(VAD_MODELS)
        self.vad_model.currentTextChanged.connect(self._vad_changed)
        self.vad_model.setEditable(True)

        self.btn_options = QtWidgets.QPushButton('VAD设置')
        self.btn_options.setEnabled(False)
        self.btn_options.clicked.connect(self._options)

        def add(r, c, lbl, w):
            g.addWidget(QtWidgets.QLabel(lbl), r, c * 2)
            g.addWidget(w, r, c * 2 + 1)

        add(0, 0, 'ASR模型', self.model)
        add(0, 1, '语言', self.lang)
        add(1, 0, '加速方式', self.backend)
        add(1, 1, '线程数量', self.nthreads)

        add(2, 0, 'VAD模型', self.vad_model)

        g.addWidget(self.btn_options, 2, 2, 1, 2)

        g.addWidget(QtWidgets.QLabel('文本提示'), 3, 0)
        self.prompt = QtWidgets.QLineEdit('')
        self.prompt.setPlaceholderText("输入上下文提示文本，部分模型可能不支持")
        g.addWidget(self.prompt, 3, 1, 1, 4)

        g.addWidget(QtWidgets.QLabel('自定义'), 4, 0)
        self.custom_args = QtWidgets.QLineEdit('')
        self.custom_args.setPlaceholderText("输入额外的命令行参数")
        g.addWidget(self.custom_args, 4, 1, 1, 4)

        v.addWidget(grp)

        #运行控制
        box3 = QtWidgets.QWidget()
        h2 = QtWidgets.QHBoxLayout(box3)
        h2.setContentsMargins(0, 0, 0, 0)

        self.btn_start = QtWidgets.QPushButton('开始转写')
        self.btn_start.clicked.connect(self._start)
        self.btn_stop = QtWidgets.QPushButton('停止')
        self.btn_stop.clicked.connect(self._stop)
        self.btn_stop.setEnabled(False)
        h2.addWidget(self.btn_start)
        h2.addWidget(self.btn_stop)

        v.addWidget(box3)

        # 日志
        v.addWidget(QtWidgets.QLabel('运行日志:'))
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        v.addWidget(self.log_view, 2)
        return box

    def _build_center(self):
        box = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)

        v.addWidget(self._build_player())

        # 分段表
        head = QtWidgets.QLabel('转写分段 (双击/单击行 -> 播放该段; 直接编辑"文本"列即可修正):')
        v.addWidget(head)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['#', '开始', '结束', '文本 (可编辑)'])
        self.table.setColumnWidth(0, 40)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 90)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)

        # 【关键】开启自动换行
        self.table.setWordWrap(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.DoubleClicked)
        self.table.itemClicked.connect(self._on_seg_clicked)
        self.table.itemChanged.connect(self._on_seg_edited)

        # 【关键】设置多行编辑代理
        self._setup_multiline_editor()

        v.addWidget(self.table, 1)

        # 导出按钮行
        ex = QtWidgets.QHBoxLayout()
        b_srt = QtWidgets.QPushButton('导出 SRT')
        b_txt = QtWidgets.QPushButton('导出 TXT')
        b_json = QtWidgets.QPushButton('导出 JSON')
        b_import = QtWidgets.QPushButton('导入 SRT 校对')
        b_srt.clicked.connect(lambda: self._export('srt'))
        b_txt.clicked.connect(lambda: self._export('txt'))
        b_json.clicked.connect(lambda: self._export('json'))
        b_import.clicked.connect(self._import_srt)
        for b in (b_import, b_srt, b_txt, b_json):
            ex.addWidget(b)
        ex.addStretch(1)
        ex.addWidget(QtWidgets.QLabel('  循环本段:'))
        self.cb_loop = QtWidgets.QCheckBox()
        self.cb_loop.toggled.connect(self._toggle_loop)
        ex.addWidget(self.cb_loop)
        ex.addWidget(QtWidgets.QLabel('  选中即播:'))
        self.cb_click_play = QtWidgets.QCheckBox()
        self.cb_click_play.setChecked(True)
        ex.addWidget(self.cb_click_play)
        v.addLayout(ex)
        return box

    def _setup_multiline_editor(self):
        """为第3列（文本列）设置支持多行编辑的代理"""
        class MultiLineDelegate(QtWidgets.QStyledItemDelegate):
            def createEditor(self, parent, option, index):
                editor = QtWidgets.QPlainTextEdit(parent)
                editor.setMinimumHeight(60)
                return editor

            def setEditorData(self, editor, index):
                text = index.model().data(index, QtCore.Qt.EditRole)
                editor.setPlainText(text)

            def setModelData(self, editor, model, index):
                model.setData(index, editor.toPlainText(), QtCore.Qt.EditRole)

            def updateEditorGeometry(self, editor, option, index):
                rect = option.rect
                rect.setHeight(max(rect.height(), 60))
                editor.setGeometry(rect)

        delegate = MultiLineDelegate(self.table)
        self.table.setItemDelegateForColumn(3, delegate)

    def _build_player(self):
        grp = QtWidgets.QGroupBox('播放控制')
        g = QtWidgets.QGridLayout(grp)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(4)

        self.btn_play = QtWidgets.QPushButton('播放')
        self.btn_play.clicked.connect(self._toggle_play)
        self.btn_stop2 = QtWidgets.QPushButton('停止')
        self.btn_stop2.clicked.connect(self._toggle_stop)
        self.btn_back5 = QtWidgets.QPushButton('-5s')
        self.btn_back5.clicked.connect(lambda: self._nudge(-5000))
        self.btn_fwd5 = QtWidgets.QPushButton('+5s')
        self.btn_fwd5.clicked.connect(lambda: self._nudge(5000))
        self.slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderMoved.connect(lambda ms: self.player.seek(ms))
        self.time_lbl = QtWidgets.QLabel('00:00.0 / 00:00.0')
        self.time_lbl.setMinimumWidth(120)

        for w in (self.btn_play, self.btn_stop2, self.btn_back5,
                  self.btn_fwd5, self.slider, self.time_lbl):
            w.setMaximumHeight(28)
        g.addWidget(self.btn_play, 0, 0)
        g.addWidget(self.btn_stop2, 0, 1)
        g.addWidget(self.btn_back5, 0, 2)
        g.addWidget(self.btn_fwd5, 0, 3)
        g.addWidget(self.slider, 1, 0, 1, 3)
        g.addWidget(self.time_lbl, 1, 3, 1, 1)

        if not HAS_MEDIA:
            self.btn_play.setEnabled(False)
            self.btn_stop2.setEnabled(False)
            self.slider.setEnabled(False)
            grp.setTitle('音频播放 (QtMultimedia 未安装, 仅转写与编辑可用)')
        return grp

    # ---------------------------------------------------- 事件过滤 (拖放音频)
    def eventFilter(self, obj, event):
        if obj is self.files and event.type() in (
                QtCore.QEvent.DragEnter, QtCore.QEvent.Drop):
            if event.mimeData().hasUrls():
                if event.type() == QtCore.QEvent.DragEnter:
                    event.acceptProposedAction()
                    return True
                if event.type() == QtCore.QEvent.Drop:
                    for u in event.mimeData().urls():
                        p = u.toLocalFile()
                        if p and p.lower().endswith(AUDIO_EXT):
                            self._add_file(p)
                    event.acceptProposedAction()
                    return True
        return super(Studio, self).eventFilter(obj, event)

    # ---------------------------------------------------- 音频队列
    def _add_audio(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, '选择音频文件', '', '音频 (' + ' '.join('*' + e for e in AUDIO_EXT) + ');;所有文件 (*)')
        for p in paths:
            self._add_file(p.replace('/', os.sep))

    def _add_file(self, p):
        if not os.path.isfile(p):
            return
        for i in range(self.files.count()):
            if self.files.item(i).data(QtCore.Qt.UserRole) == p:
                return
        it = QtWidgets.QListWidgetItem(os.path.basename(p))
        it.setData(QtCore.Qt.UserRole, p)
        it.setToolTip(p)
        self.files.addItem(it)

    def _remove_selected(self):
        it = self.files.currentItem()
        if it is not None:
            self.files.takeItem(self.files.row(it))
        self.play_path = None
        self.current_audio = None

    def _clear(self):
        self.files.clear()
        self.play_path = None
        self.current_audio = None
        self.player.stop()
        self._reset_segments()

    def _on_file_selected(self, it):
        p = it.data(QtCore.Qt.UserRole)
        if p and os.path.isfile(p):
            self.current_audio = p
            self._load_player(p)
            self.statusBar().showMessage('已选中音频: ' + p)

    def _vad_changed(self, text):
        if text == "disable":
            self.btn_options.setEnabled(False)
        else:
            self.btn_options.setEnabled(True)

    def _options(self):
        dialog = OptionsDialog()
        if dialog.exec_() == QtWidgets.QDialog.Accepted:
            self.custom_args.setText(dialog.get_options())
        return

    # ---------------------------------------------------- 播放器接线
    def _load_player(self, path):
        self.play_path = path
        if self.player.available:
            self.player.load(path)

    def _toggle_play(self):
        if not self.player.available:
            QtWidgets.QMessageBox.information(
                self, APP_TITLE, '当前环境未安装 QtMultimedia, 无法播放。\n'
                '转写与文本修正功能不受影响。')
            return
        if not self.play_path:
            QtWidgets.QMessageBox.information(
                self, APP_TITLE, '尚未选择音频文件。\n'
                '请先选择待播放文件。')
            return
        st = self.player.state()
        if st == QMediaPlayer.PlayingState:
            self.player.pause()
            self.btn_play.setText('播放')
        else:
            self.player.resume()
            self.btn_play.setText('暂停')

    def _toggle_stop(self):
        self.player.stop()
        self.btn_play.setText('播放')
        self.player.seek(0)

    def _nudge(self, delta_ms):
        if not self.player.available:
            return
        cur = self.player.position()
        self.player.seek(max(0, cur + delta_ms))

    def _on_seg_clicked(self, item):
        if not self.cb_click_play.isChecked():
            return
        if item.column() == 3:
            return
        self._play_segment(item.row())

    def _on_seg_edited(self, item):
        if item.column() == 3:
            row = item.row()
            if 0 <= row < len(self.segments):
                self.segments[row]['text'] = item.text()

    def _play_segment(self, row):
        if not (0 <= row < len(self.segments)):
            return
        seg = self.segments[row]
        self._rows_playing = row
        self.player.play(seg['start'], seg['end'])
        self.btn_play.setText('暂停')
        self._highlight(row)
        self.statusBar().showMessage(
            '播放第 %d 段: [%s -> %s]' % (
                row + 1, fmt_ms(seg['start']), fmt_ms(seg['end'])))

    def _toggle_loop(self, on):
        self.player.loop_seg = bool(on)
        if self._rows_playing >= 0:
            self._play_segment(self._rows_playing)

    def _highlight(self, row):
        HL_BG = QtGui.QColor(210, 232, 255)
        for r in (self._hl_row, row):
            if r is None or r < 0 or r >= self.table.rowCount():
                continue
            for c in range(self.table.columnCount()):
                it = self.table.item(r, c)
                if it is None:
                    continue
                f = it.font()
                f.setBold(r == row)
                it.setFont(f)
                it.setBackground(HL_BG if (r == row) else QtGui.QBrush())
        self._hl_row = row

    # ---------------------------------------------------- 播放联动高亮
    def _on_position(self, pos):
        self.slider.setValue(pos)
        dur = self.slider.maximum()
        self.time_lbl.setText('%s / %s' % (fmt_ms(pos), fmt_ms(dur)))
        if not self.segments:
            return
        if self.player.media.state() != QMediaPlayer.PlayingState:
            return

        row = -1
        for i, seg in enumerate(self.segments):
            if seg['start'] <= pos <= max(seg['start'], seg['end']):
                row = i
                break
        if row >= 0 and row != self._rows_playing:
            self._rows_playing = row
            self._highlight(row)
            item = self.table.item(row, 0)
            if item:
                self.table.scrollToItem(item)

    # ---------------------------------------------------- 开始/停止转写
    def _start(self):
        if self.worker is not None:
            return
        if self.files.count() == 0:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, '请先添加音频文件。')
            return
        it = self.files.currentItem() or self.files.item(0)
        audio = it.data(QtCore.Qt.UserRole)
        self.current_audio = audio
        self._load_player(audio)
        # 清空旧分段
        self._reset_segments()
        # 【修改】每次转写重置 SRT 流式解析器
        self._srt_parser = SrtStreamParser()

        exe = self._resolve_exe()
        if not exe:
            QtWidgets.QMessageBox.warning(
                self, APP_TITLE, '未找到 crispasr 程序, 请指定路径。')
            return
        out_srt = self._out_path(audio, '.srt')
        args = self._collect_args(audio, out_srt)
        self._log('命令行: ' + ' '.join([os.path.basename(exe)] + args))
        self.thread = QtCore.QThread()
        self.worker = Worker(exe, args, os.path.dirname(exe) or None)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.line.connect(self._on_line)
        self.worker.log.connect(self._log)
        self.worker.finished.connect(self._on_finished)
        self.thread.start()
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.files.setEnabled(False)
        self.statusBar().showMessage('转写中: ' + os.path.basename(audio))

    def _stop(self):
        if self.worker is not None:
            self.worker.stop()
        self._log('[已请求停止]')

    def _collect_args(self, audio, out_srt):
        # 关键: -osrt 写文件, --flush-after 1 让每段实时刷 stdout 供流式解析。
        a = []
        a += ['-f', audio]
        a += ['-osrt', '-otxt']
        a += ['--flush-after', '1']

        mdl = self.model.text().strip()
        if mdl:
            a += ['-m', mdl]
        lang = self.lang.currentText()
        if lang != 'auto':
            a += ['-l', lang]
        if self.backend.currentText() != 'auto':
            a += ['--gpu-backend', self.backend.currentText()]

        nt = self.nthreads.currentText()
        if nt != '4':
            a += ['-t', nt]

        vm = self.vad_model.currentText().strip()
        if vm != 'disable':
            a += ['--vad', '--vad-model', vm]

        pt = self.prompt.text().strip()
        if vm != '':
            a += ['--prompt', pt]

        ca = self.custom_args.text().strip()
        if ca != '':
            try:
                custom_args_list = shlex.split(ca)
                a.extend(custom_args_list)
            except ValueError as e:
                self._log(f"警告: 自定义参数格式错误: {e}")

        return a

    # ---------------------------------------------------- 接收 stdout 行
    def _on_line(self, line):
        # 【修改】同时兼容两种 crispasr 输出:
        #   (A) 单行带方括号时间戳: [00:00:00.000 --> 00:00:11.000] 文本
        #   (B) 标准 SRT 块: 序号行 / 时间行 / 文本行 / 空行
        self._log(line)

        # 通道 A: 单行格式
        m = LOG_SRT.match(line)
        if m:
            start = (int(m.group(1)) * 3600000 + int(m.group(2)) * 60000
                     + int(m.group(3)) * 1000
                     + int(m.group(4).ljust(3, '0')[:3]))
            end = (int(m.group(5)) * 3600000 + int(m.group(6)) * 60000
                   + int(m.group(7)) * 1000
                   + int(m.group(8).ljust(3, '0')[:3]))
            text = (m.group(9) or '').strip()
            if text:
                self._append_segment({
                    'start': start,
                    'end': end,
                    'text': text,
                    'idx': self.table.rowCount(),
                })
            return

        # 通道 B: 标准 SRT 块, 喂给常驻流式解析器
        for seg in self._srt_parser.feed(line):
            self._append_segment({
                'start': seg['start'],
                'end': seg['end'],
                'text': seg['text'],
                'idx': self.table.rowCount(),
            })

    def _append_segment(self, seg):
        self.segments.append(seg)
        row = self.table.rowCount()
        self.table.insertRow(row)
        it0 = QtWidgets.QTableWidgetItem(str(row + 1))
        it0.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)
        it1 = QtWidgets.QTableWidgetItem(fmt_ms(seg['start']))
        it1.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)
        it2 = QtWidgets.QTableWidgetItem(fmt_ms(seg['end']))
        it2.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)
        it3 = QtWidgets.QTableWidgetItem(seg['text'])
        it3.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable |
                     QtCore.Qt.ItemIsEditable)
        it3.setTextAlignment(QtCore.Qt.AlignTop | QtCore.Qt.AlignLeft)

        for c, it in enumerate((it0, it1, it2, it3)):
            self.table.setItem(row, c, it)

        self.table.resizeRowsToContents()

        st = self.player.state()
        current_item = self.table.currentItem()
        is_editing = current_item and (current_item.flags() & QtCore.Qt.ItemIsEditable)

        if st != QMediaPlayer.PlayingState and not is_editing:
            self.table.scrollToBottom()

    def _on_finished(self, code):
        # 【修改】收尾: 处理末尾无空行的最后一段(标准 SRT 块通道)。
        for seg in self._srt_parser.finish():
            self._append_segment({
                'start': seg['start'],
                'end': seg['end'],
                'text': seg['text'],
                'idx': self.table.rowCount(),
            })
        self._log('[转写结束, 退出码 %d, 共 %d 段]' % (code, len(self.segments)))

        self._cleanup_thread()
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.files.setEnabled(True)
        if self.segments:
            self.statusBar().showMessage(
                '转写完成: %d 段。可直接编辑"文本"列修正, 点行回放。' % len(self.segments))

    def _cleanup_thread(self):
        if self.thread is not None:
            self.thread.quit()
            self.thread.wait(2000)
        self.worker = None
        self.thread = None

    def _reset_segments(self):
        self.segments = []
        self.table.setRowCount(0)
        self._rows_playing = -1
        self._hl_row = -1

    # ---------------------------------------------------- 导入已有 SRT 校对
    def _import_srt(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, '导入 SRT', '', 'SRT (*.srt);;所有文件 (*)')
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = f.read()
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, '读取失败: ' + str(exc))
            return
        p = SrtStreamParser()
        segs = p.feed_all(data) + p.finish()
        if not segs:
            QtWidgets.QMessageBox.information(self, APP_TITLE, '未在文件中解析到 SRT 分段。')
            return
        self._reset_segments()
        for s in segs:
            self._append_segment(s)
        self.statusBar().showMessage('已导入 %d 段 (来自 %s)。' % (len(segs), os.path.basename(path)))

    # ---------------------------------------------------- 导出
    def _export(self, kind):
        if not self.segments:
            QtWidgets.QMessageBox.information(self, APP_TITLE, '暂无分段可导出。')
            return
        base = self.current_audio or os.getcwd()
        stem = os.path.splitext(base)[0]
        rows = self._read_rows()
        if kind == 'srt':
            out = stem + '.corrected.srt'
            lines = []
            for i, r in enumerate(rows):
                lines.append(str(i + 1))
                lines.append('%s --> %s' % (srt_time(r['start']), srt_time(r['end'])))
                lines.append(r['text'])
                lines.append('')
            text = '\n'.join(lines)
        elif kind == 'txt':
            out = stem + '.corrected.txt'
            text = '\n'.join(r['text'] for r in rows)
        else:
            out = stem + '.corrected.json'
            payload = [{'start': r['start'], 'end': r['end'], 'text': r['text']}
                       for r in rows]
            text = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            with open(out, 'w', encoding='utf-8') as f:
                f.write(text)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, '导出失败: ' + str(exc))
            return
        self._log('[已导出] ' + out)
        QtWidgets.QMessageBox.information(self, APP_TITLE, '已导出:\n' + out)

    def _read_rows(self):
        rows = []
        for i in range(self.table.rowCount()):
            st = self.table.item(i, 1).text()
            en = self.table.item(i, 2).text()
            tx = self.table.item(i, 3).text()
            rows.append({'start': parse_ms(st), 'end': parse_ms(en), 'text': tx})
        return rows

    # ---------------------------------------------------- 工具
    def _resolve_exe(self):
        v = APP_EXE
        if os.path.isfile(v):
            return v
        for d in os.environ.get('PATH', '').split(os.pathsep):
            cand = os.path.join(d, v)
            if os.path.isfile(cand):
                return cand
            if os.name == 'nt' and os.path.isfile(cand + '.exe'):
                return cand + '.exe'
        return v if v.endswith('.exe') else None

    def _out_path(self, audio, ext):
        stem = os.path.splitext(audio)[0]
        return stem + ext if ext == '.srt' else stem + '.studio' + ext

    def _log(self, msg):
        self.log_view.appendPlainText('[%s] %s' % (time.strftime('%H:%M:%S'), msg))

    # ---------------------------------------------------- 配置持久化
    def _settings_path(self):
        d = os.getcwd()
        return os.path.join(d, SETTINGS_NAME)

    def _save_settings(self):
        data = {
            'model': self.model.text(),
            'lang': self.lang.currentText(),
            'backend': self.backend.currentText(),
            'nthreads': self.nthreads.currentText(),
            'vad_model': self.vad_model.currentText(),
            'custom_args': self.custom_args.text(),
            'loop': self.cb_loop.isChecked(),
            'click_play': self.cb_click_play.isChecked(),
        }
        try:
            with open(self._settings_path(), 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _restore_settings(self):
        p = self._settings_path()
        if not os.path.isfile(p):
            return
        try:
            with open(p, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return
        self.model.setText(data.get('model', ''))
        self.lang.setCurrentText(data.get('lang', self.lang.currentText()))
        self.backend.setCurrentText(data.get('backend', self.backend.currentText()))
        self.nthreads.setCurrentText(data.get('nthreads', self.nthreads.currentText()))
        self.custom_args.setText(data.get('custom_args', ''))
        self.vad_model.setCurrentText(data.get('vad_model', 'disable'))

        self.cb_loop.setChecked(bool(data.get('loop', False)))
        self.cb_click_play.setChecked(bool(data.get('click_play', True)))

    def closeEvent(self, event):
        self._closing = True
        self._save_settings()
        if self.player.available and self.player.media is not None:
            try:
                self.player.media.stop()
            except Exception:
                pass
        if self.worker is not None:
            self.worker.stop()
        if self.thread is not None:
            self.thread.quit()
            self.thread.wait(3000)

        for f in self._temp_files:
            try:
                if os.path.exists(f):
                    os.remove(f)
            except Exception:
                pass

        event.accept()


# ---------------------------------------------------------------- 时间格式化
def fmt_ms(ms):
    ms = max(0, int(ms))
    total_s = ms // 1000
    h = total_s // 3600
    m = (total_s % 3600) // 60
    s = total_s % 60
    frac = ms % 1000
    if h:
        return '%d:%02d:%02d.%03d' % (h, m, s, frac)
    return '%02d:%02d.%03d' % (m, s, frac)


def srt_time(ms):
    ms = max(0, int(ms))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    frac = ms % 1000
    return '%02d:%02d:%02d,%03d' % (h, m, s, frac)


def parse_ms(text):
    # 解析 '00:12.3' / '1:02:03.4' / 'HH:MM:SS,mmm' -> ms
    t = text.strip()
    if not t:
        return 0
    try:
        if ':' in t:
            parts = t.split(':')
            if len(parts) == 3:
                h, m, rest = parts
            else:
                h = '0'
                m, rest = parts
            if '.' in rest:
                s, fr = rest.split('.')
            elif ',' in rest:
                s, fr = rest.split(',')
            else:
                s, fr = rest, '0'
            frac = int((fr + '000')[:3])
            return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + frac
        return int(float(t) * 1000)
    except Exception:
        return 0


def main():
    if hasattr(QtCore.Qt, 'AA_EnableHighDpiScaling'):
        QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling, True)
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName('CrispASRStudio')
    w = Studio()
    w.show()
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
