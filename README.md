# 小度语音点歌服务（MusicFree 音源 + 官方 MCP）

对小度说「**小度小度，本地，孤勇者**」，它就会用我们自己的免费音源播放这首歌。

## 一、最终效果

```
你对小度说「本地，孤勇者」
  → 小度语音识别 → 记进设备历史
  → 守护进程轮询历史，抓到「本地孤勇者」
  → 提取歌名"孤勇者"
  → 本地服务搜索（网易云移动端，免登录）→ 取流（B站回退）→ ffmpeg 转 MP3
  → 官方 MCP push_resource_to_xiaodu 推给小度
  → 小度播放 + 说「正在为你播放孤勇者」
```

**全程不刷机、不买会员、不受 VIP 限制、不需要 miniPC 麦克风。** 语音识别用小度原生，音源用我们自己的。

## 二、目录结构

```
xiaodu-musicfree/
├─ daemon.ps1          守护进程（主服务+隧道+语音桥，都自动拉起）
├─ start-service.bat   开机自启入口（启动守护进程）
├─ mcp_auth.py         MCP 设备码授权（获取 access_token）
├─ mcp_exchange.py     用 device_code 换 token
├─ token_manager.py    access_token 自动刷新（单飞锁/熔断/原子落盘）
├─ mcp_call.py         MCP 客户端（list_devices/speak/push_audio 等）
├─ voice_bridge.py     ★ 语音桥（轮询历史→搜歌→推送播放）
├─ test_playback_state.py  播放状态机回归测试（不连真机）
├─ bridge_state.json   断点续播状态（桥重启后接管正在播的那首，勿提交）
├─ mcp_token.json      access_token（含敏感信息，勿外传）
├─ bridge/             本地音乐服务（搜索/取流/转码/HTTP服务）
│  ├─ server.py        HTTP 服务 + DuerOS 协议
│  ├─ media_source.py  统一音源层
│  ├─ plugin_source.py 网易云插件调用
│  ├─ plugin_runner.js Node 插件运行时
│  ├─ transcoder.py    ffmpeg 转码
│  └─ config.json      配置
├─ plugins/            网易云插件（内置）
├─ vendor/             ffmpeg + node_modules
├─ music/              本地音乐（可选）
├─ cache/              转码缓存
├─ logs/               日志
└─ README.md           本文档
```

## 三、核心机制说明

### 1. 音源链路（bridge/）

- 搜索：网易云**移动端接口** `/api/v1/search/get`（免登录、免 PC 端风控）
- 取流：网易云取流被风控时，自动回退到 B 站同名音频
- 转码：ffmpeg 把 AAC/m4s 转成标准 MP3（小度能播）
- 输出：公网 HTTPS URL（经 Cloudflare Tunnel）

### 2. 语音链路（voice_bridge.py）

- 每 3 秒轮询 `xiaodu_list_device_history`，找 `trigger=voice` 的最新记录
- 匹配触发前缀「本地」+ 歌名
- 调本地服务搜歌拿 URL → `push_resource_to_xiaodu` 推给小度
- 用 `xiaodu_speak` 让小度说「正在为你播放XXX」

### 3. 触发词

当前触发词：**「本地，歌名」**（如「本地，孤勇者」）

设计原则：前缀不含"播放/放/听/音乐"等敏感词，避免触发小度原生意图（否则小度会追问"想听什么"或去自己曲库播）。

## 四、使用

### 日常使用

对小度说：
```
小度小度，本地，孤勇者
```

### 启动 / 停止

- **开机自启**：已配置计划任务 `XiaoduMusicService`，开机自动运行
- **手动启动**：双击 `start-service.bat`
- **停止**：任务管理器结束 python.exe 和 cloudflared.exe

### 查看状态

```
http://127.0.0.1:8765/api/health     服务健康
http://127.0.0.1:8765/api/source     音源状态
```

日志：
```
logs\voice_bridge.log   语音桥日志（看触发情况）
logs\server.err         主服务日志
logs\current_url.txt    当前隧道域名
```

## 五、重要维护事项

### 1. access_token 有效期 30 天

`mcp_token.json` 里的 access_token 30 天过期，**现在会自动刷新**
（`token_manager.py`）：

- 剩余有效期不足 3 天时自动刷新
- MCP 调用遇到 401 时自动刷新一次并重试一次
- 刷新失败（服务端拒绝）会熔断并提示重新授权；网络类失败不熔断、带退避重试
- `refresh_token` 一次性，多进程通过 `.token.lock` 文件锁单飞，避免被用掉两次

日常无需操作。需要查看/手动处理时：

```powershell
cd C:\Users\Administrator\projects\xiaodu-musicfree
python token_manager.py status    # 查看状态（不打印密钥）
python token_manager.py refresh   # 立即刷新
python token_manager.py auth      # 重新走设备码授权
```

AppKey/SecretKey 在 [DuerOS MCP 控制台](https://dueros.baidu.com/dbp/mcp/console)
的应用详情页，保存在本地 `device.json` 的 `appkey` / `secret` 字段（该文件
已被 `.gitignore` 排除）。

**重要规则**（官方文档）：`refresh_token` 只能使用一次；刷新请求返回失败时
旧的 `refresh_token` 立即失效，不得反复重试，必须重新授权。

### 2. 隧道域名漂移

Cloudflare quick tunnel 每次重启换域名。守护进程会自动同步，但：
- 如果域名变了，`mcp_call.py` 里推的音频 URL 要保证用**当前域名**（守护进程自动处理）
- 长期稳定建议用命名隧道（需自有域名）

### 3. 设备标识

设备标识（CUID / CLIENT_ID / AppKey）从本地 `device.json` 读取（该文件已被 `.gitignore` 排除，不提交）。换设备或换应用时，重新用 `python mcp_call.py list_devices` 获取，并更新本地 `device.json`。

## 六、已知限制

1. **同音字错误**：小度语音识别可能把"孤勇者"听成"雇佣者"，需要优化（未实现同音字纠错）
2. **小度原生广告**：播放时小度偶尔会插一句"扫码看APP放免费音乐"，无法通过 MCP 关闭
3. **token 30天过期**：已实现自动刷新（`token_manager.py`）；只有在
   `refresh_token` 失效（刷新被拒）时才需要 `python token_manager.py auth` 重新授权
4. **隧道域名漂移**：quick tunnel 不稳定
5. **勿扰模式**：设备若开启勿扰，可能影响播放，需在小度设置里检查

## 七、排障记录（重要，勿删）

### 2026-11-21：语音点歌"推了但不播"/"关机后还在后台播"

**根因：日志编码崩溃，不是播放逻辑问题。**

daemon 用 `Start-Process -RedirectStandardOutput` 拉起 `voice_bridge.py`，
stdout 的 encoding 是系统 ANSI 代码页（中文 Windows 为 GBK/cp936），
无法编码 `▶`(U+25B6)、`⚠`(U+26A0)、`◀`(U+25C0) 这类字符，
`print()` 抛 `UnicodeEncodeError`。

因为异常发生在业务代码中间，直接打断了调用栈，造成两个后果：

1. **推送后崩**：`play_index()` 里 `push_url()` 已发出，紧接着的
   `print("▶ 播放...")` 崩溃 → 后面的 `speak("正在为你播放…")`、
   `prefetch()`、播放态维护全部跳过。
2. **关机防护失效**：连播检查里
   `print("⚠ 设备离线 → 停止连播")` 崩在 `player.stop()` **之前**
   → 队列永远清不掉、`playing` 一直为 True，桥继续 `next()` 推歌。
   这正是"小度关机后后台一直在放"的成因。

**已做的修复（三项，缺一不可）：**

1. `voice_bridge.py` 启动时 `sys.stdout/stderr.reconfigure(encoding="utf-8",
   errors="replace")`；daemon 加 `-X utf8` 参数（双保险）。
2. 所有日志改走 `log()`，内部 try 兜住任何输出异常，**日志永远不能中断业务**。
   并把 `▶ ⚠ ◀ ■` 换成 ASCII 的 `> ! < #`。
3. 状态重置与日志顺序调整：`stop()` 和 `play_index()` 都**先改状态，再做
   可能失败的事**（speak/日志/网络）。

**另外补的三个防护（针对"关机后继续播"）：**

- `push_url()` 现在**检查返回值**。MCP 推送失败时不抛异常，只返回
  「资源推送失败：目标设备当前不可用…」，旧代码完全不看返回值，会把失败
  当成功。现在推送失败就不会设置 `playing=True`。
- `device_online()` 改为三态：`True/False/None`。接口抖动返回 `None`，
  不再被当成"离线"而误杀正在播放的歌。
- 离线判定需连续 2 次（`OFFLINE_CONFIRM`）确认才停，避免云端抖动误停。

**排查手法**：日志里若出现成片的
`[错误] 'gbk' codec can't encode character '\u25b6'`，就是这个病。
直接看 `logs/voice_bridge.log` 有没有成对的
`取流中 → > 播放 → 预取好下一首`，三行不齐就是被异常打断了。

### 2026-11-21（第二次）：关机再开机后仍然自动播放

**这是真正顽固的那个问题，根因有三个，缺一个都复现。**

实测数据（20:16~20:19 一次完整关机/开机）：

```
20:16:49  online=True   act=PLAYING  off=10852   ← 正常播放
20:17:31  online=False  act=None     off=None    ← 关机
20:19:06  online=True   act=IDLE     off=0       ← 开机
```

**根因 1：关机时 `list_user_devices` 返回空字符串 `""`，被判成"未知"**

这是最关键的一条。代码里 `device_online()` 看到 `""` 不是 list/dict，
就 `return None`，主循环遇到 `None` 直接 `continue`——**什么都不做**，
队列永远留着。设备一开机，队列还在，于是接着播。

修复：`""`/`[]`/`{}`/`None` 全部判定为**明确不在线**（返回 False）。
真正的"未知"只保留给网络异常（抛异常的情况）。

**根因 2：`OFFLINE_CONFIRM=2` 要连续两次离线才停，给了钻空子的时间**

只判定到 1 次离线时队列没被清，外层继续轮询 → `next()` 被调用 →
**把整条队列挨个推了一遍**（19 首全试）。实测推送全部失败，
但只要设备恰好在此时开机，第一首就会播出去。

修复：`OFFLINE_CONFIRM = 1`（空返回是明确信号，不是抖动）；
并且 `next()` 里新增 `MAX_CONSECUTIVE_PUSH_FAIL=2`：
连续 2 首推不出去就判定设备不可用，立即停止并清空队列。

**根因 3：开机后 `activity=IDLE, offset=0` 被当成"这首播完了"**

设备重启会让播放器进度归零。旧逻辑只要 `activity` 属于
`FINISHED/IDLE/STOPPED` 就 `next()`，于是"开机"被理解成"上一首放完了"，
立刻推下一首——这就是你看到的"开机就继续播"。

修复（两层）：
- `device_rebooted()`：推送过内容 + 进度归零 + 非播放态 → 判定设备重启，停止。
  放在冷却期**之前**判断，因为可能刚推歌就被关机。
  刚推送 `REBOOT_GRACE_SEC=20` 秒内 offset=0 属正常建流，不算重启。
- 播完判定用**进度**二次确认：`offset >= 总时长 - END_MARGIN_MS(8s)` 才算真播完；
  进度停在中段 → 判定为"被中断（关机）"，停止并清队列。

**另外**：`UNKNOWN_GRACE_SEC=60`，网络异常导致状态持续未知超过 60 秒也停止，
避免网络长期不好时队列滞留。

**验证（真实设备跑通）**：
```
关机 → device_online()=False        → stop() 清队列 ✓
开机 → device_rebooted()=True       → stop() 清队列 ✓
开机后 40 秒 → activity 恒为 IDLE/0 → 无自动播放 ✓
```

回归测试：`test_powercycle.py` 24 项全通过。

### 同日修复：连播"歌手串味"（不是自己的歌手）

**现象**：点「本地 甲乙丙丁」，第 1 首是李佳薇，后面却冒出黄丽玲的歌；
同名的「煎熬」还会播两遍。

**根因在 `bridge/media_source.py` 的 `search_with_related()`：**

1. 它拿第一首的歌手名去二次搜索（搜"李佳薇"），但**完全不校验返回结果的歌手**。
   网易云搜"李佳薇"会把黄丽玲等歌手的歌一起返回，于是原样塞进队列。
2. 去重只按 `song.id`，同一首歌的不同版本/不同专辑 id 不同，所以「煎熬」重复。

**修复**：新增 `_norm_artist()` 归一化歌手名（取主歌手、去括号补充说明、忽略大小写），
扩展队列时**只接受归一化后与首曲一致的歌手**；去重同时按
`(标题, 归一化歌手)` 判断，避免同曲异 id 重复。

实测：孤勇者 20 首全陈奕迅、演员 19 首全薛之谦、甲乙丙丁 16 首全李佳薇，重复 0。

### 同日修复：`music/` 下的测试占位音频抢占正版

`music\测试专辑\` 里有两个 **2 秒 / 8kHz** 的测试占位 WAV
（`测试歌手 - 晴天.wav`、`测试歌手 - 稻香.wav`）。
因为 `config.json` 里 `preferLocal: true`，本地曲库优先，
搜「晴天」「稻香」时这两个占位文件排在正版前面并被推到小度，
表现为"点歌出来是 2 秒的假音 / 歌手不对"。

**已删除** `music\测试专辑\` 整个目录，`/api/health` 的 `tracks` 现为 0。
以后放本地音乐注意：**同名歌曲的本地文件会覆盖线上音源**，
测试文件不要放进 `music/`。

### 已知限制（版权，非 bug）

**周杰伦的歌在网易云已整体下架**，不是搜索排序问题：

```
搜"晴天"  → 前 6 条全是翻唱，周杰伦原唱 0 条
搜"七里香" / "青花瓷" → 含周杰伦的结果 0 条
搜"稻香 周杰伦"        → 0 条
```

对比陈奕迅（有版权）搜"孤勇者"第一条就是正主。
插件的 B 站回退只作用在**取流**阶段（已知歌曲去 B 站找同名音频），
并不能解决"网易云搜不到这首歌"。想听周杰伦只能：
① 用有版权的平台；② 把音频下载到 `music/` 当本地曲库。

### 同日修复：daemon 重启不再强杀隧道

旧版 `daemon.ps1` 开头有一句
`Get-Process cloudflared | Stop-Process -Force`，每次 daemon 重启都会
强杀隧道并新建一条 quick tunnel，**公网域名随之改变**，正在播的音频当场断流，
正在播放的歌对小度来说就成了"文件消失"。

现已改为"缺了才起"（复用已有 cloudflared），重启 daemon 时域名保持不变。
验证方法：看 `logs/daemon.log`，重启只会有一行 `===== daemon started =====`，
不应出现 `cloudflared not running, starting tunnel`。

### 2026-11-21 21:00：部分歌"推了但没声"——http 直链转码 500

**现象**：20:57~21:01 点《若把你》《物理》《范进中举》等，
MCP 侧全是「推送成功 / 播报成功」，日志里也有「取流中 → > 播放」，
但小度不出声。`logs/server.err` 里每首歌都成对出现：

```
GET /stream/t/<key> 500   （连续 5 次，设备重试后放弃）
```

随后桥把设备的 `activity=STOPPED, 进度=0s` 误判成「关机」，清空了队列。

**根因**：转码命令里固定带了 `-tls_verify 0`。这个选项只属于 TLS/HTTPS
协议，而网易云大量曲目给的是 `http://m7xx.music.126.net/...` 纯 http 直链：

```
Option tls_verify not found.
Error opening input file http://m7xx.music.126.net/...
```

FFmpeg 直接以非 0 退出 → `/stream/t/<key>` 返回 500 JSON → 小度拿到错误
就放弃。B站回退是 https，所以表现为「有的歌能放，有的歌永远放不出来」。

**修复**：`bridge/server.py` 的 `_serve_proxy()` 只在输入是 `https://`
时才追加 `-tls_verify 0`，http 直链不再带这个选项。

**验证**：改后 `/stream/t/feba11d335898873329395ed`（精忠报国）
本机直取 200、5,000,543 字节；真机 MCP 推送后 `server.err` 出现
`GET /stream/t/... 206`（Range 请求），设备开始正常播放。

**排查手法**：以后「推送成功但不出声」，先看 `logs/server.err` 有没有
`/stream/t/... 500`；再 `python` 用同一 URL 的 path 在
`http://127.0.0.1:8765` 上直取一次，500 的 JSON body 里就写着真正原因
（转码失败/上游 4xx），不要只看桥日志。

### 2026-11-21 23:20：单首"加载失败"不再拖垮整条队列

**背景**：20:20 那次「本地演员」——第一首《演员》正常播完，第二首
《污点证人 (Live)》服务端 500，设备进度停在 0s、`activity=STOPPED`。
旧逻辑把"结束态 + 没播到末尾"一律当关机，`stop()` 直接把 19 首的队列
清空，所以按「下一首」只得到「后面没有能播放的歌了」。

**现在（`voice_bridge.py`）**：

- 结束态先看本首的**进度历史**（`note_progress()` 记录的 `_max_offset_ms`）：
  - 进度到过 3 秒以上 → 真的播过，按老规则判"播完 / 被关机 / 被重启"
  - 进度从头到尾 ≈0 → 设备在线、推送也成功，但没拿到音频 →
    **判"加载失败"，只跳过这首，队列保留**，继续推下一首
- 连续 `MAX_CONSECUTIVE_LOAD_FAIL = 2` 首都加载失败才停止并清队列
  （多半是音源/服务端整体挂了，再跳也没意义）
- 进度采样放在 15s 冷却期**之后**：刚推送时云端可能还返回上一首的进度
  （如 199s），若记成本首进度，真正的 0s 加载失败会被误判成"中途被打断"
- 关机防护不变：`device_rebooted()` 现在要求"本首真的播起来过"，
  从来没播起来的不算重启，避免一首坏歌把队列误清

**回归测试**：`python test_playback_state.py`，8 项覆盖正常连播、加载失败
跳过、连续失败停止、中途关机停止、重启判定、失败计数清零。

### 2026-11-22 00:40：断点续播（桥重启不再丢队列）

**背景**：队列只存在进程内存里。23:26 为了加载新代码重启了一次语音桥，
当时《演员》正播到十几秒——歌本身照常播完，但新进程队列为空，
播完就没有下一首了。守护进程崩溃拉起也一样会丢。

**现在**：`bridge_state.json`（已 gitignore）在 `play_index / load_playlist /
stop / next` 之后落盘（队列、序号、当前 URL、时长、推送时间）。启动时
`load_state()` **只在设备此刻真的在播时才接管**：

- `activity == PLAYING` 且进度 > 3s（还在建流不算）
- 进度没超出本首总时长（说明播的还是这首）
- 推送时间在「总时长 + 180s」窗口内（防止拿很久以前的状态乱接管）

任一条件不满足 → 不接管，队列作废。设备关机/播完/被原生音乐占着都不会
续播，**"关机后不自动播"的防护不受影响**。

**测试**：`test_playback_state.py` 增加到 13 项，新增 5 项覆盖接管成功、
非播放不接管、进度太小不接管、状态太旧不接管、主动停止后不续播。

### 2026-12-05：隧道 QUIC 频繁断线，播放中途「加载失败」并停播

**现象**：小度播到一半提示「加载失败」并停止连播，且集中在网络较差的时段；
`logs/daemon.log` 可见隧道被反复重拉。

**根因**：`cloudflared` quick tunnel 默认走 QUIC(UDP)。本机网络下 QUIC
握手/保活频繁超时——按 `logs/cloudflared.err` 统计，13.6 小时内断线 **225 次**、
`Failed to dial` **266 次**。隧道一断，正在播那首歌的音频 URL 就取不到，
小度表现为「加载失败」并停播。

**修复**：`daemon.ps1` 的 `Start-Tunnel` 启动 cloudflared 时显式加
`--protocol http2`，强制走 TCP，绕开 QUIC 的握手/保活问题：

```powershell
Start-Process -FilePath $CF -ArgumentList 'tunnel','--protocol','http2','--url',$target,'--no-autoupdate' -WindowStyle Hidden -RedirectStandardOutput $cfOut -RedirectStandardError $CFLOG
```

注意：`Start-Tunnel` 仍是「缺了才起」（复用已有 cloudflared），重启 daemon
不会换域名；新参数只在 cloudflared 进程被重新拉起时生效。

**验证**：改后隧道不再频繁重连，小度播放全程无中断；进程参数应为
`cloudflared.exe tunnel --protocol http2 --url http://127.0.0.1:8765 --no-autoupdate`。
（实际部署机已在跑这个参数。）

**排查手法**：若再出现「播到一半加载失败」，先看 `logs/cloudflared.err`
是否有成片的 `Failed to dial` / `timeout`；再确认 cloudflared 进程是否带
`--protocol http2`。

## 八、版权声明

音源来自网易云搜索 + B站音频，属于逆向接口使用。**仅限个人学习研究，请勿传播或商用。**
