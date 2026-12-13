"""考试预约助手 V3 桌面界面。

在 V2 基线上补齐：
- Worker 增加"人工验证暂停/继续"通信（threading.Event gate），
  验证处脚本停住，用户本人完成后点按钮继续。
- 停止按钮：随时中止（含中止阻塞等待）。
- 定时启动：到点自动开始（每天 HH:MM）。
- API 检测移入后台线程，不再阻塞界面。
- 修复 keyring_ref 首读默认值不一致。
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QFileDialog, QMessageBox,
    QTableWidget, QTableWidgetItem, QTabWidget, QFormLayout,
    QTextEdit, QTimeEdit, QCheckBox,
)
from PySide6.QtCore import Qt, QThread, Signal, QTime

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db
from bailian import test_api, DEFAULT_BASE
from excel_import import read_candidates
from workflow import Workflow
import proxy_util


class Worker(QThread):
    log = Signal(str)
    need_human = Signal(str)   # 通知界面：需要人工完成验证
    status = Signal(int, str, str)  # 行号(0起), 状态类型("登录"/"结果"), 状态值
    progress = Signal(str)     # 当前进度文字，状态栏显示（浏览器静默时看这里）
    done = Signal()

    def __init__(
        self,
        candidates: list[dict],
        api_key: str,
        base_url: str,
        model: str,
        start_at: str = "",
        proxies: list[dict] | None = None,
    ) -> None:
        super().__init__()
        self.candidates = candidates
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.start_at = start_at.strip()
        # 与 candidates 一一对应的代理（一人一个），None 表示该人不使用代理
        self.proxies = proxies or []
        self._gate = threading.Event()
        self._gate.set()          # 默认不阻塞
        self._stop = False

    # --- 供 GUI 调用 ---
    def resume(self) -> None:
        """用户点「我已完成验证，继续执行」。"""
        self._gate.set()

    def stop(self) -> None:
        """停止：置停止位并唤醒任何等待。"""
        self._stop = True
        self._gate.set()

    # --- 供 Workflow 回调 ---
    def _wait_gate(self, msg: str) -> bool:
        self._gate.clear()
        self.need_human.emit(msg)
        # 阻塞等待用户点继续或点停止
        while not self._gate.wait(timeout=0.3):
            if self._stop:
                return False
        return not self._stop

    def _is_stopped(self) -> bool:
        return self._stop

    def _wait_until(self, hhmm: str) -> None:
        """等到当天的 HH:MM，若已过则等明天；期间可被 stop 中断。"""
        try:
            h, m = [int(x) for x in hhmm.split(":")[:2]]
        except Exception:
            return
        now = datetime.now()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        self.log.emit(f"定时启动：将于 {target:%Y-%m-%d %H:%M} 开始")
        while datetime.now() < target:
            if self._stop:
                raise RuntimeError("用户中止（定时等待中）")
            for _ in range(10):
                if self._stop:
                    raise RuntimeError("用户中止（定时等待中）")
                threading.Event().wait(0.1)
        self.log.emit("到点，开始执行")

    def run(self) -> None:
        try:
            # 百炼接口仅用于页面识别辅助，且本版验证码为人工接管，
            # 故检测失败不阻断报名流程，只记录提示。
            self.log.emit("正在检测百炼接口（不影响报名，仅提示）……")
            try:
                ok, msg = test_api(self.api_key, self.base_url, self.model)
                self.log.emit(f"百炼检测：{'通过' if ok else '未通过（不影响报名）'} — {msg}")
            except Exception as e:
                self.log.emit(f"百炼检测异常（不影响报名）：{str(e)[:80]}")

            if self.start_at:
                self._wait_until(self.start_at)

            # 表格导入多少人就处理多少人，不写死人数。
            # 每人新建一个 Workflow + 一个独立浏览器实例（run_candidate 内部新建 Playwright），
            # 会话/Cookie/CDATA 全部隔离；一人失败或暂停不影响下一人。
            total = len(self.candidates)
            self.log.emit(f"共识别 {total} 名考生，将依次逐个登录报名（每人独立浏览器）")

            for idx, c in enumerate(self.candidates):
                if self._stop:
                    break
                mask = c["account"][:2] + "***" + c["account"][-2:] if len(c["account"]) > 4 else "***"
                row = idx  # 表格行索引（0 起），绑定给本考生的状态回传

                def _on_status(kind: str, value: str, row: int = row) -> None:
                    self.status.emit(row, kind, value)

                self.log.emit(f"===== 第 {idx + 1}/{total} 人（表格第 {c['row']} 行）：{mask} =====")
                self.progress.emit(f"正在处理第 {idx + 1}/{total} 人：{mask}")

                # 此人专属代理（严格一人一 IP 一窗口）
                proxy = self.proxies[idx] if idx < len(self.proxies) else None
                if proxy:
                    self.log.emit(f"    使用独立代理：{proxy.get('server', '')}")
                else:
                    self.log.emit("    未分配代理（使用本机 IP）")

                # 每人独立实例，登录状态/结果状态/浏览器窗口互不残留
                wf = Workflow(
                    self.log.emit,
                    wait_gate=self._wait_gate,
                    is_stopped=self._is_stopped,
                    open_browser=lambda: True,   # 由 workflow 用 CDP 弹出/最小化窗口
                    status_cb=_on_status,
                    progress_cb=self.progress.emit,
                    proxy=proxy,
                )
                try:
                    status, detail = wf.run_candidate(c)
                except Exception as e:
                    status, detail = "失败", f"{type(e).__name__}: {str(e)[:160]}"
                db.add_run(mask, status, detail)
                self.log.emit(f"第 {idx + 1}/{total} 人结果：{mask} — {status} — {detail}")
                self.progress.emit(f"已完成第 {idx + 1}/{total} 人：{status}")
        finally:
            self.done.emit()


class ProxyCheckWorker(QThread):
    """后台逐个检查代理是否可用，避免卡住界面。"""
    log = Signal(str)
    item = Signal(str, str, bool)   # 代理地址, 出口IP/错误, 是否通
    done = Signal(int, int)         # 通的数量, 总数

    def __init__(self, proxies: list[dict]) -> None:
        super().__init__()
        self.proxies = proxies
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        ok_cnt = 0
        total = len(self.proxies)

        def _on_result(proxy, ip, ok):
            nonlocal ok_cnt
            if ok:
                ok_cnt += 1
            addr = proxy.get("server", "")
            self.log.emit(f"    代理 {addr} → {ip} {'✓通' if ok else '✗不通'}")
            self.item.emit(addr, ip, ok)

        self.log.emit(f"开始检查 {total} 个代理……")
        try:
            proxy_util.check_proxies(self.proxies, on_result=_on_result)
        except Exception as e:
            self.log.emit(f"代理检查异常：{type(e).__name__}: {str(e)[:120]}")
        self.log.emit(f"代理检查完成：{ok_cnt}/{total} 个可用")
        self.done.emit(ok_cnt, total)


class Main(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("考试预约助手 V3")
        self.resize(1000, 760)
        self.candidates: list[dict] = []
        self.worker: Worker | None = None
        self.proxy_worker: ProxyCheckWorker | None = None
        tabs = QTabWidget()
        self.setCentralWidget(tabs)

        home = QWidget(); hl = QVBoxLayout(home)
        hl.addWidget(QLabel(
            "导入 Excel →（需要一人一 IP 时到「代理设置」单独导入代理 TXT）→ 配置百炼 → 点「一键自动运行」。"
            "遇到滑块/随机验证时脚本会停住，你在浏览器里手动完成后点「我已完成验证，继续执行」。"
        ))

        row = QHBoxLayout()
        self.file_label = QLabel("尚未导入考生表格")
        b = QPushButton("导入 Excel"); b.clicked.connect(self.import_excel)
        row.addWidget(b); row.addWidget(self.file_label, 1); hl.addLayout(row)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "账号（脱敏）", "工种", "考试中心", "考试点", "登录状态", "结果状态", "时间和场次", "检查"
        ])
        self.table.horizontalHeader().setStretchLastSection(True)
        hl.addWidget(self.table)

        timing = QHBoxLayout()
        self.timing_chk = QCheckBox("定时启动（每天）")
        self.timing_time = QTimeEdit(); self.timing_time.setDisplayFormat("HH:mm")
        self.timing_time.setTime(QTime(17, 0))
        timing.addWidget(self.timing_chk); timing.addWidget(self.timing_time)
        timing.addStretch(1)
        hl.addLayout(timing)

        bar = QHBoxLayout()
        self.run_btn = QPushButton("一键自动运行")
        self.run_btn.setMinimumHeight(46); self.run_btn.clicked.connect(self.start_run)
        self.continue_btn = QPushButton("我已完成验证，继续执行")
        self.continue_btn.setMinimumHeight(46); self.continue_btn.setEnabled(False)
        self.continue_btn.clicked.connect(self.resume_worker)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setMinimumHeight(46); self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_worker)
        bar.addWidget(self.run_btn); bar.addWidget(self.continue_btn); bar.addWidget(self.stop_btn)
        hl.addLayout(bar)

        self.status = QLabel("状态：等待导入表格和百炼配置")
        hl.addWidget(self.status)
        self.log = QTextEdit(); self.log.setReadOnly(True); hl.addWidget(self.log)
        tabs.addTab(home, "预约执行")

        settings = QWidget(); sl = QVBoxLayout(settings); form = QFormLayout()
        self.key = QLineEdit(); self.key.setEchoMode(QLineEdit.Password)
        self.base = QLineEdit(db.get_setting("base_url", DEFAULT_BASE))
        self.model = QLineEdit(db.get_setting("model", "qwen-plus"))
        # 修复：默认值与 save_settings 实际写入的 keyring_ref 保持一致
        stored_ref = db.get_setting("keyring_ref", "bailian_api_key")
        try:
            import keyring
            saved = keyring.get_password("ExamBookingAssistant", stored_ref) or ""
        except Exception:
            saved = ""
        self.key.setText(saved)
        form.addRow("百炼 API Key", self.key)
        form.addRow("Base URL", self.base)
        form.addRow("模型名称", self.model)
        sl.addLayout(form)
        buttons = QHBoxLayout()
        save = QPushButton("保存配置"); save.clicked.connect(self.save_settings)
        test = QPushButton("检测百炼 API 接口"); test.clicked.connect(self.check_api)
        buttons.addWidget(save); buttons.addWidget(test); sl.addLayout(buttons)
        self.api_status = QLabel("尚未检测")
        sl.addWidget(self.api_status)
        sl.addWidget(QLabel("API Key 存于 Windows 凭据管理器；数据库只存配置与凭据引用。"))
        sl.addStretch(1)
        tabs.addTab(settings, "百炼设置")

        # --- 代理设置：单独标签页，支持 http/https/socks5 各种格式，一人一个 IP ---
        proxy_tab = QWidget(); vl = QVBoxLayout(proxy_tab)
        vl.addWidget(QLabel(
            "代理 IP：每行一个，按市面上代理商家常见格式导入，自动识别账号密码。一行一个考生，按顺序分配，"
            "一个窗口一个 IP，两人绝不共用；重复行自动忽略。"
        ))
        vl.addWidget(QLabel(
            "支持格式：\n"
            "  IP:端口（如 123.45.67.89:8080，白名单无账号密码）\n"
            "  账号:密码@IP:端口（如 user123:pass456@123.45.67.89:8080，商家最常用）\n"
            "  IP:端口:账号:密码（如 123.45.67.89:8080:user123:pass456）\n"
            "  IP:端口,账号,密码（如 123.45.67.89:8080,user123,pass456）\n"
            "  http:// / https:// / socks5:// 开头同样支持，例如 socks5://user:pass@1.2.3.4:1080"
        ))
        proxy_bar = QHBoxLayout()
        pb_import = QPushButton("导入代理 IP（txt）"); pb_import.clicked.connect(self.import_proxies)
        pb_check = QPushButton("检查代理"); pb_check.clicked.connect(self.check_proxies)
        self.proxy_check_btn = pb_check
        pb_clear = QPushButton("清空代理"); pb_clear.clicked.connect(self.clear_proxies)
        proxy_bar.addWidget(pb_import); proxy_bar.addWidget(pb_check); proxy_bar.addWidget(pb_clear)
        proxy_bar.addStretch(1)
        vl.addLayout(proxy_bar)
        self.proxy_edit = QTextEdit()
        self.proxy_edit.setReadOnly(True)  # 只能从 TXT 导入，不在界面手填、也不进考生表格
        self.proxy_edit.setPlaceholderText(
            "请点上方「导入代理 IP（txt）」选择单独的代理文件。示例：\n"
            "123.45.67.89:8080                       ← 白名单，无账号密码\n"
            "user123:pass456@123.45.67.89:8080       ← 账号:密码@IP:端口（最常用）\n"
            "123.45.67.89:8080:user123:pass456       ← IP:端口:账号:密码\n"
            "socks5://user:pass@9.10.11.12:1080      ← socks5 带账号密码"
        )
        vl.addWidget(self.proxy_edit)
        self.proxy_status = QLabel("代理：未导入（不填则用本机 IP，多人会共用同一出口）")
        vl.addWidget(self.proxy_status)
        vl.addWidget(QLabel("检查结果（每个代理的出口 IP / 是否可用）："))
        self.proxy_table = QTableWidget(0, 3)
        self.proxy_table.setHorizontalHeaderLabels(["代理地址", "出口 IP / 结果", "是否可用"])
        self.proxy_table.horizontalHeader().setStretchLastSection(True)
        vl.addWidget(self.proxy_table)
        tabs.addTab(proxy_tab, "代理设置")

    # --- 日志 ---
    def append(self, s: str) -> None:
        self.log.append(s)

    # --- Excel ---
    def import_excel(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择考生 Excel", "", "Excel (*.xlsx)")
        if not path:
            return
        try:
            self.candidates = read_candidates(path)
            self.file_label.setText(f"{Path(path).name}（{len(self.candidates)} 人）")
            self.table.setRowCount(len(self.candidates))
            for r, c in enumerate(self.candidates):
                mask = c["account"][:2] + "***" + c["account"][-2:] if len(c["account"]) > 4 else "***"
                vals = [mask, c["trade"], c["center"], c["site"], "未登录", "未报名", "等待释放中", "字段完整"]
                for col, v in enumerate(vals):
                    item = QTableWidgetItem(v)
                    # 状态列居中显示，一改就能看到
                    if col in (4, 5, 6):
                        item.setTextAlignment(Qt.AlignCenter)
                    self.table.setItem(r, col, item)
            self.status.setText("状态：Excel 已导入，等待百炼配置")
            self.append(f"已导入 {len(self.candidates)} 名考生；密码不显示在界面与日志中。")
        except Exception as e:
            QMessageBox.critical(self, "导入失败", str(e))

    # --- 代理 IP ---
    def _refresh_proxy_status(self) -> None:
        proxies, errors = proxy_util.parse_proxies(self.proxy_edit.toPlainText())
        msg = f"代理：已导入 {len(proxies)} 个（自动去重，一人一个）"
        if errors:
            msg += f"；{len(errors)} 行格式/重复已忽略"
        n_cand = len(self.candidates)
        if n_cand:
            if len(proxies) < n_cand:
                msg += f"  ⚠ 少于考生数 {n_cand}，将有人分不到独立 IP"
            else:
                msg += f"  ✓ 足够分配给 {n_cand} 人"
        self.proxy_status.setText(msg)

    def import_proxies(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择代理 IP 列表（txt）", "", "文本文件 (*.txt);;所有文件 (*)")
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8-sig", errors="ignore")
        except Exception as e:
            QMessageBox.critical(self, "读取代理失败", str(e))
            return
        self.proxy_edit.setPlainText(text)
        self._refresh_proxy_status()
        self.append(f"已导入代理列表：{Path(path).name}")

    def clear_proxies(self):
        self.proxy_edit.clear()
        self._refresh_proxy_status()
        self.append("已清空代理列表")

    def check_proxies(self):
        if self.proxy_worker is not None and self.proxy_worker.isRunning():
            QMessageBox.information(self, "正在检查", "上一轮代理检查尚未结束。")
            return
        proxies, errors = proxy_util.parse_proxies(self.proxy_edit.toPlainText())
        if not proxies:
            QMessageBox.warning(self, "没有代理", "请先导入或粘贴代理 IP（每行一个）。")
            return
        if errors:
            self.append("代理格式提示：" + "；".join(errors[:5]))
        self.proxy_check_btn.setEnabled(False)
        self.proxy_status.setText(f"代理检查中……（{len(proxies)} 个）")
        self.proxy_table.setRowCount(len(proxies))
        for r, p in enumerate(proxies):
            self.proxy_table.setItem(r, 0, QTableWidgetItem(p.get("server", "")))
            self.proxy_table.setItem(r, 1, QTableWidgetItem("检查中…"))
            self.proxy_table.setItem(r, 2, QTableWidgetItem(""))
        self.proxy_worker = ProxyCheckWorker(proxies)
        self.proxy_worker.log.connect(self.append)
        self.proxy_worker.item.connect(self.on_proxy_item)
        self.proxy_worker.done.connect(self.on_proxy_check_done)
        self.proxy_worker.start()

    def on_proxy_item(self, addr: str, ip: str, ok: bool):
        # 按地址回填到检查结果表
        for r in range(self.proxy_table.rowCount()):
            it = self.proxy_table.item(r, 0)
            if it is not None and it.text() == addr:
                self.proxy_table.setItem(r, 1, QTableWidgetItem(ip))
                flag = QTableWidgetItem("✓ 可用" if ok else "✗ 不通")
                flag.setTextAlignment(Qt.AlignCenter)
                flag.setForeground(Qt.darkGreen if ok else Qt.darkRed)
                self.proxy_table.setItem(r, 2, flag)
                break

    def on_proxy_check_done(self, ok_cnt: int, total: int):
        self.proxy_check_btn.setEnabled(True)
        self._refresh_proxy_status()
        self.proxy_status.setText(f"代理检查完成：{ok_cnt}/{total} 个可用")
        self.append(f"代理检查完成：{ok_cnt}/{total} 个可用")

    # --- 设置 ---
    def save_settings(self) -> bool:
        try:
            import keyring
            key = self.key.text().strip()
            if key:
                keyring.set_password("ExamBookingAssistant", "bailian_api_key", key)
            db.set_setting("keyring_ref", "bailian_api_key")
        except Exception as e:
            QMessageBox.critical(self, "保存失败", f"Windows 凭据管理器不可用：{e}")
            return False
        db.set_setting("base_url", self.base.text().strip() or DEFAULT_BASE)
        db.set_setting("model", self.model.text().strip())
        self.api_status.setText("配置已保存")
        self.append("百炼配置已保存到本机。")
        return True

    def check_api(self):
        if not self.save_settings():
            return
        self.api_status.setText("正在检测接口……")
        QApplication.processEvents()
        ok, msg = test_api(self.key.text(), self.base.text(), self.model.text())
        self.api_status.setText(("连接成功：" if ok else "连接失败：") + msg)
        self.append(("百炼检测成功：" if ok else "百炼检测失败：") + msg)
        db.set_setting("api_checked", "1" if ok else "0")

    # --- 运行控制 ---
    def start_run(self):
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.warning(self, "已在运行", "当前任务尚未结束。")
            return
        if not self.candidates:
            QMessageBox.warning(self, "不能启动", "请先导入 Excel 考生表格。")
            return
        if not self.key.text().strip() or not self.model.text().strip():
            QMessageBox.warning(self, "不能启动", "请先配置百炼 API Key 和模型名称。")
            return
        if not self.save_settings():
            return

        # 代理：单独 TXT 导入，按顺序一人一个，不足则拦截（不共用 IP）
        proxies, _ = proxy_util.parse_proxies(self.proxy_edit.toPlainText())
        if proxies and len(proxies) < len(self.candidates):
            QMessageBox.warning(
                self, "代理数量不足",
                f"已导入 {len(proxies)} 个代理，但有 {len(self.candidates)} 个考生。"
                "一人一 IP 不能共用，请补足代理后再运行（或清空代理用本机 IP）。"
            )
            return
        # 没有导入代理 → 每人 None，走本机 IP（多人会共用出口，界面已有提示）
        assigned = proxies[:len(self.candidates)]

        start_at = self.timing_time.time().toString("HH:mm") if self.timing_chk.isChecked() else ""
        self.worker = Worker(
            self.candidates,
            self.key.text().strip(),
            self.base.text().strip() or DEFAULT_BASE,
            self.model.text().strip(),
            start_at,
            proxies=assigned,
        )
        self.worker.log.connect(self.append)
        self.worker.need_human.connect(self.on_need_human)
        self.worker.status.connect(self.on_status)
        self.worker.progress.connect(self.on_progress)
        self.worker.done.connect(self.on_done)
        self.run_btn.setEnabled(False)
        self.continue_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.status.setText("状态：运行中（验证处会暂停等待你操作）")
        self.worker.start()

    def on_progress(self, msg: str):
        """浏览器静默运行时，状态栏实时显示当前进度。"""
        self.status.setText("状态：" + msg)

    def on_need_human(self, msg: str):
        self.continue_btn.setEnabled(True)
        self.status.setText("状态：需要人工验证（浏览器已弹出）→ 完成后点「我已完成验证，继续执行」")
        self.append("▶ " + msg)
        self.raise_()
        self.activateWindow()

    def on_status(self, row: int, kind: str, value: str):
        """更新表格里的「登录状态 / 结果状态」单元格。"""
        if row < 0 or row >= self.table.rowCount():
            return
        col_map = {"登录": 4, "结果": 5, "场次": 6}
        col = col_map.get(kind)
        if col is None:
            return
        item = self.table.item(row, col)
        if item is None:
            item = QTableWidgetItem("")
            self.table.setItem(row, col, item)
        item.setText(value)
        item.setTextAlignment(Qt.AlignCenter)
        # 结果状态按真实返回着色，一眼能看到成功还是失败
        if col == 5:
            if value == "报名成功":
                item.setForeground(Qt.darkGreen)
            elif value in ("未成功", "待核验"):
                item.setForeground(Qt.darkRed if value == "未成功" else Qt.darkYellow)
        elif col == 4:
            item.setForeground(Qt.darkGreen if value == "成功" else Qt.darkRed)
        elif col == 6:
            # 时间和场次：齐了绿、等待中黄
            if value == "时间和场次成功":
                item.setForeground(Qt.darkGreen)
            elif value in ("等待释放中", "已选日期，等场次"):
                item.setForeground(Qt.darkYellow)
        self.table.scrollToItem(item)

    def resume_worker(self):
        if self.worker is not None:
            self.worker.resume()
            self.continue_btn.setEnabled(False)
            self.status.setText("状态：已继续，脚本自动执行后续步骤")
            self.append("已收到继续指令，脚本继续执行。")

    def stop_worker(self):
        if self.worker is not None:
            self.worker.stop()
            self.continue_btn.setEnabled(False)
            self.status.setText("状态：正在停止……")
            self.append("已发出停止指令。")

    def on_done(self):
        self.run_btn.setEnabled(True)
        self.continue_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        self.status.setText("状态：本轮结束，请查看日志与 captures/ 现场文件")


if __name__ == "__main__":
    app = QApplication(sys.argv)
    w = Main()
    w.show()
    sys.exit(app.exec())
