# -*- coding: utf-8 -*-
"""voice_bridge 播放状态机回归测试（不连真机、不连 MCP）

覆盖"结束态"的几种处置：
  1. 正常播完              -> 推下一首
  2. 加载失败（进度一直 0）-> 只跳过这首，队列保留
  3. 连续 N 首加载失败     -> 停止并清空队列
  4. 播到一半被关机        -> 停止并清空队列（老规则，不能改坏）
  5. 播过之后进度归零      -> 判设备重启（老规则）
  6. 从没播起来            -> 不能判重启（否则会误清队列）

跑法：python test_playback_state.py
"""

import os
import sys
import tempfile
import time

import voice_bridge
from voice_bridge import (
    MAX_CONSECUTIVE_LOAD_FAIL,
    Player,
    REBOOT_OFFSET_MS,
)

# 测试里不输出业务日志
voice_bridge.log = lambda *a, **k: None


class FakeClient:
    """只实现状态查询；推送/播报由 FakePlayer 打桩。"""

    def __init__(self):
        self.status = {}

    def call_tool(self, name, args=None):
        if name == "xiaodu_get_device_status":
            return self.status
        return ""


class FakePlayer(Player):
    def __init__(self, songs, state_path=None):
        super().__init__(FakeClient(), state_path=state_path)
        self.spoken = []
        self.pushed = []
        self.queue = [
            {
                "song_id": f"plugin:{i}",
                "title": title,
                "artist": artist,
                "duration_ms": 200000,
                "source": "plugin",
                "track_id": "",
                "plugin_item": {},
            }
            for i, (title, artist) in enumerate(songs)
        ]
        self.index = -1

    def speak(self, text):
        self.spoken.append(text)

    def push_url(self, url):
        self.pushed.append(url)
        return True

    def resolve_url(self, item):
        return "http://127.0.0.1:8765/stream/t/" + item["song_id"]

    def prefetch(self, i):  # 测试里不要后台线程
        pass


def start(player):
    """点第一首，并把"刚推送"的宽限期拨过去。"""
    assert player.play_index(0), "第一首应该能播"
    player.last_push_ts = 0


def status(offset_ms, activity):
    return {"audio": {"offset_ms": offset_ms, "activity": activity}}


# ---------------------------------------------------------------- 正常连播
def test_finished_goes_next():
    p = FakePlayer([("演员", "薛之谦"), ("污点证人 (Live)", "薛之谦")])
    start(p)
    p.note_progress(status(199000, "PLAYING"))
    assert p.handle_finished("FINISHED", 199000) == "next"
    assert p.playing and p.index == 1
    assert len(p.pushed) == 2, "播完应该推出第二首"


# ---------------------------------------------------------------- 加载失败
def test_load_fail_skips_and_keeps_queue():
    p = FakePlayer([("演员", "薛之谦"), ("污点证人 (Live)", "薛之谦"), ("认真的雪", "薛之谦")])
    start(p)
    p.note_progress(status(0, "STOPPED"))
    assert p.handle_finished("STOPPED", 0) == "skipped"
    assert p.playing and p.index == 1, "应该跳到第二首并继续播"
    assert len(p.queue) == 3, "加载失败不能清空队列"
    assert len(p.pushed) == 2


def test_two_load_fails_stop():
    assert MAX_CONSECUTIVE_LOAD_FAIL == 2, "下面的用例按 2 首写"
    p = FakePlayer([("a", "x"), ("b", "x"), ("c", "x")])
    start(p)
    p.note_progress(status(0, "STOPPED"))
    assert p.handle_finished("STOPPED", 0) == "skipped"
    p.note_progress(status(0, "STOPPED"))
    assert p.handle_finished("STOPPED", 0) == "stopped-load-fail"
    assert not p.playing and p.queue == [], "连续两首失败才停并清队列"


def test_queue_ended_when_last_song_fails():
    p = FakePlayer([("演员", "薛之谦")])
    start(p)
    p.note_progress(status(0, "STOPPED"))
    assert p.handle_finished("STOPPED", 0) == "queue-ended"
    assert not p.playing


# ---------------------------------------------------------------- 老规则回归
def test_mid_song_interrupt_still_stops():
    p = FakePlayer([("演员", "薛之谦"), ("污点证人 (Live)", "薛之谦")])
    start(p)
    p.note_progress(status(100000, "PLAYING"))
    assert p.handle_finished("STOPPED", 30000) == "stopped-interrupted"
    assert not p.playing and p.queue == [], "播到一半被打断仍要停并清队列"


def test_reboot_after_real_play():
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")])
    start(p)
    p.last_push_ts = 0
    p.note_progress(status(100000, "PLAYING"))
    assert p.device_rebooted(status(0, "IDLE")) is True


def test_no_reboot_when_never_played():
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")])
    start(p)
    p.last_push_ts = 0
    p.note_progress(status(0, "STOPPED"))
    assert p.device_rebooted(status(0, "IDLE")) is False, "没播起来不是重启"


def test_progress_resets_load_fail_counter():
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")])
    start(p)
    p._load_fail_count = 1
    p.note_progress(status(REBOOT_OFFSET_MS + 2000, "PLAYING"))
    assert p._load_fail_count == 0, "真的播起来了，失败计数要清零"


# ---------------------------------------------------------------- 断点续播
def _tmp_state():
    return os.path.join(tempfile.mkdtemp(prefix="xd_state_"), "bridge_state.json")


def test_save_and_adopt_while_playing():
    path = _tmp_state()
    p = FakePlayer([("演员", "薛之谦"), ("污点证人 (Live)", "薛之谦")], state_path=path)
    start(p)
    assert os.path.isfile(path), "play_index 后应该存盘"

    # 模拟桥被杀→重启：新进程读同一个状态文件，设备此刻正在播
    q = FakePlayer([("x", "y")], state_path=path)
    q.client.status = status(30000, "PLAYING")
    assert q.load_state() is True
    assert q.playing and q.index == 0 and len(q.queue) == 2
    assert q._max_offset_ms == 30000, "接管后不能把已播的进度当 0"


def test_no_adopt_when_not_playing():
    path = _tmp_state()
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")], state_path=path)
    start(p)
    for act in ("IDLE", "STOPPED", "FINISHED"):
        q = FakePlayer([("x", "y")], state_path=path)
        q.client.status = status(30000, act)
        assert q.load_state() is False, f"{act} 状态不该接管（关机防护）"


def test_no_adopt_when_too_early():
    path = _tmp_state()
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")], state_path=path)
    start(p)
    q = FakePlayer([("x", "y")], state_path=path)
    q.client.status = status(REBOOT_OFFSET_MS - 500, "PLAYING")  # 还在建流
    assert q.load_state() is False


def test_no_adopt_when_push_too_old():
    path = _tmp_state()
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")], state_path=path)
    start(p)
    p.last_push_ts = time.time() - 9999
    p.save_state()
    q = FakePlayer([("x", "y")], state_path=path)
    q.client.status = status(30000, "PLAYING")
    assert q.load_state() is False, "推送太久远，可能早就不是这首了"


def test_stop_invalidates_state():
    path = _tmp_state()
    p = FakePlayer([("演员", "薛之谦"), ("b", "x")], state_path=path)
    start(p)
    p.stop(reason="测试")
    q = FakePlayer([("x", "y")], state_path=path)
    q.client.status = status(30000, "PLAYING")
    assert q.load_state() is False, "主动停止后重启不该续播"


TESTS = [
    test_finished_goes_next,
    test_load_fail_skips_and_keeps_queue,
    test_two_load_fails_stop,
    test_queue_ended_when_last_song_fails,
    test_mid_song_interrupt_still_stops,
    test_reboot_after_real_play,
    test_no_reboot_when_never_played,
    test_progress_resets_load_fail_counter,
    test_save_and_adopt_while_playing,
    test_no_adopt_when_not_playing,
    test_no_adopt_when_too_early,
    test_no_adopt_when_push_too_old,
    test_stop_invalidates_state,
]


def main():
    failed = 0
    for t in TESTS:
        try:
            t()
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
        else:
            print(f"PASS  {t.__name__}")
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())