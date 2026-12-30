"""在 MP V3 测试环境中验证通知声明、实际消息模型及模板渲染，隔离外部发送。"""
import unittest
from unittest.mock import MagicMock, patch

import pytest

bootstrap = pytest.importorskip("app.testing.bootstrap")
bootstrap.ensure_sites_stub()
from app.application.chain.context import configure_chain_runtime_context_provider
from app.application.messaging.template.plugin import plugin_notice_variables, validate_plugin_template_vars
from app.application.messaging.template.sandbox import render_field
from app.schemas.types import ContentType, MessageType
from app.sdk.plugin import _PluginBase


class NotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # STRM 模块导入时构造 StorageChain，不启动真实的存储服务。
        configure_chain_runtime_context_provider(MagicMock)
        cls.addClassCleanup(configure_chain_runtime_context_provider, None)
        from heyboxsignin import HeyboxSignin
        from temoxsignin import TemoxSignin
        from redisautorestart import RedisAutoRestart
        from p115strmhelper import P115StrmHelper
        cls.plugins = [HeyboxSignin, TemoxSignin, RedisAutoRestart, P115StrmHelper]

    def setUp(self):
        self.heybox, self.temox, self.redis, self.strm = [object.__new__(cls) for cls in self.plugins]
        for plugin in (self.heybox, self.temox, self.redis, self.strm):
            plugin.chain = MagicMock()
            plugin.save_data = MagicMock()

    def check_notice(self, plugin, kind, **expected):
        call = plugin.chain.post_message.call_args
        message = call.args[0]
        self.assertEqual(message.ctype, ContentType.PluginMessage)
        notice = plugin_notice_variables(message)
        self.assertEqual(notice["plugin_id"], type(plugin).__name__)
        sample = next(entry.sample for entry in plugin.get_notification_types() if entry.type == kind)
        variables = call.kwargs.get("_plugin_template_vars", {})
        self.assertEqual(variables.keys(), validate_plugin_template_vars(sample.variables).keys())
        for key, value in expected.items():
            self.assertEqual(variables[key], value)
        text = render_field("{{ notice.type }} {{ notice.text }}", {"notice": notice, **variables})
        self.assertEqual(text, f"{kind} {message.text}")

    def test_daily_results(self):
        self.heybox._HeyboxSignin__finish(False, "执行失败", "任务完成", [
            {"success": True, "name": "甲"}, {"success": False, "name": "乙"}])
        self.check_notice(self.heybox, "task_result", account_count=2, success_count=1, success=False)
        self.temox._TemoxSignin__finish(True, "已登录", "已获得奖励")
        self.check_notice(self.temox, "signin_result", success=True)

    def test_redis(self):
        self.redis._restart_mode = "notify"
        self.redis._RedisAutoRestart__trigger_restart("异常")
        self.check_notice(self.redis, "restart_trigger")
        self.redis._RedisAutoRestart__finish(False, "异常", "异常", "检测失败", False, 2)
        self.check_notice(self.redis, "check_result", failure_count=2, restart_triggered=False)

    def test_strm(self):
        from p115strmhelper.core import message
        with patch.object(message, "configer", plugin_instance=self.strm):
            message.post_message(mtype=MessageType.Plugin, title="同步", text="已完成")
            self.check_notice(self.strm, "task_result")
            message.post_message(userid="42", title="交互", text="回复")
            self.assertIsNone(self.strm.chain.post_message.call_args.args[0].plugin_notice)
        message.UploadNotifyAggregator(self.strm)._send_batch([
            message.UploadResult(True, "a", 23), message.UploadResult(False, "b", 24)])
        self.check_notice(self.strm, "upload_batch", file_count=2, success_count=1, failure_count=1)

    def test_old_sdk_keeps_plain_message_and_notify_switch(self):
        self.temox.post_message = MagicMock()
        with patch.object(_PluginBase, "get_notification_types"):
            del _PluginBase.get_notification_types
            self.temox._TemoxSignin__finish(True, "已登录", "奖励")
            self.temox.post_message.assert_called_once_with(title=f"{self.temox.plugin_name}：已登录", text="奖励")
            self.temox._notify = False
            self.temox._TemoxSignin__finish(True, "已登录", "奖励")
            self.assertEqual(self.temox.post_message.call_count, 1)
