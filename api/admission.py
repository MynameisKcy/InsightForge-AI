"""应用级账号准入及单进程滚动限额。"""
import os
import threading
import time
from collections import deque

from fastapi import Depends, HTTPException, Request

from api.auth import require_auth


class RequestBudget:
    """按单调时钟维护有界时间窗，锁内完成检查和扣减。"""

    def __init__(self, seconds: int, maximum: int):
        self.seconds = seconds
        self.maximum = maximum
        self._events = {}
        self._lock = threading.Lock()

    def charge(self, identity: str):
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.seconds
            if len(self._events) >= 4096 and identity not in self._events:
                self._events = {k: v for k, v in self._events.items() if v[-1] > cutoff}
                if identity not in self._events and len(self._events) >= 4096:
                    raise HTTPException(429, "请求过于频繁，请稍后重试")
            timestamps = self._events.setdefault(identity, deque())
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if len(timestamps) >= self.maximum:
                raise HTTPException(429, "请求次数已达上限，请稍后重试")
            timestamps.append(now)


_auth_budget = RequestBudget(60, 20)
_model_minute = RequestBudget(60, 10)
_model_day = RequestBudget(86400, 100)
_all_models = RequestBudget(86400, 500)
_slots = threading.BoundedSemaphore(8)


def check_login_rate(request: Request):
    _auth_budget.charge(request.client.host if request.client else "unknown")


async def require_model_access(user=Depends(require_auth)):
    """模型、向量化和重排共享服务端额度，按不可修改的用户 ID 明确授权。"""
    allowed = os.getenv("INSIGHTFORGE_MODEL_USER_IDS", "").split(",")
    uid = user["user_id"]
    if not uid or uid not in {item.strip() for item in allowed}:
        raise HTTPException(403, "此账号尚未获授权使用模型服务，请联系管理员")
    _model_minute.charge(uid)
    _model_day.charge(uid)
    _all_models.charge("service")
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "当前模型请求过多，请稍后重试")
    try:
        yield user
    finally:
        _slots.release()
