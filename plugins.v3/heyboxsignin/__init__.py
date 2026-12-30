import base64
import json
import re
import secrets
import string
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlencode

import requests
from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel, Field

from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk import scheduler as scheduler_sdk
from app.sdk.config import settings

try:
    from app.sdk.plugin import _PluginBase
except ModuleNotFoundError as err:
    # Early V3 releases expose the same public contract through app.plugins.
    if err.name != "app.sdk.plugin":
        raise
    from app.plugins import _PluginBase
from app.schemas.types import EventType

from .signature import make_web_signature


API_BASE = "https://api.xiaoheihe.cn"
DATA_BASE = "https://data.xiaoheihe.cn"
HKEY_API = "https://heybox-meta-worker.yowiv08.workers.dev/hkey"
APP_UA = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2272.118 Safari/537.36 ApiMaxJia/1.0"
APP_REFERER = "http://api.maxjia.com/"
OK_STATE = "ok"

APP_PROFILE = {
    "os_type": "Android",
    "x_os_type": "Android",
    "x_client_type": "mobile",
    "x_app": "heybox",
    "time_zone": "Asia/Shanghai",
}
APP_DEVICE_KEYS = {"imei", "device_info", "os_version", "dw", "channel"}
IDENTITY_COOKIE_KEYS = {"pkey", "x_xhh_tokenid", "x_pkey", "x_heybox_id"}
APP_SIGNED_KEYS = {
    "heybox_id", "imei", "device_info", "nonce", "hkey", "_rnd", "_time",
    "os_type", "x_os_type", "x_client_type", "os_version", "version", "build",
    "dw", "channel", "x_app", "time_zone",
}

PATH_LIST = "/task/list_v2/"
PATH_SIGN = "/task/sign_v3/sign"
PATH_STATE = "/task/sign_v3/get_sign_state"
PATH_FEEDS = "/bbs/app/feeds"
PATH_GAME_RECOMMEND = "/game/all_recommend/v2"
PATH_GAME_COMMENTS = "/bbs/app/link/game/comments"
PATH_VIEW_TIME = "/bbs/app/link/view/time"
PATH_DATA_REPORT = "/account/data_report/"
PATH_BBS_POST = "/bbs/app/api/link/post"
PATH_BBS_DELETE = "/bbs/app/link/delete"
UPSTREAM_REVISION = "fdad90752bfb4e5f11c5bc6370815ce7787f0548"
DEFAULT_POST_TITLE = "前面忘了中间忘了后面也忘了"
DEFAULT_POST_CONTENT = "孩子很爱用，很好吃，会复购"
DEFAULT_REVIEW_CONTENT = "好玩推荐游戏体验非常好"
WEB_PROFILE = {"app": "heybox", "os_type": "web", "x_app": "heybox",
               "x_client_type": "web", "x_os_type": "Android", "x_client_version": "1.3.393"}
WEB_UA = ("Mozilla/5.0 (Linux; Android 16; 23113RKC6C Build/BP2A.250605.031.A3; wv) "
          "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/143.0.7499.192 Mobile Safari/537.36")

WAITING_STATE = "waiting"
FINISH_STATE = "finish"
POST_SHARE_VIEW_SECONDS = 5
POST_SHARE_VIEW_MILLISECONDS = 5000
SHARE_TASK_SETTLE_SECONDS = 2.2
SIGN_SETTLE_ATTEMPTS = 7
SIGN_SETTLE_SECONDS = 2

FEEDS_QUERY_BASE = {
    "pull": "1",
    "is_first": "1",
    "list_ver": "2",
    "use_waterfall_style": "2",
    "has_cache": "0",
    "media_volume_percent": "6",
    "audio_output_type": "speaker",
    "screen_brightness_percent": "68",
    "thermal_state": "nominal",
    "is_charging": "0",
    "netmode": "wifi",
}
GAME_RECOMMEND_QUERY_BASE = {"offset": "0", "limit": "1"}
GAME_COMMENTS_QUERY_BASE = {"api_version": "4", "offset": "0", "limit": "30"}


def to_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def build_query_string(source: Dict[str, Any]) -> str:
    # Empty h_src is meaningful to App review requests in the upstream client.
    return urlencode({key: str(value) for key, value in (source or {}).items() if value is not None})


def make_nonce(length: int = 32) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def parse_cookie_map(cookie: str) -> Dict[str, str]:
    """Keep one account identity and its captured App device fields."""
    if cookie is not None and not isinstance(cookie, str):
        raise ValueError("Cookie 必须为字符串")
    if re.search(r"[\x00-\x1f\x7f]", cookie or ""):
        raise ValueError("Cookie 含有非法控制字符")
    values = {}
    for raw in (cookie or "").split(";"):
        item = raw.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("Cookie 字段格式错误，应为 name=value")
        name, value = item.split("=", 1)
        name = name.strip()
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ValueError("Cookie 字段名格式错误")
        if name in IDENTITY_COOKIE_KEYS | APP_DEVICE_KEYS and name in values:
            raise ValueError(f"Cookie 包含重复字段 {name}")
        values[name] = value.strip()
    return values


def pick_cookie(cookie: str, key: str) -> str:
    return parse_cookie_map(cookie).get(key, "")


def decode_pkey_to_user_id(cookie: str) -> str:
    pkey = pick_cookie(cookie, "pkey")
    if not pkey:
        return ""
    try:
        encoded = unquote(pkey)
    except Exception:
        return ""
    compact = re.sub(r"_+$", "", encoded) or encoded
    if not re.fullmatch(r"[A-Za-z0-9+/_-]+={0,2}", compact):
        return ""
    if len(compact.rstrip("=")) % 4 == 1:
        return ""
    padded = compact + ("=" * ((4 - (len(compact) % 4)) % 4))
    try:
        plain = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True).decode("utf-8", errors="replace")
    except Exception:
        return ""
    match = re.search(r"_([0-9]{5,})", plain)
    return match.group(1) if match and int(match.group(1)) > 0 else ""


def make_imei(cookie: str) -> str:
    """Read the captured device identifier instead of manufacturing one from pkey."""
    return pick_cookie(cookie, "imei")


def build_app_cookie(cookie: str) -> str:
    pkey = pick_cookie(cookie, "pkey")
    token_id = pick_cookie(cookie, "x_xhh_tokenid")
    if not pkey:
        raise ValueError("Cookie 缺少 pkey")
    if not token_id:
        raise ValueError("Cookie 缺少 x_xhh_tokenid")
    return f"pkey={pkey};x_xhh_tokenid={token_id}"


def parse_maxjia(value: Any) -> Optional[dict]:
    """Decode both raw and URL-encoded heybox task links."""
    raw = to_text(value)
    if raw.startswith("heybox://"):
        raw = raw[len("heybox://"):]
    try:
        result = json.loads(unquote(raw))
        return result if isinstance(result, dict) else None
    except (ValueError, TypeError):
        return None


def build_web_cookie(cookie: str, heybox_id: str) -> str:
    """Use the current App identity and omit App device metadata from Web cookies."""
    build_app_cookie(cookie)
    values = parse_cookie_map(cookie)
    parsed_id = decode_pkey_to_user_id(cookie)
    if not parsed_id:
        raise ValueError("无法从 pkey 解析 heybox_id")
    if str(heybox_id) != parsed_id:
        raise ValueError("Cookie 账号 ID 与 pkey 解析结果不一致")
    values["x_pkey"] = values["pkey"]
    values["x_heybox_id"] = parsed_id
    for key in APP_DEVICE_KEYS:
        values.pop(key, None)
    return ";".join(f"{key}={value}" for key, value in values.items() if value)


def response_preview(response: requests.Response, limit: int = 500) -> str:
    try:
        text = response.text or ""
    except Exception:
        return ""
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    return f"{text[:limit]}..." if len(text) > limit else text


def validate_signature_payload(payload: Dict[str, Any], time_sec: Any, report: bool = False) -> Dict[str, str]:
    """Reject incomplete or mismatched service signatures before account requests."""
    def fail(message: str):
        server_message = to_text(payload.get("msg")) if isinstance(payload, dict) else ""
        raise RuntimeError(f"hkey接口{message}" + (f"：{server_message}" if server_message else ""))

    if not isinstance(payload, dict) or payload.get("status") != OK_STATE:
        fail("请求失败")
    result = payload.get("result")
    if not isinstance(result, dict):
        fail("缺少 result 对象")
    hkey, rnd = to_text(result.get("hkey")), to_text(result.get("_rnd"))
    version, build = to_text(result.get("version")), to_text(result.get("build"))
    if not re.fullmatch(r"[0-9A-F]{1,8}", hkey):
        fail("缺少有效 hkey")
    if not re.fullmatch(r"[0-9]+:[0-9A-F]{1,8}", rnd):
        fail("缺少有效 _rnd")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        fail("缺少有效 version")
    if not re.fullmatch(r"[1-9][0-9]*", build):
        fail("缺少有效 build")
    if result.get("time") != str(time_sec):
        fail("返回时间与请求时间不一致")
    if report and (
        not isinstance(result.get("data"), str) or not result["data"]
        or not isinstance(result.get("key"), str) or not result["key"]
        or not isinstance(result.get("sid"), str) or not re.fullmatch(r"[0-9a-f]{64}", result["sid"])
    ):
        fail("缺少有效 data/key/sid")
    return {**result, "hkey": hkey, "_rnd": rnd, "version": version, "build": build}


class HeyboxAccount:
    def __init__(self, name: str, cookie: str):
        fields = parse_cookie_map(cookie)
        self.raw_cookie = (cookie or "").strip()
        self.heybox_id = decode_pkey_to_user_id(self.raw_cookie)
        if not self.heybox_id:
            raise ValueError("无法从 pkey 解析 heybox_id，请确认 Cookie 完整")
        self.name = str(name or "").strip() or self.heybox_id
        self.imei = make_imei(self.raw_cookie)
        self.device_info = fields.get("device_info", "")
        self.app_profile = {
            **APP_PROFILE,
            "device_info": self.device_info,
            "os_version": fields.get("os_version", ""),
            "dw": fields.get("dw", ""),
            "channel": fields.get("channel") or None,
        }
        self.app_cookie = build_app_cookie(self.raw_cookie)
        self.web_cookie = build_web_cookie(self.raw_cookie, self.heybox_id)


class HeyboxClient:
    def __init__(self, account: HeyboxAccount, timeout: int, retry_count: int, retry_interval: int):
        self.account = account
        self.timeout = timeout
        self.retry_count = retry_count
        self.retry_interval = retry_interval
        self.runtime = {"version": "", "build": ""}
        self.expected_task_keys = []
        self.session = requests.Session()

    def app_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": APP_UA,
            "Referer": APP_REFERER,
            "Cookie": self.account.app_cookie,
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[str] = None,
        json_body: Optional[Dict[str, Any]] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        method = method.upper()
        retry_count = (self.retry_count if method in ("GET", "HEAD", "OPTIONS") else 0) if retries is None else retries
        attempts = max(1, retry_count + 1)
        last_error = None
        for attempt in range(1, attempts + 1):
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=headers,
                    data=data,
                    json=json_body,
                    timeout=self.timeout,
                )
                if not 200 <= response.status_code < 300:
                    raise RuntimeError(f"HTTP {response.status_code}: {response_preview(response)}")
                try:
                    data_obj = response.json()
                except Exception:
                    raise RuntimeError(f"JSON解析失败：{response_preview(response)}")
                if not isinstance(data_obj, dict):
                    raise RuntimeError("响应不是 JSON 对象")
                return data_obj
            except Exception as err:
                last_error = err
                if attempt >= attempts or not isinstance(err, (requests.Timeout, requests.ConnectionError)):
                    break
                logger.warning(f"小黑盒请求异常，第 {attempt}/{attempts} 次重试：{method} {url}，错误：{err}")

            if self.retry_interval > 0:
                time.sleep(self.retry_interval)

        raise RuntimeError(str(last_error) if last_error else f"请求失败：{method} {url}")

    def signing_input(self, path: str, time_sec: Any) -> Dict[str, str]:
        profile = self.account.app_profile
        for key in ("device_info", "os_version", "dw"):
            if not to_text(profile.get(key)):
                raise ValueError(f"账号配置缺少 App 请求字段 {key}，请在 Cookie 中补充抓包值")
        if not re.fullmatch(r"[\x21-\x7e]+", self.account.imei):
            raise ValueError("账号配置缺少有效 App 请求字段 imei，请在 Cookie 中补充抓包值")
        if not re.fullmatch(r"[1-9][0-9]*", str(time_sec)):
            raise ValueError("签名时间必须为正整数秒")
        return {
            "path": path,
            "time": str(time_sec),
            "imei": self.account.imei,
            "heybox_id": self.account.heybox_id,
            "os_version": profile["os_version"],
        }

    def request_hkey(self, path: str, time_sec: Optional[int] = None) -> Dict[str, str]:
        now = int(time.time()) if time_sec is None else time_sec
        query = build_query_string({"mode": "request", **self.signing_input(path, now)})
        payload = self.request_json("GET", f"{HKEY_API}?{query}", headers={"User-Agent": APP_UA, "Accept": "application/json"})
        return validate_signature_payload(payload, now)

    @staticmethod
    def validate_extra_query(path: str, extra_query: Optional[Dict[str, Any]] = None):
        for key in extra_query or {}:
            if key in APP_SIGNED_KEYS:
                raise ValueError(f"{path}: 业务参数不能覆盖签名字段 {key}")

    def build_signed_query(self, path: str, hkey_result: Dict[str, str], extra_query: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.validate_extra_query(path, extra_query)
        if hkey_result.get("version"):
            self.runtime["version"] = hkey_result["version"]
        if hkey_result.get("build"):
            self.runtime["build"] = hkey_result["build"]
        query = {
            **(extra_query or {}),
            "heybox_id": self.account.heybox_id,
            "imei": self.account.imei,
            "device_info": self.account.device_info,
            "nonce": make_nonce(),
            "hkey": hkey_result.get("hkey"),
            "_rnd": hkey_result.get("_rnd"),
            **self.account.app_profile,
            "version": self.runtime["version"],
            "build": self.runtime["build"],
            "_time": hkey_result.get("time"),
        }
        return query

    def get_json(self, path: str, extra_query: Optional[Dict[str, Any]] = None, base_url: str = API_BASE) -> Dict[str, Any]:
        self.validate_extra_query(path, extra_query)
        time_sec = int(time.time())
        hkey = self.request_hkey(path, time_sec)
        query = build_query_string(self.build_signed_query(path, hkey, extra_query))
        return self.request_json("GET", f"{base_url}{path}?{query}", headers=self.app_headers())

    def post_encrypted_form(
        self,
        path: str,
        text_payload: str,
        extra_query: Optional[Dict[str, Any]] = None,
        base_url: str = DATA_BASE,
    ) -> Dict[str, Any]:
        if not isinstance(text_payload, str):
            raise ValueError("report 数据必须为 JSON 字符串")
        self.validate_extra_query(path, extra_query)
        if "time_" in (extra_query or {}):
            raise ValueError("业务参数不能覆盖 report 时间 time_")
        time_sec = str(int(time.time()))
        hkey_payload = self.request_json(
            "POST",
            HKEY_API,
            headers={"Content-Type": "application/json"},
            json_body={
                "mode": "report",
                "text": text_payload,
                **self.signing_input(path, time_sec),
            },
        )
        result = validate_signature_payload(hkey_payload, time_sec, report=True)

        query = self.build_signed_query(
            path,
            result,
            {**(extra_query or {}), "time_": time_sec},
        )
        body = build_query_string({"data": result.get("data"), "key": result.get("key"), "sid": result.get("sid")})
        return self.request_json(
            "POST",
            f"{base_url}{path}?{build_query_string(query)}",
            headers=self.app_headers({"Content-Type": "application/x-www-form-urlencoded"}),
            data=body,
        )

    def post_json(self, path: str, body: dict, extra_query: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Submit App form writes once; an uncertain response must not duplicate a post."""
        self.validate_extra_query(path, extra_query)
        hkey = self.request_hkey(path)
        query = build_query_string(self.build_signed_query(path, hkey, extra_query))
        return self.request_json("POST", f"{API_BASE}{path}?{query}",
                                 headers=self.app_headers({"Content-Type": "application/x-www-form-urlencoded"}),
                                 data=build_query_string(body), retries=0)


class HeyboxWebClient(HeyboxClient):
    """Use upstream local Web signatures with the account's own Cookie."""

    def build_query(self, path: str, extra_query: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        source = extra_query or {}
        for key in ("hkey", "_rnd"):
            if key in source:
                raise ValueError(f"{path}: 业务参数不能覆盖签名字段 {key}")
        time_sec = source.get("_time", int(time.time()))
        if not re.fullmatch(r"[1-9][0-9]*", str(time_sec)) or int(time_sec) > 2 ** 53 - 1:
            raise ValueError(f"{path}: 无效的签名时间")
        signature = make_web_signature(path, time_sec=int(time_sec), nonce=source.get("nonce"))
        return {**WEB_PROFILE, **source, **signature, "heybox_id": self.account.heybox_id}

    def web_headers(self, has_body: bool = False) -> Dict[str, str]:
        headers = {"User-Agent": WEB_UA, "Accept": "application/json, text/plain, */*",
                   "Origin": "https://web.xiaoheihe.cn", "Referer": "https://web.xiaoheihe.cn/",
                   "X-Requested-With": "com.max.xiaoheihe", "Cookie": self.account.web_cookie}
        if has_body:
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        return headers

    def get_json(self, path: str, extra_query: Optional[Dict[str, Any]] = None, base_url: str = API_BASE) -> Dict[str, Any]:
        query = build_query_string(self.build_query(path, extra_query))
        return self.request_json("GET", f"{base_url}{path}?{query}", headers=self.web_headers())

    def post_json(self, path: str, body: dict, extra_query: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        query = self.build_query(path, extra_query)
        return self.request_json("POST", f"{API_BASE}{path}?{build_query_string(query)}",
                                 headers=self.web_headers(True), data=build_query_string(body), retries=0)


class AccountResult(BaseModel):
    """Describe the daily task result for one account."""

    success: bool
    name: str
    heybox_id: str
    message: str
    detail: str


class SigninResult(BaseModel):
    """Describe the complete daily task result without changing its JSON keys."""

    success: bool
    title: str
    message: str
    time: str
    items: List[AccountResult] = Field(default_factory=list)


class TaskListError(RuntimeError):
    """Stop an account when task state can no longer be verified."""


class HeyboxSignin(_PluginBase):
    plugin_name = "小黑盒每日任务"
    plugin_desc = "根据小黑盒 App 接口执行每日签到和支持的每日任务。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "2.2.4"
    plugin_author = "bingbinghj"
    author_url = "https://github.com/bingbinghj"
    plugin_config_prefix = "heyboxsignin_"
    plugin_order = 53
    auth_level = 1

    MAX_ACCOUNT_COUNT = 20

    def get_notification_types(self):
        from app.sdk.notification import PluginNotificationSample, PluginNotificationType

        return [
            PluginNotificationType(
                type="task_result", name="每日任务结果", description="全部账号执行结束",
                sample=PluginNotificationSample(
                    title=f"{self.plugin_name}：每日任务完成", text="2 个账号，成功 2 个",
                    variables={"success": True, "run_time": "2026-12-30 09:10:00", "account_count": 2, "success_count": 2},
                ),
            ),
        ]

    _enabled = False
    _stopped = False
    _onlyonce = False
    _notify = True
    _cron = "10 9 * * *"
    _timeout = 20
    _retry_count = 1
    _retry_interval = 3
    _share_tasks = True
    _time_limit_tasks = False
    _game_review_tasks = False
    _post_title = DEFAULT_POST_TITLE
    _post_content = DEFAULT_POST_CONTENT
    _review_content = DEFAULT_REVIEW_CONTENT
    _review_score = 5
    _account_count = 1
    _account_configs: List[Dict[str, Any]] = []
    _last_result: Dict[str, Any] = {}

    def init_plugin(self, config: dict = None):
        self.stop_service()
        self._stopped = False
        config = dict(config or {})
        self._enabled = bool(config.get("enabled"))
        self._onlyonce = bool(config.get("onlyonce"))
        self._notify = bool(config.get("notify", True))
        self._cron = config.get("cron") or "10 9 * * *"
        self._timeout = max(5, self.__to_int(config.get("timeout"), 20))
        self._retry_count = max(0, self.__to_int(config.get("retry_count"), 1))
        self._retry_interval = max(0, self.__to_int(config.get("retry_interval"), 3))
        self._share_tasks = bool(config.get("share_tasks", True))
        self._time_limit_tasks = bool(config.get("time_limit_tasks", False))
        self._game_review_tasks = bool(config.get("game_review_tasks", False))
        self._post_title = self.__clean(config.get("post_title", DEFAULT_POST_TITLE))
        self._post_content = self.__clean(config.get("post_content", DEFAULT_POST_CONTENT))
        self._review_content = self.__clean(config.get("review_content", DEFAULT_REVIEW_CONTENT))
        self._review_score = max(1, min(5, self.__to_int(config.get("review_score"), 5)))
        self._account_configs = self.__load_account_configs(config)
        default_account_count = max([
            index for index, account in enumerate(self._account_configs, start=1)
            if account.get("name") or account.get("cookie")
        ] or [1])
        self._account_count = max(1, min(self.MAX_ACCOUNT_COUNT, self.__to_int(config.get("account_count"), default_account_count)))

        try:
            self._last_result = self.get_data("last_result") or {}
        except Exception:
            self._last_result = {}

        if self._onlyonce:
            # Persist the reset before execution, including failures and restarts.
            self._onlyonce = False
            self.__save_config()
            self._schedule_run_once()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/heybox_signin",
            "event": EventType.PluginAction,
            "desc": "立即执行小黑盒每日任务",
            "category": "插件命令",
            "data": {"action": "heybox_signin"},
        }]

    def get_service(self) -> List[Dict[str, Any]]:
        if not self.get_state():
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron, timezone=settings.TZ)
        except Exception as err:
            logger.error(f"{self.plugin_name} Cron 表达式无效：{err}")
            return []
        return [{
            "id": f"{self.__class__.__name__}.signin",
            "name": self.plugin_name,
            "trigger": trigger,
            "func": self.signin,
            "kwargs": {},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/signin",
            "endpoint": self.api_signin,
            "response_model": SigninResult,
            "methods": ["POST"],
            "auth": "bear",
            "summary": "立即执行小黑盒每日任务",
        }]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        model = {
            "enabled": False,
            "onlyonce": False,
            "notify": True,
            "cron": "10 9 * * *",
            "timeout": 20,
            "retry_count": 1,
            "retry_interval": 3,
            "share_tasks": True,
            "time_limit_tasks": False,
            "game_review_tasks": False,
            "post_title": DEFAULT_POST_TITLE,
            "post_content": DEFAULT_POST_CONTENT,
            "review_content": DEFAULT_REVIEW_CONTENT,
            "review_score": 5,
            "account_count": 1,
        }
        for index in range(1, self.MAX_ACCOUNT_COUNT + 1):
            model.update({
                f"account_{index}_enabled": index == 1,
                f"account_{index}_name": "",
                f"account_{index}_cookie": "",
            })

        return [{
            "component": "VForm",
            "content": [
                {
                    "component": "VRow",
                    "content": [
                        self.__col_switch("enabled", "启用插件", 3),
                        self.__col_switch("onlyonce", "立即运行一次", 3),
                        self.__col_switch("notify", "发送通知", 3),
                        self.__col_switch("share_tasks", "执行分享任务", 3),
                    ],
                },
                {
                    "component": "VRow",
                    "content": [
                        self.__col_text("cron", "Cron 表达式", "10 9 * * *", 4),
                        self.__col_text("timeout", "请求超时秒数", "20", 3, "number"),
                        self.__col_text("retry_count", "失败重试次数", "1", 2, "number"),
                        self.__col_text("retry_interval", "重试间隔秒数", "3", 3, "number"),
                    ],
                },
                {
                    "component": "VRow",
                    "content": [self.__col_switch("time_limit_tasks", "执行限时发帖任务", 6),
                                self.__col_switch("game_review_tasks", "执行游戏评价任务", 6)],
                },
                {
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal",
                              "text": "发帖和评价默认关闭。启用后将发布下方内容，等待结算后删除本次创建的帖子；游戏评价会按所填分数提交，删除帖子不保证撤销评分。"},
                },
                {
                    "component": "VRow",
                    "content": [self.__col_text("post_title", "限时帖子标题", DEFAULT_POST_TITLE, 6),
                                self.__col_text("post_content", "限时帖子正文", DEFAULT_POST_CONTENT, 6),
                                self.__col_text("review_content", "游戏评价内容", DEFAULT_REVIEW_CONTENT, 9),
                                self.__col_text("review_score", "游戏评分（1至5）", "5", 3, "number")],
                },
                {
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal",
                              "text": "Cookie 需包含 pkey、x_xhh_tokenid，以及实际设备的 imei、device_info、os_version、dw；channel 可省略。旧配置缺少设备字段时，请从当前 App 请求补充。"},
                },
                *[self.__account_config_card(index) for index in range(1, self.MAX_ACCOUNT_COUNT + 1)],
                {
                    "component": "VRow",
                    "content": [{
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [{
                            "component": "VBtn",
                            "props": {
                                "color": "primary",
                                "variant": "tonal",
                                "prepend-icon": "mdi-plus",
                                "disabled": "{{ account_count >= 20 }}",
                                "onClick": (
                                    "function(event) { "
                                    "const next = Math.min(20, Number(account_count || 1) + 1); "
                                    "model['account_' + next + '_enabled'] = true; "
                                    "account_count = next; "
                                    "}"
                                ),
                            },
                            "text": "新增账号",
                        }],
                    }],
                },
            ],
        }], model

    def get_page(self) -> List[dict]:
        if not self._last_result:
            return [{"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "暂无执行记录"}}]

        executed_at = self._last_result.get("time") or "未知"
        summary = f"执行时间：{executed_at}"
        if self._last_result.get("message"):
            summary += f"；{self._last_result['message']}"

        rows = []
        for item in self._last_result.get("items", []):
            rows.append({
                "component": "tr",
                "content": [
                    {"component": "td", "text": item.get("name") or "-"},
                    {"component": "td", "text": item.get("heybox_id") or "-"},
                    {"component": "td", "text": "成功" if item.get("success") else "失败"},
                    {"component": "td", "text": item.get("message") or "-"},
                    {"component": "td", "text": item.get("detail") or "-"},
                ],
            })

        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "success" if self._last_result.get("success") else "error",
                    "variant": "tonal",
                    "title": self._last_result.get("title") or "最近一次执行结果",
                    "text": summary,
                },
            },
            {
                "component": "VTable",
                "content": [
                    {
                        "component": "thead",
                        "content": [{
                            "component": "tr",
                            "content": [
                                {"component": "th", "text": "账号"},
                                {"component": "th", "text": "黑盒ID"},
                                {"component": "th", "text": "状态"},
                                {"component": "th", "text": "结果"},
                                {"component": "th", "text": "详情"},
                            ],
                        }],
                    },
                    {"component": "tbody", "content": rows},
                ],
            },
        ]

    def stop_service(self):
        """Cancel pending work when the host disables or reloads this instance."""
        self._stopped = True
        self._enabled = False
        remove = getattr(scheduler_sdk, "remove_plugin_once_job", None)
        if remove:
            try:
                remove(self.__class__.__name__, "run_once")
            except RuntimeError:
                # The scheduler is absent during early host startup.
                pass

    def _schedule_run_once(self) -> None:
        """Queue one execution on modern V3 hosts and support early V3 releases."""
        add = getattr(scheduler_sdk, "add_plugin_once_job", None)
        if add:
            try:
                if add(self.__class__.__name__, "run_once", self._run_once,
                       f"{self.plugin_name}：立即运行一次", delay_seconds=3):
                    return
            except RuntimeError:
                pass
        self._run_once()

    def _run_once(self) -> None:
        """Discard a callback delivered after this instance was stopped."""
        if not self._stopped:
            self.signin(manual=True)

    def api_signin(self) -> SigninResult:
        """Validate the existing API payload against its documented schema."""
        return SigninResult.model_validate(self.signin(manual=True))

    @eventmanager.register(EventType.PluginAction)
    def remote_signin(self, event: Event):
        if self._stopped:
            return
        event_data = event.event_data or {}
        if event_data.get("action") == "heybox_signin":
            self.signin(manual=True)

    def signin(self, manual: bool = False) -> Dict[str, Any]:
        accounts = [
            account for account in self._account_configs
            if account.get("enabled") and self.__clean(account.get("cookie"))
        ]
        if not accounts:
            return self.__finish(False, "配置不完整", "请至少配置一个小黑盒 Cookie", [])

        logger.info(f"{self.plugin_name} 开始执行，账号数：{len(accounts)}")
        items = []
        for index, account_config in enumerate(accounts, start=1):
            client = None
            name = account_config.get("name") or f"小黑盒账号 {index}"
            try:
                account = HeyboxAccount(name, account_config.get("cookie") or "")
                client = HeyboxClient(account, self._timeout, self._retry_count, self._retry_interval)
                item = self.__run_account(account, client)
                items.append(item)
            except Exception as err:
                logger.exception(f"{self.plugin_name} [{name}] 执行失败：{err}")
                items.append(self.__item(False, name, "", f"执行失败：{err}", ""))
            finally:
                if client is not None:
                    client.session.close()

        success_count = sum(1 for item in items if item.get("success"))
        success = success_count == len(items)
        title = "全部完成" if success else "部分失败"
        message = f"成功 {success_count}/{len(items)}"
        return self.__finish(success, title, message, items)

    def __run_account(self, account: HeyboxAccount, client: HeyboxClient) -> Dict[str, Any]:
        logs = ["开始每日任务"]
        snapshot = self.__fetch_snapshot(client)
        logs.append(f"账号={snapshot.get('nickname') or account.heybox_id} 黑盒ID={account.heybox_id} IMEI={account.imei}")
        unsupported = set()
        failures = {}
        pending_sign_tasks = {}
        tasks = [task for task in snapshot.get("tasks", []) if self.__is_relevant_task(task)]
        for task in tasks:
            if task.get("state") == FINISH_STATE:
                award = f" ({task.get('awardText')})" if task.get("awardText") else ""
                logs.append(f"{task.get('title')}: 已完成{award}")

        for task in [item for item in tasks if item.get("state") == WAITING_STATE]:
            key = self.__task_key(task)
            snapshot = self.__fetch_snapshot(client)
            latest_task = self.__find_task_by_key(snapshot, key)
            if not latest_task or latest_task.get("state") != WAITING_STATE:
                continue
            if not self.__task_enabled(latest_task):
                unsupported.add(latest_task.get("title") or key)
                logs.append(f"{latest_task.get('title')}: 已跳过，对应任务开关未启用")
                continue
            result = self.__execute_task(latest_task, client)
            if result.get("unsupported"):
                unsupported.add(latest_task.get("title") or key)
                logs.append(f"{latest_task.get('title')}: 未支持，{result.get('message')}")
                if latest_task.get("taskId") in {"1", "19", "31", "33", "24"}:
                    failures[key] = result.get("message") or "任务参数无效"
                continue
            snapshot = result.get("snapshot") or self.__fetch_snapshot(client)
            after = self.__find_task_by_key(snapshot, key)
            if self.__is_sign_task(latest_task) and (
                    result.get("pending")
                    or (result.get("ok") and after and after.get("state") == WAITING_STATE)):
                pending_sign_tasks[key] = latest_task
                logs.append(f"{latest_task.get('title')}: 等待结算")
                continue
            if result.get("ok") and after and after.get("state") == FINISH_STATE:
                award = f" 奖励: {latest_task.get('awardText')}" if latest_task.get("awardText") else ""
                extra = f" ({result.get('message')})" if result.get("message") else ""
                logs.append(f"{after.get('title')}: 已完成{award}{extra}")
            else:
                msg = result.get("message") or "未完成"
                failures[key] = msg
                logs.append(f"{latest_task.get('title')}: 未完成，{msg}")

        snapshot = self.__fetch_snapshot(client)
        for _ in range(SIGN_SETTLE_ATTEMPTS - 1):
            if not any(
                    (self.__find_task_by_key(snapshot, key) or {}).get("state") != FINISH_STATE
                    for key in pending_sign_tasks):
                break
            time.sleep(SIGN_SETTLE_SECONDS)
            snapshot = self.__fetch_snapshot(client)
        coin = snapshot.get("coin") or "未知"
        logs.append(f"当前总H币: {coin}")
        if unsupported:
            logs.append(f"未支持或已跳过任务: {' | '.join(sorted(unsupported))}")
        final_tasks = [task for task in snapshot.get("tasks", []) if self.__is_relevant_task(task)]
        for key, task in pending_sign_tasks.items():
            final_task = self.__find_task_by_key(snapshot, key)
            if final_task and final_task.get("state") == FINISH_STATE:
                logs.append(f"{task.get('title')}: 已完成（结算回查确认）")
            else:
                failures[key] = "签到结算尚未完成"
                logs.append(f"{task.get('title')}: 未完成，签到结算尚未完成")
        done = {self.__task_key(task) for task in final_tasks
                if task.get("state") == FINISH_STATE and self.__task_key(task) not in failures}
        remaining = [task for task in final_tasks
                     if self.__task_enabled(task) and task.get("state") != FINISH_STATE]
        ok = not failures and not remaining
        message = f"完成 {len(done)} 个任务，当前总H币 {coin}"
        if failures:
            message += f"，失败 {len(failures)} 个"
        if remaining:
            message += f"，仍有待完成 {len(remaining)} 个"
        return self.__item(ok, account.name, account.heybox_id, message, "\n".join(logs))

    def __fetch_snapshot(self, client: HeyboxClient) -> Dict[str, Any]:
        payload = client.get_json(PATH_LIST)
        def invalid(reason):
            raise TaskListError(f"获取任务列表失败：{reason}")
        if not self.__is_ok_payload(payload):
            invalid(to_text(payload.get("msg")) or to_text(payload.get("status")) or "响应无状态")
        nested = payload.get("result")
        if not isinstance(nested, dict) or not isinstance(nested.get("task_list"), list):
            invalid("返回结构不完整")
        for group in nested["task_list"]:
            if (not isinstance(group, dict) or not isinstance(group.get("tasks"), list)
                    or any(not isinstance(task, dict) for task in group["tasks"])):
                invalid("无效的任务分组或任务")
        user = nested.get("user")
        level = user.get("level_info") if isinstance(user, dict) else None
        coin = level.get("coin") if isinstance(level, dict) else None
        if (isinstance(coin, bool) or not isinstance(coin, (int, float)) or coin < 0
                or (isinstance(coin, float) and not (-float("inf") < coin < float("inf")))):
            invalid("缺少有效的 H 币数据")
        snapshot = self.__extract_task_list(payload)
        daily = [task for task in snapshot["tasks"] if self.__is_daily_task(task)]
        if not any(self.__is_sign_task(task) for task in daily):
            invalid("缺少每日签到任务，无法确认任务状态")
        if any(not any(task.get("taskId") == task_id for task in daily) for task_id in ("1", "19", "31")):
            invalid("缺少核心每日分享任务，无法确认任务状态")
        for task in snapshot["tasks"]:
            if not self.__is_relevant_task(task):
                continue
            if not task.get("title") or task.get("state") not in (WAITING_STATE, FINISH_STATE):
                invalid("无效的任务标题或状态")
            if self.__is_daily_task(task) and not self.__is_sign_task(task) and not re.fullmatch(r"\d+", task.get("taskId", "")):
                invalid("每日任务缺少 task_id")
        current = {self.__task_key(task) for task in snapshot["tasks"]}
        expected = getattr(client, "expected_task_keys", [])
        if isinstance(expected, list) and expected:
            if any(key not in current for key in expected):
                invalid("回查时任务缺失，无法确认任务是否完成")
        else:
            client.expected_task_keys = [self.__task_key(task) for task in snapshot["tasks"]
                                         if self.__is_relevant_task(task)]
        return snapshot

    def __execute_task(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        if not self.__task_enabled(task):
            return {"ok": False, "unsupported": True, "message": "对应任务开关未启用"}
        try:
            if self.__is_sign_task(task):
                return self.__execute_sign(client)
            task_id = task.get("taskId")
            if task_id == "1":
                return self.__execute_share_post(task, client)
            if task_id == "19":
                return self.__execute_share_game_detail(task, client)
            if task_id == "31":
                return self.__execute_share_game_comment(task, client)
            if task_id == "33":
                return self.__execute_time_limit_task(task, client)
            if task_id == "24":
                return self.__execute_game_review_task(task, client)
            return {"ok": False, "unsupported": True, "message": f"未支持任务 task_id={task_id}"}
        except TaskListError:
            raise
        except Exception as err:
            return {"ok": False, "message": f"{task.get('title')} 请求异常 {err}"}

    def __execute_sign(self, client: HeyboxClient) -> Dict[str, Any]:
        sign_resp = client.get_json(PATH_SIGN)
        if not self.__is_ok_payload(sign_resp):
            return {"ok": False, "message": to_text(sign_resp.get("msg")) or "签到接口失败"}
        first_state = to_text((sign_resp.get("result") or {}).get("state"))
        if first_state == "ignore":
            return {"ok": True, "message": "今日已签到"}

        time.sleep(0.8)
        final_payload = client.get_json(PATH_STATE)
        result = final_payload.get("result") or {}
        status = to_text(final_payload.get("status"))
        state = to_text(result.get("state"))
        if (status == OK_STATE and state == WAITING_STATE
                and first_state in ("", OK_STATE, WAITING_STATE)):
            # 允许成功响应缺少初始 state；waiting 只记待结算，由完整任务列表确认。
            return {"ok": False, "pending": True, "message": "签到等待结算"}
        if status == OK_STATE and state in (OK_STATE, "ignore"):
            parts = []
            if result.get("sign_in_coin"):
                parts.append(f"+{result.get('sign_in_coin')}H币")
            if result.get("sign_in_exp"):
                parts.append(f"+{result.get('sign_in_exp')}经验")
            if result.get("sign_in_streak"):
                parts.append(f"连签{result.get('sign_in_streak')}天")
            return {"ok": True, "message": " ".join(parts) if parts else "签到完成"}
        return {"ok": False, "message": to_text(final_payload.get("msg")) or state or "签到失败"}

    def __execute_share_post(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        payload = client.get_json(PATH_FEEDS, FEEDS_QUERY_BASE)
        if not self.__is_ok_payload(payload):
            return {"ok": False, "message": f"{task.get('title')} 拉取帖子流失败"}
        posts = self.__extract_feed_candidates(payload)
        if not posts:
            return {"ok": False, "message": f"{task.get('title')} 没有可用帖子"}
        post = posts[0]

        time.sleep(1)
        view_payload = json.dumps({
            "duration": [{
                "id": int(post["linkId"]),
                "duration": POST_SHARE_VIEW_SECONDS,
                "duration_ms": POST_SHARE_VIEW_MILLISECONDS,
                "type": "link",
                "time": int(time.time()),
                "h_src": post["hSrc"],
            }],
            "shows": [],
            "disappear": [],
        }, ensure_ascii=False, separators=(",", ":"))
        view_resp = client.post_encrypted_form(PATH_VIEW_TIME, view_payload, {}, DATA_BASE)
        if not self.__is_ok_payload(view_resp):
            return {"ok": False, "message": f"{task.get('title')} view_time 上报失败"}

        self.__send_share_events(client, "link", {"link_id": post["linkId"], "h_src": post["hSrc"]})
        return self.__settle_share_task(task, client, f"link_id={post['linkId']}")

    def __execute_share_game_detail(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        payload = client.get_json(PATH_GAME_RECOMMEND, GAME_RECOMMEND_QUERY_BASE)
        if not self.__is_ok_payload(payload):
            return {"ok": False, "message": f"{task.get('title')} 拉取游戏列表失败"}
        games = self.__extract_recommend_game_candidates(payload)
        if not games:
            return {"ok": False, "message": f"{task.get('title')} 没有可用游戏"}
        game = games[0]
        time.sleep(1)
        self.__send_share_events(client, "game_detail", {"appid": game["appid"]})
        return self.__settle_share_task(task, client, f"appid={game['appid']}")

    def __execute_share_game_comment(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        recommend_payload = client.get_json(PATH_GAME_RECOMMEND, GAME_RECOMMEND_QUERY_BASE)
        if not self.__is_ok_payload(recommend_payload):
            return {"ok": False, "message": f"{task.get('title')} 拉取游戏列表失败"}
        games = self.__extract_recommend_game_candidates(recommend_payload)
        if not games:
            return {"ok": False, "message": f"{task.get('title')} 没有可用游戏"}
        game = games[0]
        comments_payload = client.get_json(PATH_GAME_COMMENTS, {**GAME_COMMENTS_QUERY_BASE, "appid": game["appid"]})
        if not self.__is_ok_payload(comments_payload):
            return {"ok": False, "message": f"{task.get('title')} 拉取游戏评论失败"}
        comment = self.__extract_game_comment_candidate(comments_payload)
        if not comment:
            return {"ok": False, "message": f"{task.get('title')} 评论列表缺少关键字段"}
        self.__send_share_events(client, "game_comment", {"link_id": comment["linkId"]})
        return self.__settle_share_task(task, client, f"appid={game['appid']}")

    def __delete_created_post(self, client: HeyboxClient, link_id: str) -> str:
        """Delete only the numeric post ID returned by this execution's create response."""
        try:
            response = client.post_json(PATH_BBS_DELETE, {"link_id": link_id})
            if self.__is_ok_payload(response):
                return ""
            reason = to_text(response.get("msg")) or to_text(response.get("status")) or "未知错误"
        except Exception as err:
            reason = str(err)
        return f"删除本次帖子失败 link_id={link_id}：{reason}"

    def __create_and_settle_post(self, task: Dict[str, Any], client: HeyboxClient,
                                 create, attempts: int, wait_seconds: float) -> Dict[str, Any]:
        """Check server settlement and clean up this attempt even if polling fails."""
        if self._stopped:
            return {"ok": False, "message": "插件已停止，未发布内容"}
        response = create()
        if not self.__is_ok_payload(response):
            return {"ok": False, "message": f"发布失败：{to_text(response.get('msg')) or response.get('status')}"}
        nested = response.get("result") if isinstance(response.get("result"), dict) else {}
        link_id = to_text(nested.get("link_id") or response.get("link_id"))
        if not re.fullmatch(r"[1-9]\d*", link_id):
            return {"ok": False, "cleanup_failed": True,
                    "message": "发布接口未返回有效 link_id，无法自动确认或删除，请检查账号内容"}
        result = {"ok": False, "message": f"已发布 link_id={link_id}，等待超时但任务未完成"}
        task_error = None
        try:
            for _ in range(attempts):
                if self._stopped:
                    result["message"] = "插件已停止，正在删除本次帖子"
                    break
                time.sleep(wait_seconds)
                snapshot = self.__fetch_snapshot(client)
                result["snapshot"] = snapshot
                after = self.__find_task_by_key(snapshot, self.__task_key(task))
                if after and after.get("state") == FINISH_STATE:
                    result.update(ok=True, message=f"{task.get('title')} 已完成，link_id={link_id}")
                    break
        except TaskListError as err:
            task_error = err
            result.update(ok=False, message=f"已发布 link_id={link_id}，回查任务失败：{err}")
        except Exception as err:
            result.update(ok=False, message=f"已发布 link_id={link_id}，回查任务失败：{err}")
        finally:
            cleanup_error = self.__delete_created_post(client, link_id)
        if cleanup_error:
            result.update(ok=False, cleanup_failed=True,
                          message=f"{result['message']}；{cleanup_error}")
        else:
            result["message"] += "；本次帖子已删除"
        if task_error is not None:
            raise TaskListError(result["message"]) from task_error
        return result

    def __execute_time_limit_task(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        """Port upstream task 33, including both topic_id locations in maxjia."""
        parsed = parse_maxjia(task.get("maxjia")) or {}
        params = parsed.get("params") if isinstance(parsed.get("params"), dict) else {}
        topic_id = to_text(params.get("topic_id") or parsed.get("topic_id"))
        if not re.fullmatch(r"[1-9]\d*", topic_id):
            return {"ok": False, "unsupported": True, "message": "限时发帖缺少有效 topic_id"}
        if not self._post_title or not self._post_content:
            return {"ok": False, "message": "请填写限时帖子标题和正文"}
        body = {"draft": "0", "topic_ids": topic_id, "link_tag": "27",
                "text": json.dumps([{"checked": False, "text": self._post_content, "type": "text"}],
                                   ensure_ascii=False, separators=(",", ":")),
                "title": self._post_title, "desc": self._post_content}
        return self.__create_and_settle_post(task, client, lambda: client.post_json(PATH_BBS_POST, body),
                                            attempts=1, wait_seconds=3 + SHARE_TASK_SETTLE_SECONDS)

    def __execute_game_review_task(self, task: Dict[str, Any], client: HeyboxClient) -> Dict[str, Any]:
        """Submit upstream task 24 through the App game impression endpoint."""
        parsed = parse_maxjia(task.get("maxjia")) or {}
        app_id = to_text(parsed.get("app_id"))
        if not re.fullmatch(r"[1-9]\d*", app_id):
            return {"ok": False, "unsupported": True, "message": "游戏评价缺少有效 app_id"}
        if not self._review_content:
            return {"ok": False, "message": "请填写游戏评价内容"}
        body = {"link_tag": "3", "appid": app_id, "score": str(self._review_score),
                "text": json.dumps([{"type": "text", "text": self._review_content}],
                                   ensure_ascii=False, separators=(",", ":")),
                "game_impression_post_type": "2"}
        return self.__create_and_settle_post(task, client,
                                            lambda: client.post_json(PATH_BBS_POST, body, {"h_src": ""}),
                                            attempts=7, wait_seconds=2)

    def __settle_share_task(self, task: Dict[str, Any], client: HeyboxClient, detail: str = "") -> Dict[str, Any]:
        time.sleep(SHARE_TASK_SETTLE_SECONDS)
        snapshot = self.__fetch_snapshot(client)
        after = self.__find_task_by_key(snapshot, self.__task_key(task))
        if after and after.get("state") == FINISH_STATE:
            return {"ok": True, "message": f"{task.get('title')} 完成 {detail}".strip(), "snapshot": snapshot}
        return {"ok": False, "message": f"{task.get('title')} 未完成"}

    def __send_share_events(self, client: HeyboxClient, source: str, extra: Dict[str, Any]):
        session_id = str(uuid.uuid4())
        for action in ("tap", "success"):
            payload = json.dumps({
                "events": [{
                    "type": "4" if action == "tap" else "3",
                    "path": "/share/behavior/tap" if action == "tap" else "/share/behavior/success",
                    "time": str(int(time.time())),
                    "addition": {**extra, "src": source, "plat": "WechatSession"},
                }],
            }, ensure_ascii=False, separators=(",", ":"))
            resp = client.post_encrypted_form(
                PATH_DATA_REPORT,
                payload,
                {"type": "104", "session_id": session_id},
                DATA_BASE,
            )
            if not self.__is_ok_payload(resp):
                raise RuntimeError(f"分享 {action} 上报失败 status={to_text(resp.get('status'))} msg={to_text(resp.get('msg'))}")
            if action == "tap":
                time.sleep(2)

    @staticmethod
    def __extract_task_list(payload: Dict[str, Any]) -> Dict[str, Any]:
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        user = result.get("user") if isinstance(result.get("user"), dict) else {}
        level_info = user.get("level_info") if isinstance(user.get("level_info"), dict) else {}
        groups = result.get("task_list") if isinstance(result.get("task_list"), list) else []

        tasks = []
        for group in groups:
            group_title = to_text(group.get("title"))
            task_list = group.get("tasks") if isinstance(group.get("tasks"), list) else []
            for item in task_list:
                report_extra = item.get("report_extra") if isinstance(item.get("report_extra"), dict) else {}
                awards = item.get("award_desc_v2") if isinstance(item.get("award_desc_v2"), list) else []
                award_texts = []
                for award in awards:
                    desc = to_text(award.get("desc"))
                    icon = to_text(award.get("icon"))
                    if "b9aca51c" in icon:
                        award_texts.append(f"{desc}经验")
                    elif "c10d89ae" in icon:
                        award_texts.append(f"{desc}H币")
                    elif "e63b192a" in icon:
                        award_texts.append(f"{desc}盒电")
                    elif desc:
                        award_texts.append(desc)
                tasks.append({
                    "groupTitle": group_title,
                    "title": to_text(item.get("title")),
                    "state": to_text(item.get("state")),
                    "stateDesc": to_text(item.get("state_desc")),
                    "taskId": to_text(report_extra.get("task_id")),
                    "taskType": to_text(item.get("type")),
                    "reportTaskType": to_text(report_extra.get("task_type")),
                    "maxjia": to_text(item.get("maxjia")),
                    "awardText": " ".join(filter(None, award_texts)),
                })

        return {
            "nickname": to_text(user.get("username")),
            "coin": to_text(level_info.get("coin")),
            "tasks": tasks,
        }

    @staticmethod
    def __collect_objects(root: Any, matcher, limit: int = 20) -> List[Dict[str, Any]]:
        out = []
        stack = [root]
        while stack:
            node = stack.pop()
            if not isinstance(node, (dict, list)):
                continue
            if isinstance(node, dict) and matcher(node):
                out.append(node)
                if len(out) >= limit:
                    break
            values = node if isinstance(node, list) else list(node.values())
            stack.extend(reversed(values))
        return out

    @staticmethod
    def __extract_feed_candidates(payload: Dict[str, Any]) -> List[Dict[str, str]]:
        links = ((payload.get("result") or {}).get("links") or [])
        if not isinstance(links, list):
            return []
        seen = set()
        out = []
        for item in links:
            link_id = to_text(item.get("link_id"))
            h_src = to_text(item.get("h_src"))
            if not re.fullmatch(r"[1-9]\d*", link_id) or not h_src:
                continue
            key = f"{link_id}|{h_src}"
            if key in seen:
                continue
            seen.add(key)
            out.append({"linkId": link_id, "hSrc": h_src})
        return out

    def __extract_recommend_game_candidates(self, payload: Dict[str, Any]) -> List[Dict[str, str]]:
        nested = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        sections = nested.get("all_list")
        if not isinstance(sections, list):
            return []
        objects = []
        videos = []
        for section in sections:
            if not isinstance(section, dict):
                continue
            if section.get("type") == "game_card_duo" and isinstance(section.get("games"), list):
                objects.extend(section["games"])
            elif section.get("type") == "middle_game_card_video":
                videos.append(section.get("game"))
        seen = set()
        out = []
        for obj in objects + videos:
            if not isinstance(obj, dict):
                continue
            appid = to_text(obj.get("appid"))
            h_src = to_text(obj.get("h_src"))
            if not re.fullmatch(r"[1-9]\d*", appid) or not h_src:
                continue
            key = (appid, h_src)
            if key not in seen:
                seen.add(key)
                out.append({"appid": appid, "hSrc": h_src})
        return out

    @staticmethod
    def __extract_game_comment_candidate(payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
        links = ((payload.get("result") or {}).get("links") or [])
        if not isinstance(links, list):
            return None
        for item in links:
            link_id = to_text(item.get("linkid"))
            h_src = to_text(item.get("h_src"))
            user_id = to_text(item.get("userid"))
            if re.fullmatch(r"[1-9]\d*", link_id) and re.fullmatch(r"[1-9]\d*", user_id) and h_src:
                return {"linkId": link_id, "hSrc": h_src, "userId": user_id}
        return None

    @staticmethod
    def __is_ok_payload(payload: Dict[str, Any]) -> bool:
        return to_text((payload or {}).get("status")) == OK_STATE

    @staticmethod
    def __task_key(task: Dict[str, Any]) -> str:
        return f"{task.get('taskId')}|{task.get('title')}"

    def __find_task_by_key(self, snapshot: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
        for task in snapshot.get("tasks", []):
            if self.__task_key(task) == key:
                return task
        return None

    @staticmethod
    def __is_sign_task(task: Dict[str, Any]) -> bool:
        return task.get("taskType") == "sign"

    def __is_daily_task(self, task: Dict[str, Any]) -> bool:
        return self.__is_sign_task(task) or task.get("reportTaskType") == "daily"

    def __is_relevant_task(self, task: Dict[str, Any]) -> bool:
        """Include upstream implemented time-limit tasks in the account task list."""
        return self.__is_daily_task(task) or task.get("taskId") in {"1", "19", "31", "33", "24"}

    def __task_enabled(self, task: Dict[str, Any]) -> bool:
        """Keep public content writes separate from existing daily share settings."""
        if self.__is_sign_task(task):
            return True
        if task.get("taskId") == "33":
            return self._time_limit_tasks
        if task.get("taskId") == "24":
            return self._game_review_tasks
        return self._share_tasks

    def __load_account_configs(self, config: Dict[str, Any]) -> List[Dict[str, Any]]:
        accounts = []
        for index in range(1, self.MAX_ACCOUNT_COUNT + 1):
            accounts.append({
                "enabled": bool(config.get(f"account_{index}_enabled", index == 1)),
                "name": self.__clean(config.get(f"account_{index}_name")),
                "cookie": self.__clean(config.get(f"account_{index}_cookie")),
            })
        return accounts

    def __finish(self, success: bool, title: str, message: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        result = {
            "success": success,
            "title": title,
            "message": message,
            "time": datetime.now(ZoneInfo(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S"),
            "items": items,
        }
        self._last_result = result
        try:
            self.save_data("last_result", result)
        except Exception as err:
            logger.warning(f"{self.plugin_name} 保存执行结果失败：{err}")
        if self._notify:
            try:
                detail = "\n".join([
                    f"{'成功' if item.get('success') else '失败'} {item.get('name')}: {item.get('message')}"
                    for item in items
                ])
                options = {}
                if hasattr(_PluginBase, "get_notification_types"):
                    options["notice_type"] = "task_result"
                    options["template_vars"] = {
                        "success": success, "run_time": result["time"],
                        "account_count": len(items),
                        "success_count": sum(bool(item.get("success")) for item in items),
                    }
                self.post_message(title=f"{self.plugin_name}：{title}", text=f"{message}\n{detail}".strip(), **options)
            except Exception as err:
                logger.warning(f"{self.plugin_name} 发送通知失败：{err}")
        return result

    def __save_config(self):
        config = {
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "notify": self._notify,
            "cron": self._cron,
            "timeout": self._timeout,
            "retry_count": self._retry_count,
            "retry_interval": self._retry_interval,
            "share_tasks": self._share_tasks,
            "time_limit_tasks": self._time_limit_tasks,
            "game_review_tasks": self._game_review_tasks,
            "post_title": self._post_title,
            "post_content": self._post_content,
            "review_content": self._review_content,
            "review_score": self._review_score,
            "account_count": self._account_count,
        }
        for index, account in enumerate(self._account_configs[:self.MAX_ACCOUNT_COUNT], start=1):
            config.update({
                f"account_{index}_enabled": bool(account.get("enabled")),
                f"account_{index}_name": account.get("name") or "",
                f"account_{index}_cookie": account.get("cookie") or "",
            })
        self.update_config(config)

    @staticmethod
    def __item(success: bool, name: str, heybox_id: str, message: str, detail: str = "") -> Dict[str, Any]:
        return {
            "success": success,
            "name": name,
            "heybox_id": heybox_id,
            "message": message or "",
            "detail": detail or "",
        }

    @staticmethod
    def __col_switch(model: str, label: str, md: int) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [{"component": "VSwitch", "props": {"model": model, "label": label}}],
        }

    @staticmethod
    def __col_text(model: str, label: str, placeholder: str, md: int, field_type: str = "text") -> dict:
        props = {"model": model, "label": label, "placeholder": placeholder}
        if field_type:
            props["type"] = field_type
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [{"component": "VTextField", "props": props}],
        }

    @staticmethod
    def __account_config_card(index: int) -> dict:
        show_props = {"show": f"{{{{ account_count >= {index} }}}}"} if index > 1 else {}
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mb-3", **show_props},
            "content": [
                {"component": "VCardTitle", "props": {"class": "text-subtitle-1"}, "text": f"账号 {index}"},
                {
                    "component": "VCardText",
                    "content": [
                        {
                            "component": "VRow",
                            "content": [
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 3},
                                    "content": [{"component": "VSwitch", "props": {"model": f"account_{index}_enabled", "label": "启用"}}],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12, "md": 9},
                                    "content": [{
                                        "component": "VTextField",
                                        "props": {
                                            "model": f"account_{index}_name",
                                            "label": "账号名称",
                                            "placeholder": "可选",
                                        },
                                    }],
                                },
                                {
                                    "component": "VCol",
                                    "props": {"cols": 12},
                                    "content": [{
                                        "component": "VTextarea",
                                        "props": {
                                            "model": f"account_{index}_cookie",
                                            "label": "Cookie",
                                            "placeholder": "pkey=xxx;x_xhh_tokenid=xxx;imei=设备IMEI;device_info=设备型号;os_version=16;dw=411;",
                                            "rows": 3,
                                            "auto-grow": True,
                                        },
                                    }],
                                },
                            ],
                        },
                    ],
                },
            ],
        }

    @staticmethod
    def __clean(value: Any) -> str:
        return str(value or "").strip()

    @staticmethod
    def __to_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
