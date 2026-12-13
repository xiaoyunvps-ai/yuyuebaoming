"""考试预约浏览器工作流（V3，可运行骨架 + 真实流程动作）。

边界（不可协商）：
- 滑块拼图 / 文字点选 / 风景对齐 / 方块滑动 等人机验证：脚本一律暂停，
  由用户本人在浏览器里完成，脚本不识别、不破解、不绕过。
- 不做批量抢号、不做多账号并发刷名额。
- 账号密码只填入本人可见的登录表单，不做 RSA 逆向伪造登录。

与 V2 基线的区别：
- 真正执行登录、报名各步骤，而不是打开首页看一眼就返回"待适配"。
- 每一步都有多重候选定位；定位不到时导出 DOM + 截图 + 控件清单到 captures/，
  便于按真实页面精确校准，而不是猜。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import urlparse
from typing import Callable

from playwright.sync_api import sync_playwright, Page, Locator

LOGIN_URL = (
    "https://login.hnzwfw.gov.cn/login/index"
    "?backUrl=https://pxks.hnsajj.com:8443/prod-api/examinee/stuLogin/receiveTicket"
)

BASE_DIR = Path(__file__).resolve().parent.parent
CAPTURE_DIR = BASE_DIR / "captures"

# 人机验证特征：出现在文本或 class 中即视为需要人工介入
VERIFY_TEXT = re.compile(
    r"滑块|拼图|拖动|安全验证|人机验证|行为验证|请完成验证|拖动滑块|点选|依次点击|上下对齐|向右滑动",
    re.I,
)
VERIFY_SEL = (
    '[class*="slide"], [class*="captcha"], [class*="verify"], '
    '[class*="puzzle"], [id*="slide"], [id*="captcha"], canvas'
)


class PauseSignal(Exception):
    """内部：需要人工验证而暂停（由外层转成状态，不算失败）。"""


class Workflow:
    def __init__(
        self,
        log: Callable[[str], None],
        wait_gate: Callable[[str], bool] | None = None,
        is_stopped: Callable[[], bool] | None = None,
        open_browser: Callable[[], bool] | None = None,
        status_cb: Callable[[str, str], None] | None = None,
        progress_cb: Callable[[str], None] | None = None,
        proxy: dict | None = None,
    ) -> None:
        self.log = log
        # wait_gate(msg): 阻塞等待用户点"我已完成验证，继续"，返回 False 表示用户中止
        self.wait_gate = wait_gate or (lambda msg: True)
        self.is_stopped = is_stopped or (lambda: False)
        # open_browser(msg): 由 GUI 把窗口显示出来（静默模式下临时还原），返回是否成功
        self.open_browser = open_browser or (lambda: True)
        # status_cb(kind, value): 把阶段状态回传界面，kind∈{"login","result"}
        self.status_cb = status_cb
        # progress_cb(msg): 当前进度文字，界面状态栏显示（浏览器静默时看这个）
        self.progress_cb = progress_cb
        self._login_ok = False
        # 此人专属代理（单窗口单 IP）；None 表示用本机网络
        self.proxy = proxy
        # 浏览器窗口显隐（CDP），默认静默最小化，只在人工验证时弹出
        self._cdp = None
        self._window_id = None

    # ---------- 基础工具 ----------
    def _say(self, msg: str) -> None:
        try:
            self.log(msg)
        except Exception:
            pass

    def _progress(self, msg: str) -> None:
        """把当前进度推给界面状态栏（静默模式下用户只看这里）。"""
        if not self.progress_cb:
            return
        try:
            self.progress_cb(msg)
        except Exception:
            pass

    def _init_browser_window(self, context, page: Page) -> None:
        """建立 CDP 会话，拿到浏览器窗口 id，用于最小化/弹出。失败则退化为始终可见。"""
        self._cdp = None
        self._window_id = None
        try:
            self._cdp = context.new_cdp_session(page)
            info = self._cdp.send("Browser.getWindowForTarget")
            self._window_id = info.get("windowId")
        except Exception:
            pass

    def _set_browser_visible(self, show: bool) -> None:
        """show=False 最小化静默；show=True 弹出窗口供本人完成验证。"""
        if self._cdp is None or self._window_id is None:
            return
        try:
            self._cdp.send("Browser.setWindowBounds", {
                "windowId": self._window_id,
                "bounds": {"windowState": "normal" if show else "minimized"},
            })
        except Exception:
            pass

    def _status(self, kind: str, value: str) -> None:
        """回传阶段状态给界面（登录状态 / 结果状态），失败不影响主流程。"""
        if not self.status_cb:
            return
        try:
            self.status_cb(kind, value)
        except Exception:
            pass

    def _stopped(self) -> bool:
        try:
            return self.is_stopped()
        except Exception:
            return False

    def _snapshot(self, page: Page, tag: str) -> None:
        """导出截图 + DOM + 可见控件清单，失败不影响主流程。"""
        try:
            CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^0-9A-Za-z_\-]", "_", tag)[:70]
            stamp = time.strftime("%H%M%S")
            base = CAPTURE_DIR / f"{stamp}_{safe}"
            try:
                page.screenshot(path=str(base) + ".png", full_page=True)
            except Exception:
                pass
            try:
                (base.with_suffix(".html")).write_text(page.content(), encoding="utf-8")
            except Exception:
                pass
            try:
                controls = []
                nodes = page.locator("button,a,input,select,[role=button],[role=radio],[role=checkbox]")
                for i in range(min(nodes.count(), 150)):
                    el = nodes.nth(i)
                    try:
                        if not el.is_visible():
                            continue
                        controls.append({
                            "tag": el.evaluate("(e)=>e.tagName.toLowerCase()"),
                            "text": (el.inner_text(timeout=100) or "").strip()[:80],
                            "placeholder": el.get_attribute("placeholder") or "",
                            "type": el.get_attribute("type") or "",
                            "cls": (el.get_attribute("class") or "")[:100],
                        })
                    except Exception:
                        continue
                import json
                (base.with_suffix(".json")).write_text(
                    json.dumps(controls, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except Exception:
                pass
            self._say(f"    现场已导出：captures/{base.name}.*（png/html/json）")
        except Exception:
            pass

    def _page_text(self, page: Page, limit: int = 4000) -> str:
        try:
            return page.locator("body").inner_text(timeout=5000)[:limit]
        except Exception:
            return ""

    def _need_human(self, page: Page, tip: str) -> None:
        """统一的人工验证暂停点：弹出窗口 → 通知 → 等待本人完成 → 验证过再缩回静默。"""
        self._say("  ▶ 需要你本人完成人机验证，浏览器窗口已弹出。")
        # 弹出窗口给本人操作
        self._set_browser_visible(True)
        try:
            self.open_browser()
        except Exception:
            pass
        self._progress("需要人工验证：请在弹出的浏览器窗口完成，然后点「继续执行」")
        ok = self.wait_gate(tip)
        if not ok:
            raise PauseSignal()
        page.wait_for_timeout(500)
        # 验证通过后缩回后台，继续静默
        self._set_browser_visible(False)

    def _has_verify(self, page: Page) -> bool:
        """检测页面是否出现『真实可见』的人机验证。

        关键修复：登录页会把验证组件(captcha/slide/verify)预渲染在 DOM 里但隐藏，
        早期版本只看 count()>0 导致一点登录就误判。这里要求：
        1) 控件必须 is_visible()；
        2) bounding_box 有实际宽高（>40px，排除装饰性 0 尺寸元素）；
        3) 页面文本出现明确的验证提示词。
        """
        try:
            for sel in VERIFY_SEL.split(", "):
                nodes = page.locator(sel)
                for i in range(min(nodes.count(), 15)):
                    el = nodes.nth(i)
                    try:
                        if not el.is_visible():
                            continue
                        box = el.bounding_box()
                        if box and box.get("width", 0) > 40 and box.get("height", 0) > 40:
                            return True
                    except Exception:
                        continue
        except Exception:
            pass
        # 文本兜底：只认明确的动作提示，不认页面里静态出现的"验证"字样
        text = self._page_text(page, 2500)
        strong = re.search(
            r"拖动滑块|向右滑动|请完成滑块|完成安全验证|依次点击|上下对齐|方块.*对齐|滑动拼图"
            r"|依次点击图中|点击图中文字|按文字顺序|请完成下列验证|完成图形验证"
            r"|风景.*对齐|图片.*对齐|安全验证|拖动.*拼图",
            text, re.I,
        )
        return bool(strong)

    def _wait_verify_gone(self, page: Page, seconds: int, poll: float = 0.5) -> bool:
        """等待验证弹窗真正消失（用户本人已过验证）。

        关键：用户点"继续"不代表滑块真的过了。这里持续检测，
        弹窗消失才算通过；超时仍未消失返回 False，交上层再次暂停。
        """
        end = time.time() + seconds
        while time.time() < end:
            if self._stopped():
                raise PauseSignal()
            if not self._has_verify(page):
                return True
            page.wait_for_timeout(int(poll * 1000))
        return False

    def _human_verify_loop(self, page: Page, tip: str, max_rounds: int = 6) -> bool:
        """人机验证主循环：出现→暂停→等用户本人完成→确认消失。

        每轮：暂停让用户拖滑块 → 用户点继续 → 等弹窗消失。
        若弹窗仍在（没过），再次暂停并提醒，直到通过或轮次耗尽。
        全程只等待用户本人操作，脚本绝不代为拖动/识别/破解。
        """
        round_no = 0
        while round_no < max_rounds:
            if self._stopped():
                raise PauseSignal()
            if not self._has_verify(page):
                return True  # 当前无验证，视为已通过或无需验证
            round_no += 1
            self._say(f"  ▶ 第 {round_no} 次等待你本人完成人机验证（弹窗仍在说明上次未通过）")
            self._need_human(page, tip)
            # 点继续后，给弹窗消失的时间；未消失则进入下一轮再次暂停
            if self._wait_verify_gone(page, seconds=12):
                self._say("  ✓ 验证已通过，弹窗消失")
                page.wait_for_timeout(1000)
                return True
            self._say("  ⚠ 弹窗仍在，验证未通过。请重新拖动滑块，务必让弹窗消失后再点继续。")
        self._snapshot(page, "verify_failed_after_retries")
        return False

    def _wait_verify(self, page: Page, seconds: int, tip: str, poll: float = 0.6) -> bool:
        """轮询等待验证出现；出现则暂停交由人工，并确认验证真正通过。"""
        end = time.time() + seconds
        while time.time() < end:
            if self._stopped():
                raise PauseSignal()
            if self._has_verify(page):
                ok = self._human_verify_loop(page, tip)
                if not ok:
                    raise RuntimeError("人机验证多次未通过，已停止（脚本不代为破解）")
                return True
            page.wait_for_timeout(int(poll * 1000))
        return False

    def _click_text(self, page: Page, text: str, exact: bool = False, timeout: float = 2500) -> bool:
        """按可见文本点击，兼容 button/a/span/label/role。"""
        candidates = [
            lambda: page.get_by_role("button", name=text, exact=exact),
            lambda: page.get_by_role("link", name=text, exact=exact),
            lambda: page.get_by_text(text, exact=exact),
            lambda: page.locator(f"button:has-text('{text}')"),
            lambda: page.locator(f"text={text}"),
        ]
        for make in candidates:
            try:
                loc: Locator = make()
                n = loc.count()
                for i in range(min(n, 8)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=int(timeout))
                        return True
            except Exception:
                continue
        return False

    def _click_any(self, page: Page, texts: list[str], exact: bool = False) -> bool:
        for t in texts:
            if self._click_text(page, t, exact=exact):
                self._say(f"    已点击：{t}")
                return True
        return False

    def _fill_first(self, page: Page, selectors: list[str], value: str) -> bool:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 6)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.fill(value, timeout=3000)
                        return True
            except Exception:
                continue
        return False

    def _choose_option(self, page: Page, keywords: list[str], value: str) -> bool:
        """选择下拉/单选：先按文本点选，再尝试 select。"""
        if not value:
            return False
        # 原生 select
        try:
            sels = page.locator("select")
            for i in range(min(sels.count(), 12)):
                s = sels.nth(i)
                if not s.is_visible():
                    continue
                try:
                    s.select_option(label=value, timeout=1200)
                    self._say(f"    下拉已选：{value}")
                    return True
                except Exception:
                    pass
        except Exception:
            pass
        # 自定义下拉：点开控件后按文本选
        for kw in keywords:
            if self._click_text(page, kw):
                page.wait_for_timeout(400)
                if self._click_text(page, value, exact=False):
                    self._say(f"    已选：{kw}={value}")
                    return True
                # 模糊匹配
                try:
                    opt = page.get_by_text(re.compile(re.escape(value)), exact=False)
                    if opt.count() and opt.first.is_visible():
                        opt.first.click(timeout=1500)
                        self._say(f"    已选(模糊)：{kw}={value}")
                        return True
                except Exception:
                    pass
        return False

    def _wait_url_change(self, page: Page, old_url: str, seconds: int) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if self._stopped():
                raise PauseSignal()
            if page.url != old_url and "login" not in urlparse(page.url).path.lower():
                return True
            page.wait_for_timeout(600)
        return False

    # ---------- 流程步骤 ----------
    def _step_login(self, page: Page, cand: dict) -> None:
        self._say("[1/8] 打开登录页")
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1500)

        # 个人登录 tab（若存在）
        self._click_any(page, ["个人登录", "自然人登录", "个人用户"], exact=False)
        page.wait_for_timeout(400)

        self._say("[2/8] 填入账号密码")
        acc_sel = [
            'input[placeholder*="账号"], input[placeholder*="证件号"], '
            'input[placeholder*="手机号"], input[name*="login"], '
            'input[type="text"]:visible',
        ]
        pwd_sel = ['input[type="password"]:visible', 'input[placeholder*="密码"]']
        if not self._fill_first(page, acc_sel, cand["account"]):
            self._snapshot(page, "login_no_account_box")
            raise RuntimeError("未找到账号输入框，已导出现场")
        if not self._fill_first(page, pwd_sel, cand["password"]):
            self._snapshot(page, "login_no_pwd_box")
            raise RuntimeError("未找到密码输入框，已导出现场")
        self._say("    账号密码已填入（不在日志中显示）")

        self._say("[3/8] 点击登录，等待滑块验证")
        old = page.url
        if not (self._click_text(page, "登录", exact=True) or self._click_text(page, "登 录", exact=True)):
            self._snapshot(page, "login_no_submit")
            raise RuntimeError("未找到登录按钮，已导出现场")

        # 真实探测：点登录后约 5 秒才弹滑块，故轮询 18 秒
        appeared = self._wait_verify(
            page, 18,
            "登录时弹出滑块拼图验证。请在浏览器窗口里用鼠标完成验证，"
            "完成后回到本程序点「我已完成验证，继续执行」。",
        )
        if not appeared:
            self._say("    未检测到滑块，继续观察跳转……")
        else:
            self._say("    人工验证已通过")

        # 关键：等页面真正跳转到考试系统（离开 login.hnzwfw.gov.cn）。
        # 之前版本点完继续就直接找报名入口，结果还停在登录页 → "没找到入口"。
        self._say("    等待跳转到考试系统……")
        jumped = self._wait_login_jump(page, seconds=40)
        self._say(f"    当前地址：{page.url[:140]}")
        if not jumped:
            self._snapshot(page, "login_jump_timeout")
            self._status("登录", "未登录")
            raise RuntimeError(
                "登录成功后未跳转到考试系统（仍停留在政务网登录页）。"
                "请确认滑块已真正通过、账号密码正确；已导出现场"
            )
        self._status("登录", "成功")

    def _wait_text(self, page: Page, text: str, seconds: int, poll: float = 0.5) -> bool:
        """等待页面正文出现指定文字（内容判断，比 URL 可靠）。

        实测：登录后 URL 会提前变成 pxks，但页面内容还是登录页，
        必须等正文真正出现"点击报名"才算加载完成（约 5.5 秒）。
        """
        end = time.time() + seconds
        while time.time() < end:
            if self._stopped():
                raise PauseSignal()
            if text in self._page_text(page, 6000):
                return True
            page.wait_for_timeout(int(poll * 1000))
        return False

    def _wait_login_jump(self, page: Page, seconds: int) -> bool:
        """等考试系统页面正文真正出现（等"点击报名"），而非只看 URL。"""
        return self._wait_text(page, "点击报名", seconds)

    def _click_div_text(self, page: Page, text: str, exact: bool = False) -> bool:
        """点击 div/任意标签上的文字（本系统按钮多为 div，非 button/a）。

        实测报名按钮是 <div class="btn mt30">点击报名 (进入报名流程)</div>，
        get_by_role(button) 点不中，必须用 get_by_text。
        """
        try:
            loc = page.get_by_text(text, exact=exact)
            for i in range(min(loc.count(), 10)):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        el.click(timeout=2500)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        # 兜底：:has-text 定位 div
        try:
            loc = page.locator(f"div:has-text('{text}')")
            for i in range(min(loc.count(), 10)):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        el.click(timeout=2500)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _step_enter_booking(self, page: Page) -> None:
        self._say("[4/8] 进入报名流程")
        # 已由 _wait_login_jump 确认页面加载；再保险等一次
        self._wait_text(page, "点击报名", 15)
        if not self._click_div_text(page, "点击报名"):
            self._snapshot(page, "booking_entry_not_found")
            raise RuntimeError("未找到报名入口「点击报名」，已导出现场")
        page.wait_for_timeout(2000)

    def _step_profile(self, page: Page) -> None:
        self._say("[5/8] 个人资料页：保存并下一步（信息不改动）")
        self._wait_text(page, "保存并下一步", 12)
        # "保存并下一步"是 div.right-btn；课堂：本系统所有按钮都是 div，用文本定位
        if not self._click_div_text(page, "保存并下一步"):
            self._snapshot(page, "profile_no_button")
            raise RuntimeError("个人资料页未找到「保存并下一步」，已导出现场")
        page.wait_for_timeout(2000)

    def _step_agreement(self, page: Page) -> None:
        self._say("[6/8] 报名须知：勾选同意协议")
        self._wait_text(page, "同意以上协议", 12)

        # 真实 DOM：<label class="el-checkbox checkbox-info">...<input type=checkbox class=el-checkbox__original>
        # input 是隐藏的，check() 会超时；必须点 label 或 label 内的文字。
        agreed = False
        try:
            lbl = page.locator(".checkbox-info")
            if lbl.count() and lbl.first.is_visible():
                lbl.first.click(timeout=2000)
                agreed = True
        except Exception:
            pass
        if not agreed:
            agreed = self._click_div_text(page, "同意以上协议")
        if not agreed:
            self._snapshot(page, "agreement_no_checkbox")
            raise RuntimeError("未找到「同意以上协议」勾选框，已导出现场")
        self._say("    已勾选同意协议")
        page.wait_for_timeout(400)

        # 点下一步：真实按钮是 div.right-btn「下一步」。
        # 不能用 get_by_text("下一步")——正文里"点击下一步"那句会误匹配，点了不生效。
        clicked = False
        for _ in range(3):
            btns = page.locator("div.right-btn")
            for i in range(min(btns.count(), 6)):
                el = btns.nth(i)
                try:
                    if el.is_visible() and "下一步" in (el.inner_text(timeout=200) or ""):
                        el.click(timeout=2000)
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                break
            page.wait_for_timeout(500)
        if not clicked:
            clicked = self._click_div_text(page, "下一步", exact=True)
        if not clicked:
            self._snapshot(page, "agreement_no_next")
            raise RuntimeError("报名须知页未找到「下一步」按钮(div.right-btn)，已导出现场")

        # 关键：等页面真正离开须知页（内容变化判断），不能再盲点后续步骤
        advanced = False
        for _ in range(30):
            page.wait_for_timeout(500)
            t = self._page_text(page, 2500)
            if "同意以上协议" not in t or "考试中心" in t or "选择考试" in t or "考试科目" in t:
                advanced = True
                break
        if not advanced:
            self._snapshot(page, "agreement_next_no_change")
            self._say("    ⚠ 点了下一步但页面未变化，已导出现场")
        else:
            self._say("    已进入下一页")

    def _click_right_btn(self, page: Page, keyword: str) -> bool:
        """点击主内容区的 div.right-btn（本系统"下一步/保存并下一步"等真实按钮）。"""
        btns = page.locator("div.right-btn")
        for i in range(min(btns.count(), 8)):
            el = btns.nth(i)
            try:
                if el.is_visible() and keyword in (el.inner_text(timeout=200) or ""):
                    el.click(timeout=2000)
                    return True
            except Exception:
                continue
        return False

    def _step_pick_record(self, page: Page) -> None:
        self._say("[7/8] 报名预约页：选择考试/考生记录并下一步")
        self._wait_text(page, "报名预约", 10)

        # 若仍停在报名须知页（"同意以上协议"还在），说明上一步没走成，先补点下一步
        if "同意以上协议" in self._page_text(page, 2500):
            self._say("    检测到仍在报名须知页，补点下一步……")
            self._click_right_btn(page, "下一步")
            for _ in range(20):
                page.wait_for_timeout(500)
                if "同意以上协议" not in self._page_text(page, 2500):
                    break

        # 选圆点/单选：Element UI 单选常是 label.el-radio / div.el-radio。
        # 严禁使用 [class*="step-item"]——那是顶部"首页/个人资料/报名预约/缴费"流程条，不是记录。
        picked = False
        for sel in [
            'label.el-radio', '.el-radio', 'input[type="radio"]', '[role="radio"]',
        ]:
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 12)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=1500)
                        picked = True
                        self._say(f"    已点选记录（{sel} 第{i+1}个）")
                        break
            except Exception:
                continue
            if picked:
                break
        if not picked:
            self._snapshot(page, "record_no_radio")
            self._say("    ⚠ 未找到圆点单选，已导出现场")

        # 实测：点选考生记录后页面「自动」进入考试科目页，没有"下一步"按钮。
        # 因此先等页面自己前进；只有仍停在记录页（还有"下一步"）时才补点。
        # 绝不能因为找不到"下一步"就报错——那会把已经到考试科目页的流程误判成失败。
        def exam_page_ready() -> bool:
            if self._el_select_for(page, "考试中心") is not None:
                return True
            # 确认报名按钮是 div.right-btn，页面正文也能读到
            return "确认报名" in self._page_text(page, 2500)

        advanced = False
        for _ in range(20):
            page.wait_for_timeout(500)
            if exam_page_ready():
                advanced = True
                break
            # 页面还在记录页且有下一步 → 补点一次
            if self._click_right_btn(page, "下一步"):
                continue
        if not advanced:
            # 最后再给一次机会：直接按文字点下一步
            self._click_div_text(page, "下一步", exact=True)
            for _ in range(10):
                page.wait_for_timeout(500)
                if exam_page_ready():
                    advanced = True
                    break
        if not advanced:
            self._snapshot(page, "record_next_no_change")
            self._say("    ⚠ 选记录后未能进入考试科目页，已导出现场（继续尝试，不报错）")
        else:
            self._say("    已进入考试科目选择页（无需再点下一步）")

    def _choose_el(self, page: Page, field_label: str, value: str) -> bool:
        """适配 Element UI 下拉：点开 el-select 输入框 → 在弹出选项里按文本选。"""
        if not value:
            return False
        # 找字段对应的 el-select：常见结构 label文字 + 相邻 .el-select
        sels = page.locator(".el-select")
        chosen = False
        # 先尝试所有可见下拉，看哪个点开后有目标选项
        for i in range(min(sels.count(), 15)):
            s = sels.nth(i)
            try:
                if not s.is_visible():
                    continue
                s.click(timeout=1500)
                page.wait_for_timeout(300)
                # 弹出层选项
                opt = page.locator(".el-select-dropdown__item:visible")
                hit = False
                for j in range(min(opt.count(), 50)):
                    o = opt.nth(j)
                    txt = (o.inner_text(timeout=100) or "").strip()
                    if value in txt or txt in value:
                        o.click(timeout=1500)
                        chosen = True
                        hit = True
                        self._say(f"    {field_label} 已选：{txt[:24]}")
                        break
                if hit:
                    break
                page.keyboard.press("Escape")
            except Exception:
                continue
        if chosen:
            return True
        # 兜底：原生 select
        return self._choose_option(page, [field_label], value)

    def _el_select_for(self, page: Page, *labels: str) -> Locator | None:
        """按字段标签文字精确定位它对应的 el-select（真实 DOM 校准）。

        实测结构：
          <div class="el-form-item">
            <label for="examCenter" class="el-form-item__label">考试中心</label>
            <div class="el-form-item__content">
              <div class="el-select"><input placeholder="请选择考试中心"></div>
            </div>
          </div>
        """
        # 策略1：placeholder 精确匹配（最可靠）
        for lb in labels:
            try:
                inp = page.locator(f'.el-select input[placeholder*="{lb}"]')
                if inp.count():
                    sel = inp.first.locator("xpath=ancestor::div[contains(@class,'el-select')][1]")
                    if sel.count():
                        return sel.first
            except Exception:
                pass
        # 策略2：label[for] 找同 form-item 内的 el-select
        for lb in labels:
            try:
                lab = page.locator(f'.el-form-item__label:text-is("{lb}")')
                if lab.count():
                    item = lab.first.locator("xpath=..")
                    sel = item.locator(".el-select")
                    if sel.count():
                        return sel.first
            except Exception:
                pass
        # 策略3：label 文字包含匹配
        for lb in labels:
            try:
                inp = page.locator(f'.el-select input[placeholder*="{lb}"]')
                if inp.count():
                    return inp.first.locator("xpath=ancestor::div[contains(@class,'el-select')][1]").first
            except Exception:
                pass
        return None

    def _open_select_options(self, page: Page, sel: Locator, settle_ms: int = 300) -> list[str]:
        """点开一个 el-select，返回当前弹出层的可见选项文字。

        settle_ms: 展开后等待选项渲染的时间；放号轮询传小值以做到秒级检查。
        """
        try:
            sel.click(timeout=1500)
            page.wait_for_timeout(settle_ms)
            opts = page.locator(".el-select-dropdown__item:visible")
            return [(opts.nth(j).inner_text(timeout=100) or "").strip()
                    for j in range(min(opts.count(), 60))]
        except Exception:
            return []

    def _click_option(self, page: Page, text: str) -> bool:
        """在弹出层里按文字点选一个选项。"""
        try:
            opt = page.locator(".el-select-dropdown__item:visible").filter(has_text=text).first
            if opt.count() and opt.is_visible():
                opt.click(timeout=1500)
                return True
        except Exception:
            pass
        # 兜底：遍历匹配
        try:
            opts = page.locator(".el-select-dropdown__item:visible")
            for j in range(min(opts.count(), 60)):
                o = opts.nth(j)
                if text in (o.inner_text(timeout=100) or ""):
                    o.click(timeout=1500)
                    return True
        except Exception:
            pass
        return False

    def _wait_exam_form_ready(self, page: Page, seconds: int = 30) -> bool:
        """等待考试科目表单真正加载（考试中心下拉的 placeholder 出现）。

        关键修复：不能用 _wait_text(page, "考试")——页面标题、顶部流程条都含"考试"，
        会立刻误判加载完成，刷新后表单还没渲染就去点下拉，导致"未定位到下拉框"刷屏。
        必须等真实下拉框的 placeholder 出现才算就绪。
        """
        end = time.time() + seconds
        while time.time() < end:
            if self._stopped():
                raise PauseSignal()
            if self._el_select_for(page, "考试中心") is not None:
                return True
            page.wait_for_timeout(500)
        return False

    def _select_value_in(self, page: Page, sel: Locator, value: str, label: str,
                         retries: int = 12) -> bool:
        """在某个 el-select 里选中指定文本（精确值），并验证 input 真的变了。

        选中判定：点击后该下拉 input 的 value 变成目标值。避免"点了没生效"被当成成功。
        """
        for _ in range(retries):
            if self._stopped():
                raise PauseSignal()
            for opt_text in self._open_select_options(page, sel):
                if value in opt_text or opt_text in value:
                    if self._click_option(page, opt_text):
                        page.wait_for_timeout(300)
                        try:
                            cur = sel.locator("input").first.input_value(timeout=500) or ""
                        except Exception:
                            cur = ""
                        if cur and (value in cur or cur in value):
                            self._say(f"    {label} 已选：{opt_text[:24]}")
                            return True
            page.keyboard.press("Escape")
            page.wait_for_timeout(1000)  # 级联数据/页面渲染加载时间
        return False

    def _pick_first_available(self, page: Page, make_sel, valid_fn, label: str,
                              rounds: int = 20, poll_ms: int = 0) -> str:
        """展开下拉，逐个尝试有效项，直到真正选中一个；返回选中文字，没选到返回空。

        - valid_fn(txt)->bool 过滤占位项（"请选择/暂无/未开放"）。
        - 第一个被别人抢走（点了没选中）就自动试第二个、第三个……
        - 一轮里全失败（列表可能已变）→ 重新展开再试，共 rounds 轮。
        - poll_ms>0 时为放号轮询模式：本函数内部只做一次快速探查（展开等待缩短、
          不在函数内长等），把"等多久"交给外层循环精确控制到 1 秒一次。
        """
        settle = min(poll_ms, 150) if poll_ms > 0 else 300  # 轮询模式展开只等 150ms，保证秒级节奏
        for _ in range(rounds):
            if self._stopped():
                raise PauseSignal()
            sel = make_sel()
            if sel is None:
                if poll_ms > 0:
                    return ""   # 轮询模式：快速返回，交给外层 1 秒后再查
                page.wait_for_timeout(1000)
                continue
            opts = self._open_select_options(page, sel, settle_ms=settle)
            valid = [t for t in opts if t and valid_fn(t)]
            for txt in valid:
                if self._click_option(page, txt):
                    page.wait_for_timeout(250)
                    try:
                        cur = sel.locator("input").first.input_value(timeout=500) or ""
                    except Exception:
                        cur = ""
                    if cur and (txt in cur or cur in txt):
                        self._say(f"    ✓ {label} 已选：{txt[:24]}")
                        return txt
                # 这一项没选上（可能被别人抢了），重新展开再试下一项
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
            if poll_ms > 0:
                return ""       # 轮询模式：本轮无可选项，立即返回
            page.wait_for_timeout(800)
        return ""

    def _select_center_site(self, page: Page, cand: dict, quiet: bool = True) -> bool:
        """按表格选考试中心/考点；已选中则跳过。返回两项是否都确认选中。

        quiet=True（等待/刷新场景）：找不到下拉框时静默跳过，不导出现场刷屏。
        首轮进入时也应先经 _wait_exam_form_ready 确认表单已加载。
        """
        center = cand.get("center", "")
        site = cand.get("site", "")
        all_ok = True
        for label, value in [("考试中心", center), ("考试点", site)]:
            if not value:
                continue
            sel = self._el_select_for(page, label, label + "名称")
            if sel is None:
                if not quiet:
                    self._say(f"    ⚠ 未定位到「{label}」下拉框")
                all_ok = False
                continue
            try:
                current = sel.locator("input").first.input_value(timeout=500)
            except Exception:
                current = ""
            if value in (current or ""):
                continue
            picked = self._select_value_in(page, sel, value, label)
            if not picked:
                all_ok = False
            else:
                page.wait_for_timeout(600)  # 选完中心给考点级联加载留时间
        return all_ok

    def _step_exam(self, page: Page, cand: dict) -> bool:
        """按表格选中心/考点 → 等 17:00 放号 → 选实际出现的日期和场次。

        返回 True 当且仅当「日期 + 场次」都已真正选中；否则 False。
        run_candidate 只有拿到 True 才会点确认报名。
        """
        self._say("[8/8] 报名预约页：考试中心/考点(表格) + 日期/场次(等5点释放, 选实际第一个)")

        # 防线：若还停在报名须知页，补点下一步推进到有考试中心的表单页
        for _ in range(30):
            t = self._page_text(page, 2500)
            if self._el_select_for(page, "考试中心") is not None:
                break
            if "同意以上协议" in t:
                self._click_right_btn(page, "下一步")
            elif "下一步" in t:
                self._click_right_btn(page, "下一步")
            page.wait_for_timeout(500)

        # 等表单真正加载（用下拉 placeholder 判断，不用"考试"二字误判）
        if not self._wait_exam_form_ready(page, 30):
            self._snapshot(page, "exam_form_not_ready")
            self._say("    ⚠ 考试表单迟迟未加载，已导出现场")
            return False

        # --- 选中心/考点 + 等放号选日期/场次，全在一个循环里 ---
        # 首次选中心/考点；之后若发现表单被清空（刷新或页面自身重绘）就按表格重选。
        # 只有当日期下拉连续多轮都没有名额时才刷新页面触发服务端放号；
        # 刷新后必须先等表单真正加载，再重选中心/考点，期间静默、不导出现场。
        self._say("    已按表格选好考试中心 / 考试点，接下来只等日期和场次。")
        self._status("场次", "等待释放中")
        self._select_center_site(page, cand)

        picked_date = ""
        picked_session = ""
        empty_rounds = 0
        POLL_MS = 1000          # 放号轮询间隔：1 秒检查一次，出现即选
        total_rounds = 600      # 1 秒/轮 → 约 10 分钟窗口

        def date_valid(t: str) -> bool:
            return bool(re.search(r"\d", t)) and not any(
                k in t for k in ("暂无", "请选择", "开放", "无考试")
            )

        def session_valid(t: str) -> bool:
            return bool(t.strip()) and not any(
                k in t for k in ("请选择", "暂无", "无场次")
            )

        for attempt in range(total_rounds):
            if self._stopped():
                raise PauseSignal()

            # 表单可能因刷新被清空：确保中心/考点仍在（静默补选）
            if self._el_select_for(page, "考试中心") is not None:
                self._select_center_site(page, cand)

            # ---- 日期：还没选到才处理 ----
            if not picked_date:
                chosen = self._pick_first_available(
                    page,
                    make_sel=lambda: self._el_select_for(page, "实操考试日期", "考试日期", "实操日期"),
                    valid_fn=date_valid,
                    label="实操考试日期",
                    poll_ms=POLL_MS,   # 秒级轮询：只快速探查一次，没名额立即交给外层等 1 秒
                )
                if chosen:
                    picked_date = chosen
                    self._status("场次", "已选日期，等场次")
                    page.wait_for_timeout(400)
                    continue  # 日期刚选完，下一轮专攻场次

            # ---- 场次：日期选到后才选，选不到就继续等（和日期同一放号窗口）----
            if picked_date and not picked_session:
                chosen = self._pick_first_available(
                    page,
                    make_sel=lambda: self._el_select_for(page, "场次"),
                    valid_fn=session_valid,
                    label="场次",
                    poll_ms=POLL_MS,   # 秒级轮询：只快速探查一次，没名额立即交给外层等 1 秒
                )
                if chosen:
                    picked_session = chosen
                    break  # 日期 + 场次都选齐，退出等待

            # 到这里说明还没选齐：判断是否要刷新触发放号
            if not picked_date:
                empty_rounds += 1
                self._progress(f"正在等待 17:00 释放名额（第 {attempt + 1} 次检查，每秒检查，静默进行）")
                if empty_rounds >= 20:  # 1 秒/轮 → 约 20 秒无日期才刷新一次触发服务端放号
                    self._progress("正在刷新页面加载放号数据（中心/考点按表格静默重选）")
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        self._wait_exam_form_ready(page, 30)  # 关键：等表单真加载
                        self._select_center_site(page, cand)   # 刷新清空表单，按表格重选
                    except Exception as e:
                        self._say(f"    刷新异常：{str(e)[:60]}，继续尝试")
                    empty_rounds = 0
            else:
                self._progress(f"已选日期「{picked_date[:16]}」，正在等待可选场次（静默进行）")
            page.keyboard.press("Escape")
            page.wait_for_timeout(POLL_MS)  # 1 秒后再查，出现名额立即选中

        # 只有日期和场次都选齐才算成功；否则不确认报名
        if not (picked_date and picked_session):
            self._snapshot(page, "exam_not_ready_no_confirm")
            self._say(
                f"    ⚠ 日期/场次未选齐（日期={picked_date or '无'}，场次={picked_session or '无'}），"
                "本轮不点确认报名"
            )
            return False

        self._say(f"    ✓ 时间和场次成功：{picked_date[:16]} / {picked_session[:16]}")
        self._status("场次", "时间和场次成功")
        self._snapshot(page, "exam_before_confirm")
        return True

    def _final_submit_after_verify(self, page: Page) -> None:
        """最后一道验证码人工通过后，自动点「确认报名」完成最终提交。

        用户实测流程：点「确认报名」→ 弹验证 → 本人通过 → 再点一次「确认报名」
        才真正提交。因此验证通过后必须允许再点「确认报名」，不能排除它。

        关键：
        - 每次点击后若又弹出验证，继续人工接管（脚本不识别、不破解验证码）。
        - 页面已给出成功/失败结果时不再点击，避免误操作。
        - 用 exact 精确匹配按钮文字，不误点正文里的说明文字。
        """
        self._say("    验证码已人工通过，自动点「确认报名」完成最终提交……")
        result_re = r"报名成功|预约成功|提交成功|报名已完成|报名失败|预约失败|提交失败"
        for round_no in range(8):
            if self._stopped():
                raise PauseSignal()
            text = self._page_text(page, 2500)
            if re.search(result_re, text):
                self._say("    页面已直接返回结果，无需再次提交")
                return

            # 精确点最终提交按钮：优先「确认报名」（用户实测最终按钮文字），
            # 其次兼容「确定/提交」等其他写法。
            clicked = ""
            for label in ("确认报名", "确定", "提交", "确认提交", "提交报名", "确 定"):
                if self._click_div_text(page, label, exact=True):
                    clicked = label
                    break
            if not clicked:
                page.wait_for_timeout(1000)
                continue
            self._say(f"    ✓ 已自动点「{clicked}」（第 {round_no + 1} 次）")
            page.wait_for_timeout(1500)

            # 点击后可能再次弹出验证：继续人工接管，直到通过
            if self._has_verify(page):
                self._say("    提交时再次弹出验证，继续人工接管……")
                if not self._human_verify_loop(
                    page,
                    "提交时又弹出验证。请本人完成后回到本程序点「我已完成验证，继续执行」。",
                ):
                    raise RuntimeError("提交时多次验证未通过，已停止（脚本不代为破解）")

        self._say("    已完成最终提交，转入结果核验")

    def _step_confirm(self, page: Page) -> tuple[str, str]:
        self._say("点击确认报名……")
        confirmed = (
            self._click_div_text(page, "确认报名") or self._click_div_text(page, "提交报名")
            or self._click_div_text(page, "确认提交") or self._click_div_text(page, "立即报名")
        )
        if not confirmed:
            self._snapshot(page, "confirm_no_button")
            raise RuntimeError("未找到确认报名按钮，已导出现场")

        # 最后一道随机验证：文字点选 / 风景对齐 / 方块滑动，人工接管（脚本不识别不破解）
        self._say("    弹出随机验证 → 人工接管（文字点选 / 风景对齐 / 方块滑动）……")
        self._wait_verify(
            page, 20,
            "最后一步弹出随机验证（文字依次点击 / 风景上下对齐 / 方块滑动对齐）。"
            "请在浏览器窗口里由你本人完成；验证通过后回到本程序点「我已完成验证，继续执行」，"
            "程序会自动再点一次「确认报名」完成最终提交。",
        )
        # 验证通过后：自动点确定/提交，完成最终提交
        self._final_submit_after_verify(page)

        # 结果核验：后端处理需要时间，轮询等明确结果，避免过早判成"待核验"
        text = ""
        for _ in range(30):
            if self._stopped():
                raise PauseSignal()
            text = self._page_text(page, 3000)
            if re.search(r"报名成功|预约成功|提交成功|报名已完成|报名失败|预约失败|提交失败", text):
                break
            page.wait_for_timeout(1000)
        self._snapshot(page, "submit_result")
        if re.search(r"报名成功|预约成功|提交成功|报名已完成", text):
            return "成功", "页面提示报名成功"
        if re.search(r"失败|已满|名额不足|重复报名|已报名|错误", text):
            m = re.search(r".{0,20}(?:失败|已满|名额不足|重复报名|已报名|错误).{0,30}", text)
            return "失败", (m.group(0) if m else "页面提示失败")[:120]
        return "待核验", "已提交，页面未给出明确结果，请查看 captures/submit_result 截图"

    # ---------- 入口 ----------
    def run_candidate(self, candidate: dict) -> tuple[str, str]:
        """执行单个考生完整流程，返回 (状态, 说明)。

        同时把「登录状态」「结果状态」回传给界面：
        - 登录状态：成功 / 未登录（登录页失败或未跳转）
        - 结果状态：报名成功 / 未成功 / 待核验
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            # 此人专属代理：一个浏览器上下文一个出口 IP（彼此隔离，不共用）
            if self.proxy:
                context = browser.new_context(proxy=self.proxy)
                self._say(f"    本考生使用独立代理：{self.proxy.get('server', '')}")
            else:
                context = browser.new_context()
            page = context.new_page()
            self._init_browser_window(context, page)
            # 静默模式：浏览器默认最小化到后台，只有人工验证时才弹出
            self._set_browser_visible(False)
            # 每轮开始重置登录标记
            self._login_ok = False
            self._status("登录", "未登录")
            self._status("结果", "报名中")
            self._status("场次", "等待释放中")
            try:
                self._progress("正在登录（需要验证时会弹出浏览器）")
                self._step_login(page, candidate)   # 成功时内部回传"登录=成功"
                self._progress("正在进入报名流程")
                self._step_enter_booking(page)
                self._progress("正在保存个人资料")
                self._step_profile(page)
                self._progress("正在勾选报名协议")
                self._step_agreement(page)
                self._progress("正在选择考生记录")
                self._step_pick_record(page)
                # 必须日期 + 场次都选齐才点确认报名，否则本轮到此为止
                self._progress("正在选择时间和场次（等待 17:00 放号，静默进行）")
                if not self._step_exam(page, candidate):
                    self._status("结果", "未成功")
                    self._progress("时间和场次未选齐，本轮未提交")
                    return "失败", "日期/场次未选齐，未点确认报名（等 17:00 放号时段再试）"
                self._progress("时间和场次已选齐，正在确认报名")
                status, detail = self._step_confirm(page)
                # 结果状态按真实返回映射给界面
                if status == "成功":
                    self._status("结果", "报名成功")
                elif status == "待核验":
                    self._status("结果", "待核验")
                else:
                    self._status("结果", "未成功")
                self._progress(f"本轮结束：{status}")
                return status, detail
            except PauseSignal:
                self._status("结果", "未成功")
                self._set_browser_visible(True)
                self._progress("已暂停，请在浏览器中完成人工验证")
                return "已暂停", "用户中止或需要人工验证"
            except Exception as e:
                self._snapshot(page, "error")
                self._set_browser_visible(True)
                # 登录阶段就抛错 → 登录状态保持"未登录"；否则登录已成功
                if self._login_ok:
                    self._status("结果", "未成功")
                return "失败", f"{type(e).__name__}: {str(e)[:160]}"
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
