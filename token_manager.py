# -*- coding: utf-8 -*-
"""小度 MCP access_token 自动刷新管理器（单飞 / 熔断 / 原子落盘）

官方规则（DuerOS 开放平台 · MCP Server · 接入授权）：
  * access_token 有效期 30 天，到期可刷新，刷新后仍为 30 天。
  * refresh_token 只能使用一次，用过即失效。
  * 刷新请求返回失败时，旧的 refresh_token 会立即失效，必须重新授权；
    不可以拿旧 refresh_token 反复重试。

据此本模块的四条实现原则：
  1. 单飞：多进程同时发现要刷新时，用文件锁保证只有一个进程真正发请求，
     其余进程等它落盘后直接读新结果——避免一次性 refresh_token 被用掉两次。
  2. 先落盘再返回：新 token 原子写盘成功后，才对外返回。
  3. 失败熔断：服务端明确拒绝（4xx / 返回错误体 / 拿不到 access_token）
     → 判定 dead 并写盘，此后不再重试，只提示重新授权。
     网络类失败（超时、连不上、5xx）视为"请求没送达"，不熔断，带退避重试。
  4. 提前刷新：剩余有效期不足 REFRESH_AHEAD_SEC 就主动换新，避免运行中撞线。

用法：
    python token_manager.py status     # 看状态（不打印任何密钥）
    python token_manager.py refresh    # 立即刷新
    python token_manager.py auth       # 重新走设备码授权（需要人工确认一次）
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://openapi.baidu.com/oauth/2.0/token"
DEVICE_CODE_URL = "https://openapi.baidu.com/oauth/2.0/device/code"
USER_AGENT = "dueros.baidu.com"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_PATH = os.path.join(BASE_DIR, "mcp_token.json")
DEVICE_PATH = os.path.join(BASE_DIR, "device.json")
LOCK_PATH = os.path.join(BASE_DIR, ".token.lock")

ACCESS_TOKEN_LIFETIME = 30 * 24 * 3600   # 官方：30 天
REFRESH_AHEAD_SEC = 3 * 24 * 3600        # 剩不到 3 天就提前刷新
NET_RETRY_BACKOFF = (5, 15, 45)          # 网络类失败的重试退避（秒）


class TokenDead(RuntimeError):
    """token 已无法自动恢复，必须重新授权（不要再重试）。"""


class TokenTransient(RuntimeError):
    """临时失败（网络/服务端 5xx），稍后可以再试。"""


# --------------------------------------------------------------------------
# 缓存/配置读写
# --------------------------------------------------------------------------
def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write_json(path, data):
    """临时文件 + os.replace，保证读到的永远是完整文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_token():
    return _read_json(TOKEN_PATH)


def _read_device():
    return _read_json(DEVICE_PATH)


def _appkey(token=None):
    tok = token if token is not None else read_token()
    return tok.get("appkey") or _read_device().get("appkey") or ""


def _secret():
    """SecretKey 只从本地 device.json 读取，不落日志、不进仓库。"""
    return _read_device().get("secret") or ""


# --------------------------------------------------------------------------
# 文件锁（跨进程单飞）
# --------------------------------------------------------------------------
class _FileLock:
    """Windows 用 msvcrt 区域锁，其它平台用 fcntl；拿不到就排队等。"""

    def __init__(self, path=LOCK_PATH, timeout=90.0):
        self.path = path
        self.timeout = timeout
        self._fh = None

    def __enter__(self):
        self._fh = open(self.path, "a+")
        deadline = time.time() + self.timeout
        while True:
            try:
                self._try_lock()
                return self
            except OSError:
                if time.time() >= deadline:
                    self._fh.close()
                    self._fh = None
                    raise TokenTransient("等待刷新锁超时")
                time.sleep(0.15)

    def _try_lock(self):
        if os.name == "nt":
            import msvcrt
            self._fh.seek(0)
            msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, *exc_info):
        if not self._fh:
            return False
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None
        return False


# --------------------------------------------------------------------------
# 有效期判断
# --------------------------------------------------------------------------
def remaining_sec(token=None):
    """剩余有效秒数；签发时间未知时返回 None。"""
    tok = token if token is not None else read_token()
    created = tok.get("created_at")
    if not isinstance(created, (int, float)) or created <= 0:
        return None
    lifetime = tok.get("expires_in") or ACCESS_TOKEN_LIFETIME
    try:
        lifetime = float(lifetime)
    except (TypeError, ValueError):
        lifetime = float(ACCESS_TOKEN_LIFETIME)
    return created + lifetime - time.time()


def is_fresh(token=None):
    """是否还够用（不需要现在刷新）。签发时间未知一律按"不新鲜"处理。"""
    tok = token if token is not None else read_token()
    if not tok.get("access_token"):
        return False
    if tok.get("dead"):
        return False
    left = remaining_sec(tok)
    return left is not None and left > REFRESH_AHEAD_SEC


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def _http_get_json(url, timeout=20):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore") or "{}")


def _classify_http_error(err):
    """把 HTTPError 分成"服务端明确拒绝(dead)"和"可重试(transient)"。"""
    code = getattr(err, "code", 0) or 0
    try:
        body = err.read().decode("utf-8", "ignore")
    except Exception:
        body = ""
    detail = ""
    try:
        obj = json.loads(body) if body.strip().startswith("{") else {}
        detail = obj.get("error_description") or obj.get("error") or ""
    except ValueError:
        detail = body[:120]
    # 5xx 属于服务端暂时问题，不熔断
    if code >= 500 or code == 429:
        return "transient", f"HTTP {code} {detail}".strip()
    # 4xx：服务端已经处理并拒绝，refresh_token 按官方规则已失效
    return "dead", f"HTTP {code} {detail}".strip()


# --------------------------------------------------------------------------
# 刷新
# --------------------------------------------------------------------------
def _mark_dead(reason):
    tok = read_token()
    tok["dead"] = True
    tok["dead_reason"] = reason
    tok["dead_at"] = int(time.time())
    try:
        _atomic_write_json(TOKEN_PATH, tok)
    except OSError:
        pass


def _refresh_locked(tok):
    """在持有文件锁的前提下真正发刷新请求。"""
    cur_rt = tok.get("refresh_token") or ""
    if not cur_rt:
        reason = "没有 refresh_token，需要重新授权"
        _mark_dead(reason)
        raise TokenDead(reason)

    appkey = _appkey(tok)
    secret = _secret()
    if not appkey:
        raise TokenDead("缺少 AppKey（device.json 里的 appkey）")
    if not secret:
        raise TokenDead("缺少 SecretKey（device.json 里的 secret）")

    url = TOKEN_URL + "?" + urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": cur_rt,
        "client_id": appkey,
        "client_secret": secret,
    })

    last_err = ""
    for delay in (0,) + NET_RETRY_BACKOFF:
        if delay:
            time.sleep(delay)
        try:
            data = _http_get_json(url)
        except urllib.error.HTTPError as e:
            kind, detail = _classify_http_error(e)
            if kind == "dead":
                _mark_dead(f"刷新被拒: {detail}")
                raise TokenDead(f"刷新被拒: {detail}")
            last_err = detail
            continue
        except (urllib.error.URLError, OSError, ValueError) as e:
            # 请求没送达，refresh_token 大概率还没被消费，可安全重试
            last_err = f"{type(e).__name__}: {e}"
            continue

        access = data.get("access_token")
        if not access:
            # 官方：返回失败信息 → 旧 refresh_token 立即失效
            detail = data.get("error_description") or data.get("error") or str(data)[:160]
            _mark_dead(f"刷新失败: {detail}")
            raise TokenDead(f"刷新失败: {detail}")

        now = int(time.time())
        new_tok = {
            "appkey": appkey,
            "access_token": access,
            "refresh_token": data.get("refresh_token") or cur_rt,
            "expires_in": int(data.get("expires_in") or ACCESS_TOKEN_LIFETIME),
            "created_at": now,
            "refreshed_at": now,
            "refresh_count": int(tok.get("refresh_count") or 0) + 1,
            "dead": False,
            "dead_reason": "",
        }
        # 服务端没给新 refresh_token 时明确记一笔：下次刷新会失败，需要重新授权
        if not data.get("refresh_token"):
            new_tok["refresh_token_missing"] = True
        _atomic_write_json(TOKEN_PATH, new_tok)
        return access

    raise TokenTransient(f"刷新暂时失败（网络）: {last_err}")


def refresh(stale_access_token=None, force=False):
    """刷新并返回新的 access_token。

    stale_access_token: 调用方手上那个已被判失效的 access_token。
        拿到锁后若发现盘上的 token 已经变了，说明别的进程刚刷完，
        直接复用，不再发第二次请求（保护一次性 refresh_token）。
    force: 即使还没到提前刷新阈值也强制刷新。
    """
    with _FileLock():
        tok = read_token()
        if tok.get("dead"):
            raise TokenDead(tok.get("dead_reason") or "token 已失效，需要重新授权")

        cur_access = tok.get("access_token") or ""
        if stale_access_token and cur_access and cur_access != stale_access_token:
            return cur_access            # 别人已经刷好了

        if not force and not stale_access_token and is_fresh(tok):
            return cur_access

        return _refresh_locked(tok)


def get_access_token(force=False):
    """取一个可用的 access_token（必要时自动刷新）。"""
    tok = read_token()
    if tok.get("dead"):
        raise TokenDead(tok.get("dead_reason") or "token 已失效，需要重新授权")
    if not force and is_fresh(tok):
        return tok.get("access_token") or ""
    return refresh(force=force)


def mark_dead(reason):
    _mark_dead(reason)


# --------------------------------------------------------------------------
# 重新授权（设备码流程，SecretKey 从 device.json 读）
# --------------------------------------------------------------------------
def auth_new(poll_seconds=300, on_prompt=None):
    """完整设备码授权。返回新的 access_token。

    on_prompt(info) 用于把 user_code / 链接交给调用方展示；
    不传就直接 print。
    """
    appkey = _appkey()
    secret = _secret()
    if not appkey:
        raise TokenDead("缺少 AppKey（device.json 里的 appkey）")
    if not secret:
        raise TokenDead("缺少 SecretKey（device.json 里的 secret）")

    url = DEVICE_CODE_URL + "?" + urllib.parse.urlencode({
        "response_type": "device_code",
        "client_id": appkey,
        "scope": "basic,dueros",
    })
    dc = _http_get_json(url)
    if "device_code" not in dc:
        raise TokenDead(f"获取设备码失败: {dc}")

    info = {
        "verification_url": dc.get("verification_url", ""),
        "user_code": dc.get("user_code", ""),
        "qrcode_url": dc.get("qrcode_url", ""),
        "expires_in": dc.get("expires_in", 300),
    }
    if on_prompt:
        on_prompt(info)
    else:
        print("请在浏览器打开授权页并输入用户码（或用百度App扫码）：")
        print(f"  授权网址: {info['verification_url']}")
        print(f"  用户码  : {info['user_code']}")
        print(f"  二维码  : {info['qrcode_url']}")
        print(f"  {info['expires_in']} 秒内有效")

    interval = max(int(dc.get("interval") or 5), 5)
    deadline = time.time() + poll_seconds
    device_code = dc["device_code"]
    while time.time() < deadline:
        time.sleep(interval)
        poll_url = TOKEN_URL + "?" + urllib.parse.urlencode({
            "grant_type": "device_token",
            "code": device_code,
            "client_id": appkey,
            "client_secret": secret,
        })
        try:
            data = _http_get_json(poll_url)
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read().decode("utf-8", "ignore") or "{}")
            except ValueError:
                data = {}
        except (urllib.error.URLError, OSError, ValueError):
            continue

        if data.get("access_token"):
            now = int(time.time())
            _atomic_write_json(TOKEN_PATH, {
                "appkey": appkey,
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token") or "",
                "expires_in": int(data.get("expires_in") or ACCESS_TOKEN_LIFETIME),
                "created_at": now,
                "refreshed_at": now,
                "refresh_count": 0,
                "dead": False,
                "dead_reason": "",
            })
            return data["access_token"]

        err = (data.get("error") or "").lower()
        if err in ("authorization_pending", "slow_down"):
            continue
        if err == "authorization_declined":
            raise TokenDead("授权被拒绝")
        if err:
            raise TokenDead(f"换取 token 失败: {err} {data.get('error_description','')}")

    raise TokenTransient("授权等待超时，请重试")


# --------------------------------------------------------------------------
# 状态诊断
# --------------------------------------------------------------------------
def status():
    tok = read_token()
    dev = _read_device()
    left = remaining_sec(tok)
    out = {
        "has_access_token": bool(tok.get("access_token")),
        "access_token_length": len(tok.get("access_token") or ""),
        "has_refresh_token": bool(tok.get("refresh_token")),
        "has_appkey": bool(_appkey(tok)),
        "has_secret": bool(_secret()),
        "expires_in_days": round(left / 86400, 1) if left is not None else None,
        "needs_refresh_now": not is_fresh(tok),
        "dead": bool(tok.get("dead")),
        "dead_reason": tok.get("dead_reason") or "",
        "refresh_count": tok.get("refresh_count") or 0,
        "refresh_token_missing": bool(tok.get("refresh_token_missing")),
        "cuid": dev.get("cuid") or "",
    }
    if isinstance(tok.get("created_at"), (int, float)):
        out["created_at"] = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(tok["created_at"])
        )
    return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"

    if cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "refresh":
        try:
            tok = refresh(force=True)
            print(f"✅ 刷新成功，access_token 长度 {len(tok)}")
            print(json.dumps({k: v for k, v in status().items()
                              if k not in ("cuid",)}, ensure_ascii=False, indent=2))
            return 0
        except TokenDead as e:
            print(f"❌ 需要重新授权: {e}")
            return 2
        except TokenTransient as e:
            print(f"⚠ 暂时失败（可稍后重试）: {e}")
            return 3

    if cmd == "auth":
        try:
            auth_new()
            print("✅ 重新授权成功")
            return 0
        except (TokenDead, TokenTransient) as e:
            print(f"❌ {e}")
            return 1

    print("用法: python token_manager.py [status|refresh|auth]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
