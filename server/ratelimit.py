#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验流限速模块：所有验流脚本共享同一个速率上限。

2026-11-29：120 并发同时拉流时瞬时需求近 1Gbps，而出口峰值只有 200Mbps。
一验流就把出口打满，用户看直播跟着卡，验流自己读不满预算还会大批误判。
这里用全局令牌桶把验流的合计速率压在出口的一小部分里。
"""
import asyncio
import os
import time


class Bucket:
    __slots__ = ("rate", "cap", "tokens", "ts", "lock")

    def __init__(self, mbps: float):
        self.rate = max(1.0, float(mbps)) * 125000.0   # Mbps -> bytes/s
        self.cap = self.rate * 1.0
        self.tokens = self.cap * 0.4
        self.ts = time.monotonic()
        self.lock = asyncio.Lock()

    async def take(self, n: int):
        if n <= 0:
            return
        while True:
            async with self.lock:
                now = time.monotonic()
                self.tokens = min(self.cap, self.tokens + (now - self.ts) * self.rate)
                self.ts = now
                if self.tokens >= n:
                    self.tokens -= n
                    return
                wait = (n - self.tokens) / self.rate
            await asyncio.sleep(min(max(wait, 0.002), 0.5))


VB = Bucket(float(os.environ.get("MCAST_VERIFY_MBPS", "64")))
