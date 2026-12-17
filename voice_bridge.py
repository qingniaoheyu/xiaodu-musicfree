# -*- coding: utf-8 -*-
"""小度语音点歌 完整播放器（懒加载 + 同歌手连播 + 上一首/下一首）

语音口令：
    本地 <歌名>      → 搜歌（第一首精确 + 同歌手连播）
    本地 音乐        → 播网易云新歌榜
    下一首           → 切下一首
    上一首           → 回到上一首
    停止 / 暂停      → 停止

机制：
    1. 队列存元数据（不预取流），播到哪首才调 /api/resolve 取 URL（懒加载）
    2. 预取下一首，隐藏转码延迟
    3. 轮询设备状态判断"播完"，自动下一首
"""

import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

import mcp_call
import token_manager

# ---------------------------------------------------------------------------
# 日志编码加固（重要）
#
# daemon 用 Start-Process -RedirectStandardOutput 拉起本进程时，stdout 的
# encoding 是系统 ANSI 代码页（中文 Windows 为 GBK/cp936），无法编码 ▶ ⚠ ◀
# 这类字符，print() 会抛 UnicodeEncodeError。
#
# 这个异常一旦发生在业务代码中间，会直接打断调用栈：推送后的 speak()、
# 连播状态维护、以及"设备离线→stop() 清队列"的防护逻辑统统会被跳过。
# 因此这里把 stdout/stderr 强制成 UTF-8，并且所有日志都走 log()，
# 由 log() 兜住任何编码异常，保证日志永远不可能中断播放逻辑。
# ---------------------------------------------------------------------------
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass


def log(msg=""):
    """安全打印：任何输出异常都被吞掉，绝不影响主流程。"""
    try:
        print(msg, flush=True)
    except Exception:
        try:
            text = str(msg).encode("ascii", "replace").decode("ascii")
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
        except Exception:
            pass

# 设备标识从 device.json 读取（该文件已被 .gitignore 排除，不提交到仓库）
def _load_device():
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "device.json")
    try:
        with open(cfg_path, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
            return d.get("cuid", ""), d.get("client_id", "")
    except (OSError, ValueError):
        return "", ""

CUID, CLIENT_ID = _load_device()
LOCAL_SERVICE = "http://127.0.0.1:8765"
# 断点续播状态文件：桥重启（崩溃/更新代码）后用它接管还没播完的那首
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge_state.json")

SONG_PATTERNS = [r"本地[，,]?(.+)"]
NEWSONG_WORDS = ["音乐", "歌单", "随便", "来点歌", "放首歌", "推荐"]
NEXT_WORDS = ["下一首", "下一曲", "切歌", "换一首", "下一"]
PREV_WORDS = ["上一首", "上一曲", "回到上一首", "上一"]
STOP_WORDS = ["停止", "别放了", "不听了", "停"]

# 连播检查周期（秒）
POLL_SEC = 5
# 推歌后的冷却期（秒）：这段时间内不判"播完"，避免设备还没开始播就误判
COOLDOWN_SEC = 15
# 连续多少次判定离线才真正停止。
# 说明：list_user_devices 返回空（""/[]/{}）是**非常明确**的"设备不在线"，
# 不是网络抖动（网络抖动会抛异常 → 返回 None）。实测只要返回空，
# 设备就是真关机了。所以这里取 1：一确认就停，绝不给"关机期间把队列
# 一路推完、开机正好接上"留机会。
OFFLINE_CONFIRM = 1
# 判定"真播完"的进度余量（毫秒）。
# 云端 offset 通常略小于总时长，留一点余量；否则正常播完会被误判成中断。
END_MARGIN_MS = 8000
# 进度小于该值视为"播放器被重置"（设备重启后 offset 归零）
REBOOT_OFFSET_MS = 3000
# 推送后的宽限期（秒）：这段时间内 offset=0 属于正常建流，不判重启
REBOOT_GRACE_SEC = 20
# 设备状态"未知"（网络异常）最多容忍多久；超过就停止连播并清队列，
# 避免网络长期不好时队列一直留着，设备一开机就接着播。
UNKNOWN_GRACE_SEC = 60
# next() 连续多少首推送失败就判定设备不可用，立即停止并清空队列。
# 防止"设备关机期间把整条队列挨个推一遍，开机正好接上"。
MAX_CONSECUTIVE_PUSH_FAIL = 2
# 连续多少首"加载失败"就判定音源/服务端有问题，停止并清空队列。
# 注意跟上面的"推送失败"是两回事：推送是 MCP 层被拒（设备不可用）；
# 这里是推送成功、设备也在线，但从头到尾进度一直是 0 —— 说明设备拿不到
# 音频（服务端 500/坏文件）。这种失败不能清队列，否则一首歌坏掉就把整张
# 列表废了（"演员"下一首放不出来、按下一首却说没歌，就是这个原因）。
MAX_CONSECUTIVE_LOAD_FAIL = 2


class Player:
    def __init__(self, client, state_path=None):
        self.client = client
        self.state_path = state_path   # 断点续播：None 表示不落盘（测试用）
        self.queue = []       # 元数据列表 [{song_id,title,artist,duration_ms,source,track_id,plugin_item}]
        self.index = -1
        self.playing = False
        self.current_url = ""
        self.current_duration_ms = 0
        self.last_push_ts = 0          # 上次推歌时间（用于冷却）
        self._null_audio_count = 0     # 连续几次查到 audio=null
        self._offline_count = 0        # 连续几次判定设备离线
        self._unknown_since = 0.0      # 设备状态开始"未知"的时间戳
        self._max_offset_ms = 0        # 本首推送后见过的最大进度（判"真播起来了没"）
        self._load_fail_count = 0      # 连续几首"加载失败"（设备在线但进度一直为 0）
        self._prefetch_lock = threading.Lock()
        self._prefetched = {}  # index -> url

    def speak(self, text):
        try:
            self.client.call_tool("xiaodu_speak", {
                "text": text, "cuid": CUID, "client_id": CLIENT_ID,
            })
        except Exception:
            pass

    def push_url(self, url):
        """推送音频给小度。

        注意：MCP 在推送失败时**不抛异常**，而是返回字符串
        「资源推送失败：目标设备当前不可用…」；成功返回「资源推送成功」。
        所以必须检查返回值，否则设备关机时会把失败当成成功，
        队列继续往下播 —— 这正是"关机后后台一直在播"的根源之一。
        """
        try:
            result = self.client.call_tool("push_resource_to_xiaodu", {
                "resource_type": "audio",
                "audio_url": url,
                "cuid": CUID,
                "client_id": CLIENT_ID,
            })
        except Exception as e:
            log(f"  [X] 推送异常: {e}")
            return False

        # call_tool 可能返回 dict（含 isError）或已解析的字符串
        if isinstance(result, dict):
            if result.get("isError"):
                log(f"  [X] 推送被拒: {result}")
                return False
            text = " ".join(
                c.get("text", "") for c in (result.get("content") or [])
                if isinstance(c, dict)
            ) or json.dumps(result, ensure_ascii=False)
        else:
            text = str(result or "")

        if "失败" in text or "不可用" in text:
            log(f"  [X] 推送失败: {text}")
            return False
        return True

    def resolve_url(self, item):
        """调 /api/resolve 单首取流（懒加载）。"""
        params = {
            "song_id": item.get("song_id", ""),
            "source": item.get("source", ""),
            "track_id": item.get("track_id", ""),
            "title": item.get("title", ""),
            "artist": item.get("artist", ""),
            "duration_ms": item.get("duration_ms", "0"),
            "plugin_item": json.dumps(item.get("plugin_item", {}), ensure_ascii=False),
        }
        url = f"{LOCAL_SERVICE}/api/resolve?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("url") if data.get("ok") else None

    def play_index(self, i):
        if i < 0 or i >= len(self.queue):
            return False
        item = self.queue[i]

        # 优先用预取好的 URL
        url = self._prefetched.pop(i, None)
        if not url:
            log(f"  取流中: {item.get('title','')}...")
            url = self.resolve_url(item)
        if not url:
            log(f"  [X] 取流失败: {item.get('title','')}")
            # 不在这里 speak，由调用方（next 静默跳过 / 首曲点歌失败）决定是否提示
            return False

        # 先推送，成功才认为进入播放态。
        # 推送失败时绝不设置 playing=True，否则设备关机后队列会被反复推进。
        if not self.push_url(url):
            log(f"  [X] 推送失败，未进入播放态: {item.get('title','')}")
            return False

        self.index = i
        self.current_url = url
        self.current_duration_ms = int(item.get("duration_ms", 0) or 0)
        self.playing = True
        self.last_push_ts = time.time()
        self._null_audio_count = 0
        self._max_offset_ms = 0
        log(f"  > 播放[{i+1}/{len(self.queue)}] {item.get('title','')} - {item.get('artist','')}")
        self.speak(f"正在为你播放{item.get('title','')}")
        # 预取下一首
        self.prefetch(i + 1)
        self.save_state()
        return True

    def prefetch(self, i):
        """后台预取下一首的 URL，隐藏转码延迟。"""
        if i < 0 or i >= len(self.queue) or i in self._prefetched:
            return
        item = self.queue[i]

        def _do():
            try:
                url = self.resolve_url(item)
                if url:
                    self._prefetched[i] = url
                    log(f"  预取好下一首: {item['title']}")
            except Exception as e:
                log(f"  预取失败: {e}")

        t = threading.Thread(target=_do, daemon=True)
        t.start()

    def next(self):
        """切下一首；若当前这首取流/推送失败，自动跳过继续往后找能播的。"""
        start = self.index + 1
        i = start
        consecutive_fail = 0
        while i < len(self.queue):
            if self.play_index(i):
                return True
            # 取流或推送失败，跳过，继续下一首
            consecutive_fail += 1
            log(f"  跳过取流/推送失败的歌，继续下一首")
            # 连续多首都推不出去，通常意味着设备已离线/关机。
            # 这时必须立刻停，否则会趁设备不在把整条队列挨个推一遍，
            # 设备一开机正好接上第一首 —— 这就是"关机后重开还在播"。
            if consecutive_fail >= MAX_CONSECUTIVE_PUSH_FAIL:
                log(f"  ! 连续 {consecutive_fail} 首推送失败 -> 判定设备不可用，停止并清空队列")
                self.stop(reason="连续推送失败（设备离线/关机）")
                return False
            i += 1
        # 队列里从 start 往后都没有能播的。
        # 这里必须彻底复位：否则 playing 保持 True，外层轮询会一直
        # 重复调用 next()，而 next() 又不断 speak —— 表现为"关机后还在后台动"。
        self.speak("后面没有能播放的歌了")
        self.playing = False
        self.index = -1
        self._prefetched = {}
        self.current_url = ""
        self.save_state()
        return False

    def prev(self):
        if self.index > 0:
            return self.play_index(self.index - 1)
        return False

    def stop(self, *, reason="", tell_device=False):
        """停止播放并清空队列。

        关键顺序：**先清队列，再做任何可能失败的事**。
        之前把 speak()/log 放在清队列之前，一旦日志或网络报错，
        队列就清不掉、playing 一直是 True —— 这就是"关机后后台一直在播"
        的成因。现在任何异常都不可能阻止状态被重置。

        tell_device=True 时额外让小度真正停止播放（用户主动喊"停止"的场景）。
        设备离线/关机导致的停止不要传 True，避免对已关机设备发指令。
        """
        # 1) 先无条件重置内部状态（不可能失败）
        self.playing = False
        self.queue = []
        self.index = -1
        self._prefetched = {}
        self.current_url = ""
        self._null_audio_count = 0
        self._offline_count = 0
        self._unknown_since = 0.0
        self._max_offset_ms = 0
        self._load_fail_count = 0

        # 2) 再尝试通知设备与记录日志（失败也不影响上面的重置）
        if tell_device:
            try:
                self.speak("好的，已停止")
            except Exception:
                pass
        log(f"  # 已停止{('（' + reason + '）') if reason else ''}，队列已清空")
        self.save_state()

    # ---------------- 断点续播 ----------------
    def save_state(self):
        """把队列/进度写盘，供重启后接管（写失败绝不影响播放）。"""
        if not self.state_path:
            return
        data = {
            "queue": self.queue,
            "index": self.index,
            "playing": self.playing,
            "current_url": self.current_url,
            "current_duration_ms": self.current_duration_ms,
            "last_push_ts": self.last_push_ts,
            "saved_at": time.time(),
        }
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except (OSError, TypeError, ValueError) as e:
            log(f"  [X] 状态存盘失败: {e}")

    def load_state(self):
        """启动时尝试接管上次没播完的那首。

        只有在【设备此刻确实在播】时才接管：
          - activity == PLAYING 且进度已过建流期（> REBOOT_OFFSET_MS）
          - 进度没超出本首总时长（说明播的还是这首）
          - 推送时间也在合理窗口内（总时长 + 180s）
        设备一旦是 IDLE/STOPPED/FINISHED（关机、播完、被别的音乐占着），
        一律不接管，队列作废 —— 保证"关机后不自动播"的防护不被破坏。
        """
        if not self.state_path or not os.path.isfile(self.state_path):
            return False
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return False

        queue = data.get("queue") or []
        # 注意 index 可能是 0，不能写 int(x or -1)（0 会被吞掉）
        raw_index = data.get("index")
        index = int(raw_index) if raw_index is not None else -1
        url = data.get("current_url") or ""
        duration = int(data.get("current_duration_ms") or 0)
        pushed = float(data.get("last_push_ts") or 0)
        if not (data.get("playing") and queue and 0 <= index < len(queue) and url):
            return False

        st = self.device_status()
        audio = st.get("audio") if isinstance(st, dict) else None
        if not isinstance(audio, dict):
            return False
        activity = (audio.get("activity") or "").upper()
        offset = int(audio.get("offset_ms") or 0)
        if activity != "PLAYING" or offset <= REBOOT_OFFSET_MS:
            return False
        if duration and offset > duration + 15000:
            return False
        if pushed and duration and (time.time() - pushed) > duration / 1000.0 + 180:
            return False

        self.queue = queue
        self.index = index
        self.playing = True
        self.current_url = url
        self.current_duration_ms = duration
        self.last_push_ts = pushed or (time.time() - COOLDOWN_SEC)
        self._max_offset_ms = offset      # 已经在播了，不能当"没播起来"
        self._prefetched = {}
        item = queue[index]
        log(f"  已接管上次连播: [{index+1}/{len(queue)}] {item.get('title','')}"
            f" - {item.get('artist','')}（当前进度 {offset//1000}s）")
        return True

    def load_playlist(self, song=None, mode=None):
        if mode == "newsongs":
            url = f"{LOCAL_SERVICE}/api/playlist?mode=newsongs&limit=20"
        else:
            url = f"{LOCAL_SERVICE}/api/playlist?q={urllib.parse.quote(song)}&limit=20"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode("utf-8"))
        items = data.get("data") or []
        self.queue = items
        self.index = -1
        self._prefetched = {}
        log(f"  队列就绪，{len(items)} 首")
        self.save_state()
        return len(items) > 0

    def device_status(self):
        """返回完整设备状态 dict；失败返回 None。"""
        try:
            return self.client.call_tool("xiaodu_get_device_status", {
                "cuid": CUID, "client_id": CLIENT_ID,
            })
        except Exception:
            return None

    def device_online(self):
        """用 list_user_devices 判断设备是否在线。

        返回值：
            True  —— 明确查到设备且 online_status=true
            False —— 设备不在线（真关机/离线），**应停止连播**
            None  —— 网络异常等真正的"未知"，本轮不推进

        实测关机时 list_user_devices 返回的是**空字符串 ""**（不是空列表、
        也不是 online_status=false）。早期版本把 "" 归到"未知"里，外层就
        continue 什么都不做，队列一直留着 —— 这就是"关机后重新开机
        还会继续自动播放"的直接原因。
        现在 "" / 空列表 / 空字典都判定为"设备不在线"。
        """
        try:
            d = self.client.call_tool("list_user_devices", {})
        except Exception:
            # 网络异常：真未知，本轮不判停
            return None

        # 空返回（""、None、[]、{}）＝ 查不到任何在线设备＝不在线
        if d is None or d == "" or d == [] or d == {}:
            return False
        if isinstance(d, str):
            # 去掉空白后仍为空才算不在线；有内容则无法解析，按未知处理
            return False if not d.strip() else None
        if not isinstance(d, (list, dict)):
            return None

        devices = d if isinstance(d, list) else [d]
        if not devices:
            return False
        found = False
        for dev in devices:
            if not isinstance(dev, dict):
                continue
            if dev.get("cuid") == CUID:
                found = True
                if not dev.get("online_status", False):
                    return False
        # 列表里没有这台设备，或设备明确不在线：都是不在线
        return True if found else False

    def device_rebooted(self, status=None):
        """检测设备是否刚重启过。

        关机再开机时，云端 online_status 很快就恢复 true，
        device_online() 根本抓不到"离线过"这个事实，这是"关机后重开
        仍然继续播"的主因。

        这里用两个开机才会清零的信号判断重启：
          1. audio.offset_ms 归零（重启后播放器进度重置）
          2. 之前明明在播、现在 activity 变成结束态且 offset≈0
        真播完时 offset 停在接近总时长的位置，不会归零，所以能区分开。
        另外要求本首**真的播起来过**（进度曾超过 REBOOT_OFFSET_MS）：
        从来没播起来的（加载失败）不算重启，见 handle_interrupted()。

        status: 可传入已查询到的设备状态，避免重复请求。
        返回 True/False；查询失败返回 False（不误判）。
        """
        st = status if isinstance(status, dict) else self.device_status()
        if not isinstance(st, dict):
            return False
        audio = st.get("audio")
        if not isinstance(audio, dict):
            return False
        offset_ms = int(audio.get("offset_ms") or 0)
        activity = (audio.get("activity") or "").upper()

        # 我们推送过内容，但进度归零且处于非播放态 → 说明播放器被重置了
        if self.current_url and offset_ms <= REBOOT_OFFSET_MS:
            # 必须先"真的播起来过"才谈得上重启：本首推送后进度一直 <= 阈值，
            # 说明设备从来没拿到音频（加载失败），那不是重启，交给
            # handle_interrupted() 按"跳过这首"处理，别在这里把队列清掉。
            if self._max_offset_ms <= REBOOT_OFFSET_MS:
                return False
            if activity in ("IDLE", "STOPPED", "FINISHED"):
                # 刚推送的一小段时间内，设备还在建流，offset 天然是 0，
                # 不能据此判重启；过了宽限期仍为 0 才算真重启。
                if self.last_push_ts and (time.time() - self.last_push_ts) < REBOOT_GRACE_SEC:
                    return False
                return True
        return False

    def note_progress(self, status=None):
        """记录本首推送后见过的最大播放进度。

        用来区分两种"结束态"：
          - 进度到过中段 → 真的播过（播完/被打断/被重启都按老规则处理）
          - 进度一直≈0   → 这首根本没加载出来（服务端 500 / 坏文件）
        """
        st = status if isinstance(status, dict) else self.device_status()
        audio = st.get("audio") if isinstance(st, dict) else None
        if not isinstance(audio, dict):
            return
        try:
            offset_ms = int(audio.get("offset_ms") or 0)
        except (TypeError, ValueError):
            return
        if offset_ms > self._max_offset_ms:
            self._max_offset_ms = offset_ms
        # 真的播起来了：之前的"连续加载失败"作废，重新计数
        if offset_ms > REBOOT_OFFSET_MS:
            self._load_fail_count = 0

    def handle_finished(self, activity, offset_ms):
        """处理结束态（FINISHED/IDLE/STOPPED）。返回处置结果，方便测试。

        返回：'next' | 'queue-ended' | 'skipped' | 'stopped-load-fail'
              | 'stopped-interrupted'
        """
        total = self.current_duration_ms or 0
        # 无法得知总时长时不臆断，按"播完"处理（保守，避免卡死）
        reached_end = True
        if total > 0:
            reached_end = offset_ms >= (total - END_MARGIN_MS)
        if not reached_end:
            return self.handle_interrupted(activity, offset_ms)
        log(f"  < 当前曲播完 (activity={activity}, "
            f"进度={offset_ms//1000}s/{total//1000}s)")
        if not self.next():
            # next() 因"连续推送失败"停过时队列已被清空，别重复记一条
            if self.queue:
                self.stop(reason="队列播完")
            return "queue-ended"
        return "next"

    def handle_interrupted(self, activity, offset_ms):
        """结束态但没播到末尾：是"这首没加载出来"还是"播到一半被关机"？

        区分靠本首的进度历史（note_progress 记录的 _max_offset_ms）：
          - 一直 <= REBOOT_OFFSET_MS：设备在线、推送也成功，但从来没播起来，
            是加载失败（服务端 500/坏文件）。**只跳过这首**，队列保留，
            连续 MAX_CONSECUTIVE_LOAD_FAIL 首都这样才停止。
          - 到过中段：真的播过，按原有安全策略判中断（关机/断电），停止并清队列。

        调用前提：外层已确认设备在线（device_online() is True），
        所以这里看到"进度 0 + 结束态"不可能是关机。
        """
        total = self.current_duration_ms or 0
        if self._max_offset_ms <= REBOOT_OFFSET_MS:
            title = ""
            if 0 <= self.index < len(self.queue):
                title = self.queue[self.index].get("title", "") or ""
            self._load_fail_count += 1
            log(f"  ! 《{title}》加载失败（设备在线，进度一直 0s）"
                f" -> 跳过这首（连续失败 {self._load_fail_count} 首）")
            if self._load_fail_count >= MAX_CONSECUTIVE_LOAD_FAIL:
                log(f"  ! 连续 {self._load_fail_count} 首加载失败 -> 停止连播并清空队列")
                self.stop(reason="连续多首加载失败（音源/服务端异常）")
                return "stopped-load-fail"
            if not self.next():
                if self.queue:
                    self.stop(reason="队列播完")
                return "queue-ended"
            return "skipped"

        log(f"  ! 播放被中断 (activity={activity}, "
            f"进度={offset_ms//1000}s/{total//1000}s) -> 判定为关机，停止连播")
        self.stop(reason="播放被中断（设备关机/断电）")
        return "stopped-interrupted"


def load_token():
    """取 access_token，快过期会自动刷新（见 token_manager）。"""
    return token_manager.get_access_token()


def get_history(client, limit=8):
    return client.call_tool("xiaodu_list_device_history", {
        "cuid": CUID,
        "client_id": CLIENT_ID,
        "limit": limit,
    })


def parse_command(query):
    q = (query or "").strip()
    if not q:
        return None, None
    for w in STOP_WORDS:
        if q == w or q.startswith(w):
            return "stop", None
    for w in NEXT_WORDS:
        if q == w or q.startswith(w):
            return "next", None
    for w in PREV_WORDS:
        if q == w or q.startswith(w):
            return "prev", None
    for w in NEWSONG_WORDS:
        if q == w:
            return "newsongs", None
    for pat in SONG_PATTERNS:
        m = re.search(pat, q)
        if m:
            song = m.group(1).strip().strip("。.！!？?，, ")
            if song:
                return "song", song
    return None, None


# 授权不可用时的重试间隔（秒）。只在需要人重新授权时才会用到，
# 所以给得比较长，避免把日志刷满。
AUTH_RETRY_SEC = 300


def _connect():
    """建立 MCP 连接（access_token 快过期会自动刷新）。"""
    client = mcp_call.McpClient()
    client.initialize()
    client.notify("notifications/initialized")
    return client


def _connect_forever():
    """拿不到可用连接就一直等。

    token 过期或被吊销时，这里只**周期性**提示一次，不再像以前那样
    每 3 秒刷一屏 "HTTP Error 401"。等本机执行
    `python token_manager.py auth`（或 refresh）后会自动接上，
    不需要重启本进程。
    """
    while True:
        try:
            return _connect()
        except token_manager.TokenDead as e:
            log(f"  [X] 授权已失效：{e}")
            log("      请在本机执行: python token_manager.py auth")
            log(f"      {AUTH_RETRY_SEC} 秒后自动重试，授权完成后无需重启本进程")
        except token_manager.TokenTransient as e:
            log(f"  [!] 授权服务暂时不可用：{e}（{AUTH_RETRY_SEC} 秒后重试）")
        except Exception as e:  # noqa: BLE001
            log(f"  [!] 连接 MCP 服务器失败：{e}（{AUTH_RETRY_SEC} 秒后重试）")
        time.sleep(AUTH_RETRY_SEC)


def main():
    client = _connect_forever()

    player = Player(client, state_path=STATE_PATH)
    last_ts = 0
    last_progress_check = 0

    log("=" * 60)
    log("小度语音点歌 完整播放器已启动")
    log("口令：本地 <歌名> / 本地 音乐 / 下一首 / 上一首 / 停止")
    log("=" * 60)

    # 断点续播：桥重启时如果设备还在放我们推的那首，接管队列接着连播
    try:
        if player.load_state():
            player.prefetch(player.index + 1)
    except Exception as e:  # noqa: BLE001
        log(f"  [X] 断点续播接管失败: {e}")

    while True:
        try:
            history = get_history(client, limit=8)
            items = (history.get("items") or []) if isinstance(history, dict) else []
            for item in items:
                if item.get("trigger") != "voice":
                    continue
                ts = item.get("timestamp") or 0
                if ts <= last_ts:
                    continue
                last_ts = max(last_ts, ts)
                query = item.get("query") or ""
                cmd, arg = parse_command(query)
                if not cmd:
                    continue

                log(f"\n[指令] {query!r} -> {cmd} {arg or ''}")
                # 单条指令独立兜异常：一条指令中途失败，绝不能影响
                # 后续指令和连播状态机（以前靠最外层 except 兜，会连带
                # 跳过后续所有指令的处理）。
                try:
                    if cmd == "song":
                        if player.load_playlist(song=arg):
                            if not player.play_index(0):
                                # 首曲取流/推送失败，尝试跳下一首
                                player.speak(f"{arg}第一首放不了，试试别的")
                                player.next()
                        else:
                            player.speak(f"没有找到{arg}这首歌")
                    elif cmd == "newsongs":
                        if player.load_playlist(mode="newsongs"):
                            if not player.play_index(0):
                                player.next()
                        else:
                            player.speak("新歌榜获取失败")
                    elif cmd == "next":
                        player.next()  # 内部已提示
                    elif cmd == "prev":
                        if not player.prev():
                            player.speak("已经是第一首了")
                    elif cmd == "stop":
                        player.stop(tell_device=True)
                except Exception as e:
                    log(f"[指令异常] {cmd} {arg or ''}: {e}")

            # 连播检查（仅在有播放会话时进行）
            now = time.time()
            if player.playing and (now - last_progress_check) >= POLL_SEC:
                last_progress_check = now

                # 主闸门：设备必须在线。关机/离线立刻停止连播并清空队列，
                # 等设备回来也不会自动补播（需重新点歌）。
                #
                # 判定必须保守：device_online() 返回 None 表示网络异常，
                # 此时不立刻判停（避免抖动误杀正在播放的歌），但如果
                # 连续未知太久，同样要停 —— 否则网络长期不好时队列会一直留着，
                # 设备一开机就接着播，等于变相的"关机后还在播"。
                online = player.device_online()
                if online is True:
                    player._offline_count = 0
                    player._unknown_since = 0.0
                elif online is None:
                    if not player._unknown_since:
                        player._unknown_since = now
                    if now - player._unknown_since < UNKNOWN_GRACE_SEC:
                        # 短暂未知：本轮不推进，等下一次确认
                        continue
                    log(f"  ! 设备状态持续未知超过 {UNKNOWN_GRACE_SEC}s -> 停止连播，清空队列")
                    player.stop(reason="设备状态长时间未知")
                    continue
                else:
                    player._unknown_since = 0.0
                    player._offline_count += 1
                    if player._offline_count < OFFLINE_CONFIRM:
                        # 首次明确离线，可能只是瞬断，等下一轮再确认
                        continue
                    # 先停（stop 内部先清状态，绝不会被日志异常打断）
                    player.stop(reason="设备离线/关机")
                    continue

                # 冷却期：推歌后 COOLDOWN_SEC 秒内不判播完，避免设备还没
                # 开始播就因云端旧状态/抖动被误判。
                #
                # 进度采样必须等冷却期结束：刚推送时云端可能还在返回**上一首**
                # 的进度（例如 199s），若记成"本首进度"，真正加载失败时的
                # 0s 就会被误判成"播到一半被打断"，整条队列又会被清掉。
                #
                # 重启检测也依赖本首进度历史，所以一并放到冷却期之后；
                # 它的 REBOOT_GRACE_SEC(20s) 本来就大于 COOLDOWN_SEC(15s)，
                # 放后面不会漏掉"推歌后立刻关机"（那种情况由 device_online 拦）。
                if now - player.last_push_ts < COOLDOWN_SEC:
                    continue

                st = player.device_status()
                player.note_progress(st)
                if player.device_rebooted(st):
                    log("  ! 检测到设备重启（播放进度归零）-> 停止连播，清空队列")
                    player.stop(reason="设备重启过")
                    continue

                audio = (st.get("audio") if isinstance(st, dict) else None)

                # audio=null：设备已无播放会话。连续多次确认才停，
                # 避免云端状态瞬时抖动误杀。
                if not audio or not isinstance(audio, dict):
                    player._null_audio_count += 1
                    if player._null_audio_count >= 2:
                        # 先停再打日志：日志在 stop() 内部由 log() 兜住
                        player.stop(reason="播放会话已结束")
                    continue
                player._null_audio_count = 0

                activity = audio.get("activity", "") or ""
                offset_ms = int(audio.get("offset_ms") or 0)

                # ------------------------------------------------------------
                # 判断"这首播完了"还是"被中途打断（关机/断电）"。
                #
                # 旧逻辑：activity 属于结束态就直接 next()。
                # 但设备关机/断电时云端同样报 STOPPED/IDLE/FINISHED，
                # 于是"关机"被当成"这首放完了"，桥立刻推下一首 ——
                # 设备重新开机后接着播，表现为"关机了还在自动播"。
                #
                # 现在统一交给 handle_finished()：
                #   - 进度到末尾            -> 真播完，放下一首
                #   - 播到过中段后进度归零  -> 真被打断（关机），停、清队列
                #   - 进度从头到尾都是 0    -> 这首没加载出来，只跳过这首
                #     （连续 MAX_CONSECUTIVE_LOAD_FAIL 首才停，见 handle_interrupted）
                # ------------------------------------------------------------
                finished = activity in ("FINISHED", "IDLE", "STOPPED")
                if finished:
                    player.handle_finished(activity, offset_ms)

        except token_manager.TokenDead as e:
            # 授权已被吊销，且无法自动刷新 -> 先停播清队列，等人重新授权
            log(f"[授权失效] {e}")
            try:
                player.stop(reason="授权失效", tell_device=False)
            except Exception:  # noqa: BLE001
                pass
            client = _connect_forever()
            player.client = client
        except token_manager.TokenTransient as e:
            log(f"[授权服务异常] {e}（稍后重试）")
            time.sleep(15)
        except Exception as e:
            log(f"[错误] {e}")

        time.sleep(3)


if __name__ == "__main__":
    main()
