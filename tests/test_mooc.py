"""mooc 核心行为的最小回归测试（不依赖网络）。"""
from __future__ import annotations

import io
import os
import time

from mooc.app import Account, read_accounts
from mooc.cli import Console
from mooc.app import AccountResult, Runner
from mooc.app import ResumeState


def test_read_accounts_from_csv(tmp_path):
    csv_file = tmp_path / "accounts.csv"
    csv_file.write_text(
        "序号,学号,姓名,登录密码\n"
        "1,20260021001,王梓涵,a111220\n"
        "2,20260021002,李四,a111221\n"
        "3,20260021002,重复,a111221\n",
        encoding="utf-8-sig",
    )
    accounts = read_accounts(str(csv_file))
    assert [a.username for a in accounts] == ["20260021001", "20260021002"]
    assert accounts[0].name == "王梓涵"
    assert accounts[0].password == "a111220"


def test_state_key_and_ttl(tmp_path):
    path = str(tmp_path / "state.json")
    state = ResumeState(path=path)
    account = Account("20260021001", "王梓涵", "a111220")
    assert not state.is_done(account, "https://yit.xinghanjjkj.com")
    state.mark_done(account, "https://yit.xinghanjjkj.com")
    assert state.is_done(account, "https://yit.xinghanjjkj.com")
    assert not state.is_done(account, "https://other.example")
    state.finished["https://yit.xinghanjjkj.com|20260021001"] = time.time() - 25 * 3600
    assert state.prune() == 1
    assert not state.is_done(account, "https://yit.xinghanjjkj.com")


def test_state_roundtrip(tmp_path):
    path = str(tmp_path / "state.json")
    state = ResumeState(path=path)
    state.mark_done(Account("u1", "n1", "p1"), "https://yit.xinghanjjkj.com")
    state.save()
    loaded = ResumeState.load(path)
    assert loaded.is_done(Account("u1", "n1", "p1"), "https://yit.xinghanjjkj.com")


def test_console_only_active_rows_and_summary():
    """终端只保留正在并行的账号；结束后移出活动区，只在屏幕输出汇总。"""
    from mooc.cli import AccountLine, _coerce

    stream = io.StringIO()
    console = Console(stream=stream)
    console.start("a", AccountLine("20260021001", "王梓涵", "刷课中", "10% 已完成"))
    console.update("a", AccountLine("20260021001", "王梓涵", "刷课中", "60% 已完成"))
    assert "a" in console._rows  # 活动列表中
    console.finish("a", AccountLine("20260021001", "王梓涵", "完成", "12/12 节点"))
    assert "a" not in console._rows  # 结束后立刻移出，不再占用屏幕
    assert "a" not in console._bars  # 对应 tqdm 条也被回收
    console.summary("总计 2 账号: done=1 waiting=1")
    text = stream.getvalue()
    assert "总计 2 账号" in text
    # 旧字符串仍可兼容解析
    assert _coerce("20260021002 李四 等待").username == "20260021002"


def test_console_ansi_in_place_refresh():
    """TTY 下用 tqdm + ANSI 光标上移/清行实现原地刷新，绝不向下堆叠。"""
    from mooc.cli import Console, AccountLine

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    stream = FakeTTY()
    console = Console(stream=stream, total=1)
    console.start("a", AccountLine("20260021001", "王梓涵", "刷课中", "登录中"))
    console.update("a", AccountLine("20260021001", "王梓涵", "刷课中", "44% 节点 8/17"))
    # tqdm 条里含百分比、速率、ETA 与彩色虚线
    assert "44%" in console._row_text(console._bars["a"])
    assert "\033[" in console._row_text(console._bars["a"])  # 状态色
    console.finish("a", AccountLine("20260021001", "王梓涵", "完成", "17/17 节点"))
    console.summary("总计 1 账号: done=1")
    out = stream.getvalue()
    assert "\033[" in out and "\033[K" in out  # 光标控制 + 清行
    assert "\033[?25h" in out  # 结束时恢复光标
    assert "总计 1 账号" in out  # 汇总确实输出


def test_console_non_tty_degrades_to_log():
    """非 TTY 下不写任何 ANSI 控制字符，只输出精简日志。"""
    from mooc.cli import AccountLine

    stream = io.StringIO()
    console = Console(stream=stream, total=1)
    console.start("a", AccountLine("20260021001", "王梓涵", "刷课中", "登录中"))
    console.update("a", AccountLine("20260021001", "王梓涵", "刷课中", "50% 节点 5/10"))
    console.finish("a", AccountLine("20260021001", "王梓涵", "完成", "10/10 节点"))
    console.summary("总计 1 账号: done=1")
    out = stream.getvalue()
    assert "\033[" not in out  # 日志里绝不混入 ANSI
    assert "[完成] 20260021001" in out  # 结束账号留精简记录
    assert "总计 1 账号" in out


def test_startup_animation_static_when_not_tty():
    """非 TTY 下退化为静态大字：不写 ANSI 控制序列，仍显示 YITCAT 与版本作者。"""
    from mooc.cli import play_startup_animation

    stream = io.StringIO()
    play_startup_animation(stream=stream, duration=0.01)
    out = stream.getvalue()
    assert "\033[" not in out          # 日志里不混入转义序列
    assert "YITCAT" in out
    assert "Jay" in out


def test_startup_animation_tty_uses_cursor_control():
    """TTY 下逐字母弹出：有光标隐藏/恢复与上移重绘，且播完保留画面。"""
    from mooc.cli import play_startup_animation

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    stream = FakeTTY()
    play_startup_animation(stream=stream, duration=0.05)
    out = stream.getvalue()
    assert "\033[?25l" in out and "\033[?25h" in out   # 隐藏/恢复光标
    assert "\033[A" in out or "\033[5A" in out         # 上移重绘
    assert "\033[38;2;" in out                         # 青蓝真彩渐变
    assert "Author: Jay" in out
    assert not out.rstrip().endswith("\033[0m") or "Jay" in out


def test_tqdm_bar_is_colored_and_gbk_safe():
    """tqdm 进度条用彩色虚线，含百分比/速率/ETA，且全部字符 GBK 可编码。"""
    from mooc.cli import Console, AccountLine

    class FakeTTY(io.StringIO):
        def isatty(self):
            return True

    console = Console(stream=FakeTTY(), total=1, mininterval=0)
    console.start("a", AccountLine("20260021001", "王梓涵", "刷课中", "44% 节点 8/17"))
    text = console._row_text(console._bars["a"])
    assert "44%" in text                 # 百分比
    assert "\033[" in text              # 状态色（tqdm colour）
    assert "=" in text and "-" in text   # 彩色虚线条
    text.encode("gbk")                   # 全部字符 GBK 可编码
    console.finish("a", AccountLine("20260021001", "王梓涵", "完成", "17/17 节点"))


def test_cli_short_options_and_aliases(tmp_path):
    """短选项为主，长选项与中文别名保持兼容。"""
    from mooc.cli import build_parser

    parser = build_parser()
    short = parser.parse_args(["-w", "5", "-l", "a,b", "-d"])
    assert (short.workers, short.whitelist, short.dry_run) == (5, "a,b", True)

    long = parser.parse_args(["--workers", "3", "--whitelist", "c", "--dry-run"])
    assert (long.workers, long.whitelist, long.dry_run) == (3, "c", True)

    chinese = parser.parse_args(["--并行", "2", "--白名单", "d", "--试运行"])
    assert (chinese.workers, chinese.whitelist, chinese.dry_run) == (2, "d", True)


def test_runner_dry_run_and_invalid_persistence(tmp_path):
    from mooc.core import StudyOptions

    state_path = str(tmp_path / "state.json")
    state = ResumeState(path=state_path)
    accounts = [Account("bad", "坏账号", "wrong")]
    runner = Runner(
        accounts=accounts,
        options=StudyOptions(base_url="https://yit.xinghanjjkj.com"),
        state=state,
        console=Console(stream=io.StringIO()),
        workers=1,
        dry_run=True,
    )
    results = runner.run()
    assert results["https://yit.xinghanjjkj.com|bad"].status == "skipped"
    # 每个账号的明细写入结果文件（屏幕不再逐个打印）
    assert os.path.exists(runner.result_path)


def test_ctrl_c_marks_interrupted_and_saves_state(tmp_path):
    """模拟 Ctrl+C：请停止后账号标记为已中断，且不会被误记入断点完成。"""
    import threading
    from unittest.mock import patch

    from mooc.core import StudyOptions

    state_path = str(tmp_path / "state.json")
    state = ResumeState(path=state_path)
    account = Account("u1", "甲", "p1")
    stop = threading.Event()
    runner = Runner(
        accounts=[account],
        options=StudyOptions(base_url="https://x"),
        state=state,
        console=Console(stream=io.StringIO()),
        workers=1,
        stop_event=stop,
    )

    # 模拟一个正在刷课的客户端：login 正常，但 study_course 因停止标志返回未完成
    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def login(self):
            pass

        def get_courses(self):
            course = type("C", (), {"closed": False, "finished": False, "id": 1})()
            return [course]

        def study_course(self, course):
            return __import__("mooc.core", fromlist=["StudyStats"]).StudyStats(0, 0, 0, 0)

        def close(self):
            pass

    # 预置停止标志，模拟账号跑到检查点时收到中断
    stop.set()
    with patch("mooc.app.YingHua", FakeClient):
        results = runner.run()

    res = results["https://x|u1"]
    assert res.status == "interrupted"
    assert not state.is_done(account, "https://x")  # 中断账号绝不能记入完成
    assert os.path.exists(state_path)  # 进度正常落盘
