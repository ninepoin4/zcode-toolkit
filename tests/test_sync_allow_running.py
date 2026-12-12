# -*- coding: utf-8 -*-
"""--allow-running 的回归测试。

背景：ZCode 升级会覆盖 app.asar；旧逻辑要求用户“完全退出”后由看护写入，但
Windows 上关窗口只最小化、子进程残留会让看护永远等不到退出，表现为“更新后
补丁一直不生效”。新逻辑允许在客户端运行中直接写 app.asar（当前会话不读，
下次启动生效），从而绕开这个死结。

这些测试钉住三件事：
  1. patcher 确实接受 --allow-running，且守卫真的看它；
  2. sync 在运行中会优先带 --allow-running 立即写，而不是无脑转交看护；
  3. 文件被占用（WinError 5/32）时返回 locked 并回落看护，不误报成补丁损坏。
"""

import contextlib
import inspect
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "zcode-tokenspeed" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sync  # noqa: E402
import zcode_patcher as zp  # noqa: E402


class TestPatcherAllowRunningFlag(unittest.TestCase):
    def test_flag_and_guard_are_wired(self):
        src = inspect.getsource(zp.main)
        self.assertIn("--allow-running", src)
        self.assertIn("args.allow_running", src)

    def test_running_is_refused_without_flag(self):
        argv = ["zcode_patcher.py", "--usage-chart"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(zp, "zcode_running", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(zp.main(), 2)

    def test_running_is_allowed_with_flag(self):
        argv = ["zcode_patcher.py", "--usage-chart", "--allow-running"]
        # 过了守卫后会去探测安装位置；这里用 SystemExit 截断，证明没有在守卫处返回 2。
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(zp, "zcode_running", return_value=True), \
             mock.patch.object(zp, "_resolve_asars", side_effect=SystemExit("stop")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertNotEqual(zp.main(), 2)


class TestSyncPassesAllowRunning(unittest.TestCase):
    def _fake_run(self, returncode=0, stdout="合计 1 项：成功 1，失败 0", stderr=""):
        return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)

    def test_run_patcher_adds_flag(self):
        with mock.patch.object(sync.subprocess, "run", return_value=self._fake_run()) as run, \
             mock.patch.object(sync, "log", lambda _m: None):
            verdict = sync.run_patcher(["--tps-footer"], False, allow_running=True)
        self.assertEqual(verdict, "ok")
        cmd = run.call_args.args[0]
        self.assertIn("--allow-running", cmd)
        self.assertNotIn("--revert", cmd)

    def test_run_patcher_can_combine_revert(self):
        with mock.patch.object(sync.subprocess, "run", return_value=self._fake_run()) as run, \
             mock.patch.object(sync, "log", lambda _m: None):
            sync.run_patcher(["--tps-footer"], True, allow_running=True)
        cmd = run.call_args.args[0]
        self.assertIn("--allow-running", cmd)
        self.assertIn("--revert", cmd)

    def test_locked_verdict(self):
        fake = self._fake_run(
            returncode=1,
            stdout="执行失败：PermissionError: [WinError 5] 拒绝访问。",
        )
        with mock.patch.object(sync.subprocess, "run", return_value=fake), \
             mock.patch.object(sync, "log", lambda _m: None):
            verdict = sync.run_patcher(["--tps-footer"], False, allow_running=True)
        self.assertEqual(verdict, "locked")


class TestSyncAppliesWhileRunning(unittest.TestCase):
    def test_repack_is_deferred_and_prompted(self):
        """重打包级补丁运行中必须转交看护，并在用户会话里弹出“立即重启”询问。"""
        with mock.patch.object(sync, "resolve_wanted",
                               return_value=({"tps_footer": True}, "test")),              mock.patch.object(sync, "check_state", return_value="off"),              mock.patch.object(sync, "run_patcher") as rp,              mock.patch.object(sync, "start_watchdog") as wd,              mock.patch.object(sync, "prompt_force_restart") as pr,              mock.patch.object(sync, "log", lambda _m: None):
            summary = sync.run_sync(echo=False, prompt_restart=True)
        rp.assert_not_called()
        wd.assert_called_once()
        self.assertEqual(wd.call_args.args[0], {"tps_footer": True})
        pr.assert_called_once_with({"tps_footer": True})
        self.assertIn("退出时写入", summary)

    def test_usage_chart_locked_falls_back_to_watchdog(self):
        """字节级补丁运行中写入被占用 → 回落看护，不误报成补丁损坏。"""
        with mock.patch.object(sync, "resolve_wanted",
                               return_value=({"usage_chart": True}, "test")),              mock.patch.object(sync, "check_state", return_value="off"),              mock.patch.object(sync, "run_patcher", return_value="locked"),              mock.patch.object(sync, "start_watchdog") as wd,              mock.patch.object(sync, "log", lambda _m: None):
            summary = sync.run_sync(echo=False)
        wd.assert_called_once()
        self.assertEqual(wd.call_args.args[0], {"usage_chart": True})
        self.assertIn("退出时写入", summary)


class TestForceRestartPrompt(unittest.TestCase):
    """一键重启弹窗：点“是”必须 taskkill 全部 ZCode.exe；点“否”不能动手。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_snooze = sync.PROMPT_SNOOZE
        sync.PROMPT_SNOOZE = Path(self._tmp.name) / "_prompt_snooze.json"

    def tearDown(self):
        sync.PROMPT_SNOOZE = self._orig_snooze
        self._tmp.cleanup()

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def _fake_windll(self, answer):
        import ctypes

        class _User32:
            def MessageBoxW(self, *_a):
                return answer

        class _Windll:
            user32 = _User32()

        return mock.patch.object(ctypes, "windll", _Windll(), create=True)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_yes_kills_all_zcode(self):
        import apply_after_exit
        with mock.patch.object(apply_after_exit, "zcode_running", return_value=True), \
             self._fake_windll(6), \
             mock.patch.object(sync.subprocess, "run") as run, \
             mock.patch.object(sync, "log", lambda _m: None):
            self.assertTrue(sync.prompt_force_restart({"tps_footer": True}))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["taskkill", "/IM"])
        self.assertIn("ZCode.exe", cmd)
        self.assertIn("/F", cmd)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_no_does_not_kill(self):
        import apply_after_exit
        with mock.patch.object(apply_after_exit, "zcode_running", return_value=True), \
             self._fake_windll(7), \
             mock.patch.object(sync.subprocess, "run") as run, \
             mock.patch.object(sync, "log", lambda _m: None):
            self.assertFalse(sync.prompt_force_restart({"tps_footer": True}))
        run.assert_not_called()
        self.assertTrue(sync.PROMPT_SNOOZE.is_file(), "点“稍后”必须记下 snooze")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_snooze_suppresses_prompt(self):
        import ctypes
        import hashlib
        import json
        import time
        import apply_after_exit
        wanted = {"tps_footer": True}
        key = hashlib.sha1(json.dumps(wanted, sort_keys=True, ensure_ascii=False)
                           .encode()).hexdigest()
        sync.PROMPT_SNOOZE.write_text(
            json.dumps({"key": key, "ts": time.time()}), encoding="utf-8")
        calls = []

        class _User32:
            def MessageBoxW(self, *_a):
                calls.append(1)
                return 7

        class _Windll:
            user32 = _User32()

        with mock.patch.object(apply_after_exit, "zcode_running", return_value=True),              mock.patch.object(ctypes, "windll", _Windll(), create=True),              mock.patch.object(sync.subprocess, "run") as run,              mock.patch.object(sync, "log", lambda _m: None):
            self.assertFalse(sync.prompt_force_restart(wanted))
        self.assertEqual(calls, [], "24 小时内不应再次弹窗")
        run.assert_not_called()

    def test_not_running_skips_dialog(self):
        import apply_after_exit
        with mock.patch.object(apply_after_exit, "zcode_running", return_value=False), \
             mock.patch.object(sync.subprocess, "run") as run, \
             mock.patch.object(sync, "log", lambda _m: None):
            self.assertFalse(sync.prompt_force_restart({"tps_footer": True}))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
