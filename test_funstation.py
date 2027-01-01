"""Run with python3 -m unittest; no Pi hardware or real reboot required."""
import importlib.util
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location("funstation", Path(__file__).parent / "pi/funstation.py")
app = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {name: MagicMock() for name in ("evdev", "websocket", "tkinter")}):
    spec.loader.exec_module(app)


class RebootTest(unittest.TestCase):
    def test_games_finish_saving_before_reboot(self):
        calls = MagicMock()
        with patch.dict(app.games_running, {"game.gba": calls.game}, clear=True), \
                patch.object(app.subprocess, "run", calls.run):
            app.reboot()
        self.assertEqual([c[0] for c in calls.mock_calls],
                         ["game.send_signal", "game.terminate", "game.wait", "run"])
        calls.game.send_signal.assert_called_once_with(signal.SIGCONT)
        calls.game.wait.assert_called_once_with(timeout=10)
        calls.run.assert_called_once_with(["sudo", "-n", "systemctl", "reboot"],
                                          check=True, capture_output=True, timeout=10)

    def test_save_timeout_aborts_reboot(self):
        game = MagicMock()
        game.wait.side_effect = subprocess.TimeoutExpired("mgba", 10)
        with patch.dict(app.games_running, {"game.gba": game}, clear=True), \
                patch.object(app.subprocess, "run") as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                app.reboot()
            run.assert_not_called()

    def test_http_reboot_origin_and_errors(self):
        handler = object.__new__(app.Handler)
        handler.path = "/api/reboot"
        handler.send_json = MagicMock()
        handler.send_error = MagicMock()
        with patch.object(app, "reboot") as reboot, patch.object(app.log, "exception"):
            handler.headers = {"Origin": "https://gemflix.site"}
            handler.do_POST()
            handler.send_error.assert_called_once_with(403)
            reboot.assert_not_called()
            handler.headers = {"Origin": "http://localhost:8080"}
            handler.do_POST()
            handler.send_json.assert_called_with({"ok": True})
            reboot.side_effect = subprocess.CalledProcessError(1, "sudo")
            handler.do_POST()
            self.assertEqual(handler.send_json.call_args.args[1], 500)


class EmulatorTest(unittest.TestCase):
    def test_n64_uses_retroarch_and_stays_hidden(self):
        self.assertEqual(app.emulator("Snap.Z64"), ["/opt/funstation/n64/play"])
        self.assertEqual(app.emulator("FireRed.gba"), ["mgba", "-f"])
        with patch.object(app.os.path, "isdir", return_value=True), \
                patch.object(app.os, "listdir", return_value=["Snap.z64", "FireRed.gba"]):
            self.assertEqual([g["file"] for g in app.games()], ["FireRed.gba"])


class ReapTest(unittest.TestCase):
    def test_kills_only_a_hung_n64_game(self):
        p = MagicMock()
        app.reap("Snap.z64", p)
        p.kill.assert_not_called()
        p.wait.side_effect = subprocess.TimeoutExpired("retroarch", 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            app.reap("FireRed.gba", p)
        p.kill.assert_not_called()
        with patch.object(app.log, "warning"):
            app.reap("Snap.Z64", p)
        p.kill.assert_called_once_with()


class KeyboardTest(unittest.TestCase):
    def press(self, code, value=1, kind=None):
        return app.osk_event(MagicMock(type=kind or app.e.EV_KEY, code=code, value=value))

    def test_dpad_moves_and_a_types(self):
        app.osk_show((1, 0))  # q
        with patch.object(app, "tap") as tap:
            self.press(app.e.ABS_HAT0X, -1, app.e.EV_ABS)  # wraps to p
            self.assertEqual(app.osk_at, (1, 9))
            self.press(app.e.ABS_HAT0Y, 1, app.e.EV_ABS)  # down keeps the column
            self.assertEqual(app.osk_at, (2, 9))
            self.press(app.e.ABS_HAT0Y, 1, app.e.EV_ABS)
            self.press(app.e.ABS_HAT0Y, 1, app.e.EV_ABS)  # into the 3-key row: right end
            self.assertEqual(app.osk_at, (4, 2))
            self.press(app.e.ABS_HAT0Y, -1, app.e.EV_ABS)  # back up: right end of the long row
            self.assertEqual(app.osk_at, (3, 9))
            self.press(app.e.BTN_SOUTH)
            tap.assert_called_with(app.e.KEY_MINUS)
            self.press(app.e.BTN_EAST)
            tap.assert_called_with(app.e.KEY_BACKSPACE)
            self.assertFalse(self.press(app.e.BTN_TL))  # LB still changes the volume
            self.press(app.e.BTN_START)  # Menu: Enter, and the keyboard goes away
            tap.assert_called_with(app.e.KEY_ENTER)
        self.assertIsNone(app.osk_at)


class PopupTest(unittest.TestCase):
    def test_ad_tabs_close_and_app_comes_back(self):
        tabs = [{"type": "page", "id": "L", "url": app.LAUNCHER},
                {"type": "page", "id": "G", "url": "https://gemflix.site/movie/1"},
                {"type": "page", "id": "AD", "url": "https://stake.com/?c=x"},
                {"type": "page", "id": "X", "url": "chrome://omnibox-popup.top-chrome/"},
                {"type": "iframe", "id": "F", "url": "https://player.example/"}]
        calls = []
        cdp = lambda path, method="GET": calls.append(path) or app.json.dumps(tabs).encode()
        with patch.dict(app.WEBAPPS, {"gemflix": "https://gemflix.site/"}, clear=True), \
                patch.object(app, "cdp", cdp), patch.object(app, "show_tab") as show, patch.object(app, "fg", "gemflix"):
            app.close_popups()
            show.assert_called_once_with("https://gemflix.site/")
            self.assertEqual(calls, ["/json/list", "/json/close/AD"])
            calls.clear(); show.reset_mock(); tabs.pop(2)
            app.close_popups()
            show.assert_not_called()
            self.assertEqual(calls, ["/json/list"])


class HomeTest(unittest.TestCase):
    def test_stuck_page_neither_delays_the_launcher_nor_queues_presses(self):
        shown = []
        stuck = app.threading.Event()
        frames = lambda t: stuck.wait(5) and []  # Jellyfin's page not answering CDP
        with patch.object(app, "show_tab", shown.append), patch.object(app, "tab"), patch.object(app, "frames", frames), \
                patch.object(app, "fg", "jellyfin"), patch.object(app, "bg", []), \
                patch.dict(app.WEBAPPS, {"jellyfin": "https://jf/"}, clear=True), patch.object(app, "home_done", 0.0):
            t0 = app.time.monotonic()
            presses = [app.threading.Thread(target=app.home) for _ in range(5)]  # mashing, plus a Bluetooth double
            for p in presses:
                p.start()
            for p in presses:
                p.join()
            self.assertLess(app.time.monotonic() - t0, 1)
            self.assertEqual(shown, [app.LAUNCHER])
            self.assertEqual((app.fg, app.bg), ("launcher", ["jellyfin"]))
            app.home()  # still inside the 0.5 s window: dropped
            self.assertEqual(shown, [app.LAUNCHER])
            app.home_done = 0.0
            app.home()  # a real second press resumes Jellyfin
            self.assertEqual(shown, [app.LAUNCHER, "https://jf/"])
            stuck.set()


class FramesTest(unittest.TestCase):
    def test_nested_player_frames_belong_to_their_tab(self):
        targets = [{"id": "P2", "type": "iframe", "parentId": "P1"},  # listed before its parent
                   {"id": "P1", "type": "iframe", "parentId": "G"},
                   {"id": "G", "type": "page"},
                   {"id": "L", "type": "page"},
                   {"id": "Y", "type": "iframe", "parentId": "L"},
                   {"id": "W", "type": "worker", "parentId": "G"}]  # Jellyfin's worker never answers
        with patch.object(app, "cdp", return_value=app.json.dumps(targets).encode()):
            self.assertEqual([t["id"] for t in app.frames({"id": "G"})], ["P2", "P1", "G"])


if __name__ == "__main__":
    unittest.main()
