#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件批量改名工具

图形界面：选文件夹 → 填前缀 / 起始编号 / 排序 → 预览 → 执行改名。

约定：
  - 只改当前文件夹这一层，不进子文件夹
  - 扩展名原样保留
  - 隐藏文件、系统文件跳过（预览底部会写忽略了多少个）
  - 目标名冲突时停下来问：跳过该文件 / 自动加序号 / 整体向后顺延
  - 每次改名写一条日志，可以撤销上一次改名
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

APP_TITLE = "文件批量改名"
HISTORY_FILE = Path(__file__).resolve().parent / "history" / "rename_history.jsonl"
INVALID_CHARS = set('<>:"/\\|?*')


# --------------------------------------------------------------------------
# 纯逻辑部分（不依赖界面，方便单独测试）
# --------------------------------------------------------------------------


@dataclass
class PlanItem:
    path: Path
    old_name: str
    new_name: str
    status: str = "rename"  # rename / same / skip / conflict
    conflict: str = ""
    number: int | None = None


def natural_key(text: str):
    """自然排序：IMG_2 排在 IMG_10 前面。"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def is_hidden(path: Path) -> bool:
    """文件是否带隐藏/系统属性。"""
    try:
        st = path.stat()
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    mask = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0) | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0)
    return bool(attrs & mask)


def scan_folder(folder: Path) -> tuple[list[Path], int]:
    """返回（文件夹里的普通文件列表, 被忽略的隐藏/系统文件数）。不递归。"""
    files: list[Path] = []
    ignored = 0
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return [], 0
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        p = Path(entry.path)
        if p.name.startswith(".__fr_"):
            ignored += 1  # 上次改到一半留下的临时文件，别再卷进改名
            continue
        if is_hidden(p):
            ignored += 1
            continue
        files.append(p)
    return files, ignored


def validate_prefix(prefix: str) -> str:
    p = prefix.strip()
    if any(ch in INVALID_CHARS for ch in p):
        return "前缀里有 Windows 文件名不允许的字符（< > : \" / \\ | ? *）"
    if p.endswith("."):
        return "前缀不能以英文句点结尾"
    return ""


def make_new_name(prefix: str, number: int, width: int, ext: str) -> str:
    p = prefix.strip()
    body = f"{number:0{width}d}"
    if not p:
        return body + ext
    if p.endswith(("_", "-", " ")):
        return f"{p}{body}{ext}"
    return f"{p}_{body}{ext}"


def build_plan(
    folder: Path,
    files: list[Path],
    prefix: str,
    start: int,
    order: str,
    skip_names: set[str] | None = None,
    overrides: dict[str, int] | None = None,
    shift: int = 0,
) -> list[PlanItem]:
    """按规则生成改名计划，并标出冲突。

    skip_names   : 本次不改名的旧文件名（保留原名，不占编号）
    overrides    : 旧文件名 -> 指定编号（“自动加序号”用）
    shift        : 所有编号统一后移几位（“整体顺延”用）
    """
    skip_names = skip_names or set()
    overrides = overrides or {}

    if order == "mtime":
        ordered = sorted(files, key=lambda p: (p.stat().st_mtime, natural_key(p.name)))
    else:
        ordered = sorted(files, key=lambda p: natural_key(p.name))

    active = [p for p in ordered if p.name not in skip_names]
    numbers: dict[str, int] = {}
    for i, p in enumerate(active):
        n = start + i + shift
        if p.name in overrides:
            n = max(0, int(overrides[p.name]))
        numbers[p.name] = n

    width = 3
    if numbers:
        width = max(3, len(str(max(numbers.values()))))

    plan: list[PlanItem] = []
    for p in ordered:
        if p.name in skip_names:
            plan.append(PlanItem(p, p.name, p.name, "skip", "跳过，不改名"))
            continue
        n = numbers[p.name]
        new_name = make_new_name(prefix, n, width, p.suffix)
        if new_name == p.name:
            plan.append(PlanItem(p, p.name, new_name, "same", "", n))
        else:
            plan.append(PlanItem(p, p.name, new_name, "rename", "", n))

    try:
        existing = {e.name.lower() for e in os.scandir(folder)}
    except OSError:
        existing = {p.name.lower() for p in files}

    renaming = [it for it in plan if it.status == "rename"]

    # 1) 本批目标名彼此重复
    seen: dict[str, list[PlanItem]] = {}
    for it in renaming:
        seen.setdefault(it.new_name.lower(), []).append(it)
    for group in seen.values():
        if len(group) > 1:
            for it in group:
                it.status = "conflict"
                it.conflict = "和其他文件的新名字重复"

    # 2) 目标名在磁盘上已存在，且占着这个名字的文件不是本批要改走的
    moving_away = {it.old_name.lower() for it in renaming}
    for it in renaming:
        if it.status == "conflict":
            continue
        low = it.new_name.lower()
        if low == it.old_name.lower():
            continue  # 只是大小写变了，两阶段改名能处理
        if low in existing and low not in moving_away:
            it.status = "conflict"
            it.conflict = "目标文件已存在"
    return plan


def _temp_name(folder: Path, tag: str, index: int) -> Path:
    return folder / f".__fr_{tag}_{index}_{uuid.uuid4().hex[:8]}__"


def execute_renames(plan: list[PlanItem]) -> tuple[int, str]:
    """执行改名。两阶段：先统一改到临时名，再改成目标名，避免互相覆盖。

    返回（成功个数, 错误信息）。失败时会尽量还原。
    """
    todo = [it for it in plan if it.status == "rename"]
    if not todo:
        return 0, ""
    temps: list[tuple[PlanItem, Path]] = []
    placed: list[tuple[PlanItem, Path, Path]] = []
    try:
        for i, it in enumerate(todo):
            tmp = _temp_name(it.path.parent, "tmp", i)
            os.rename(it.path, tmp)
            temps.append((it, tmp))
        for it, tmp in temps:
            target = it.path.parent / it.new_name
            os.rename(tmp, target)
            placed.append((it, tmp, target))
    except OSError as exc:
        rollback_err = ""
        for it, tmp, target in reversed(placed):
            try:
                if target.exists() and not tmp.exists():
                    os.rename(target, tmp)
            except OSError as e2:
                rollback_err = rollback_err or str(e2)
        for it, tmp in reversed(temps):
            try:
                if tmp.exists() and not it.path.exists():
                    os.rename(tmp, it.path)
            except OSError as e2:
                rollback_err = rollback_err or str(e2)
        msg = f"改名失败：{exc}"
        if rollback_err:
            msg += f"\n还原时也出了问题：{rollback_err}"
        return 0, msg
    return len(placed), ""


# --------------------------------------------------------------------------
# 日志 / 撤销
# --------------------------------------------------------------------------


def read_history() -> list[dict]:
    if not HISTORY_FILE.exists():
        return []
    out: list[dict] = []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("pairs"):
                    out.append(obj)
    except OSError:
        return []
    return out


def write_history(entries: list[dict]) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY_FILE.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, HISTORY_FILE)


def append_history(entry: dict) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def undo_last_rename() -> tuple[int, str]:
    """把最近一次改名按日志改回去。任何一项不满足条件就整体不动。"""
    entries = read_history()
    if not entries:
        return 0, "没有可撤销的记录。"
    last = entries[-1]
    folder = Path(last.get("folder", ""))
    pairs = last.get("pairs", [])
    if not folder.is_dir():
        return 0, f"无法撤销：文件夹不存在。\n{folder}"
    if not pairs:
        return 0, "无法撤销：日志里没有文件对。"

    for old, new in pairs:
        new_p, old_p = folder / new, folder / old
        if not new_p.exists():
            return 0, f"无法撤销：「{new}」已经不在了。"
        if old.lower() != new.lower() and old_p.exists():
            return 0, f"无法撤销：「{old}」这个名字已经被占用。"

    temps: list[tuple[str, str, Path]] = []
    try:
        for i, (old, new) in enumerate(pairs):
            tmp = _temp_name(folder, "undo", i)
            os.rename(folder / new, tmp)
            temps.append((old, new, tmp))
        for old, new, tmp in temps:
            os.rename(tmp, folder / old)
    except OSError as exc:
        for old, new, tmp in reversed(temps):
            try:
                if tmp.exists():
                    os.rename(tmp, folder / new)
                elif (folder / old).exists() and not (folder / new).exists():
                    os.rename(folder / old, folder / new)
            except OSError:
                pass
        return 0, f"撤销失败：{exc}"

    write_history(entries[:-1])
    return len(pairs), ""


# --------------------------------------------------------------------------
# 界面
# --------------------------------------------------------------------------

QSS = """
QWidget { background: #151920; color: #E6EAF2; font: 12px 'Microsoft YaHei UI'; }
QLabel { background: transparent; }
QLabel#path { color: #A9B4C4; }
QLabel#hint { color: #8590A3; }
QPushButton { background: #232A36; border: 1px solid #333C4D; border-radius: 8px;
              padding: 7px 14px; color: #E6EAF2; font: 600 12px 'Microsoft YaHei UI'; }
QPushButton:hover { background: #2C3545; }
QPushButton:pressed { background: #394456; }
QPushButton:disabled { color: #5D6575; background: #1B212B; border-color: #262D3A; }
QPushButton#primary { background: #3A7BFF; border-color: #5C93FF; color: #FFFFFF; }
QPushButton#primary:hover { background: #4C8AFF; }
QPushButton#primary:pressed { background: #2F6BE0; }
QLineEdit, QSpinBox, QComboBox { background: #1D232E; border: 1px solid #2E3645;
              border-radius: 6px; padding: 6px 8px; color: #E6EAF2; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: #4C8DFF; }
QComboBox QAbstractItemView { background: #1D232E; color: #E6EAF2;
              selection-background-color: #2C3A52; border: 1px solid #2E3645; }
QTableWidget { background: #161B23; border: 1px solid #29303D; border-radius: 8px;
              gridline-color: #222935; alternate-background-color: #191F28; }
QHeaderView::section { background: #1B212B; color: #9AA4B5; border: none;
              border-bottom: 1px solid #29303D; padding: 7px 8px; font-weight: 600; }
QTableWidget::item { padding: 6px 8px; }
QTableWidget::item:selected { background: #263247; }
QMessageBox { background: #1A2029; }
QMessageBox QLabel { color: #E6EAF2; }
"""


class FileRenameWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(860, 620)
        self.folder: Path | None = None
        self.files: list[Path] = []
        self.ignored = 0
        self.plan: list[PlanItem] = []
        self._skip_names: set[str] = set()
        self._overrides: dict[str, int] = {}
        self._shift = 0
        self._unchecked: set[str] = set()  # 用户手动取消勾选的文件（不参与改名）
        self._build_ui()
        self._refresh_undo_button()

    # -- 搭建界面 --------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        row1 = QHBoxLayout()
        self.btn_folder = QPushButton("选择文件夹")
        self.btn_folder.clicked.connect(self.choose_folder)
        self.lbl_folder = QLabel("还没有选文件夹")
        self.lbl_folder.setObjectName("path")
        self.lbl_folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row1.addWidget(self.btn_folder)
        row1.addWidget(self.lbl_folder, 1)
        root.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.ed_prefix = QLineEdit()
        self.ed_prefix.setPlaceholderText("留空 = 只用编号，如 001.jpg")
        self.sp_start = QSpinBox()
        self.sp_start.setRange(0, 999999)
        self.sp_start.setValue(1)
        self.cb_order = QComboBox()
        self.cb_order.addItems(["文件名", "修改时间"])
        row2.addWidget(QLabel("前缀"))
        row2.addWidget(self.ed_prefix, 1)
        row2.addSpacing(6)
        row2.addWidget(QLabel("起始编号"))
        row2.addWidget(self.sp_start)
        row2.addSpacing(6)
        row2.addWidget(QLabel("排序"))
        row2.addWidget(self.cb_order)
        root.addLayout(row2)

        self.lbl_example = QLabel("示例：旅行照片_001.jpg")
        self.lbl_example.setObjectName("hint")
        root.addWidget(self.lbl_example)

        select_row = QHBoxLayout()
        select_row.setSpacing(8)
        self.btn_select_all = QPushButton("全选")
        self.btn_select_none = QPushButton("全不选")
        for b in (self.btn_select_all, self.btn_select_none):
            b.setFixedHeight(26)
            select_row.addWidget(b)
        select_row.addWidget(QLabel("取消勾选的文件不参与改名"))
        select_row.addStretch(1)
        root.addLayout(select_row)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["选", "旧文件名", "新文件名", "状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.table, 1)

        self.lbl_status = QLabel("先选一个文件夹")
        self.lbl_status.setObjectName("hint")

        row3 = QHBoxLayout()
        row3.addWidget(self.lbl_status, 1)
        self.btn_preview = QPushButton("预览")
        self.btn_apply = QPushButton("执行改名")
        self.btn_apply.setObjectName("primary")
        self.btn_undo = QPushButton("撤销上次改名")
        for b in (self.btn_preview, self.btn_apply, self.btn_undo):
            b.setMinimumWidth(96)
        row3.addWidget(self.btn_preview)
        row3.addWidget(self.btn_apply)
        row3.addWidget(self.btn_undo)
        root.addLayout(row3)

        self.btn_preview.clicked.connect(lambda: self.refresh_preview(keep_resolution=True))
        self.btn_apply.clicked.connect(self.on_apply)
        self.btn_undo.clicked.connect(self.on_undo)
        self.btn_select_all.clicked.connect(self.select_all)
        self.btn_select_none.clicked.connect(self.select_none)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(150)
        self._debounce.timeout.connect(lambda: self.refresh_preview(keep_resolution=False))
        self.ed_prefix.textChanged.connect(self._on_rule_changed)
        self.sp_start.valueChanged.connect(self._on_rule_changed)
        self.cb_order.currentIndexChanged.connect(self._on_rule_changed)

    def _on_rule_changed(self, *_args) -> None:
        self._debounce.start()

    # -- 状态 ------------------------------------------------------------
    def _order_value(self) -> str:
        return "mtime" if self.cb_order.currentIndex() == 1 else "name"

    def choose_folder(self) -> None:
        start_dir = str(self.folder) if self.folder else str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择文件夹", start_dir)
        if not chosen:
            return
        self.folder = Path(chosen)
        self.lbl_folder.setText(str(self.folder))
        self.lbl_folder.setToolTip(str(self.folder))
        self._skip_names.clear()
        self._overrides.clear()
        self._shift = 0
        self._unchecked.clear()
        self.refresh_preview()

    def refresh_preview(self, keep_resolution: bool = False) -> None:
        if not self.folder or not self.folder.is_dir():
            self.plan = []
            self.table.setRowCount(0)
            self.lbl_status.setText("先选一个文件夹")
            return
        if not keep_resolution:
            self._skip_names.clear()
            self._overrides.clear()
            self._shift = 0

        self.files, self.ignored = scan_folder(self.folder)
        self._unchecked &= {p.name for p in self.files}
        prefix = self.ed_prefix.text()
        err = validate_prefix(prefix)
        self._update_example()
        if err:
            self.plan = []
            self.table.setRowCount(0)
            self.lbl_status.setText(err)
            self.btn_apply.setEnabled(False)
            return
        self.btn_apply.setEnabled(True)

        self.plan = build_plan(
            self.folder, self.files, prefix, self.sp_start.value(),
            self._order_value(), self._skip_names | self._unchecked,
            self._overrides, self._shift,
        )
        self._populate_table()

        rename_n = sum(1 for it in self.plan if it.status == "rename")
        conflict_n = sum(1 for it in self.plan if it.status == "conflict")
        same_n = sum(1 for it in self.plan if it.status == "same")
        skip_n = sum(1 for it in self.plan if it.status == "skip")
        parts = [f"共 {len(self.plan)} 个文件", f"{rename_n} 个将改名"]
        if same_n:
            parts.append(f"{same_n} 个不变")
        if skip_n:
            parts.append(f"{skip_n} 个跳过")
        if self._unchecked:
            parts.append(f"未勾选 {len(self._unchecked)} 个")
        if conflict_n:
            parts.append(f"{conflict_n} 个冲突")
        if self.ignored:
            parts.append(f"已忽略 {self.ignored} 个隐藏/系统文件")
        self.lbl_status.setText(" · ".join(parts))

    def _update_example(self) -> None:
        prefix = self.ed_prefix.text().strip()
        start = max(0, self.sp_start.value() + self._shift)
        width = max(3, len(str(start)))
        self.lbl_example.setText(f"示例：{make_new_name(prefix, start, width, '.jpg')}")

    def _populate_table(self) -> None:
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(self.plan))
            for r, it in enumerate(self.plan):
                status_text = {
                    "rename": "将改名",
                    "same": "不变",
                    "skip": "跳过",
                    "conflict": f"冲突：{it.conflict}",
                }[it.status]
                chk = QTableWidgetItem()
                chk.setFlags(
                    Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                )
                chk.setCheckState(
                    Qt.CheckState.Unchecked if it.old_name in self._unchecked
                    else Qt.CheckState.Checked
                )
                cells = [
                    chk,
                    QTableWidgetItem(it.old_name),
                    QTableWidgetItem(it.new_name),
                    QTableWidgetItem(status_text),
                ]
                if it.status == "conflict":
                    for c in cells:
                        c.setBackground(QColor(90, 32, 40))
                        c.setForeground(QColor(255, 170, 170))
                elif it.status in ("same", "skip"):
                    for c in cells:
                        c.setForeground(QColor(120, 130, 148))
                for col, cell in enumerate(cells):
                    self.table.setItem(r, col, cell)
        finally:
            self.table.blockSignals(False)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 0:
            return
        row = item.row()
        if row < 0 or row >= len(self.plan):
            return
        old_name = self.plan[row].old_name
        if item.checkState() == Qt.CheckState.Checked:
            self._unchecked.discard(old_name)
        else:
            self._unchecked.add(old_name)
        self.refresh_preview(keep_resolution=True)

    def select_all(self) -> None:
        if not self.folder:
            return
        self._unchecked.clear()
        self.refresh_preview(keep_resolution=True)

    def select_none(self) -> None:
        if not self.folder:
            return
        self._unchecked = {p.name for p in self.files}
        self.refresh_preview(keep_resolution=True)

    # -- 冲突处理 --------------------------------------------------------
    def _ask_conflict(self, it: PlanItem, total: int, _plan: list[PlanItem]) -> str | None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("目标文件名冲突")
        box.setText(f"「{it.old_name}」想改成「{it.new_name}」，但{it.conflict}。")
        box.setInformativeText(f"现在共有 {total} 个冲突。怎么处理？（选完之前不会改任何文件）")
        b_skip = box.addButton("跳过该文件", QMessageBox.ButtonRole.ActionRole)
        b_next = box.addButton("自动加序号", QMessageBox.ButtonRole.ActionRole)
        b_shift = box.addButton("整体向后顺延", QMessageBox.ButtonRole.ActionRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        b_skip.setToolTip("这个文件保持原名，其他文件按原计划改")
        b_next.setToolTip("给这个文件找下一个没被占用的编号")
        b_shift.setToolTip("从这个编号开始，所有文件编号往后挪一位")
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_skip:
            return "skip"
        if clicked is b_next:
            return "next"
        if clicked is b_shift:
            return "shift"
        return None

    def _next_free_number(self, it: PlanItem, plan: list[PlanItem], prefix: str) -> int | None:
        ext = it.path.suffix
        try:
            existing = {e.name.lower() for e in os.scandir(self.folder)}
        except OSError:
            existing = set()
        used = {p.new_name.lower() for p in plan if p is not it}
        used |= existing
        base = it.number or 0
        for n in range(base + 1, base + 50001):
            width = max(3, len(str(n)))
            if make_new_name(prefix, n, width, ext).lower() not in used:
                return n
        return None

    def _resolve_conflicts(self) -> list[PlanItem] | None:
        prefix = self.ed_prefix.text()
        start = self.sp_start.value()
        order = self._order_value()
        for _ in range(200):
            plan = build_plan(
                self.folder, self.files, prefix, start, order,
                self._skip_names | self._unchecked, self._overrides, self._shift,
            )
            conflicts = [it for it in plan if it.status == "conflict"]
            if not conflicts:
                return plan
            it = conflicts[0]
            choice = self._ask_conflict(it, len(conflicts), plan)
            if choice is None:
                return None
            if choice == "skip":
                self._skip_names.add(it.old_name)
            elif choice == "next":
                num = self._next_free_number(it, plan, prefix)
                if num is None:
                    QMessageBox.information(self, "找不到空号", "向后找了很多号都被占用了，已停止。")
                    return None
                self._overrides[it.old_name] = num
            elif choice == "shift":
                self._shift += 1
        QMessageBox.information(self, "冲突太多", "处理了很多次仍然有冲突，已停止，没有改任何文件。")
        return None

    # -- 执行 / 撤销 -----------------------------------------------------
    def on_apply(self) -> None:
        if not self.folder or not self.folder.is_dir():
            QMessageBox.information(self, "提示", "先选一个文件夹。")
            return
        err = validate_prefix(self.ed_prefix.text())
        if err:
            QMessageBox.warning(self, "前缀不合法", err)
            return
        self.files, self.ignored = scan_folder(self.folder)
        plan = self._resolve_conflicts()
        if plan is None:
            self.refresh_preview(keep_resolution=True)
            return
        self.plan = plan
        self._populate_table()
        todo = [it for it in plan if it.status == "rename"]
        if not todo:
            QMessageBox.information(self, "无需改名", "没有需要改名的文件。")
            return

        done, error = execute_renames(plan)
        if error:
            QMessageBox.warning(self, "改名失败", error)
            self.refresh_preview()
            return

        entry = {
            "time": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "folder": str(self.folder),
            "pairs": [[it.old_name, it.new_name] for it in todo],
        }
        try:
            append_history(entry)
        except OSError as exc:
            QMessageBox.warning(
                self, "已改名但没写进日志",
                f"文件已经改好了，但日志写入失败：{exc}\n「撤销上次改名」可能用不了。",
            )
        self.refresh_preview()
        self._refresh_undo_button()
        QMessageBox.information(self, "完成", f"已改名 {done} 个文件。\n想反悔的话点「撤销上次改名」。")

    def on_undo(self) -> None:
        entries = read_history()
        if not entries:
            QMessageBox.information(self, "撤销", "还没有可以撤销的改名记录。")
            self._refresh_undo_button()
            return
        last = entries[-1]
        pairs = last.get("pairs", [])
        ret = QMessageBox.question(
            self, "撤销上次改名",
            f"撤销 {last.get('folder', '')} 里最近一次改名（{len(pairs)} 个文件）？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        count, err = undo_last_rename()
        if err:
            QMessageBox.warning(self, "无法撤销", err)
            return
        self.refresh_preview()
        self._refresh_undo_button()
        QMessageBox.information(self, "完成", f"已还原 {count} 个文件名。")

    def _refresh_undo_button(self) -> None:
        self.btn_undo.setEnabled(bool(read_history()))


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("FileRename")
    app.setStyle("Fusion")
    app.setStyleSheet(QSS)
    win = FileRenameWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
