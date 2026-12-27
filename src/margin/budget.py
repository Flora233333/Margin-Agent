"""深度调研的 token 预算：发请求前先按最多会用多少扣掉，拿到结果后把没用完的退回。

为什么要先扣：3 个子 Agent 同时在调模型，等用完再记，谁都以为还够，合起来就超了。
余额在 attempts 的两列（查找一份、写作一份），每次调用在 llm_calls 记一行，
两边在同一个事务里改，所以不会对不上。为什么不放 Redis：反正每次调用都要写数据库记账。

三种崩溃：
    预扣提交之前    自动回滚，等于没发生
    预扣之后、结算前  按预扣的数算作花掉：请求可能已经发出去、已经收费了，宁可多算
    结算之后       已经对好
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from .lease import Lease, LeaseLost
from .llm import LLMCallRecord, current_llm_call_scope
from .models import Attempt, LLMCall


class OutOfBudget(Exception):
    """剩下的额度不够再发一次请求。"""

    error_code = "out_of_budget"


def estimate_tokens(value: Any) -> int:
    """粗算有多少 token，宁多勿少：实测 786 次请求，每个字符最多 0.495 个 token。"""
    return len(json.dumps(value, ensure_ascii=False)) // 2 + 1


class Budget:
    """一次深度调研的账。每次真正发出的请求（包括重试）都要走一遍 reserve 和 settle。"""

    def __init__(self, engine: Engine, lease: Lease) -> None:
        self.engine = engine
        self.lease = lease

    @staticmethod
    def _pot(purpose: str):
        """子 Agent 查资料（harness）用查找那份，其余都用写作那份。"""
        return Attempt.search_tokens_left if purpose == "harness" else Attempt.write_tokens_left

    def reserve(self, model: str, tokens: int, wait_ms: int, http_retry: int) -> int:
        """扣掉这么多，记一行 reserved，返回这一行的编号。额度不够抛 OutOfBudget。"""
        scope = current_llm_call_scope()
        left = self._pot(scope.purpose)
        mine = (Attempt.id == self.lease.attempt_id, Attempt.lease_epoch == self.lease.epoch,
                Attempt.status == "running")
        with Session(self.engine) as session, session.begin():
            # 一条 UPDATE 同时做三件事：是不是还归我执行、够不够、扣掉。几个线程同时来也不会扣成负数
            taken = session.execute(
                update(Attempt).where(*mine, left >= tokens).values({left: left - tokens}))
            if taken.rowcount == 0:
                if session.scalar(select(Attempt.id).where(*mine)) is None:
                    raise LeaseLost
                raise OutOfBudget
            call = LLMCall(
                attempt_id=self.lease.attempt_id, lease_epoch=self.lease.epoch,
                purpose=scope.purpose, item_no=scope.item_no, step_no=scope.step_no,
                turn_retry=scope.turn_retry, http_retry=http_retry, model=model,
                started_at=datetime.now(UTC), wait_ms=wait_ms, status="reserved",
                reserved_tokens=tokens,
            )
            session.add(call)
            session.flush()
            return call.id

    def settle(self, call_id: int, record: LLMCallRecord, *, billed: bool) -> None:
        """记下结果，把多扣的退回。之后 reserved_tokens 就是最终算作花掉的数。

        billed：接口有没有真的开始处理。被拒绝（429、502）或没连上的不收费，全退；
        中途断开的不知道用了多少，按预扣的算。
        """
        with Session(self.engine) as session, session.begin():
            call = session.get_one(LLMCall, call_id)
            if record.prompt_tokens is not None and record.completion_tokens is not None:
                spent = record.prompt_tokens + record.completion_tokens
            else:
                spent = call.reserved_tokens if billed else 0
            left = self._pot(call.purpose)
            attempt = update(Attempt).where(Attempt.id == call.attempt_id)
            if call.purpose == "plan":
                # 用户已经确认、换成正式预算了，列清单时的调用才来结算：不能退进正式预算里
                attempt = attempt.where(Attempt.search_tokens_left.is_(None))
            session.execute(attempt.values({left: left + call.reserved_tokens - spent}))
            call.reserved_tokens = spent
            call.status = record.status
            call.started_at = record.started_at
            call.first_token_ms = record.first_token_ms
            call.duration_ms = record.duration_ms
            call.prompt_tokens = record.prompt_tokens
            call.completion_tokens = record.completion_tokens
