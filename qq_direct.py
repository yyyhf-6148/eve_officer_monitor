# -*- coding: utf-8 -*-
"""
QQ 直连客户端: 本地直接连接官方 QQ 机器人网关(qq-botpy),无需独立服务器
- 独立线程+事件循环,发送群告警消息
- 支持群内 @机器人 whoami 获取 group_openid
"""
import asyncio
import threading
import time


class QQDirectClient:
    def __init__(self, appid: str, secret: str, log_cb=print):
        self.appid = appid
        self.secret = secret
        self.log = log_cb
        self.connected = threading.Event()
        self._loop = None
        self._bot = None
        self._thread = None
        self._stop = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        import botpy
        from botpy.message import GroupMessage

        client = self

        class Bot(botpy.Client):
            async def on_ready(self):
                client._loop = asyncio.get_running_loop()
                client.connected.set()
                client.log(f"QQ 机器人已上线: {self.robot.name}")

            async def _whoami(self, message: GroupMessage):
                if (message.content or "").strip().lower() == "whoami":
                    gid = message.group_openid
                    client.log(f"收到 whoami,群 group_openid={gid}")
                    await self.api.post_group_message(
                        group_openid=gid, msg_type=0,
                        content=f"本群 group_openid：\n{gid}\n\n把它填到监控软件的「群组ID」里。",
                        msg_id=message.id)

            async def on_group_at_message_create(self, message: GroupMessage):
                await self._whoami(message)

            async def on_group_message_create(self, message: GroupMessage):
                await self._whoami(message)

        while not self._stop:
            try:
                self.log("正在连接 QQ 机器人网关...")
                self._bot = Bot(intents=botpy.Intents(public_messages=True))
                self._bot.run(appid=self.appid, secret=self.secret)
            except Exception as e:
                self.log(f"QQ 连接断开: {e}")
            self.connected.clear()
            self._loop = None
            if not self._stop:
                time.sleep(10)

    def send(self, character: str, npc: str, group_openid: str):
        """同步发送群告警(线程安全), 返回 (ok, detail)"""
        if not self.connected.is_set() or self._loop is None:
            return False, "QQ 未连接"
        text = f"角色：{character}\n检测到指定NPC：{npc}"
        future = asyncio.run_coroutine_threadsafe(
            self._bot.api.post_group_message(
                group_openid=group_openid, msg_type=0, content=text),
            self._loop)
        try:
            future.result(timeout=15)
            return True, "ok"
        except Exception as e:
            return False, str(e)

    def stop(self):
        self._stop = True
        self.connected.clear()
